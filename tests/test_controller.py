"""The controller: bearing geometry, settings, and the arena map it draws.

Per-frame verdict rules are tested in test_judge.py.

Run:  python tests/test_controller.py
"""
import importlib
import math
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "tests")]

os.environ["DELTA_ANGLE"] = "20"
import controller as C            # noqa: E402

import numpy as np                # noqa: E402
import rat_fixture as R           # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def reload_with(**env):
    for k, v in env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = str(v)
    importlib.reload(C)
    return C


def frame(bearing=None, vis=1.0, w=1280, h=1280):
    """A /control payload with neck+nose placed on `bearing`.

    Carries `delta_angle`, as a real payload from a rig with a protocol in
    force does. Without it nothing is judged at all - the capture server
    resolves that number from the authored protocol and publishes it, and a
    payload lacking it means no protocol is loaded.
    """
    if bearing is None:
        return {"objects": [], "frame_id": 1, "source_size": [w, h],
                "delta_angle": C.DELTA_ANGLE}
    a = math.radians(bearing - 90.0)
    tx, ty = 0.5, 0.5
    nx, ny = tx + 0.2 * math.cos(a), ty + 0.2 * math.sin(a)
    kps = [[nx, ny, vis]] + [[0.0, 0.0, 0.0]] * 2 \
        + [[(tx + nx) / 2, (ty + ny) / 2, vis], [tx, ty, vis],
           [tx - 0.1 * math.cos(a), ty - 0.1 * math.sin(a), vis]] \
        + [[0.0, 0.0, 0.0]] * 2
    return {"objects": [{"keypoints": kps}], "frame_id": 1,
            "source_size": [w, h], "infer_ms": 3.2,
            "delta_angle": C.DELTA_ANGLE,
            "keypoint_names": C.KP_NAMES}


print("\n1. ang_diff wraps")
for a, b, want in ((359, 1, 2), (1, 359, 2), (0, 180, 180), (350, 10, 20),
                   (135, 135, 0), (90, 271, 179)):
    got = C.ang_diff(a, b)
    check("ang_diff(%s, %s) == %s" % (a, b, want), abs(got - want) < 1e-9,
          str(got))

print("\n2. drawing and scoring share one zero")
# bearing_to_screen is used to draw; heading_from's atan2(dx, -dy) is used to
# score. If they disagreed the sector would look right and judge wrong.
for bearing in (0, 45, 90, 135, 180, 225, 270, 315, 359):
    got = C.heading_from(frame(bearing)["objects"], 1280, 1280, C.KP_NAMES)
    check("round-trip %3d deg" % bearing,
          got is not None and C.ang_diff(got[1], bearing) < 1e-6,
          "got %s" % (None if got is None else round(got[1], 4),))

print("\n3. a bearing of 0 points up the screen, 90 to the right")
for bearing, want in ((0, (0, -1)), (90, (1, 0)), (180, (0, 1)), (270, (-1, 0))):
    a = C.bearing_to_screen(bearing)
    dx, dy = math.cos(a), math.sin(a)
    check("%3d deg -> %s" % (bearing, want),
          abs(dx - want[0]) < 1e-9 and abs(dy - want[1]) < 1e-9,
          "(%.2f, %.2f)" % (dx, dy))

print("\n4. no heading is its own state")
reload_with(DELTA_ANGLE=20)
check("no objects -> no heading",
      C.heading_from([], 1280, 1280, C.KP_NAMES) is None)
check("a low-visibility keypoint -> no heading",
      C.heading_from(frame(135, vis=0.1)["objects"], 1280, 1280, C.KP_NAMES)
      is None)

print("\n5. env parsing")
c = reload_with(DELTA_ANGLE=999)
check("delta clamps to 180", c.DELTA_ANGLE == 180.0, str(c.DELTA_ANGLE))
c = reload_with(DELTA_ANGLE=-5)
check("a negative delta clamps to 0", c.DELTA_ANGLE == 0.0, str(c.DELTA_ANGLE))
c = reload_with(DELTA_ANGLE="banana")
check("garbage falls back to the default", c.DELTA_ANGLE == 20.0, str(c.DELTA_ANGLE))
c = reload_with(DELTA_ANGLE=None, TARGET_FEEDER=None)
check("unset: delta 20, no target feeder",
      c.DELTA_ANGLE == 20.0 and c.TARGET.feeder is None)
check("TARGET_ANGLE is gone", not hasattr(c, "TARGET_ANGLE"))
c = reload_with(TARGET_FEEDER=3)
check("TARGET_FEEDER=3", c.TARGET.feeder == 3)
for bad in ("0", "10", "two", "2.5"):
    c = reload_with(TARGET_FEEDER=bad)
    check("TARGET_FEEDER=%s -> no target" % bad, c.TARGET.feeder is None)
c = reload_with(TARGET_FEEDER=None, DELTA_ANGLE=20)

print("\n6. the map: verdict colours, feeders, zone")
c = reload_with(DELTA_ANGLE=20, VIS_MIN=0.25, TARGET_FEEDER=2, CONTROLLER_MAP_WIDTH=640)


def has(canvas, col, tol=40):
    """Is a colour close to `col` painted anywhere? (anti-aliasing blends)"""
    d = np.abs(canvas.astype(np.int16) - np.array(col, np.int16)).sum(axis=2)
    return bool((d <= tol).any())


def colour_at(canvas, xy, r=2):
    """The pixels around a canvas point."""
    x, y = xy
    return canvas[max(0, y - r):y + r + 1, max(0, x - r):x + r + 1]


def map_payload(obj=None, feeders=R.FEEDERS, radius=90, delta=c.DELTA_ANGLE):
    """A payload from a rig WITH a protocol in force.

    `delta_angle` is part of that: the capture server resolves it from the
    authored protocol and publishes it, and a payload without one means
    nothing is judged. The "no protocol" case has its own section below.
    """
    return R.payload(obj, feeders=feeders, radius=radius, delta_angle=delta)


g = c.MapGeom(R.W, R.H)
check("map keeps the frame's aspect", g.mw == 640 and g.mh == 360, "%sx%s" % (g.mw, g.mh))
check("canvas = text band + map + text band", g.H == c.TOP + 360 + c.BOTTOM)
check("a source pixel maps by scale", g.pt((R.W, R.H)) == (g.ox + 640, g.oy + 360))
tall = c.MapGeom(720, 1280)
check("a tall frame is limited to MAX_MAP_H", tall.mh <= c.MAX_MAP_H)

canvas = c.render(map_payload(R.facing(640, 360, 2)[0]))    # facing feeder_2
check("on target: green arrow", has(canvas, c.OK_COL))
check("and no red anywhere", not has(canvas, c.BAD_COL, tol=25))
canvas = c.render(map_payload(R.facing(640, 360, 2, off=90)[0]))
check("off target: red arrow", has(canvas, c.BAD_COL))
canvas = c.render(map_payload(None))
check("no rat: neither verdict colour",
      not has(canvas, c.OK_COL, tol=25) and not has(canvas, c.BAD_COL, tol=25))
c = reload_with(TARGET_FEEDER=None)
res = c.judge_frame(map_payload(R.facing(640, 360, 2)[0]))
canvas = c.render(map_payload(R.facing(640, 360, 2)[0]), res)
check("no target feeder: NO TARGET, neither verdict colour", res["state"] == "NO TARGET"
      and not has(canvas, c.OK_COL, tol=25) and not has(canvas, c.BAD_COL, tol=25))
check("feeders are drawn blue", has(canvas, c.FEEDER_COL))
check("no orange without a target feeder", not has(canvas, c.TARGET_FEEDER_COL, tol=25))
f1 = g.pt(R.feeder_px(1))
check("feeder_1 sits where it should", has(colour_at(canvas, f1), c.FEEDER_COL, 20))

print("\n7. the dashed target line really is dashed")
canvas = np.zeros((300, 300, 3), np.uint8)
c._dashed(canvas, (10, 10), (10, 200), (0, 255, 0), 2, dash=10, gap=8)
column = canvas[10:201, 10]
lit = column.any(axis=1)
runs = 1 + int(np.sum(lit[1:] != lit[:-1]))
check("more than one run of lit pixels", runs > 3, "runs=%d" % runs)
check("and it is not fully lit", not lit.all())

print("\n8. every delta and state renders without error")
for d in (0, 1, 20, 90, 179, 180):
    c = reload_with(DELTA_ANGLE=d, TARGET_FEEDER=2)
    try:
        for obj in (R.rat(640, 360, 135), None, R.rat(*R.feeder_px(2), 90),
                    R.rat(640, 360, 45, nose=0.1), R.rat(640, 360, 45, neck=0.1),
                    R.rat(640, 360, 45, tail=0.1)):
            c.render(map_payload(obj))
        c.render(R.payload(R.rat(640, 360, 135), feeders=None))
        c.render({"objects": []})                       # a minimal payload
        ok, err = True, ""
    except Exception as e:
        ok, err = False, repr(e)
    check("delta %3d renders" % d, ok, err)

print("\n9. vis_min: env default, live value from the payload")
c = reload_with(DELTA_ANGLE=20, VIS_MIN=0.25, TARGET_FEEDER=None)
check("seeded from env", abs(c.VIS_MIN - 0.25) < 1e-9, str(c.VIS_MIN))
c = reload_with(VIS_MIN=0.8)
check("a different env value takes", abs(c.VIS_MIN - 0.8) < 1e-9, str(c.VIS_MIN))
c = reload_with(VIS_MIN=5)
check("out of range clamps to 1.0", c.VIS_MIN == 1.0, str(c.VIS_MIN))
c = reload_with(VIS_MIN="junk")
check("garbage falls back", abs(c.VIS_MIN - 0.25) < 1e-9, str(c.VIS_MIN))

c = reload_with(DELTA_ANGLE=20, VIS_MIN=0.25, TARGET_FEEDER=2)
f = frame(140, vis=0.4)          # above the env floor, below a raised one
check("visible at the env floor",
      c.heading_from(f["objects"], 1280, 1280, c.KP_NAMES) is not None)
check("the payload floor overrides it",
      c.heading_from(f["objects"], 1280, 1280, c.KP_NAMES, 0.5) is None,
      "a server-sent floor of 0.5 must reject a 0.4 keypoint")
check("and a lower one lets it back in",
      c.heading_from(f["objects"], 1280, 1280, c.KP_NAMES, 0.1) is not None)

print("\n10. judge_frame honours the floor the server sent with the frame")
d = map_payload(R.facing(640, 360, 2, nose=0.4, neck=0.4, tail=0.4)[0])
d["vis_min"] = 0.5
check("a raised floor gives NO HEADING", c.judge_frame(d)["state"] == "NO HEADING")
d["vis_min"] = 0.1
check("a lowered floor judges it", c.judge_frame(d)["state"] == "CORRECT")
d.pop("vis_min")
check("no vis_min in the payload: the env value", c.judge_frame(d)["state"] == "CORRECT")
check("render uses the same answer", has(c.render(d), c.OK_COL))

print("\n11. gui and controller apply the same floor")
sys.path.insert(0, os.path.join(REPO, "clients"))
import gui                                                    # noqa: E402

img = np.zeros((400, 400, 3), np.uint8)
# a spread of confidences, so each floor admits a different number of joints
obj = {"bbox": [0.2, 0.2, 0.8, 0.8],
       "keypoints": [[0.30 + 0.05 * i, 0.30 + 0.05 * i, conf]
                     for i, conf in enumerate(
                         (0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2))]}
counts = []
for floor in (0.15, 0.55, 0.95):
    img[:] = 0
    gui.draw(img, [obj], floor)
    counts.append(int(img.any(axis=2).sum()))
check("each rise in the floor draws strictly less",
      counts[0] > counts[1] > counts[2],
      "lit pixels at 0.15/0.55/0.95: %s" % (counts,))
img[:] = 0
gui.draw(img, [obj], 0.99)
check("the box survives when every keypoint is rejected",
      int(img.any(axis=2).sum()) > 0,
      "the box comes from the detection score, not the keypoints")
img[:] = 0
gui.draw(img, [{"bbox": [0.2, 0.2, 0.8, 0.8],
                "keypoints": [[0.5, 0.3, 0.9], [0.1, 0.1, 0.01]]}], 0.5)
check("no skeleton line reaches a rejected joint",
      not img[int(0.1 * 400) + 2, int(0.1 * 400) + 2].any(),
      "half a bone is a line to a point the model never found")

print("\n12. target feeder on the map")
c = reload_with(DELTA_ANGLE=20, VIS_MIN=0.25, TARGET_FEEDER=2)
check("TARGET_FEEDER from the env", c.TARGET.feeder == 2)
g = c.MapGeom(R.W, R.H)
obj, b = R.facing(640, 360, 2)
data = map_payload(obj)
c.TARGET.observe(data)
res = c.judge_frame(data)
canvas = c.render(data, res)
f2 = g.pt(R.feeder_px(2))
check("CORRECT when facing feeder_2", res["state"] == "CORRECT")
check("the target feeder is orange", has(colour_at(canvas, f2), c.TARGET_FEEDER_COL, 30))
check("the others stay blue", has(colour_at(canvas, g.pt(R.feeder_px(3))), c.FEEDER_COL, 20))
ring = int(round(90 * g.s))
edge = (f2[0], f2[1] - ring)          # the top: the sector wedge lies below-left
check("the AT_REWARD_SITE zone is drawn at radius R (scaled)",
      has(colour_at(canvas, edge, 2), c.TARGET_FEEDER_COL, 80), "r=%d" % ring)
inside = (f2[0], f2[1] - ring // 2)
check("and not filled", not has(colour_at(canvas, inside, 1), c.TARGET_FEEDER_COL, 40))
check("green heading arrow", has(canvas, c.OK_COL))

data = map_payload(R.rat(R.feeder_px(2)[0] - 40, R.feeder_px(2)[1], 90))
res = c.judge_frame(data)
canvas = c.render(data, res)
mp = canvas[c.TOP:c.TOP + g.mh]
check("AT_REWARD_SITE: no verdict colour on the map", res["state"] == "AT_REWARD_SITE"
      and not has(mp, c.OK_COL, 25) and not has(mp, c.BAD_COL, 25))
c.TARGET.set_feeder(7)
data = map_payload(R.rat(640, 360, 45))
res = c.judge_frame(data)
canvas = c.render(data, res)
check("NO TARGET: grey arrow, no verdict colour", res["state"] == "NO TARGET"
      and not has(canvas, c.OK_COL, 25) and not has(canvas, c.BAD_COL, 25))
c.TARGET.set_feeder(2)

print("\n13. colours stay apart")
cols = {"feeder": c.FEEDER_COL, "target feeder": c.TARGET_FEEDER_COL,
        "correct": c.OK_COL, "incorrect": c.BAD_COL}
names = list(cols)
for a_i in range(len(names)):
    for b_i in range(a_i + 1, len(names)):
        a, b = cols[names[a_i]], cols[names[b_i]]
        dist = sum(abs(x - y) for x, y in zip(a, b))
        check("%s vs %s far apart" % (names[a_i], names[b_i]), dist > 150, str(dist))

print("\n14. the rat is fitted to its box, whatever its rotation")
for ang_deg in (0, 30, 45, 90, 135, 200):
    ang = math.radians(ang_deg)
    box = (100, 100, 300, 180)
    cx, cy, L = c.fit_rat(box, ang)
    canvas = np.zeros((400, 400, 3), np.uint8)
    c.draw_rat(canvas, cx, cy, ang, L)
    ys, xs = np.nonzero(canvas.any(axis=2))
    inside = xs.min() >= box[0] - 3 and xs.max() <= box[2] + 3 \
        and ys.min() >= box[1] - 3 and ys.max() <= box[3] + 3
    fills = (xs.max() - xs.min()) > 0.8 * (box[2] - box[0]) \
        or (ys.max() - ys.min()) > 0.8 * (box[3] - box[1])
    check("%3d deg: inside the box and filling it" % ang_deg, inside and fills,
          "x %d..%d y %d..%d" % (xs.min(), xs.max(), ys.min(), ys.max()))

print("\n15. the heading API's last message is shown at the bottom")
c = reload_with(DELTA_ANGLE=20, VIS_MIN=0.25, TARGET_FEEDER=None)
data = map_payload(None)
g = c.MapGeom(R.W, R.H)
y = g.H - 58
strip = (slice(y - 14, y + 5), slice(0, g.W))
check("the line sits below the map", y - 14 > c.TOP + g.mh)
check("not drawn unless asked (API disabled)", not c.render(data)[strip].any())
canvas = c.render(data, None, {"decision": "INCORRECT", "angle_consistency": 0.98}, True)
check("INCORRECT is drawn in red", has(canvas[strip], c.BAD_COL))
canvas = c.render(data, None, {"decision": "CORRECT", "angle_consistency": 1.0}, True)
check("CORRECT is drawn in green", has(canvas[strip], c.OK_COL))
canvas = c.render(data, None, {"decision": None, "angle_consistency": None,
                               "target_changed": True}, True)
check("target_changed is shown, in orange", has(canvas[strip], c.TARGET_FEEDER_COL))
canvas = c.render(data, None, {"decision": "AT_REWARD_SITE", "angle_consistency": None}, True)
check("AT_REWARD_SITE is drawn in orange, no verdict colour",
      has(canvas[strip], c.TARGET_FEEDER_COL) and not has(canvas[strip], c.OK_COL, 25)
      and not has(canvas[strip], c.BAD_COL, 25))
canvas = c.render(data, None, None, True)
check("before the first message: drawn, no verdict colour",
      canvas[strip].any() and not has(canvas[strip], c.OK_COL, 25))
if os.path.isdir(os.path.join(REPO, "scratch")):
    import cv2                                                # noqa: E402
    c = reload_with(TARGET_FEEDER=2)
    d = map_payload(R.facing(640, 360, 2, off=8)[0])
    c.TARGET.observe(d)
    cv2.imwrite(os.path.join(REPO, "scratch", "controller_map.png"),
                c.render(d, None, {"decision": "CORRECT", "angle_consistency": 0.99}, True))


print("\nonly the capture server can say what counts as correct")
# delta_angle comes from the AUTHORED PROTOCOL, which only the capture server
# has adopted; it publishes the number in every /control payload. A payload
# without one means no protocol is in force, and this process has nothing of
# its own to put there: judging by .env would produce verdicts pinned to
# nothing while looking exactly like verdicts pinned to a protocol, and that
# is invisible in the data afterwards.
import controller as C                                    # noqa: E402

check("no delta in the payload -> nothing is judged",
      C.delta_of({}) is None, str(C.delta_of({})))
check("...and a null one too", C.delta_of({"delta_angle": None}) is None)
check("a delta in the payload wins", C.delta_of({"delta_angle": 35}) == 35.0)
check("...as a float, whatever the json held",
      isinstance(C.delta_of({"delta_angle": 35}), float))
check("nonsense reads as nothing rather than raising",
      C.delta_of({"delta_angle": "wide"}) is None)
check("zero is a value, not a missing one",
      C.delta_of({"delta_angle": 0}) == 0.0)

# ...and it reaches the verdict. A rat facing 30 deg off target is WRONG with
# the default 20 and CORRECT with an arena that allows 40.
import judge as J                                          # noqa: E402

# 30 degrees off the line to feeder 2: inside a 60-degree sector, outside a
# 10-degree one. The same frame, judged twice.
CX, CY = 640, 360
OFF = R.toward(CX, CY, 2) + 30.0
FRAME = {"source_size": [R.W, R.H], "keypoint_names": R.KP_NAMES,
         "static_keypoints": R.FEEDERS, "feeder_radius_px": 0,
         "objects": [R.rat(CX, CY, OFF)]}
tight = C.judge_frame(dict(FRAME, delta_angle=10), J.Target(2))
wide = C.judge_frame(dict(FRAME, delta_angle=60), J.Target(2))
check("the same frame is judged against the arena's delta",
      (tight["state"], wide["state"]) == (J.INCORRECT, J.CORRECT),
      "%s vs %s (diff %.1f)" % (tight["state"], wide["state"],
                                tight["diff"] or 0.0))
check("the result says which delta it used", wide["delta"] == 60.0,
      str(wide.get("delta")))
check("...so the window draws the sector that was judged",
      tight["delta"] == 10.0)

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
