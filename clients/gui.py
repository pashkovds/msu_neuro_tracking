"""Mock experiment_gui.

Subscribes to the server's /stream WebSocket (one binary message per frame:
[uint32 header_len][JSON header][JPEG]), decodes the frame and draws the
bounding box + the 8 keypoints on it in an OpenCV window.

Keys
----
  R      start / stop the experiment recording (stop finalizes to disk and
         can take a few seconds - the window stays responsive)
  V      print the keypoint-confidence floor currently in force
  M      print the server's throughput metrics to the console
  K      feeder edit mode (static_keypoints.md):
           1..9       arm feeder_N; a left click then places it (saved at once)
           C          draw the arena circle: click its centre, then its edge
           Del/Bksp   remove the armed feeder, or the arena circle after C
           Esc        disarm; a second Esc leaves edit mode
  Q/Esc  quit (Esc only outside edit mode)

The feeders the server publishes are drawn on the picture with their names and
the AT_REWARD_SITE zone (feeder_radius_px) around each, and the arena circle - the
boundary of the arena, drawn here and published to everything downstream - as a
white outline.

The recording controls call the server's HTTP API on a worker thread, so a slow
or unreachable server cannot stall the render loop.
"""

import asyncio
import json
import math
import os
import struct
import sys
import threading
import time
import urllib.error
import urllib.request

import cv2
import numpy as np
import websockets

# Natively shared/ is a sibling directory; in the image skeleton.py and
# envfile.py are flat beside this file. Guarded so the flat layout does not put
# a nonexistent path on sys.path (same convention as server/server.py).
_shared = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       os.pardir, "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)

# The repo's .env, for a native run: SERVER_URL and VIS_MIN below are read at
# import. Compose passes the same file's contents to the containers, and there
# is no .env in the image, so this is a no-op there. An already-set variable
# wins over the file.
try:
    import envfile
    envfile.autoload(__file__, log=lambda m: print(f"[gui] {m}", flush=True))
except ImportError:                  # an image without envfile.py: env is set
    pass

SERVER_URL = os.environ.get("SERVER_URL", "ws://server:8000").rstrip("/")
# same host, http scheme - the recording API is REST, the frames arrive over WS
HTTP_URL = SERVER_URL.replace("wss://", "https://").replace("ws://", "http://")
WIN = "mock gui - pose stream"


def _env_float(name, default, lo=0.0, hi=1.0):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return min(hi, max(lo, float(raw)))
    except ValueError:
        print(f"[gui] {name}={raw!r} is not a number - using {default}",
              flush=True)
        return default


# Minimum per-keypoint confidence to draw a joint. The startup value comes
# from .env; the server then sends its live value in every frame header, so
# the control panel can retune it mid-run. controller.py gates headings on
# the same number - see draw().
VIS_MIN = _env_float("VIS_MIN", 0.25)

# How close to the arena's edge the controller calls `near_wall`, in pixels of
# the CAMERA frame. Drawn here as a second circle inside the arena, so the zone
# a verdict talks about is visible while the arena is being drawn rather than
# only in the messages. The same .env value the controller reads; a gui that
# was not given it falls back to the same default, so the two agree unless
# somebody sets it for one and not the other.
WALL_MARGIN_PX = _env_float("WALL_MARGIN_PX", 40.0, lo=0.0, hi=100000.0)

# rough rat skeleton over the 8 keypoints (indices into keypoint_names), shared
# with the server, which records it, and the archive web UI, which draws it.
# shared/ went on sys.path with the .env load above.
from skeleton import SKELETON  # noqa: E402

REC_COL = (60, 60, 255)        # BGR red
FEEDER_COL = (230, 150, 40)    # BGR blue, as in the controller window
EDIT_COL = (0, 220, 255)       # BGR yellow: edit-mode hints and the armed feeder
ARENA_COL = (255, 255, 255)    # BGR white: the arena circle, on any picture
WALL_ZONE_COL = (210, 210, 210)  # BGR grey: the near-wall threshold inside it
OK_COL = (255, 255, 255)
WARN_COL = (0, 200, 255)
DIM_COL = (160, 160, 160)
GOOD_COL = (90, 220, 90)       # BGR green

# How often to ask the server for the upload status of the latest recording.
# Uploads take seconds to minutes, so a few seconds is plenty.
ARCHIVE_POLL_S = 3.0
# colour per archive_status for the "s3 loading status" line
ARCHIVE_COL = {"COMPLETE": GOOD_COL, "UPLOADING": WARN_COL, "PENDING": WARN_COL,
               "INCOMPLETE": WARN_COL, "FAILED": REC_COL, "LOCAL_ONLY": DIM_COL}

# UI state: written by worker threads, read by the render loop
ui = {"recording": False, "busy": False, "msg": "", "msg_until": 0.0,
      "experiment": "", "complete": True, "last_header": None,
      "archive_status": None,
      # feeder edit mode: the server's current set while editing, the armed
      # feeder number, the mouse position and the displayed image size (a
      # click is divided by the image, never the window - C9)
      "edit": False, "armed": None, "points": None, "mouse": None,
      "img_size": None,
      # the arena circle: what the server has, and the centre of the one being
      # drawn (set by the first click, cleared by the second)
      "circle": None, "circle_centre": None}

# waitKeyEx codes for Delete and Backspace differ by backend and OS (C14)
DELETE_KEYS = {8, 127, 65288, 65535, 3014656, 3014400, 0x01000003, 0x01000007}


def _post(path, payload=None, timeout=5):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(HTTP_URL + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get(path):
    with urllib.request.urlopen(HTTP_URL + path, timeout=5) as r:
        return json.loads(r.read())


def _flash(msg, secs=4.0):
    ui["msg"] = msg
    ui["msg_until"] = time.monotonic() + secs


def _toggle_recording():
    """Runs on a worker thread - never blocks the render loop."""
    if ui["busy"]:
        return
    ui["busy"] = True
    try:
        if ui["recording"]:
            _flash("stopping - finalizing the last video part ...", 30.0)
            # Stop is deliberately slow: it drains the queues, closes the part,
            # waits out the result grace interval and writes the manifest. The
            # flash above is so the window does not look frozen while it does.
            # 90 s, comfortably past the server's own 60 s stop deadline:
            # timing out here would leave the GUI thinking the recording is
            # still running while the server had already finalized it.
            info = _post("/recording/stop", timeout=90)
            ui["recording"] = False
            ui["complete"] = info.get("complete", True)
            archive = info.get("archive") or {}
            man = archive.get("manifest") or {}
            tail = "" if info.get("complete", True) else "   INCOMPLETE!"
            _flash("stopped: {} frames, {}s, {} parts{}".format(
                info["frames_seen"], info["duration_s"],
                archive.get("parts_ready", "?"), tail), 8.0)
            print("", flush=True)
            print("[gui] recording finished: {} frames in {}s".format(
                info["frames_seen"], info["duration_s"]), flush=True)
            if archive.get("dir"):
                print("[gui]   stored at {}".format(archive["dir"]), flush=True)
                print("[gui]   {} video part(s), {} object(s), complete={}".format(
                    archive.get("parts_ready"), man.get("objects"),
                    info.get("complete")), flush=True)
                if man.get("gaps"):
                    print("[gui]   gaps: {}".format(man["gaps"]), flush=True)
        else:
            info = _post("/recording/start", {})
            ui["recording"] = True
            ui["experiment"] = info["name"]
            ui["complete"] = True
            _flash("recording: " + info["name"])
    except urllib.error.HTTPError as e:
        # the server refuses with 409 and an explanation - show it verbatim
        try:
            detail = json.loads(e.read()).get("detail", str(e))
        except Exception:
            detail = str(e)
        _flash("refused: " + str(detail), 8.0)
    except Exception as e:
        _flash("server unreachable: {!r}".format(e), 6.0)
    finally:
        ui["busy"] = False


def _show_metrics():
    try:
        m = _get("/metrics")
        c, r = m["capture"], m["recorder"]
        print("", flush=True)
        print("[gui] ---- server metrics ----", flush=True)
        print("  fps            {}   (mean since start {}, {} frames)".format(
            c["fps"], c["fps_since_start"], c["frames_total"]), flush=True)
        for k in ("read_ms", "infer_ms", "submit_frame_ms", "submit_result_ms",
                  "pack_ms", "resize_ms", "jpeg_ms", "send_control_ms",
                  "send_stream_ms", "loop_ms"):
            d = c.get(k)
            if not d:
                continue            # a server from before that meter
            print("  {:<16} p50 {}   p95 {}   max {}   n={}".format(
                k, d["p50"], d["p95"], d["max"], d["n"]), flush=True)
        print("  recorder       running={}  complete={}  sink={}".format(
            r["running"], r["complete"], r.get("sink")), flush=True)
        for k in ("encode_ms", "finalize_ms"):
            d = r.get(k) or {}
            if d.get("n"):
                print("  {:<14} p50 {}   p95 {}   max {}   n={}".format(
                    k, d["p50"], d["p95"], d["max"], d["n"]), flush=True)
        parts = r.get("parts") or {}
        if parts:
            print("    parts    open={}  ready={}  failed={}  finalizing={}".format(
                parts.get("open"), parts.get("ready"), parts.get("failed"),
                parts.get("pending_finalize")), flush=True)
        if r.get("dir"):
            print("    writing to {}".format(r["dir"]), flush=True)
        print("    frames   {} accepted, {} rejected, peak {:.1f} MB / {} items"
              .format(r["frames"]["accepted"], r["frames"]["rejected"],
                      r["frames"]["peak_bytes"] / 1e6, r["frames"]["peak_items"]),
              flush=True)
        print("    results  {} accepted, {} rejected   {}".format(
            r["results"]["accepted"], r["results"]["rejected"],
            r["detection_counts"]), flush=True)
        if r["fatal"]:
            print("    FATAL: " + str(r["fatal"]), flush=True)
        _flash("metrics printed to console")
    except Exception as e:
        _flash("metrics failed: {!r}".format(e), 5.0)


def _show_keypoints():
    """Print the floor in force and the last frame's per-keypoint confidences.

    The question this answers is "the box is right there, why does the
    controller say NO HEADING" - which is nearly always one joint, usually the
    tail, sitting under the floor.
    """
    header = ui.get("last_header")
    if not header:
        _flash("no frame yet")
        return
    floor = header.get("vis_min")
    floor = VIS_MIN if floor is None else float(floor)
    names = header.get("keypoint_names") or []
    objs = header.get("objects") or []
    print("", flush=True)
    print("[gui] ---- keypoint confidence (frame {}) ----".format(
        header.get("frame_id", "?")), flush=True)
    print("  floor (vis_min) {:.2f}{}".format(
        floor, "" if header.get("vis_min") is not None else "   (from .env - "
        "the server did not send one)"), flush=True)
    if not objs:
        print("  no objects in this frame", flush=True)
    for t, o in enumerate(objs):
        print("  track {}  score {:.2f}{}".format(
            t, o.get("score", float("nan")),
            "  <- the controller judges this one" if t == 0 else ""), flush=True)
        for i, kp in enumerate(o.get("keypoints") or []):
            v = kp[2] if len(kp) > 2 else None
            name = names[i] if i < len(names) else "kp{}".format(i)
            mark = "ok " if v is not None and v >= floor else "LOW"
            print("    {:<8} {:>6}  {}".format(
                name, "-" if v is None else "{:.3f}".format(v), mark), flush=True)
    _flash("keypoint confidences printed to console")


def _sync_state():
    """Adopt whatever the server already thinks - the GUI may start mid-run."""
    try:
        st = _get("/recording/status")
        ui["recording"] = st["recording"]
        if st.get("current"):
            ui["experiment"] = st["current"]["name"]
    except Exception:
        pass


def _poll_archive():
    """Worker thread: keep ui["archive_status"] current for the HUD line.

    None hides the line - no recordings yet, no publisher (RECORD_SINK=null),
    or a server too old to have the route. A failed poll also hides it rather
    than leaving a stale status on screen.
    """
    while True:
        try:
            ui["archive_status"] = _get("/archive/latest").get("archive_status")
        except Exception:
            ui["archive_status"] = None
        time.sleep(ARCHIVE_POLL_S)


def _bg(fn):
    threading.Thread(target=fn, daemon=True).start()


# ----------------------------------------------------------------- feeders
def click_to_norm(x, y, size):
    """Mouse position on the displayed image -> normalized (x, y), clamped."""
    w, h = size
    return (min(1.0, max(0.0, x / max(w, 1))), min(1.0, max(0.0, y / max(h, 1))))


def with_point(points, n, x, y):
    """The set with feeder_n placed at (x, y) - added, or moved."""
    name = "feeder_{}".format(n)
    out = [dict(p) for p in points or () if p.get("name") != name]
    out.append({"name": name, "x": round(x, 5), "y": round(y, 5)})
    return sorted(out, key=lambda p: p["name"])


def without_point(points, n):
    name = "feeder_{}".format(n)
    return [dict(p) for p in points or () if p.get("name") != name]


def _put(path, payload, timeout=5):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(HTTP_URL + path, data=data, method="PUT",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _arena_notes(doc):
    """Flash what the server says is wrong with the feeder set, if anything."""
    note = doc.get("mismatch") or doc.get("owner_warning")
    if note:
        _flash(note, 10.0)
        print("[gui] " + note, flush=True)
    return bool(note)


def _fetch_points():
    """Worker: the server's current set, the one edit mode changes."""
    try:
        doc = _get("/static_keypoints")
        ui["points"] = doc.get("points") or []
        ui["circle"] = doc.get("circle")
        if doc.get("source_key") is None:
            _flash("no source is running - feeders are stored per source", 6.0)
        elif not _arena_notes(doc):
            _flash("edit: 1..9 places a feeder, C draws the arena circle", 5.0)
    except Exception as e:
        ui["points"] = None
        _flash("could not read the feeders: {!r}".format(e), 6.0)


def _save_points(points, done):
    """Worker: PUT the whole feeder set; show the server's answer.

    Only `points` is sent, so the arena circle is left exactly as it is: the
    server keeps a field the request does not mention.
    """
    _save({"points": points}, done)


def _save_circle(circle, done):
    """Worker: PUT the arena circle alone. `None` removes it."""
    _save({"circle": circle}, done)


def _save(payload, done):
    try:
        doc = _put("/static_keypoints", payload)
        ui["points"] = doc.get("points") or []
        ui["circle"] = doc.get("circle")
        if not _arena_notes(doc):
            _flash(done)
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("detail", str(e))
        except Exception:
            detail = str(e)
        _flash("refused: " + str(detail), 8.0)
    except Exception as e:
        _flash("server unreachable: {!r}".format(e), 6.0)


def on_mouse(event, x, y, flags, param):
    ui["mouse"] = (x, y)
    if event != cv2.EVENT_LBUTTONDOWN or not ui["edit"]:
        return
    if ui["img_size"] is None or ui["points"] is None:
        _flash("no picture / feeder set yet")
        return

    if ui["armed"] == "circle":
        # click 1 is the centre, click 2 is any point on the rim. The radius
        # is normalized by the WIDTH alone (shared/arena.py): normalizing it by
        # both axes would store an ellipse on a 16:9 frame.
        nx, ny = click_to_norm(x, y, ui["img_size"])
        if ui["circle_centre"] is None:
            ui["circle_centre"] = (nx, ny)
            _flash("now click the arena's edge", 30.0)
            return
        cx, cy = ui["circle_centre"]
        w, h = ui["img_size"]
        r = math.hypot((nx - cx) * w, (ny - cy) * h) / max(w, 1)
        ui["circle_centre"] = None
        ui["armed"] = None
        if r <= 0.002:                      # a double-click, not an arena
            _flash("that radius is zero - press C and try again", 6.0)
            return
        circle = {"x": round(cx, 5), "y": round(cy, 5), "r": round(r, 5)}
        _bg(lambda: _save_circle(circle, "saved the arena circle"))
        return

    if ui["armed"] is None:
        return
    n = ui["armed"]
    nx, ny = click_to_norm(x, y, ui["img_size"])
    points = with_point(ui["points"], n, nx, ny)
    _bg(lambda: _save_points(points, "saved feeder_{}".format(n)))


def edit_key(key):
    """Edit-mode key handling (waitKeyEx code). True when the key was used."""
    if ord("1") <= key <= ord("9"):
        ui["armed"], ui["circle_centre"] = key - ord("0"), None
        _flash("click to place feeder_{}".format(ui["armed"]), 30.0)
        return True
    if key in (ord("c"), ord("C")):
        ui["armed"], ui["circle_centre"] = "circle", None
        _flash("click the arena's centre, then its edge", 30.0)
        return True
    if key == 27:
        if ui["armed"] is not None:
            ui["armed"], ui["circle_centre"] = None, None
            _flash("disarmed - Esc again leaves edit mode")
        else:
            ui["edit"] = False
            _flash("feeder edit off")
        return True
    if key in (ord("k"), ord("K")):
        ui["edit"], ui["armed"], ui["circle_centre"] = False, None, None
        _flash("feeder edit off")
        return True
    if key in DELETE_KEYS and ui["armed"] is not None:
        if ui["armed"] == "circle":
            ui["armed"], ui["circle_centre"] = None, None
            _bg(lambda: _save_circle(None, "removed the arena circle"))
            return True
        n = ui["armed"]
        if ui["points"] is not None:
            points = without_point(ui["points"], n)
            _bg(lambda: _save_points(points, "removed feeder_{}".format(n)))
        return True
    return False


def arena_radii(circle, img_w, src_w, margin_px=None):
    """(arena radius, near-wall radius) in pixels of the DISPLAYED image.

    The arena's radius is stored normalized by the frame width, while the wall
    margin is in pixels of the camera frame - so the margin is scaled by the
    same factor the picture was, or the zone would be drawn the wrong width in
    a window that is not full size.

    The inner radius is None when the margin swallows the arena: a zone that
    covers the whole arena is not a zone, and a dot at the centre would claim
    something the numbers do not.
    """
    if not circle:
        return None, None
    scale = img_w / max(float(src_w or img_w), 1.0)
    outer = circle["r"] * img_w
    margin = (WALL_MARGIN_PX if margin_px is None else float(margin_px)) * scale
    inner = outer - margin
    return outer, (inner if inner >= 1.0 else None)


def _dashed_circle(img, centre, radius, col, thickness=1, dash_deg=7, gap_deg=7):
    """A dashed circle. cv2 has no line style, so step round it in arcs.

    Dashed on purpose: the arena's edge is a wall and is drawn solid, while
    this is a threshold somebody chose. Two solid circles would read as two
    walls.
    """
    for a in range(0, 360, dash_deg + gap_deg):
        cv2.ellipse(img, centre, (radius, radius), 0, a, a + dash_deg, col,
                    thickness, cv2.LINE_AA)


def draw_arena(img, header):
    """The arena circle, and the near-wall zone inside it.

    Drawn from the picture's own width, the way the radius is stored, so a
    window scaled to any size still shows a circle and not an ellipse.
    """
    H, W = img.shape[:2]
    circle = header.get("arena_circle")
    if ui["edit"] and ui["circle"] is not None:
        circle = ui["circle"]
    if circle:
        c = (int(round(circle["x"] * W)), int(round(circle["y"] * H)))
        src_w = (header.get("source_size") or [W])[0] or W
        outer, inner = arena_radii(circle, W, src_w)
        r = int(round(outer))
        if r > 0:
            # a dark halo under the white, so the outline survives a pale floor
            cv2.circle(img, c, r, (0, 0, 0), 4, cv2.LINE_AA)
            cv2.circle(img, c, r, ARENA_COL, 2, cv2.LINE_AA)
            cv2.drawMarker(img, c, ARENA_COL, cv2.MARKER_CROSS, 14, 1, cv2.LINE_AA)
        # everything BETWEEN this circle and the wall is what the controller
        # reports as near_wall: same centre, radius arena_r - WALL_MARGIN_PX
        if inner is not None:
            ri = int(round(inner))
            _dashed_circle(img, c, ri, (20, 20, 20), 4)
            _dashed_circle(img, c, ri, WALL_ZONE_COL, 2)

    # the one being placed: centre down, radius following the cursor
    centre = ui["circle_centre"]
    if ui["edit"] and centre is not None and ui["mouse"] and ui["img_size"]:
        iw, ih = ui["img_size"]
        c = (int(round(centre[0] * W)), int(round(centre[1] * H)))
        mx, my = ui["mouse"]
        r = int(round(math.hypot(mx - centre[0] * iw, my - centre[1] * ih)
                      * W / max(iw, 1)))
        cv2.drawMarker(img, c, EDIT_COL, cv2.MARKER_CROSS, 20, 2, cv2.LINE_AA)
        if r > 0:
            cv2.circle(img, c, r, EDIT_COL, 1, cv2.LINE_AA)


def draw_feeders(img, header):
    """The feeders the server publishes: dot, name, AT_REWARD_SITE zone.

    In edit mode, the set being edited instead - it is drawn even when the
    server does not publish it (placed on a picture of another shape).
    """
    points = header.get("static_keypoints") or []
    if ui["edit"] and ui["points"] is not None:
        points = ui["points"]
    if not points:
        return
    H, W = img.shape[:2]
    src_w = (header.get("source_size") or [W])[0] or W
    radius = float(header.get("feeder_radius_px") or 0.0) * W / src_w
    big = ui["edit"]
    for p in points:
        c = (int(round(p["x"] * W)), int(round(p["y"] * H)))
        armed = big and p["name"] == "feeder_{}".format(ui["armed"])
        col = EDIT_COL if armed else FEEDER_COL
        if radius > 0:
            cv2.circle(img, c, int(round(radius)), col, 1, cv2.LINE_AA)
        cv2.circle(img, c, 8 if big else 5, col, -1, cv2.LINE_AA)
        for colour, width in (((0, 0, 0), 3), (col, 1)):
            cv2.putText(img, p["name"], (c[0] + 10, c[1] + 5),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6 if big else 0.45, colour,
                        width, cv2.LINE_AA)


def draw_edit(img):
    """Edit-mode hint bar and, while armed, a crosshair at the cursor."""
    if not ui["edit"]:
        return
    W = img.shape[1]
    cv2.rectangle(img, (0, 64), (W, 118), (0, 0, 0), -1)
    cv2.putText(img, "ARENA EDIT   1-9 feeder   C circle   click place   "
                "Del remove   Esc disarm/leave", (10, 86),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, EDIT_COL, 1, cv2.LINE_AA)
    armed = ui["armed"]
    if armed == "circle":
        hint = ("click the arena's EDGE" if ui["circle_centre"] is not None
                else "click the arena's CENTRE")
    elif armed:
        hint = "click to place feeder_{}".format(armed)
    else:
        hint = "press a number for a feeder, or C for the arena circle"
    cv2.putText(img, hint, (10, 110),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    if armed and armed != "circle" and ui["mouse"]:
        cv2.drawMarker(img, ui["mouse"], EDIT_COL, cv2.MARKER_CROSS, 28, 1,
                       cv2.LINE_AA)


def idle_pump(note):
    """Draw a placeholder and service the window. Returns True to quit.

    An OpenCV window that does not get waitKey() called on it is marked "not
    responding" by the window manager and looks crashed. The server can legally
    take a minute before the first frame (downloading weights, opening the
    camera), so the idle path must keep pumping.
    """
    canvas = np.zeros((360, 640, 3), np.uint8)
    cv2.putText(canvas, note, (20, 165), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                WARN_COL, 1, cv2.LINE_AA)
    cv2.putText(canvas, "server: " + HTTP_URL, (20, 195),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, DIM_COL, 1, cv2.LINE_AA)
    cv2.putText(canvas, "R = record   V = keypoints   M = status   K = feeders   Q = quit",
                (20, 225),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, DIM_COL, 1, cv2.LINE_AA)
    if ui["msg"] and time.monotonic() < ui["msg_until"]:
        cv2.putText(canvas, ui["msg"], (20, 330), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5, WARN_COL, 1, cv2.LINE_AA)
    cv2.imshow(WIN, canvas)
    key = cv2.waitKey(1) & 0xFF
    if key in (27, ord("q")):
        return True
    if key in (ord("m"), ord("M")):
        _bg(_show_metrics)
    elif key in (ord("r"), ord("R")):
        # Will usually be refused while there are no frames ("capture is not
        # running") - but showing that refusal beats a key that does nothing.
        _bg(_toggle_recording)
    return False


async def idle_sleep(secs, note):
    """Wait, pumping the window. True to quit."""
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if idle_pump(note):
            return True
        await asyncio.sleep(0.03)
    return False


def draw(img, objects, vis_min=None):
    """Box + skeleton for each object, drawing only keypoints the model found.

    `vis_min` is the same floor the controller judges headings with, sent by
    the server with every frame. Applying it here as well is the point: this
    window used to draw a dot for anything with confidence above 0 and to
    connect the skeleton with no check at all, so it could show a complete
    animal while the controller - looking at the same payload - reported
    NO HEADING. One threshold, one answer.
    """
    floor = VIS_MIN if vis_min is None else vis_min
    H, W = img.shape[:2]
    for o in objects:
        x1, y1, x2, y2 = o["bbox"]
        # The box comes from the DETECTION score, which YOLO_CONF already
        # filtered - it is drawn whatever the keypoints did, and says nothing
        # about whether any joint was localized.
        cv2.rectangle(img, (int(x1 * W), int(y1 * H)), (int(x2 * W), int(y2 * H)),
                      (0, 180, 255), 2)
        kps = o["keypoints"]
        pts = [(int(x * W), int(y * H)) for (x, y, v) in kps]
        seen = [len(k) > 2 and k[2] >= floor for k in kps]
        # a limb is only drawn when BOTH ends are real; half a bone is a line
        # to a point the model never found
        for a, b in SKELETON:
            if a < len(pts) and b < len(pts) and seen[a] and seen[b]:
                cv2.line(img, pts[a], pts[b], (0, 255, 0), 2)
        for i, (px, py) in enumerate(pts):
            if not seen[i]:
                continue
            cv2.circle(img, (px, py), 4, (0, 0, 255) if i == 0 else (255, 255, 0), -1)
        if pts and seen[0]:
            cv2.putText(img, "nose", (pts[0][0] + 6, pts[0][1] - 6),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1, cv2.LINE_AA)


def draw_hud(img, header):
    H, W = img.shape[:2]
    objects = header.get("objects", [])
    cv2.putText(img, "frame {}   objects {}".format(header["frame_id"], len(objects)),
                (10, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, OK_COL, 2, cv2.LINE_AA)

    if ui["recording"]:
        col = REC_COL if ui["complete"] else WARN_COL
        cv2.circle(img, (W - 155, 21), 8, col, -1)
        cv2.putText(img, "REC" if ui["complete"] else "REC!", (W - 138, 28),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, col, 2, cv2.LINE_AA)
        rec = header.get("recording") or {}
        if rec.get("rel_ns"):
            secs = int(rec["rel_ns"]) / 1e9
            cv2.putText(img, "{:02d}:{:02d}".format(int(secs // 60), int(secs % 60)),
                        (W - 155, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2,
                        cv2.LINE_AA)
        if ui["experiment"]:
            cv2.putText(img, ui["experiment"][:30], (10, H - 42),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 1, cv2.LINE_AA)
    else:
        cv2.putText(img, "R = record", (W - 155, 28), cv2.FONT_HERSHEY_SIMPLEX,
                    0.6, DIM_COL, 1, cv2.LINE_AA)

    status = ui["archive_status"]
    if status:
        cv2.putText(img, "s3 loading status: " + status, (10, 52),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    ARCHIVE_COL.get(status, DIM_COL), 1, cv2.LINE_AA)

    if ui["msg"] and time.monotonic() < ui["msg_until"]:
        cv2.putText(img, ui["msg"], (10, H - 16), cv2.FONT_HERSHEY_SIMPLEX,
                    0.55, WARN_COL, 1, cv2.LINE_AA)


async def main():
    url = SERVER_URL + "/stream"
    cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WIN, 960, 540)
    cv2.setMouseCallback(WIN, on_mouse)
    print("[gui] recording API at {}   keys: R record   V keypoint conf   "
          "M metrics   K feeders   Q quit".format(HTTP_URL), flush=True)
    _bg(_sync_state)
    _bg(_poll_archive)

    while True:
        try:
            print("[gui] connecting {}".format(url), flush=True)
            async with websockets.connect(url, max_size=None) as ws:
                print("[gui] connected - waiting for the first frame", flush=True)
                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=0.1)
                    except asyncio.TimeoutError:
                        # Connected, but no frame yet: the server may still be
                        # downloading weights or opening the camera. Keep the
                        # window alive rather than letting it look hung.
                        if idle_pump("connected - waiting for frames "
                                     "(server still starting up?)"):
                            return
                        continue
                    if isinstance(msg, str):
                        continue
                    (hlen,) = struct.unpack(">I", msg[:4])
                    from experiment_config import legacy_geometry
                    header = legacy_geometry(json.loads(msg[4:4 + hlen]))
                    img = cv2.imdecode(np.frombuffer(msg[4 + hlen:], np.uint8),
                                       cv2.IMREAD_COLOR)
                    if img is None:
                        continue
                    ui["last_header"] = header
                    ui["img_size"] = (img.shape[1], img.shape[0])
                    draw_arena(img, header)
                    draw_feeders(img, header)
                    draw(img, header.get("objects", []),
                         header.get("vis_min"))
                    # the server is the source of truth for recording state;
                    # don't trust the local flag while a toggle is in flight
                    if not ui["busy"]:
                        ui["recording"] = bool(header.get("recording"))
                    draw_hud(img, header)
                    draw_edit(img)
                    cv2.imshow(WIN, img)
                    key = cv2.waitKeyEx(1)
                    if key == -1:
                        continue
                    if ui["edit"] and edit_key(key):
                        continue
                    key &= 0xFF
                    if key in (27, ord("q")):
                        return
                    if key in (ord("k"), ord("K")):
                        ui["edit"], ui["armed"], ui["points"] = True, None, None
                        _bg(_fetch_points)
                    elif key in (ord("r"), ord("R")):
                        _bg(_toggle_recording)
                    elif key in (ord("m"), ord("M")):
                        _bg(_show_metrics)
                    elif key in (ord("v"), ord("V")):
                        _bg(_show_keypoints)
        except Exception as e:
            print("[gui] {!r}; retrying in 2s".format(e), flush=True)
            if await idle_sleep(2.0, "server unreachable - retrying"):
                return


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        cv2.destroyAllWindows()
