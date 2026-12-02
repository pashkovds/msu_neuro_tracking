"""The controller's heading API (message v10): per-window averaging with a
moving target, the counts, target_changed, the set_target command, and the
live socket.

Run:  python tests/test_controller_api.py
"""
import asyncio
import json
import math
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "tests")]

import websockets                       # noqa: E402

import controller_api as A              # noqa: E402
import judge as J                       # noqa: E402
from experiment_config import legacy_geometry
import rat_fixture as R                 # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def near(a, b, tol=0.01):
    return a is not None and abs(J.signed_diff(a, b)) <= tol


def feed(window, obj, fid=1, **kw):
    """Judge one synthetic frame against the window's target and add it."""
    data = R.payload(obj, frame_id=fid, **kw)
    data["thresholds"] = {"delta_correct_angle_deg": window.delta_angle,
                          "wall_margin_px": window.wall_margin,
                          "feeder_radius_approach_px": data.get("feeder_radius_px")}
    data["zones"] = [{"id": p["name"], "declaration_id": "feeder", "shape": "point",
                      "center": {"x": p["x"], "y": p["y"]}, "coordinate_space": "normalized_image"}
                     for p in data.get("static_keypoints", [])]
    if data.get("arena_circle"):
        circle = data["arena_circle"]
        data["zones"].append({"id": "arena", "shape": "circle", "center": {"x": circle["x"], "y": circle["y"]},
                              "radius": circle["r"], "radius_unit": "frame_width", "coordinate_space": "normalized_image"})
    window.target.observe(data)
    res = J.judge(data, window.target, window.delta_angle, 0.25)
    window.add(data, res)
    return res


def take(window):
    message = window.take()
    assert not {"delta_angle", "wall_margin_px", "feeders", "arena_circle"} & message.keys()
    return legacy_geometry(message)


def feeder_window(n=2, delta=20, wall_margin=40):
    """A window with both thresholds already pinned.

    Both are given explicitly because neither has a default any more: they
    belong to the authored protocol, which the capture server publishes in
    every payload, and a window that has been told neither judges nothing.
    That state has its own tests; these are about the geometry.
    """
    return A.HeadingWindow(J.Target(n), delta, wall_margin=wall_margin)


def diff_frame(window, off, fid=1):
    """A rat whose own diff to the window's target feeder is exactly `off`."""
    return feed(window, R.off_by(640, 360, window.target.feeder, off), fid=fid)


print("\n1. signed_diff wraps and keeps the side")
for a, t, want in ((140, 135, 5), (130, 135, -5), (10, 350, 20), (350, 10, -20),
                   (315, 135, 180), (135, 135, 0), (0, 180, 180)):
    got = A.signed_diff(a, t)
    check("signed_diff(%s, %s) == %s" % (a, t, want), abs(got - want) < 1e-9, str(got))

print("\n2. an empty window is a heartbeat with nulls")
w = feeder_window()
m = take(w)
check("type heading, v 12", m["type"] == "heading" and m["v"] == 12)
check("all counts 0", all(m[k] == 0 for k in (
    "frames", "detected_frames", "judged_frames", "at_target_reward_frames",
    "neck_heading_frames")))
check("v4: nose_origin_frames is gone", "nose_origin_frames" not in m)
check("angle, diff, decision null",
      m["angle"] is None and m["angle_diff"] is None and m["decision"] is None)
check("no frames: no averaged keypoints, no feeder",
      m["averaged_keypoints"] == {} and m["at_reward_site"] is None)
check("no frames: distance and wall unknown, not zero or false",
      m["target_distance_px"] is None and m["dist_to_wall_px"] is None
      and m["near_wall"] is None)
check("no frames: every ratio 0.0, not a division by zero",
      [m[k] for k in ("detected_ratio", "judged_ratio", "at_target_reward_site_ratio",
                      "nose_fallback_ratio", "target_from_neck_ratio")]
      == [0.0] * 5)
check("no frames, no arena drawn: arena_circle null", m["arena_circle"] is None)
check("nothing judged: target_angle null, feeder named",
      m["target_angle"] is None and m["target_reward_site"] == 'feeder_2')
check("delta sent", m["delta_angle"] == 20.0)
check("target_changed false", m["target_changed"] is False)
check("sent_utc_ns is a decimal string", m["sent_utc_ns"].isdigit())
check("seq increments", m["seq"] == 1 and take(w)["seq"] == 2)
w = A.HeadingWindow(J.Target(None), 20)
feed(w, R.facing(640, 360, 2)[0])
m = take(w)
check("no target feeder: frames seen, none judged, decision null",
      m["frames"] == 1 and m["detected_frames"] == 1 and m["judged_frames"] == 0
      and m["decision"] is None and m["target_reward_site"] is None and m["target_angle"] is None)

print("\n3. circular means")
w = feeder_window(delta=180)
obj = R.rat(640, 360, 90)
neck = obj["keypoints"][J.KP_NAMES.index("neck")]
obj["keypoints"][J.KP_NAMES.index("nose")] = [neck[0], neck[1] - 40 / R.H, 0.9]
feed(w, obj)
m = take(w)
check("API angle follows neck -> nose when the head turns away from the body",
      near(m["angle"], 0) and m["neck_heading_frames"] == 0, str(m["angle"]))
obj["keypoints"][J.KP_NAMES.index("nose")][2] = 0.1
feed(w, obj)
m = take(w)
check("API angle falls back to back -> neck when the nose is hidden",
      near(m["angle"], 90) and m["neck_heading_frames"] == 1, str(m["angle"]))
feed(w, R.rat(640, 360, 90, neck=0.1))
m = take(w)
check("hidden neck supplies no angle and no judged vote",
      m["angle"] is None and m["judged_frames"] == 0 and m["decision"] is None)
w = feeder_window(delta=30)
diff_frame(w, -10)
diff_frame(w, 10)
m = take(w)
check("diffs -10 and +10 average to 0, not 180", near(m["angle_diff"], 0, 0.5),
      str(m["angle_diff"]))
check("CORRECT", m["decision"] == "CORRECT")
check("diff_consistency ~cos(10)", abs(m["diff_consistency"] - 0.985) < 3e-3,
      str(m["diff_consistency"]))
w = feeder_window()
for off in (5, 10, 15):
    diff_frame(w, off)
m = take(w)
check("diffs 5/10/15 -> ~10, CORRECT", 9.5 < m["angle_diff"] < 10.5
      and m["decision"] == "CORRECT", str(m["angle_diff"]))

print("\n4. the decision is the mean of per-frame differences")
# A rat circling feeder_2 while always facing it: every frame's own diff is
# ~0, but its heading and the target both swing through 90 degrees.
w = feeder_window(2)
fx, fy = R.feeder_px(2)
headings = []
for k, (dx, dy) in enumerate(((-300, 0), (-212, 212), (0, 300))):
    obj, b = R.facing(fx + dx, fy + dy, 2)
    headings.append(b)
    feed(w, obj, fid=k)
m = take(w)
check("CORRECT while circling and facing it", m["decision"] == "CORRECT",
      str(m["decision"]))
check("per-frame diffs ~0", near(m["angle_diff"], 0, 0.5), str(m["angle_diff"]))
check("while the heading swung through ~90 degrees",
      J.ang_diff(headings[0], headings[-1]) > 80)
check("mean target reported", m["target_angle"] is not None)
# Documented behaviour, not an accident: frames off by +60 and -60 average to
# ~0 and so decide CORRECT (the mean of the differences), and it is
# diff_consistency that says the window disagreed with itself. Only exactly
# opposite differences cancel to null.
w = feeder_window(2, delta=20)
diff_frame(w, 60)
diff_frame(w, -60)
m = take(w)
check("+60 and -60: mean ~0 -> CORRECT, flagged by diff_consistency ~0.5",
      m["decision"] == "CORRECT" and 0.4 < m["diff_consistency"] < 0.55,
      "%s %s" % (m["decision"], m["diff_consistency"]))
w = feeder_window(2, delta=20)
res_a = diff_frame(w, 90)
w2 = feeder_window(2, delta=20)
w2.add(R.payload(None), dict(res_a))               # a frame, then one 180 deg off it
mirror = dict(res_a, diff=J.signed_diff(res_a["diff"] + 180.0, 0.0))
w2.add(R.payload(None), mirror)
m = take(w2)
check("exactly opposite differences cancel -> decision null",
      m["decision"] is None and m["diff_consistency"] < 1e-3, str(m["diff_consistency"]))
w = feeder_window(2, delta=20)
diff_frame(w, 50)
diff_frame(w, 40)
m = take(w)
check("both frames ~45 off -> INCORRECT", m["decision"] == "INCORRECT"
      and 40 < m["angle_diff"] < 50, str(m["angle_diff"]))

print("\n5. counts, and what does not vote")
w = feeder_window(2)
feed(w, R.rat(fx - 40, fy, 90))                       # AT_REWARD_SITE
feed(w, R.facing(640, 360, 2)[0])                     # judged
feed(w, R.facing(640, 360, 2, nose=0.1)[0])           # judged, neck heading
feed(w, R.facing(640, 360, 2, tail=0.1)[0])           # judged, tail not needed
feed(w, None)                                         # no detection
m = take(w)
check("frames 5", m["frames"] == 5)
check("judged 3", m["judged_frames"] == 3, str(m["judged_frames"]))
check("at_reward_site 1", m["at_target_reward_frames"] == 1)
check("neck_heading 1", m["neck_heading_frames"] == 1)
check("legacy nose_origin_frames remains absent", "nose_origin_frames" not in m)
check("decided by the judged frames", m["decision"] == "CORRECT")
w = feeder_window(2)
for k in range(3):
    feed(w, R.rat(fx - 30, fy, 90), fid=k)
m = take(w)
check("only AT_REWARD_SITE frames -> decision AT_REWARD_SITE", m["decision"] == "AT_REWARD_SITE"
      and m["judged_frames"] == 0 and m["at_target_reward_frames"] == 3, str(m["decision"]))
check("no angle_diff with it", m["angle_diff"] is None and m["target_angle"] is None)
w = feeder_window(2)
feed(w, R.rat(fx - 30, fy, 90))                          # AT_REWARD_SITE
feed(w, None)                                            # rat lost for a frame
feed(w, R.rat(640, 360, 90, neck=0.1))                   # NO HEADING, away from it
m = take(w)
check("AT_REWARD_SITE mixed with unjudged frames -> AT_REWARD_SITE",
      m["decision"] == "AT_REWARD_SITE" and m["at_target_reward_frames"] == 1, str(m["decision"]))
w = feeder_window(2)
feed(w, R.rat(fx - 30, fy, 90))                          # AT_REWARD_SITE
feed(w, R.rat(fx - 30, fy, 90))                          # AT_REWARD_SITE
feed(w, R.facing(640, 360, 2, off=90)[0])                # judged, INCORRECT
m = take(w)
check("one judged frame outvotes two AT_REWARD_SITE: decided by the judged ones",
      m["decision"] == "INCORRECT" and m["at_target_reward_frames"] == 2, str(m["decision"]))
w = feeder_window(2)
w.mark_target_changed()
feed(w, R.rat(fx - 30, fy, 90))
check("AT_REWARD_SITE in a window with a target change -> null",
      take(w)["decision"] is None)
w = feeder_window(2)
feed(w, None)
feed(w, R.rat(640, 360, 90, neck=0.1))
check("no rat / no heading, nothing at the feeder -> null", take(w)["decision"] is None)
w = feeder_window(5)
feed(w, R.rat(640, 360, 45))
m = take(w)
check("unknown feeder -> nothing judged, decision null",
      m["judged_frames"] == 0 and m["decision"] is None and m["detected_frames"] == 1)

print("\n6. the rat's position: averaged keypoints")
w = feeder_window(2)
feed(w, R.facing(640, 360, 2)[0])
m = take(w)
check("one frame: the back keypoint, in pixels, with its frame count",
      m["averaged_keypoints"]["back"] == {"x": 640.0, "y": 360.0, "frames": 1},
      str(m["averaged_keypoints"].get("back")))
check("every keypoint the frame had", sorted(m["averaged_keypoints"])
      == ["back", "neck", "nose", "tail"], str(sorted(m["averaged_keypoints"])))
check("source_size comes with them, to normalize by",
      m["source_size"] == [R.W, R.H], str(m["source_size"]))
check("v7 dropped the single back field", "back" not in m and "back_frames" not in m)
w = feeder_window(2)
for cx in (100, 600, 1100):
    feed(w, R.facing(cx, 300, 2)[0])
m = take(w)
check("three frames: the plain arithmetic mean of the positions",
      m["averaged_keypoints"]["back"] == {"x": 600.0, "y": 300.0, "frames": 3},
      str(m["averaged_keypoints"]["back"]))
w = feeder_window(2)
feed(w, R.facing(200, 200, 2)[0])
feed(w, R.facing(400, 300, 2, back=0.1)[0])          # back below vis_min
m = take(w)
check("a frame without a visible back does not drag its mean",
      m["averaged_keypoints"]["back"] == {"x": 200.0, "y": 200.0, "frames": 1},
      str(m["averaged_keypoints"]["back"]))
check("...while the keypoints it DID have are averaged over both",
      m["averaged_keypoints"]["neck"]["frames"] == 2)
check("...and it is still counted as a frame", m["frames"] == 2)
w = feeder_window(2)
feed(w, R.facing(640, 360, 2, nose=0.1)[0])
check("a keypoint no frame showed is absent, not null",
      "nose" not in take(w)["averaged_keypoints"])
w = feeder_window(2)
feed(w, R.rat(fx - 30, fy, 90))                      # AT_REWARD_SITE, nothing judged
m = take(w)
check("reported even when no frame was judged",
      m["judged_frames"] == 0
      and m["averaged_keypoints"]["back"] == {"x": round(fx - 30, 1),
                                              "y": round(fy, 1), "frames": 1},
      str(m["averaged_keypoints"].get("back")))
w = A.HeadingWindow(J.Target(None), 20)
feed(w, R.facing(640, 360, 2)[0])
check("...and with no target feeder at all",
      take(w)["averaged_keypoints"]["back"]["x"] == 640.0)
w = feeder_window(2)
feed(w, None)
m = take(w)
check("no rat: an empty dict, source_size still there",
      m["averaged_keypoints"] == {} and m["source_size"] == [R.W, R.H])

print("\n6a. ratios over the window")
w = feeder_window(2)
feed(w, R.facing(640, 360, 2)[0])                    # judged, nose
feed(w, R.facing(650, 360, 2, nose=0.1)[0])          # judged, from the neck
feed(w, None)                                        # no rat
feed(w, R.rat(fx - 30, fy, 90))                      # AT_REWARD_SITE
m = take(w)
check("detected_ratio is over frames", m["detected_ratio"] == 0.75,
      str(m["detected_ratio"]))
check("judged_ratio is over frames", m["judged_ratio"] == 0.5, str(m["judged_ratio"]))
check("at_target_reward_site_ratio is over frames", m["at_target_reward_site_ratio"] == 0.25,
      str(m["at_target_reward_site_ratio"]))
check("nose_fallback_ratio is over JUDGED frames, not all of them",
      m["nose_fallback_ratio"] == 0.5, str(m["nose_fallback_ratio"]))
check("target_from_neck_ratio too", m["target_from_neck_ratio"] == 0.5,
      str(m["target_from_neck_ratio"]))
check("the counts they are built from are still sent",
      (m["frames"], m["detected_frames"], m["judged_frames"],
       m["at_target_reward_frames"], m["neck_heading_frames"]) == (4, 3, 2, 1, 1),
      str([m["frames"], m["detected_frames"], m["judged_frames"],
           m["at_target_reward_frames"], m["neck_heading_frames"]]))
w = feeder_window(2)
for _ in range(3):
    feed(w, R.facing(640, 360, 2)[0])
m = take(w)
check("all seen, all judged, none at a feeder, no fallbacks",
      [m[k] for k in ("detected_ratio", "judged_ratio", "at_target_reward_site_ratio",
                      "nose_fallback_ratio", "target_from_neck_ratio")]
      == [1.0, 1.0, 0.0, 0.0, 0.0])

print("\n6b. at_reward_site: any feeder, not just the target")
f1x, f1y = R.feeder_px(1)
w = feeder_window(2)
feed(w, R.rat(f1x - 20, f1y, 90))
m = take(w)
check("the rat sits at feeder 1 while feeder 2 is the target",
      m["at_reward_site"] == 'feeder_1', str(m["at_reward_site"]))
check("...which is NOT the AT_REWARD_SITE decision",
      m["decision"] != "AT_REWARD_SITE" and m["at_target_reward_frames"] == 0, str(m["decision"]))
w = feeder_window(2)
feed(w, R.rat(fx - 30, fy, 90))
m = take(w)
check("at the target feeder both fire",
      m["at_reward_site"] == 'feeder_2' and m["decision"] == "AT_REWARD_SITE")
w = feeder_window(2)
feed(w, R.facing(640, 360, 2)[0])
check("mid-arena: null", take(w)["at_reward_site"] is None)
w = feeder_window(2)
feed(w, R.rat(f1x - 20, f1y, 90))
feed(w, R.rat(f1x - 20, f1y, 90))
feed(w, R.rat(fx - 30, fy, 90))
m = take(w)
check("the feeder most frames put it at wins", m["at_reward_site"] == 'feeder_1', str(m["at_reward_site"]))
w = feeder_window(2)
feed(w, R.rat(f1x - 20, f1y, 90))
feed(w, R.rat(fx - 30, fy, 90))
check("a tie goes to the one seen last", take(w)["at_reward_site"] == 'feeder_2')
w = A.HeadingWindow(J.Target(None), 20)
feed(w, R.rat(f1x - 20, f1y, 90))
check("answered with no target feeder selected", take(w)["at_reward_site"] == 'feeder_1')

print("\n6d. distance to the target, and the arena wall")
# the fixture frame is 1280x720; this circle is 512 px around (640, 360)
ARENA = {"x": 0.5, "y": 0.5, "r": 0.4}
w = feeder_window(2)
feed(w, R.rat(640, 360, 90), arena_circle=ARENA)
m = take(w)
feeder_px = R.feeder_px(2)
want = round(math.dist((700.0, 360.0), feeder_px), 1)
check("target_distance_px is from the nose to the target feeder",
      m["target_distance_px"] == want, f"{m['target_distance_px']} vs {want}")
check("dead centre: dist_to_wall is the radius, not near the wall",
      m["dist_to_wall_px"] == 512.0 and m["near_wall"] is False,
      str(m["dist_to_wall_px"]))
check("the margin in force is echoed", m["wall_margin_px"] == 40.0)
w = feeder_window(2)
feed(w, R.rat(640, 360, 90, nose=0.1, back=0.1))
check("uses the neck when the nose is unavailable, even without a heading",
      take(w)["target_distance_px"] == round(math.dist((673.0, 360.0), feeder_px), 1))
w = feeder_window(2)
feed(w, R.rat(640, 360, 90, neck=0.1))
feed(w, R.rat(640, 460, 90, nose=0.1))
feed(w, R.rat(640, 560, 90, nose=0.1, neck=0.1))
check("averages the selected positions and skips frames missing both",
      take(w)["target_distance_px"] == round(math.dist((686.5, 410.0), feeder_px), 1))
w = feeder_window(2)
feed(w, R.rat(640, 360, 90, nose=0.1, neck=0.1), arena_circle=ARENA)
m = take(w)
check("a visible back is enough for wall distance but not target distance",
      m["target_distance_px"] is None and m["dist_to_wall_px"] == 512.0)
w = feeder_window(2)
feed(w, R.facing(640 + 500, 360, 2)[0], arena_circle=ARENA)
m = take(w)
check("12 px from the edge: near the wall",
      m["dist_to_wall_px"] == 12.0 and m["near_wall"] is True, str(m["dist_to_wall_px"]))
w = feeder_window(2)
feed(w, R.facing(640 + 472, 360, 2)[0], arena_circle=ARENA)
m = take(w)
check("exactly at the margin counts as near (<=)",
      m["dist_to_wall_px"] == 40.0 and m["near_wall"] is True, str(m["dist_to_wall_px"]))
w = feeder_window(2)
feed(w, R.facing(640 + 560, 360, 2)[0], arena_circle=ARENA)
m = take(w)
check("detected outside the circle: negative, still near the wall",
      m["dist_to_wall_px"] == -48.0 and m["near_wall"] is True, str(m["dist_to_wall_px"]))
w = A.HeadingWindow(J.Target(2), 20, wall_margin=150)
feed(w, R.facing(640 + 400, 360, 2)[0], arena_circle=ARENA)
m = take(w)
check("a wider margin catches it earlier",
      m["near_wall"] is True and m["wall_margin_px"] == 150)
w = feeder_window(2)
feed(w, R.rat(640, 360, 90))
m = take(w)
check("no arena drawn: null, NOT false", m["near_wall"] is None
      and m["dist_to_wall_px"] is None)
check("...while the target distance still works", m["target_distance_px"] == want)
w = A.HeadingWindow(J.Target(None), 20, wall_margin=40)
feed(w, R.facing(640, 360, 2)[0], arena_circle=ARENA)
m = take(w)
check("no target feeder: no distance, but the wall is still known",
      m["target_distance_px"] is None and m["near_wall"] is False)
w = feeder_window(5)
feed(w, R.facing(640, 360, 2)[0], arena_circle=ARENA)
check("a target that was never placed: no distance",
      take(w)["target_distance_px"] is None)
w = feeder_window(2)
feed(w, None, arena_circle=ARENA)
m = take(w)
check("no rat: both unknown",
      m["target_distance_px"] is None and m["near_wall"] is None)
w = feeder_window(2)
feed(w, R.facing(200, 200, 2)[0], arena_circle=ARENA)
feed(w, R.facing(600, 200, 2)[0], arena_circle=ARENA)
m = take(w)
mid = m["averaged_keypoints"]["back"]
check("measured from the MEAN back, not per frame",
      mid["x"] == 400.0 and m["dist_to_wall_px"]
      == round(512.0 - math.hypot(400.0 - 640.0, 200.0 - 360.0), 1),
      str([mid, m["dist_to_wall_px"]]))

print("\n6e. WALL_MARGIN_PX from the environment")
old_env = os.environ.get("WALL_MARGIN_PX")
for raw, want_margin in (("60", 60.0), ("", 40.0), ("wide", 40.0), ("-5", 40.0)):
    os.environ["WALL_MARGIN_PX"] = raw
    got = A.wall_margin_px(log=lambda _m: None)
    check(f"WALL_MARGIN_PX={raw!r} -> {want_margin}", got == want_margin, str(got))
os.environ.pop("WALL_MARGIN_PX", None)
check("unset -> 40", A.wall_margin_px(log=lambda _m: None) == 40.0)
logs = []
os.environ["WALL_MARGIN_PX"] = "nope"
A.wall_margin_px(log=logs.append)
check("a bad value says so", logs and "WALL_MARGIN_PX" in logs[0], str(logs))
if old_env is None:
    os.environ.pop("WALL_MARGIN_PX", None)
else:
    os.environ["WALL_MARGIN_PX"] = old_env

print("\n6c. the arena circle is relayed, in pixels")
CIRCLE = {"x": 0.5, "y": 0.5, "r": 0.4}
w = feeder_window(2)
feed(w, R.facing(640, 360, 2)[0], arena_circle=CIRCLE)
m = take(w)
check("centre by width and height, radius by the WIDTH alone",
      m["arena_circle"] == {"x": 640.0, "y": 360.0, "r": 512.0},
      str(m["arena_circle"]))
check("still null in a window that never saw one",
      take(A.HeadingWindow(J.Target(2), 20))["arena_circle"] is None)
m2 = take(w)
check("a window with no frames keeps the arena it knows",
      m2["frames"] == 0 and m2["arena_circle"] == {"x": 640.0, "y": 360.0, "r": 512.0})
feed(w, R.facing(640, 360, 2)[0])          # a frame with no circle in it
check("a frame without it means it was removed",
      take(w)["arena_circle"] is None)
w = feeder_window(2)
feed(w, None, arena_circle=CIRCLE)         # no rat, but the room is still there
m = take(w)
check("reported with no rat in frame",
      m["averaged_keypoints"] == {} and m["arena_circle"]["r"] == 512.0,
      str(m["arena_circle"]))

print("\n6f. the feeders are relayed, in pixels")
# The same contract as the circle above: converted, taken from the last frame,
# kept across empty windows. Worth its own section because the conversion is
# the part a client cannot do for itself - x by the width, y by the height.
w = feeder_window(2)
feed(w, R.facing(640, 360, 2)[0])
m = take(w)
check("every feeder, keyed by name, x by the width and y by the height",
      m["feeders"] == {"feeder_1": {"x": 192.0, "y": 144.0},
                       "feeder_2": {"x": 1088.0, "y": 180.0},
                       "feeder_3": {"x": 640.0, "y": 633.6}},
      str(m["feeders"]))
check("the target's place is a lookup away, not a second field",
      m["feeders"][m["target_reward_site"]] == {"x": 1088.0, "y": 180.0})
check("{}, never null, in a window that never saw any",
      take(A.HeadingWindow(J.Target(2), 20))["feeders"] == {})
m2 = take(w)
check("a window with no frames keeps the feeders it knows",
      m2["frames"] == 0 and m2["feeders"] == m["feeders"], str(m2["feeders"]))
feed(w, R.facing(640, 360, 2)[0], feeders=None)   # a source with none placed
check("a frame without them means they were cleared",
      take(w)["feeders"] == {})
w = feeder_window(2)
feed(w, None)                              # no rat, but the room is still there
m = take(w)
check("reported with no rat in frame",
      m["averaged_keypoints"] == {}
      and m["feeders"]["feeder_3"] == {"x": 640.0, "y": 633.6},
      str(m["feeders"]))

print("\n7. set_target and target_changed")
w = feeder_window(2)
logs = []


def cmd(obj):
    return A.handle_command(json.dumps(obj) if not isinstance(obj, str) else obj,
                            w, logs.append)


feed(w, R.facing(640, 360, 2)[0])
r = cmd({"type": "set_target", "reward_site": "feeder_2"})
check("same feeder: ok", r["ok"] and r["target_reward_site"] == 'feeder_2' and r["known"])
feed(w, R.facing(640, 360, 2)[0])
check("repeating the current feeder is not a change",
      take(w)["decision"] == "CORRECT")
r = cmd({"type": "set_target", "reward_site": "feeder_3"})
check("switch to 3: ok, known", r["ok"] and r["target_reward_site"] == 'feeder_3' and r["known"])
feed(w, R.facing(640, 360, 3)[0])
m = take(w)
check("a window with a change: decision null even though CORRECT",
      m["decision"] is None and m["target_changed"] is True and m["judged_frames"] == 1)
check("its angles are still reported", m["angle"] is not None and m["angle_diff"] is not None)
feed(w, R.facing(640, 360, 3)[0])
m = take(w)
check("the next window is judged normally", m["decision"] == "CORRECT"
      and m["target_changed"] is False and m["target_reward_site"] == 'feeder_3')
cmd({"type": "set_target", "reward_site": "feeder_2"})
cmd({"type": "set_target", "reward_site": "feeder_3"})
feed(w, R.facing(640, 360, 3)[0])
check("3 -> 2 -> 3 within a window: still null", take(w)["decision"] is None)
feed(w, R.facing(640, 360, 3)[0])
r = cmd({"type": "set_target", "reward_site": "feeder_7"})
check("a feeder not placed: ok but known false", r["ok"] and r["known"] is False)
check("an unplaced target does not inherit the previous target's distance",
      take(w)["target_distance_px"] is None)
feed(w, R.rat(640, 360, 45))
take(w)
feed(w, R.rat(640, 360, 45))
check("...and then nothing is judged", take(w)["judged_frames"] == 0)
r = cmd({"type": "set_target", "reward_site": None})
check("feeder null: no target", r["ok"] and r["target_reward_site"] is None
      and r["known"] is False and w.target.feeder is None)
feed(w, R.facing(640, 360, 2)[0])
take(w)
feed(w, R.facing(640, 360, 2)[0])
check("...and nothing is judged", take(w)["judged_frames"] == 0)
take(w)
for label, bad in (("not JSON", "hello"), ("not an object", "[1]"),
                   ("unknown type", {"type": "go", "feeder": "feeder_1"}),
                   ("missing feeder", {"type": "set_target"}),
                   ("feeder 0", {"type": "set_target", "reward_site": 0}),
                   ("feeder 10", {"type": "set_target", "reward_site": 10}),
                   ("feeder '2'", {"type": "set_target", "reward_site": "2"}),
                   ("feeder true", {"type": "set_target", "reward_site": True}),
                   ("feeder 2.0", {"type": "set_target", "reward_site": 2.0}),
                   ("extra field", {"type": "set_target", "reward_site": "feeder_2", "angle": 5})):
    r = cmd(bad)
    check("rejects " + label, r["ok"] is False and r["detail"], r.get("detail", ""))
check("rejected commands changed nothing", w.target.feeder is None
      and take(w)["target_changed"] is False)
check("changes are logged", any("feeder_3" in m for m in logs))

print("\n8. window_ms")
t = [100.0]
w = A.HeadingWindow(J.Target(2), 20, clock=lambda: t[0])
t[0] += 0.1234
check("123.4 ms", take(w)["window_ms"] == 123.4)

print("\n9. env_config and parse_feeder")
saved = {k: os.environ.pop(k, None) for k in
         ("CONTROLLER_API_HOST", "CONTROLLER_API_PORT", "CONTROLLER_PUBLISH_MS")}
logs = []
check("defaults", A.env_config(logs.append) == ("127.0.0.1", 8002, 0.1))
os.environ.update(CONTROLLER_API_HOST="0.0.0.0", CONTROLLER_API_PORT="9100",
                  CONTROLLER_PUBLISH_MS="250")
check("overrides", A.env_config(logs.append) == ("0.0.0.0", 9100, 0.25))
os.environ["CONTROLLER_PUBLISH_MS"] = "1"
check("too fast clamps to 10 ms", A.env_config(logs.append)[2] == 0.01)
os.environ["CONTROLLER_API_PORT"] = "0"
check("port 0 disables", A.env_config(logs.append)[1] is None)
for k, v in saved.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v
check("parse_feeder(4)", A.parse_feeder(4) == 4 and A.parse_feeder(None) is None)

print("\n10. live socket: cadence, commands, and a change inside a window")


async def live():
    window = feeder_window(2)
    api = A.HeadingAPI(window, 0.1, log=lambda m: None)
    port = await api.start("127.0.0.1", 0)
    feeding = True

    async def feeder():
        fid = 0
        while feeding:
            fid += 1
            n = window.target.feeder or 2
            feed(window, R.facing(640, 360, n)[0], fid=fid)
            await asyncio.sleep(1 / 30)

    task = asyncio.create_task(feeder())
    got, replies = [], []
    async with websockets.connect("ws://127.0.0.1:%d/" % port) as ws:
        t_end = time.monotonic() + 1.5
        switched = False
        while time.monotonic() < t_end:
            m = json.loads(await ws.recv())
            if m["type"] == "heading":
                got.append((time.monotonic(), m))
            else:
                replies.append(m)
            if not switched and time.monotonic() > t_end - 0.8:
                switched = True
                await ws.send(json.dumps({"type": "set_target", "reward_site": "feeder_3"}))
                await ws.send("garbage")
        async with websockets.connect("ws://127.0.0.1:%d/" % port) as ws2:
            # v9: a new subscriber is greeted with the recording state before
            # anything else, so one attaching mid-recording does not have to
            # wait for the stop to learn that anything was running.
            hello = json.loads(await asyncio.wait_for(ws2.recv(), 1.0))
            m2 = hello
            while m2.get("type") != "heading":
                m2 = json.loads(await asyncio.wait_for(ws2.recv(), 1.0))
    feeding = False
    await task
    await api.close()
    return got, replies, m2, hello


got, replies, m2, hello = asyncio.run(live())
msgs = [m for _, m in got]
gaps = [b - a for (a, _), (b, _) in zip(got, got[1:])]
check("~15 messages in 1.5 s", 12 <= len(msgs) <= 17, str(len(msgs)))
check("mean gap ~100 ms", 0.09 <= sum(gaps) / len(gaps) <= 0.11,
      "%.1f ms" % (1000 * sum(gaps) / len(gaps)))
check("the command got its reply", any(r.get("ok") and r.get("target_reward_site") == 'feeder_3'
                                       for r in replies), str(replies))
check("garbage got ok: false, connection kept",
      any(r.get("ok") is False for r in replies))
changed = [i for i, m in enumerate(msgs) if m["target_changed"]]
check("exactly one window has target_changed", len(changed) == 1, str(changed))
i = changed[0] if changed else 0
check("that window's decision is null", msgs[i]["decision"] is None)
check("before it: CORRECT on feeder_2",
      all(m["decision"] == "CORRECT" and m["target_reward_site"] == 'feeder_2'
          for m in msgs[1:i] if m["judged_frames"]))
check("after it: CORRECT on feeder_3",
      all(m["decision"] == "CORRECT" and m["target_reward_site"] == 'feeder_3'
          for m in msgs[i + 1:] if m["judged_frames"]))
check("a new client is greeted with the recording state first",
      hello.get("type") == "recording")
check("...which says nothing is recording, with every field present",
      hello.get("active") is False and hello.get("archive_prefix") == "")
check("second client receives messages", m2.get("type") == "heading")
check("every heading message carries a recording field",
      all("recording" in m for _, m in got), str(len(got)))
check("...null here, because nothing is being recorded",
      all(m["recording"] is None for _, m in got))


print("\nthe arena's numbers beat this process's .env")
# Both of these used to be read once at import. The capture server now
# publishes whichever is in force - the arena's own, else its .env - in every
# /control payload, and a window that ignored that would publish a verdict
# made with a rule nobody chose.
w = A.HeadingWindow(J.Target(None), 20)
# NOT .env. These two say what the experiment counts as correct, and they
# come from the authored protocol by way of the capture server's payload. A
# controller that filled them in from its own environment would produce
# verdicts pinned to nothing while looking exactly like verdicts pinned to a
# protocol - invisible in the data afterwards, which is why it refuses.
check("it starts on nothing, not on .env",
      (w.delta_angle, w.wall_margin) == (20.0, None),
      "%s %s" % (w.delta_angle, w.wall_margin))

res = J.judge({"source_size": [100, 100], "objects": []}, J.Target(None), 20, 0.25)
w.add({"delta_angle": 45, "wall_margin_px": 70, "thresholds": {"delta_correct_angle_deg": 45, "wall_margin_px": 70}}, res)
check("a frame carrying both is adopted",
      (w.delta_angle, w.wall_margin) == (45.0, 70.0),
      "%s %s" % (w.delta_angle, w.wall_margin))
check("...and published as what was applied",
      take(w)["wall_margin_px"] == 70.0)

# A payload without them is an older capture server, or a source with no
# arena open - keeping the last known value beats snapping back to .env
# halfway through a window.
w.add({}, res)
check("a payload with neither keeps what it had",
      (w.delta_angle, w.wall_margin) == (45.0, 70.0),
      "%s %s" % (w.delta_angle, w.wall_margin))
w.add({"wall_margin_px": "near"}, res)
check("nonsense is ignored rather than raising", w.wall_margin == 70.0)
w.add({"wall_margin_px": 0}, res)
check("zero is a value: nothing is ever near the wall", w.wall_margin == 0.0)

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
