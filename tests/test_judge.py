"""One frame's verdict (clients/judge.py): neck -> nose heading, back -> neck
fallback, target origin, AT_REWARD_SITE, and the order of the states.

Run:  python tests/test_judge.py
"""
import math
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "tests")]

import judge as J                     # noqa: E402
import rat_fixture as R               # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def near(a, b, tol=0.05):
    return a is not None and abs(J.signed_diff(a, b)) <= tol


def run(obj, feeder=2, delta=20.0, radius=90, feeders=R.FEEDERS,
        fallback=True, vis_min=0.25):
    t = J.Target(feeder)
    return J.judge(R.payload(obj, feeders=feeders, radius=radius), t, delta,
                   vis_min, fallback)


print("\n1. bearing convention, in pixels")
for (dx, dy), want in (((0, -1), 0), ((1, 0), 90), ((0, 1), 180), ((-1, 0), 270),
                       ((1, -1), 45)):
    check("bearing(%d, %d) == %d" % (dx, dy, want), near(J.bearing(dx, dy), want))
check("signed_diff keeps the side", J.signed_diff(10, 350) == 20
      and J.signed_diff(350, 10) == -20 and J.signed_diff(315, 135) == 180)

print("\n2. no target feeder: nothing is judged")
for b in (0, 45, 135, 200, 315):
    res = run(R.rat(640, 360, b), feeder=None)
    check("heading %3d on a 16:9 frame, still measured" % b, near(res["heading"], b),
          str(res["heading"]))
res = run(R.rat(640, 360, 140), feeder=None)
check("no feeder -> NO TARGET, no target direction, no diff",
      res["state"] == J.NO_TARGET and res["target"] is None and res["diff"] is None)
check("not even next to a feeder (no zone without a target)",
      run(R.rat(*R.feeder_px(2), 140), feeder=None)["state"] == J.NO_TARGET)
check("no detection is still NO HEADING", run(None, feeder=None)["state"] == J.NO_HEADING)

print("\n3. heading fallbacks")
obj, b = R.facing(640, 360, 2, nose=0.1)
res = run(obj)
check("nose hidden: back -> neck, same heading on a straight body",
      res["state"] == J.CORRECT and near(res["heading"], b)
      and res["heading_from"] == "neck", str(res["state"]))
check("with the fallback off: NO HEADING", run(obj, fallback=False)["state"] == J.NO_HEADING)
check("tail hidden: still CORRECT", run(R.facing(640, 360, 2, tail=0.1)[0])["state"] == J.CORRECT)
check("nose hidden and back hidden: NO HEADING",
      run(R.facing(640, 360, 2, nose=0.1, back=0.1)[0])["state"] == J.NO_HEADING)
check("nose visible and back hidden: still CORRECT",
      run(R.facing(640, 360, 2, back=0.1)[0])["state"] == J.CORRECT)
check("nose and tail hidden: back -> neck still CORRECT",
      run(R.facing(640, 360, 2, nose=0.1, tail=0.1)[0])["state"] == J.CORRECT)
check("nose and neck hidden: NO HEADING",
      run(R.facing(640, 360, 2, nose=0.1, neck=0.1)[0])["state"] == J.NO_HEADING)
check("no detection: NO HEADING", run(None)["state"] == J.NO_HEADING)
check("vis_min from the caller decides",
      run(R.facing(640, 360, 2, nose=0.4, neck=0.4, tail=0.4)[0], vis_min=0.5)["state"]
      == J.NO_HEADING)
res = run(R.facing(640, 360, 2, off=20)[0], delta=180)
check("DELTA_ANGLE 180 accepts any heading", res["state"] == J.CORRECT)
res = run(R.facing(640, 360, 2, off=0)[0], delta=1e-6)
check("a tiny DELTA_ANGLE still accepts the exact direction", res["state"] == J.CORRECT,
      str(res["diff"]))

print("\n3b. a bent rat: heading follows the selected vector, not the tail")


def set_point(obj, name, x, y, confidence=0.9):
    obj["keypoints"][J.KP_NAMES.index(name)] = [x / R.W, y / R.H, confidence]


obj = R.rat(640, 360, 90)
set_point(obj, "neck", 640, 360)
set_point(obj, "nose", 640, 320)
set_point(obj, "back", 600, 360)
set_point(obj, "tail", 500, 500)
res = run(obj)
check("neck -> nose points up despite the bent body and tail",
      near(res["heading"], 0) and res["heading_from"] == "nose", str(res["heading"]))
check("heading endpoints are neck and nose in source pixels",
      res["heading_start"] == (640, 360) and res["tip"] == (640, 320))
set_point(obj, "tail", 800, 200)
check("moving the tail does not change the heading", near(run(obj)["heading"], 0))
set_point(obj, "nose", 640, 320, 0.1)
res = run(obj)
check("nose hidden: back -> neck points right despite the tail",
      near(res["heading"], 90) and res["heading_from"] == "neck", str(res["heading"]))
check("fallback endpoints and target origin use back and neck",
      res["heading_start"] == (600, 360) and res["tip"] == res["origin"] == (640, 360))
set_point(obj, "nose", 640.5, 360)
check("neck -> nose shorter than 1 pixel: no heading, no fallback",
      run(obj)["heading"] is None)
set_point(obj, "nose", 641, 360)
check("neck -> nose exactly 1 pixel: valid heading", near(run(obj)["heading"], 90))
set_point(obj, "nose", 640, 320, 0.1)
set_point(obj, "back", 640, 360)
check("coincident back and neck: no heading", run(obj)["heading"] is None)
set_point(obj, "back", 639.5, 360)
check("back -> neck shorter than 1 pixel: no heading", run(obj)["heading"] is None)
set_point(obj, "back", 639, 360)
check("back -> neck exactly 1 pixel: valid heading", near(run(obj)["heading"], 90))

print("\n4. facing a feeder, from several positions")
for n in (1, 2, 3):
    for cx, cy in ((640, 360), (300, 500), (1000, 600), (200, 650)):
        obj, b = R.facing(cx, cy, n)
        res = run(obj, feeder=n)
        check("feeder_%d from (%d, %d): CORRECT, diff ~0" % (n, cx, cy),
              res["state"] == J.CORRECT and near(res["diff"], 0, 0.5),
              "%s %s" % (res["state"], res["diff"]))


def expected_diff(cx, cy, b, n):
    """heading - bearing(nose -> feeder) for a rat along b: turning the rat
    also moves its nose, so the target moves a little with it."""
    kx, ky = R.nose_px(cx, cy, b)
    fx, fy = R.feeder_px(n)
    return J.signed_diff(b, R.bearing_px(fx - kx, fy - ky))


obj, b = R.facing(640, 360, 2, off=30)
res = run(obj, feeder=2)
want = expected_diff(640, 360, b + 30, 2)
check("turned 30 off -> INCORRECT, diff ~+30 (nose moved too)",
      res["state"] == J.INCORRECT and near(res["diff"], want, 0.01) and 28 < want < 34,
      "%s vs %s" % (res["diff"], want))
obj, b = R.facing(640, 360, 2, off=-15)
res = run(obj, feeder=2)
want = expected_diff(640, 360, b - 15, 2)
check("turned -15 -> CORRECT, diff ~-15", res["state"] == J.CORRECT
      and near(res["diff"], want, 0.01), "%s vs %s" % (res["diff"], want))
obj, b = R.facing(640, 360, 2)
res = run(obj, feeder=2)
kx, ky = R.nose_px(640, 360, b)
check("the target vector starts at the nose", res["origin_from"] == "nose"
      and abs(res["origin"][0] - kx) < 1e-6 and abs(res["origin"][1] - ky) < 1e-6)
check("target is the direction from the rat to the feeder",
      near(res["target"], R.bearing_px(R.feeder_px(2)[0] - kx, R.feeder_px(2)[1] - ky), 0.01))
check("the origin is the tip of the heading", res["origin"] == res["tip"])
# the nose and the neck see the feeder at different angles when the rat
# points past it: close up the nose one is larger
obj, b = R.facing(900, 400, 2, off=15)
res = run(obj, feeder=2)
nk = R.neck_px(900, 400, b + 15)
from_neck = J.signed_diff(b + 15, R.bearing_px(R.feeder_px(2)[0] - nk[0],
                                               R.feeder_px(2)[1] - nk[1]))
check("pointing past a close feeder: the nose sees a larger miss than the neck",
      abs(res["diff"]) > abs(from_neck) + 0.5, "%s vs %s" % (res["diff"], from_neck))

print("\n5. neck hidden: the nose is still the origin")
obj, b = R.facing(640, 360, 2, neck=0.1)
res = run(obj, feeder=2)
check("neck required even with a visible nose: NO HEADING",
      res["state"] == J.NO_HEADING and res["heading"] is None, res["state"])
check("origin_from nose", res["origin_from"] == "nose")
fx, fy = R.feeder_px(2)
nose = (obj["keypoints"][0][0] * R.W, obj["keypoints"][0][1] * R.H)
check("nose position remains available for drawing",
      res["origin"] == nose and res["target"] is None)

print("\n5b. nose hidden: heading AND origin fall back to the neck together")
obj, b = R.facing(640, 360, 2, nose=0.1)
res = run(obj, feeder=2)
kx, ky = R.neck_px(640, 360, b)
check("judged CORRECT from the neck", res["state"] == J.CORRECT
      and res["heading_from"] == "neck" and res["origin_from"] == "neck", res["state"])
check("the target is measured from the neck",
      near(res["target"], R.bearing_px(fx - kx, fy - ky), 0.01))
res = run(obj, feeder=2, fallback=False)
check("with HEADING_NECK_FALLBACK=0: NO HEADING (the origin alone judges nothing)",
      res["state"] == J.NO_HEADING and res["origin_from"] == "neck")

print("\n6. NO TARGET: the feeder's position is unknown")
res = run(R.rat(640, 360, 45), feeder=5)
check("feeder_5 never placed -> NO TARGET", res["state"] == J.NO_TARGET)
check("the heading is still known (for drawing)", res["heading"] is not None)
check("no feeders at all -> NO TARGET",
      run(R.rat(640, 360, 45), feeder=1, feeders=None)["state"] == J.NO_TARGET)

print("\n7. AT_REWARD_SITE: the nose or fallback neck enters the target zone")
# Facing east, the nose is 60 px ahead of the back, the neck 33 px,
# and the leading edge of the box 80 px.
fx, fy = R.feeder_px(2)
res = run(R.rat(fx - 140, fy, 90), feeder=2)
check("nose 80 px away, R 90 -> AT_REWARD_SITE",
      res["state"] == J.AT_FEEDER and res["near_feeder"] == 2)
res = run(R.rat(fx - 160, fy, 90), feeder=2)
check("box enters the zone but the nose stays outside",
      res["state"] in J.JUDGED and res["near_feeder"] is None)
res = run(R.rat(fx - 150, fy, 90), feeder=2)
check("the boundary: nose exactly R away -> judged",
      res["state"] in J.JUDGED and res["near_feeder"] is None)
res = run(R.rat(fx - 130, fy + 70, 90), feeder=2)
check("nose offset by 70 px on both axes is outside the circle",
      res["state"] in J.JUDGED and res["near_feeder"] is None)
d = R.payload(R.rat(fx - 140, fy, 90))
del d["objects"][0]["bbox"]
check("a visible nose can reach without a box",
      J.judge(d, J.Target(2), 20.0, 0.25)["state"] == J.AT_FEEDER)
res = run(R.rat(fx - 80, fy, 270), feeder=2)
check("tail at the feeder does not count as a reach",
      res["state"] in J.JUDGED and res["near_feeder"] is None)
res = run(R.rat(fx - 80, fy, 270, nose=0.1, back=0.1), feeder=2, fallback=False, radius=120)
check("a visible neck can reach without a usable heading",
      res["state"] == J.AT_FEEDER and res["near_feeder"] == 2 and res["heading"] is None)
res = run(R.rat(fx - 80, fy, 270), feeder=2, radius=120)
check("the visible nose takes priority over an in-range neck",
      res["state"] in J.JUDGED and res["near_feeder"] is None)
res = run(R.rat(fx - 30, fy, 90, nose=0.1, neck=0.1), feeder=2)
check("both points below vis_min -> no reach",
      res["state"] == J.NO_HEADING and res["near_feeder"] is None)
check("R 0 disables the zone even at the feeder center",
      run(R.rat(fx - 60, fy, 90), feeder=2, radius=0)["state"] == J.NO_HEADING)
f1x, f1y = R.feeder_px(1)
check("inside ANOTHER feeder's radius: still judged",
      run(R.rat(f1x + 20, f1y + 20, 90), feeder=2)["state"] in J.JUDGED)

print("\n8. state order")
check("no detection beats NO TARGET", run(None, feeder=5)["state"] == J.NO_HEADING)
check("NO TARGET beats AT_REWARD_SITE and NO HEADING",
      run(R.rat(640, 360, 45, neck=0.1), feeder=5)["state"] == J.NO_TARGET)
check("AT_REWARD_SITE beats NO HEADING",
      run(R.rat(fx - 40, fy, 90, neck=0.1), feeder=2)["state"] == J.AT_FEEDER)

print("\n8b. keypoints_px: where the rat is, not where it faces")
kp = run(R.rat(640, 360, 45), feeder=2)["keypoints_px"]
check("every visible keypoint, in pixels", kp["back"] == (640.0, 360.0), str(kp.get("back")))
check("only the ones the fixture places", sorted(kp) == ["back", "neck", "nose", "tail"],
      str(sorted(kp)))
check("the back is the same wherever the head points",
      run(R.rat(200, 500, 300), feeder=2)["keypoints_px"]["back"] == (200.0, 500.0))
check("below vis_min: absent, never a zero",
      "back" not in run(R.rat(640, 360, 45, back=0.1), feeder=2)["keypoints_px"])
check("no detection: nothing", run(None, feeder=2)["keypoints_px"] == {})
check("reported for an unjudged frame too",
      run(R.rat(fx - 40, fy, 90), feeder=2)["state"] == J.AT_FEEDER
      and "back" in run(R.rat(fx - 40, fy, 90), feeder=2)["keypoints_px"])
check("back is not required for heading while the nose is visible",
      run(R.rat(640, 360, 45, back=0.0), feeder=2)["state"]
      == run(R.rat(640, 360, 45), feeder=2)["state"])

print("\n8c. near_feeder: AT which feeder, whatever the target is")
f1x, f1y = R.feeder_px(1)
check("feeder number when the nose enters a zone",
      run(R.rat(f1x - 20, f1y, 90), feeder=2)["near_feeder"] == 1)
check("...and that frame is still judged against the target",
      run(R.rat(f1x - 20, f1y, 90), feeder=2)["state"] in J.JUDGED)
check("at the target feeder: both agree",
      run(R.rat(fx - 20, fy, 90), feeder=2)["near_feeder"] == 2
      and run(R.rat(fx - 20, fy, 90), feeder=2)["state"] == J.AT_FEEDER)
check("mid-arena: None", run(R.rat(640, 360, 45), feeder=2)["near_feeder"] is None)
check("with no target feeder at all it still answers",
      run(R.rat(f1x - 20, f1y, 90), feeder=None)["near_feeder"] == 1)
check("no rat: None", run(None, feeder=2)["near_feeder"] is None)
check("radius 0 switches it off",
      run(R.rat(f1x - 20, f1y, 90), feeder=2, radius=0)["near_feeder"] is None)
check("feeder_number parses the names",
      [J.feeder_number(n) for n in ("feeder_1", "feeder_9", "feeder_0",
                                    "feeder_10", "bowl", None)]
      == [1, 9, None, None, None, None])

print("\n9. Target")
t = J.Target()
check("no feeder: not known", t.known() is False)
check("selecting a feeder is a change", t.set_feeder(2) is True)
check("selecting it again is not", t.set_feeder(2) is False)
check("unknown until a frame shows it", not t.known())
t.observe(R.payload(None))
check("known once seen", t.known())
t.set_feeder(7)
check("a feeder not in the set is not known", not t.known())
check("back to none is a change", t.set_feeder(None) is True)
check("and none is not known", t.known() is False)

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
