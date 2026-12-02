"""Mock experiment_controller.

Subscribes to the server's /control WebSocket and answers one question per
frame: is the rat facing its target? The rules live in judge.py; in short:

    arena     the circle drawn in the gui, relayed to the heading API; no
              rule reads it, it is drawn on the map and passed on
    heading   neck -> nose (back -> neck when the nose is not detected)
    target    the direction from the rat's nose (its neck without a nose,
              like the heading) to the target FEEDER, recalculated every frame
    verdict   CORRECT while the heading is within DELTA_ANGLE of the target

Feeders are static keypoints the operator placed (gui edit mode) and the
server sends with every frame. Which one is the target is set here, at
startup by TARGET_FEEDER and at any time by a set_target command on the
heading API (controller_api.py).

With no target feeder there is nothing to face, so nothing is judged.

Unjudged states are reported as themselves, never folded into INCORRECT:
NO HEADING (no rat, missing required neck/nose/back, or a degenerate vector),
NO TARGET (no target feeder selected, or its position is unknown) and
AT_REWARD_SITE (the nose, or neck if the nose is unavailable, is within
feeder_radius_px of the target). "The rat is facing the wrong way" and
"we could not see the rat" are different facts, and only one is about the
animal.

The window is a top-down map of the camera frame: feeders as blue dots, the
target feeder orange with its AT_REWARD_SITE zone, the schematic rat fitted to its
detection box, the dashed line to the target with the accepted sector, and
the heading arrow - green inside the sector, red outside. Everything is drawn
from the same judge() result that is scored.

Bearings are compass-style: 0 = up on the image, increasing clockwise.

VIS_MIN comes from .env, but the server also publishes the live value in every
payload, so the control panel can move it mid-run and this window follows on
the next frame. gui.py reads the same number for which keypoints it draws.

It sends nothing back to the server. It does publish its verdicts: a
WebSocket on CONTROLLER_API_PORT (default 8002) pushes them averaged over
every CONTROLLER_PUBLISH_MS (default 100) - see controller_api.py.
"""

import asyncio
import json
import math
import os
import sys
import time
import urllib.request

import cv2
import numpy as np
import websockets

# Natively shared/ is a sibling directory; in the image envfile.py is flat
# beside this file. Guarded, like server/server.py.
_shared = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       os.pardir, "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)

# The repo's .env, for a native run: SERVER_URL, DELTA_ANGLE, VIS_MIN and
# TARGET_FEEDER below are read at import. Compose passes the same file's
# contents to the containers and the image has no .env, so this is a no-op
# there. An already-set variable wins over the file.
try:
    import envfile
    envfile.autoload(__file__,
                     log=lambda m: print(f"[controller] {m}", flush=True))
except ImportError:                  # an image without envfile.py: env is set
    pass

import judge
from controller_api import (HeadingAPI, HeadingWindow, RECORDING_MSG_VERSION,
                            env_config, parse_feeder)

SERVER_URL = os.environ.get("SERVER_URL", "ws://server:8000").rstrip("/")
WIN = "mock controller - rat heading"


def _env_float(name, default, lo=None, hi=None):
    """A float from the environment, clamped, with a loud fallback.

    A typo here is silently wrong for a whole session otherwise: the window
    would show a sector nobody asked for and score every frame against it.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        print(f"[controller] {name}={raw!r} is not a number - using {default}",
              flush=True)
        return default
    if lo is not None and val < lo or hi is not None and val > hi:
        clamped = min(hi, max(lo, val)) if lo is not None and hi is not None else val
        print(f"[controller] {name}={val} is outside [{lo}, {hi}] - using {clamped}",
              flush=True)
        return clamped
    return val


def _env_feeder(name):
    """TARGET_FEEDER: 1..9, or None (blank): no target until set_target."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return parse_feeder(int(raw))
    except ValueError:
        print(f"[controller] {name}={raw!r} is not a feeder number 1..9 - "
              f"no target until set_target", flush=True)
        return None


# The half-width of the sector around the target direction counted as on
# target: the accepted zone spans 2*DELTA_ANGLE. 180 would accept every
# heading, which is allowed - a legitimate "always correct" control
# condition - but it is the ceiling.
#
# NO LONGER A JUDGING FALLBACK. The number that decides CORRECT comes from
# the authored protocol, which the capture server adopts and publishes in
# every /control payload; if it published none, this process judges nothing
# rather than filling the gap from its own environment. A controller that
# supplied its own delta would produce verdicts pinned to nothing while
# looking exactly like verdicts pinned to a protocol, and that is invisible in
# the data afterwards.
#
# It survives only for the heading-only helper below, which has no target and
# so reaches no verdict at all.
DELTA_ANGLE = _env_float("DELTA_ANGLE", 20.0, lo=0.0, hi=180.0)
# the target feeder at startup; the heading API's set_target changes it
TARGET_FEEDER = _env_feeder("TARGET_FEEDER")
# back -> neck when the nose is not detected
NECK_FALLBACK = os.environ.get("HEADING_NECK_FALLBACK", "1").strip().lower() \
    not in ("0", "false", "no", "off")

# How sure the model has to be about a keypoint before it is used. Two
# sources, on purpose: the env var is the startup value; every payload then
# carries the server's live value, which wins, because that is the one the
# control panel edits.
VIS_MIN = _env_float("VIS_MIN", 0.25, lo=0.0, hi=1.0)

# the controller's target state, shared by the window and the heading API
TARGET = judge.Target(TARGET_FEEDER)

KP_NAMES = judge.KP_NAMES

# The map: the camera frame scaled to MAP_W wide (at most MAX_MAP_H tall), with
# a text band above and below.
MAP_W = int(_env_float("CONTROLLER_MAP_WIDTH", 640, lo=320, hi=1920))
MAX_MAP_H = 900
TOP, BOTTOM = 66, 80
MIN_ARROW = 60                       # px: the heading arrow never gets shorter

# Green and red mean exactly one thing on this canvas: the verdict. The rat is
# neutral grey, the feeders blue, the target feeder orange - a red target a red
# arrow points at would read as "it points at the red thing, so it is right".
BODY_COL = (165, 165, 165)          # BGR
NOSE_COL = (255, 255, 255)
DIM = (80, 80, 80)
GREY = (150, 150, 150)
BOX_COL = (95, 95, 95)
MAP_BG = (28, 28, 28)
MAP_EDGE = (70, 70, 70)
OK_COL = (90, 240, 90)              # heading inside the sector
WALL_OK_COL = (0, 220, 255)         # correct by the wall-heading rule
BAD_COL = (60, 60, 255)             # heading outside it - gui.py's red
TARGET_COL = (110, 200, 110)        # the dashed target line
EDGE_COL = (55, 120, 55)            # the two sector edges
FILL_COL = (60, 140, 60)            # the shaded wedge
ARENA_COL = (210, 210, 210)         # light grey: the arena boundary
FEEDER_COL = (230, 150, 40)         # blue: a feeder
TARGET_FEEDER_COL = (0, 165, 255)   # orange: the target feeder and its zone
STATE_COL = {judge.CORRECT: OK_COL, judge.INCORRECT: BAD_COL}



def _rat_outline(n=12):
    """Points on the schematic rat's outline, in its own units (L = 1, nose
    along +x): what draw_rat() paints, sampled. Fitting these rather than
    the drawing's bounding rectangle keeps a diagonal rat from shrinking -
    the rectangle's corners are empty."""
    pts = [(math.cos(2 * math.pi * k / n), 0.55 * math.sin(2 * math.pi * k / n))
           for k in range(n)]                                    # body
    pts += [(-0.95, 0.0), (-1.7, 0.30), (-2.35, -0.1)]           # tail
    for (x, y), r in (((1.15, 0.0), 0.42), ((1.0, 0.5), 0.2), ((1.0, -0.5), 0.2),
                      ((1.5, 0.0), 0.14), ((0.5, 0.62), 0.12), ((0.5, -0.62), 0.12),
                      ((-0.5, 0.62), 0.12), ((-0.5, -0.62), 0.12)):
        pts += [(x + r * math.cos(2 * math.pi * k / 8), y + r * math.sin(2 * math.pi * k / 8))
                for k in range(8)]                               # head, ears, nose, feet
    return pts


RAT_OUTLINE = _rat_outline()


def _rot(x, y, ang, cx, cy):
    """Rotate local (x, y) by `ang` rad (screen space, y-down) and offset."""
    c, s = math.cos(ang), math.sin(ang)
    return (int(round(cx + x * c - y * s)), int(round(cy + x * s + y * c)))


def bearing_to_screen(bearing_deg):
    """Compass bearing (0 = up, clockwise) -> screen angle in radians.

    Screen space has y pointing down, so "up" is -90 degrees off +x. The
    inverse of judge.bearing; the two have to agree or the drawn sector and
    the judged heading would be measured from different zeros.
    """
    return math.radians(bearing_deg - 90.0)


ang_diff = judge.ang_diff


def heading_from(objs, w, h, names, vis_min=None):
    """(angle_rad_screen, bearing_deg) of the first object, or None.

    Kept for callers of the old API; judge.judge() is the full answer.
    """
    floor = VIS_MIN if vis_min is None else vis_min
    res = judge.judge({"objects": objs, "source_size": [w, h],
                       "keypoint_names": names},
                      judge.Target(), DELTA_ANGLE, floor, NECK_FALLBACK)
    if res["heading"] is None:
        return None
    return bearing_to_screen(res["heading"]), res["heading"]


def delta_of(data):
    """The sector half-width in force, or None - meaning nothing is judged.

    Only the capture server can answer this, because only it has adopted the
    protocol. A payload that carries no delta_angle is a rig with no protocol
    in force (or a capture server too old to say), and the honest answer is
    None: frames come back NO PROTOCOL rather than judged against a number
    this process invented.
    """
    value = (data or {}).get("delta_angle")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def judge_frame(data, target=None):
    """judge.judge() with the settings in force and the payload's floor."""
    floor = data.get("vis_min")
    floor = VIS_MIN if floor is None else float(floor)
    return judge.judge(data, target or TARGET, delta_of(data), floor,
                       NECK_FALLBACK)


class MapGeom:
    """Source pixels -> canvas pixels for one frame size."""

    def __init__(self, w, h):
        w, h = max(int(w or 1), 1), max(int(h or 1), 1)
        s = MAP_W / w
        if h * s > MAX_MAP_H:
            s = MAX_MAP_H / h
        self.s = s
        self.mw, self.mh = int(round(w * s)), int(round(h * s))
        self.W = max(MAP_W, self.mw)
        self.H = TOP + self.mh + BOTTOM
        self.ox, self.oy = (self.W - self.mw) // 2, TOP

    def pt(self, p):
        return (int(round(self.ox + p[0] * self.s)), int(round(self.oy + p[1] * self.s)))


def _dashed(canvas, p0, p1, col, thickness=2, dash=11, gap=8):
    """A dashed straight line. cv2 has no line style, so step along it."""
    (x0, y0), (x1, y1) = p0, p1
    span = math.hypot(x1 - x0, y1 - y0)
    if span < 1.0:
        return
    ux, uy = (x1 - x0) / span, (y1 - y0) / span
    t = 0.0
    while t < span:
        end = min(t + dash, span)
        cv2.line(canvas,
                 (int(round(x0 + ux * t)), int(round(y0 + uy * t))),
                 (int(round(x0 + ux * end)), int(round(y0 + uy * end))),
                 col, thickness, cv2.LINE_AA)
        t = end + gap


def _ray(o, bearing_deg, r):
    """Endpoint of a ray of length `r` leaving `o` on `bearing_deg`."""
    a = bearing_to_screen(bearing_deg)
    return (int(round(o[0] + r * math.cos(a))), int(round(o[1] + r * math.sin(a))))


def _label(canvas, text, org, col, scale=0.45):
    """Text with a dark outline, readable on any background."""
    cv2.putText(canvas, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), 3,
                cv2.LINE_AA)
    cv2.putText(canvas, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, col, 1,
                cv2.LINE_AA)


def fit_rat(box, ang):
    """(cx, cy, L) placing the rotated schematic rat inside `box` (canvas px).

    The box is axis-aligned but the rat is not, so the fit uses the ROTATED
    drawing's extent: a diagonal rat's box is much larger than its body, and
    fitting the unrotated length would draw it too big (static_keypoints.md C18).
    """
    c, s = math.cos(ang), math.sin(ang)
    pts = [(x * c - y * s, x * s + y * c) for x, y in RAT_OUTLINE]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    ext_x, ext_y = max(xs) - min(xs), max(ys) - min(ys)
    mid_x, mid_y = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    x1, y1, x2, y2 = box
    bw, bh = max(x2 - x1, 1), max(y2 - y1, 1)
    L = 0.95 * min(bw / ext_x, bh / ext_y)
    return (x1 + x2) / 2 - mid_x * L, (y1 + y2) / 2 - mid_y * L, L


def draw_rat(canvas, cx, cy, ang, L, col=BODY_COL, nose_col=NOSE_COL, dim=False):
    """Schematic top-down rat, nose along +local-x, rotated by `ang` (rad)."""
    if dim:
        col, nose_col = DIM, DIM
    th = 1 if L < 12 else 2
    deg = math.degrees(ang)

    def r(v):
        return max(1, int(round(v)))

    cv2.ellipse(canvas, (int(round(cx)), int(round(cy))), (r(L), r(L * 0.55)), deg,
                0, 360, col, th, cv2.LINE_AA)
    tail = np.array([_rot(-L * 0.95, 0, ang, cx, cy), _rot(-L * 1.7, L * 0.30, ang, cx, cy),
                     _rot(-L * 2.35, -L * 0.1, ang, cx, cy)], np.int32)
    cv2.polylines(canvas, [tail], False, col, th, cv2.LINE_AA)
    for sx in (-0.5, 0.5):
        for sy in (-1.0, 1.0):
            cv2.circle(canvas, _rot(L * sx, sy * L * 0.62, ang, cx, cy), r(L * 0.12),
                       col, -1, cv2.LINE_AA)
    cv2.circle(canvas, _rot(L * 1.15, 0, ang, cx, cy), r(L * 0.42), col, th, cv2.LINE_AA)
    for sy in (-1.0, 1.0):
        cv2.circle(canvas, _rot(L * 1.0, sy * L * 0.5, ang, cx, cy), r(L * 0.2), col, th,
                   cv2.LINE_AA)
    cv2.circle(canvas, _rot(L * 1.5, 0, ang, cx, cy), r(L * 0.14), nose_col, -1, cv2.LINE_AA)


def draw_arena_circle(canvas, g, data, res):
    """The arena's boundary, as the gui drew it. Nothing is judged by it.

    Behind everything else, and in grey: it is the room, not a verdict, and a
    strong colour here would compete with the feeders and the heading arrow.
    """
    circle = data.get("arena_circle")
    if not circle:
        return
    w, h = res["size"]
    c = g.pt((circle["x"] * w, circle["y"] * h))
    # the radius is normalized by the frame WIDTH (shared/arena.py), so one
    # multiplication by the map scale keeps it a circle on any frame shape
    r = int(round(circle["r"] * w * g.s))
    if r <= 0:
        return
    # drawn into the map rectangle only. An arena bigger than the picture is
    # normal - the walls run past the edge of frame - and without this it would
    # be drawn straight across the state line and the footer.
    roi = canvas[g.oy:g.oy + g.mh, g.ox:g.ox + g.mw]
    cv2.circle(roi, (c[0] - g.ox, c[1] - g.oy), r, ARENA_COL, 1, cv2.LINE_AA)


def draw_feeders(canvas, g, data, res):
    """Blue dots for the feeders, the target one orange with its zone."""
    w, h = res["size"]
    target_name = None if res["feeder"] is None else f"feeder_{res['feeder']}"
    for p in data.get("static_keypoints") or ():
        c = g.pt((p["x"] * w, p["y"] * h))
        if p["name"] == target_name:
            if res["radius_px"] > 0:
                cv2.circle(canvas, c, max(1, int(round(res["radius_px"] * g.s))),
                           TARGET_FEEDER_COL, 3 if res["state"] == judge.AT_FEEDER else 1,
                           cv2.LINE_AA)
            cv2.circle(canvas, c, 8, TARGET_FEEDER_COL, -1, cv2.LINE_AA)
            cv2.circle(canvas, c, 8, (255, 255, 255), 1, cv2.LINE_AA)
            _label(canvas, p["name"], (c[0] + 11, c[1] + 4), TARGET_FEEDER_COL)
        else:
            cv2.circle(canvas, c, 5, FEEDER_COL, -1, cv2.LINE_AA)
            _label(canvas, p["name"], (c[0] + 8, c[1] + 4), FEEDER_COL)


def draw_sector(canvas, o, t, r, delta=None):
    """The accepted sector t +- `delta` around origin `o`, radius r.

    `delta` is the one the verdict was reached with (judge.judge puts it in
    its result), not this process's .env - the arena may have set its own.
    """
    delta = DELTA_ANGLE if delta is None else float(delta)
    lo, hi = t - delta, t + delta
    if delta > 0:
        # cv2.ellipse angles run from +x the way screen angles do (y down),
        # so the screen-space bearings go straight in
        overlay = canvas.copy()
        cv2.ellipse(overlay, o, (int(r), int(r)), 0.0, lo - 90.0, hi - 90.0,
                    FILL_COL, -1, cv2.LINE_AA)
        cv2.addWeighted(overlay, 0.22, canvas, 0.78, 0.0, canvas)
        for edge in (lo, hi):
            cv2.line(canvas, o, _ray(o, edge, r), EDGE_COL, 1, cv2.LINE_AA)


def draw_vectors(canvas, g, res):
    """Target line + sector and the heading arrow, all from the origin."""
    if res["origin"] is None or res["state"] == judge.AT_FEEDER:
        return
    o = g.pt(res["origin"])
    box = res["bbox_px"]
    size = math.hypot(box[2] - box[0], box[3] - box[1]) * g.s if box else 0.0
    if res["state"] in judge.JUDGED:
        f = g.pt(res["feeder_px"])
        draw_sector(canvas, o, res["target"],
                    max(30.0, math.hypot(f[0] - o[0], f[1] - o[1])),
                    res.get("delta"))
        _dashed(canvas, o, f, TARGET_COL, 2)
    if res["heading"] is not None:
        col = WALL_OK_COL if res.get("correct_reason") == "wall_heading" else STATE_COL.get(res["state"], GREY)
        tip = _ray(o, res["heading"], max(MIN_ARROW, 0.6 * size))
        cv2.arrowedLine(canvas, o, tip, col, 3, cv2.LINE_AA, tipLength=0.18)
    # the origin: filled at the nose, hollow when it fell back to the neck
    cv2.circle(canvas, o, 4, (255, 255, 255), -1 if res["origin_from"] == "nose" else 1,
               cv2.LINE_AA)


def draw_rat_in_box(canvas, g, res):
    """The detection box and the schematic rat
    fitted into it."""
    if res["bbox_px"] is None:
        return
    x1, y1 = g.pt(res["bbox_px"][:2])
    x2, y2 = g.pt(res["bbox_px"][2:])
    cv2.rectangle(canvas, (x1, y1), (x2, y2), BOX_COL, 1, cv2.LINE_AA)
    judged = res["heading"] is not None
    ang = bearing_to_screen(res["heading"]) if judged else -math.pi / 2
    cx, cy, L = fit_rat((x1, y1, x2, y2), ang)
    draw_rat(canvas, cx, cy, ang, L, dim=not judged)


def draw_north(canvas, g):
    x, y = g.ox + g.mw - 22, g.oy + 30
    cv2.arrowedLine(canvas, (x, y), (x, y - 18), GREY, 1, cv2.LINE_AA, tipLength=0.35)
    cv2.putText(canvas, "N", (x - 5, y + 14), cv2.FONT_HERSHEY_SIMPLEX, 0.42, GREY, 1,
                cv2.LINE_AA)


def draw_sent(canvas, sent, y):
    """The heading API's last message, as sent: decision, consistency, change.

    `sent` is averaged over the last publish window, so it can briefly
    disagree with the per-frame verdict above - that is the point of showing
    it. The decision takes the verdict colours, AT_REWARD_SITE the target feeder's
    orange; null stays grey.
    """
    font, scale = cv2.FONT_HERSHEY_SIMPLEX, 0.45
    label_col = (160, 160, 160)
    if sent is None:
        cv2.putText(canvas, "sent: nothing yet", (14, y), font, scale,
                    label_col, 1, cv2.LINE_AA)
        return
    decision = sent.get("decision")
    consistency = sent.get("angle_consistency")
    parts = [
        ("decision: ", label_col),
        (decision or "null",
         WALL_OK_COL if decision == "CORRECT" and sent.get("correct_reason") == "wall_heading"
         else OK_COL if decision == "CORRECT" else BAD_COL if decision == "INCORRECT"
         else TARGET_FEEDER_COL if decision == judge.AT_FEEDER else label_col),
        ("    angle_consistency: ", label_col),
        ("null" if consistency is None else f"{consistency:.3f}", (230, 230, 230)),
    ]
    if sent.get("target_changed"):
        parts.append(("    target_changed", TARGET_FEEDER_COL))
    x = 14
    for text, col in parts:
        cv2.putText(canvas, text, (x, y), font, scale, col, 1, cv2.LINE_AA)
        x += cv2.getTextSize(text, font, scale, 1)[0][0]


def _detail(res, deg=chr(176)):
    """The line under the verdict: target, heading, difference, fallbacks."""
    who = f"feeder_{res['feeder']}  " if res["feeder"] is not None else ""
    parts = []
    if res["feeder"] is None:
        parts.append("no target feeder - send set_target")
    elif res["target"] is not None:
        parts.append(f"target {res['target']:.0f}{deg}")
    if res["heading"] is not None:
        parts.append(f"heading {res['heading']:.0f}{deg}")
    if res["diff"] is not None:
        parts.append(f"off by {res['diff']:+.0f}{deg}")
    text = who + "  ".join(parts)
    if res["heading_from"] == "neck":
        text += "  (neck)"         # no nose: heading and target both from the neck
    return text


def render(data, res=None, sent=None, show_sent=False):
    """The arena map for one frame, as a new canvas.

    `res` is judge_frame(data); computed here when not given. With
    `show_sent`, the heading API's last message (`sent`, None until the first
    one) gets a line at the bottom.
    """
    if res is None:
        res = judge_frame(data)
    g = MapGeom(*res["size"])
    canvas = np.zeros((g.H, g.W, 3), np.uint8)
    cv2.rectangle(canvas, (g.ox, g.oy), (g.ox + g.mw - 1, g.oy + g.mh - 1), MAP_BG, -1)
    cv2.rectangle(canvas, (g.ox, g.oy), (g.ox + g.mw - 1, g.oy + g.mh - 1), MAP_EDGE, 1)
    draw_north(canvas, g)
    draw_arena_circle(canvas, g, data, res)
    draw_feeders(canvas, g, data, res)
    draw_rat_in_box(canvas, g, res)
    draw_vectors(canvas, g, res)

    state = res["state"]
    col = WALL_OK_COL if res.get("correct_reason") == "wall_heading" else STATE_COL.get(state, GREY)
    cv2.putText(canvas, state, (14, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.9, col, 2,
                cv2.LINE_AA)
    cv2.putText(canvas, _detail(res), (14, 56), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                col if state in judge.JUDGED else GREY, 1, cv2.LINE_AA)

    floor = data.get("vis_min")
    floor = VIS_MIN if floor is None else float(floor)
    H = g.H
    if show_sent:
        draw_sent(canvas, sent, H - 58)
    radius = f"   R {res['radius_px']:.0f} px" if res["radius_px"] else ""
    delta = res.get("delta")
    delta = DELTA_ANGLE if delta is None else float(delta)
    cv2.putText(canvas, f"delta +-{delta:.0f}" + chr(176)
                + f"   vis_min {floor:.2f}" + radius, (14, H - 36),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, TARGET_COL, 1, cv2.LINE_AA)
    cv2.putText(canvas, f"frame {data.get('frame_id', '?')}    objects "
                f"{len(data.get('objects') or [])}    infer {data.get('infer_ms', '?')} ms",
                (14, H - 14), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1, cv2.LINE_AA)

    if state in judge.JUDGED:
        print(f"[controller] {state:<9} {_detail(res, ' deg')}", flush=True)
    else:
        print(f"[controller] {state}", flush=True)
    return canvas


def idle_pump(canvas, note):
    """Draw a placeholder and service the window. True to quit.

    An OpenCV window that never gets waitKey() called on it is marked "not
    responding" by the window manager and looks crashed. The server can take a
    while before the first frame (weights download, camera open), so the idle
    path has to keep pumping.
    """
    canvas[:] = 0
    h = canvas.shape[0]
    cv2.putText(canvas, note, (14, h // 2), cv2.FONT_HERSHEY_SIMPLEX,
                0.55, (0, 200, 255), 1, cv2.LINE_AA)
    cv2.putText(canvas, "Q = quit", (14, h // 2 + 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (160, 160, 160), 1, cv2.LINE_AA)
    cv2.imshow(WIN, canvas)
    return (cv2.waitKey(1) & 0xFF) in (27, ord("q"))


class RecordingWatch:
    """The per-frame recording stamp -> one message per edge.

    The capture server already puts {active, experiment_id, recording_id,
    rel_ns} into every /control payload, so nothing here subscribes to
    anything new and nothing polls - this only stops throwing it away.

    Keyed on recording_id rather than on `active`: two recordings back to back
    within one reconnect would otherwise read as a single continuous run, and
    a subscriber would file the second one's work under the first.
    """

    def __init__(self, http_url, announce, log=print):
        self.http_url = http_url
        self.announce = announce
        self.log = log
        self.current = ""        # recording_id in force
        self.started = None      # the message sent when it began

    async def observe(self, data):
        rec = data.get("recording") or {}
        rid = rec.get("recording_id") or ""
        if rid == self.current:
            return               # the common case: one lookup and a compare
        if self.current and self.started:
            # The stop repeats the start's ids and prefix, so a subscriber can
            # close out work it keyed on archive_prefix without having kept
            # its own copy of the start.
            self.announce({**self.started, "active": False, "rel_ns": None,
                           "sent_utc_ns": str(time.time_ns())})
            self.log(f"[controller] recording {self.current} stopped")
        self.current, self.started = rid, None
        if rid:
            self.started = self._msg(rid, rec, await self._identity())
            self.announce(self.started)
            self.log(f"[controller] recording {rid} -> "
                     f"{self.started['archive_prefix'] or '(prefix unknown)'}")

    async def _identity(self):
        """GET /recording/status, once per recording, off the event loop.

        The four ids, archive_prefix and t-zero are NOT in the frame payload,
        and putting them there would mean six more fields on every frame of
        two sockets for something that changes once a run. urllib blocks and
        this loop also renders the map, so it goes to a thread.
        """
        def fetch():
            with urllib.request.urlopen(
                    self.http_url + "/recording/status", timeout=5) as r:
                return json.load(r)

        try:
            return (await asyncio.to_thread(fetch)).get("current") or {}
        except Exception as e:
            # Announce anyway, with an empty prefix. A subscriber still learns
            # that a recording started and can ask for the rest itself;
            # silence is the one failure mode that looks exactly like "nothing
            # happened", which is what this exists to rule out.
            self.log(f"[controller] identity unavailable: {e!r}")
            return {}

    def _msg(self, rid, rec, cur):
        ident = cur.get("identity") or {}
        return {
            "type": "recording", "v": RECORDING_MSG_VERSION,
            "sent_utc_ns": str(time.time_ns()),
            "active": True,
            "recording_id": rid,
            "experiment_id": rec.get("experiment_id")
                             or cur.get("experiment_id") or "",
            # relative, '/' separated, identical to the S3 key prefix
            "archive_prefix": ident.get("archive_prefix") or "",
            "identity": {k: ident.get(k, "") for k in
                         ("arena_id", "protocol_id", "rat_id", "operator_id")},
            # t-zero. Every rel_ns a subscriber sees is counted from here.
            "started_utc_ns": cur.get("started_utc_ns") or "",
            "rel_ns": rec.get("rel_ns"),
        }


async def main():
    url = SERVER_URL + "/control"
    g = MapGeom(16, 9)
    cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WIN, g.W, g.H)
    canvas = np.zeros((g.H, g.W, 3), np.uint8)
    if TARGET.feeder is not None:
        print(f"[controller] target feeder_{TARGET.feeder} (TARGET_FEEDER)", flush=True)
    else:
        print("[controller] no target feeder - frames are NO TARGET until a "
              "set_target command (or TARGET_FEEDER) picks one", flush=True)

    # The API outlives reconnects to the server: while the server is away its
    # clients keep getting messages with frames = 0.
    # None, not DELTA_ANGLE: the window starts unpinned and adopts whatever
    # the capture server publishes. Until it does, its verdicts are
    # NO PROTOCOL.
    window = HeadingWindow(TARGET, None)
    host, port, interval_s = env_config(lambda m: print(m, flush=True))
    api = None
    if port is None:
        print("[controller] heading API disabled", flush=True)
    else:
        api = HeadingAPI(window, interval_s, log=lambda m: print(m, flush=True))
        try:
            bound = await api.start(host, port)
            print(f"[controller] heading API on ws://{host}:{bound}/ every "
                  f"{interval_s * 1000:.0f} ms", flush=True)
        except OSError as e:
            print(f"[controller] heading API could not listen on {host}:{port}: {e}",
                  flush=True)
            api = None
    # ws://host:port/control -> http://host:port, for the one status call
    # per recording. Derived the same way clients/gui.py derives its own.
    http_url = url.replace("wss://", "https://").replace("ws://", "http://")
    if http_url.endswith("/control"):
        http_url = http_url[:-len("/control")]
    watch = RecordingWatch(
        http_url,
        api.announce if api is not None else (lambda m: None),
        log=lambda m: print(m, flush=True))

    try:
        await _run(url, canvas, window, api, watch)
    finally:
        if api is not None:
            await api.close()


async def _run(url, canvas, window, api, watch):
    show_sent = api is not None
    shown = canvas.shape[:2]
    while True:
        try:
            print(f"[controller] connecting {url}", flush=True)
            async with websockets.connect(url, max_size=None) as ws:
                print("[controller] connected - waiting for the first frame",
                      flush=True)
                if api is not None:
                    api.note_upstream(url=url, connected=True, error="")
                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=0.1)
                    except asyncio.TimeoutError:
                        if idle_pump(canvas, "connected - waiting for frames"):
                            return
                        continue
                    data = json.loads(msg)
                    if api is not None:
                        data = api.configured_frame(data)
                    else:
                        from experiment_config import legacy_geometry
                        data = legacy_geometry({**data, "thresholds": {}, "zones": []})
                    if api is not None:
                        api.note_frame()
                    await watch.observe(data)
                    TARGET.observe(data)
                    res = judge_frame(data)
                    window.add(data, res)
                    frame = render(data, res, window.last_sent, show_sent)
                    if frame.shape[:2] != shown:
                        # a new frame size: fit the window to the new map once
                        shown = frame.shape[:2]
                        cv2.resizeWindow(WIN, shown[1], shown[0])
                        canvas = np.zeros_like(frame)
                    cv2.imshow(WIN, frame)
                    if (cv2.waitKey(1) & 0xFF) in (27, ord("q")):
                        return
        except Exception as e:
            print(f"[controller] {e!r}; retrying in 2s", flush=True)
            if api is not None:
                # GET /healthz answers `degraded` with this text while the
                # capture server is away - the controller itself is fine, and
                # saying so is the point of the endpoint.
                api.note_upstream(connected=False, error=repr(e))
            end = time.monotonic() + 2.0
            while time.monotonic() < end:
                if idle_pump(canvas, "server unreachable - retrying"):
                    return
                await asyncio.sleep(0.03)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        cv2.destroyAllWindows()
