"""One frame's verdict: is the rat facing its target? (static_keypoints.md §5.2)

Pure geometry, no OpenCV, so the controller's window, its heading API and the
tests all judge with the same code - what is drawn is exactly what is scored.

All in pixels (normalized x source_size), so a non-square frame is not skewed.
Bearings are compass-style: 0 = up on the image, increasing clockwise.

    N = nose, B = back, K = neck, F = target feeder
    O = N if the nose is present, else K        origin of the target vector

    heading  h = bearing(N - K)                 neck -> nose
               = bearing(K - B)                 back -> neck when the nose is missing
    target   t = bearing(F - O)                 from the rat's snout to the feeder

The heading ends where the target vector starts: both use the nose, and both
fall back to the neck together when the nose is missing.
    diff     d = signed_diff(h, t)              (-180, 180], + = clockwise of target
    verdict    = CORRECT if |d| <= delta, or the wall-heading rule accepts it

States, first match wins:

    NO HEADING   no detection
    NO TARGET    no feeder is targeted, or its position is unknown
    AT_REWARD_SITE    the nose (or neck if the nose is unavailable) is closer
                 than feeder_radius_px to the target feeder
    NO HEADING   neck missing, or nose missing and fallback disabled/back missing,
                 or the selected heading vector is shorter than one pixel
    CORRECT / INCORRECT

Only CORRECT and INCORRECT are judged; the others are null, never INCORRECT.
"""

import math

CORRECT = "CORRECT"
INCORRECT = "INCORRECT"
NO_HEADING = "NO HEADING"
NO_TARGET = "NO TARGET"
AT_FEEDER = "AT_REWARD_SITE"
# Everything needed for a verdict was there except the RULE: the capture
# server published no delta_angle, so no protocol is in force. Distinct from
# NO HEADING, which is about the rat, and from NO TARGET, which is about the
# operator - this one is about the rig, and somebody has to go and fix it.
NO_PROTOCOL = "NO PROTOCOL"
# Deliberately excludes NO_PROTOCOL: those frames were measured, not judged,
# and counting them as judged would put a denominator under verdicts that
# were never reached.
JUDGED = (CORRECT, INCORRECT)

# fallback if the server ever omits keypoint_names
KP_NAMES = ["nose", "l_eye", "r_eye", "neck", "back", "tail", "f_l_paw", "f_r_paw"]

MAX_FEEDER = 9


def bearing(dx, dy):
    """Compass bearing of a pixel vector (y down): 0 = up, clockwise."""
    return (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0


def signed_diff(angle_deg, target_deg):
    """angle - target on the circle, in (-180, 180]; positive = clockwise."""
    d = (angle_deg - target_deg) % 360.0
    return d - 360.0 if d > 180.0 else d


def ang_diff(a_deg, b_deg):
    """Smallest absolute angle between two bearings, 0..180."""
    return abs((a_deg - b_deg + 180.0) % 360.0 - 180.0)


def feeder_position(data, n):
    """Normalized (x, y) of feeder_n in a payload, or None."""
    if n is None:
        return None
    name = f"feeder_{n}"
    for p in data.get("static_keypoints") or ():
        if p.get("name") == name:
            return p.get("x"), p.get("y")
    return None


def feeder_number(name):
    """2 for "feeder_2", None for anything else."""
    if isinstance(name, str) and name.startswith("feeder_"):
        tail = name[len("feeder_"):]
        if tail.isdigit() and 1 <= int(tail) <= MAX_FEEDER:
            return int(tail)
    return None


def nearest_feeder(data, origin, radius, w, h):
    """Which feeder the rat is AT, target or not - its number, or None.

    The same nose/neck distance as the AT_REWARD_SITE state, measured for
    every feeder instead of only the target: "the rat is at
    feeder 3" is a fact about the animal, while AT_REWARD_SITE is a statement about
    the trial. A rat sitting at the wrong feeder is still judged on whether it
    faces the right one, so these two must not be conflated.

    The nearest one wins when zones overlap, so the answer is a single feeder
    rather than whichever happened to be listed first.
    """
    if origin is None or radius <= 0:
        return None
    best, best_distance = None, radius
    for p in data.get("static_keypoints") or ():
        n = feeder_number(p.get("name"))
        if n is None:
            continue
        distance = math.dist(origin, (p["x"] * w, p["y"] * h))
        if distance < best_distance:
            best, best_distance = n, distance
    return best


class Target:
    """Which feeder the rat should face (None = none: nothing is judged).

    Controller state, changed by the heading API's set_target command. It
    remembers the last feeder positions it saw so a command can say whether
    the chosen feeder is known yet.
    """

    def __init__(self, feeder=None):
        self.feeder = feeder
        self._points = []

    def set_feeder(self, n):
        """Select feeder n (1..9) or None. True if that is a change."""
        changed = n != self.feeder
        self.feeder = n
        return changed

    def observe(self, data):
        """Remember the feeders of the latest frame."""
        self._points = data.get("static_keypoints") or []

    def known(self):
        """Is a feeder selected and its position known?"""
        if self.feeder is None:
            return False
        return feeder_position({"static_keypoints": self._points}, self.feeder) is not None


def _kp(kps, names, name, w, h, floor):
    """Pixel (x, y) of a keypoint at or above the floor, else None."""
    try:
        i = names.index(name)
    except ValueError:
        return None
    if i >= len(kps):
        return None
    x, y, v = kps[i][:3]
    if v is None or v < floor:
        return None
    return x * w, y * h


def wall_heading_correct(data, back, heading, target, delta, w, h):
    """Head follows the wall toward the first feeder in that angular direction.

    Back defines both wall proximity and position on the circle. No velocity
    is needed. All feeder centers participate, even away from the wall band.
    """
    circle = data.get("arena_circle")
    margin = (data.get("thresholds") or {}).get("wall_margin_px", data.get("wall_margin_px"))
    if back is None or not circle or margin is None or delta is None:
        return False
    cx, cy, radius = circle["x"] * w, circle["y"] * h, circle["r"] * w
    dx, dy = back[0] - cx, back[1] - cy
    distance = math.hypot(dx, dy)
    if radius <= 0 or distance < 1 or radius - distance > margin:
        return False
    cw = bearing(-dy, dx)
    cw_error, ccw_error = ang_diff(heading, cw), ang_diff(heading, cw + 180)
    if min(cw_error, ccw_error) > delta or abs(cw_error - ccw_error) < 1e-9:
        return False
    direction = 1 if cw_error < ccw_error else -1
    start = math.atan2(dy, dx)

    def advance(x, y):
        return (direction * (math.atan2(y - cy, x - cx) - start)) % (2 * math.pi)

    target_point = feeder_position(data, target)
    if target_point is None:
        return False
    end = advance(target_point[0] * w, target_point[1] * h)
    # Coincident angular positions do not define a route around the wall.
    if min(end, 2 * math.pi - end) < 1e-9:
        return False
    declared = {z.get("id") for z in data.get("zones") or ()
                if z.get("declaration_id") == "feeder"}
    for point in data.get("static_keypoints") or ():
        name = point.get("name")
        if name == f"feeder_{target}":
            continue
        is_feeder = name in declared if data.get("zones") else feeder_number(name) is not None
        if not is_feeder:
            continue
        step = advance(point["x"] * w, point["y"] * h)
        if 1e-9 < step < end - 1e-9:
            return False
    return True


def judge(data, target, delta, vis_min, neck_fallback=True):
    """Everything about one /control frame, as a dict.

    Beyond the verdict it returns the pixel positions it used (origin, box,
    feeder, heading_start, tip), so the window can draw exactly what was
    judged. Visible keypoints also provide positions for the heading API;
    the back supplies the heading start only when the nose is missing.
    """
    w, h = (data.get("source_size") or [1, 1])[:2]
    w, h = max(w or 1, 1), max(h or 1, 1)
    names = data.get("keypoint_names") or KP_NAMES
    objs = data.get("objects") or []
    radius = float(data.get("feeder_radius_px") or 0.0)

    res = {"state": NO_HEADING, "heading": None, "heading_from": None,
           "target": None, "origin": None, "origin_from": None, "diff": None,
           "feeder": target.feeder, "feeder_px": None, "radius_px": radius,
           "bbox_px": None, "box_centre": None, "size": (w, h),
           "tail": None, "heading_start": None, "tip": None,
           "keypoints_px": {}, "near_feeder": None, "correct_reason": None,
           # The half-width this verdict was reached with, beside the radius
           # it used: both can now come from the arena rather than from the
           # judging process's own .env, and a window that drew one number
           # while the verdict used another would be the worst kind of wrong.
           "delta": delta}

    if target.feeder is not None:
        fp = feeder_position(data, target.feeder)
        if fp is not None:
            res["feeder_px"] = (fp[0] * w, fp[1] * h)

    if not objs:
        return res
    o = objs[0]
    bb = o.get("bbox")
    if bb and len(bb) >= 4:
        x1, y1, x2, y2 = bb[:4]
        res["bbox_px"] = (x1 * w, y1 * h, x2 * w, y2 * h)
        res["box_centre"] = ((x1 + x2) / 2 * w, (y1 + y2) / 2 * h)

    # the heading and the origin are computed before the state is decided,
    # so an unjudged frame can still be drawn with what is known
    kps = o.get("keypoints") or []
    nose = _kp(kps, names, "nose", w, h, vis_min)
    neck = _kp(kps, names, "neck", w, h, vis_min)
    back = _kp(kps, names, "back", w, h, vis_min)
    # every keypoint the frame saw, in pixels, for the heading API to average.
    # Only those above vis_min are present: a hidden joint is absent, never a
    # zero, which would be a real point in the corner of the arena.
    res["keypoints_px"] = {name: p for name, p in
                           ((n, _kp(kps, names, n, w, h, vis_min)) for n in names)
                           if p is not None}
    # Select the fallback only when the nose is unavailable, never merely
    # because neck -> nose is invalid. Both vectors require a visible neck.
    start, tip, tip_from = (neck, nose, "nose") if nose is not None else \
        ((back, neck, "neck") if neck_fallback else (None, None, None))
    res["tail"] = res["keypoints_px"].get("tail")
    if start is not None and tip is not None \
            and math.hypot(tip[0] - start[0], tip[1] - start[1]) >= 1.0:
        res.update(heading=bearing(tip[0] - start[0], tip[1] - start[1]),
                   heading_from=tip_from, heading_start=start, tip=tip)
    # the target vector starts where the heading ends: the nose, or the neck
    # when the nose is missing - so a judged frame measures both from one point
    if nose is not None:
        res.update(origin=nose, origin_from="nose")
    elif neck is not None:
        res.update(origin=neck, origin_from="neck")

    # Which feeder the rat is AT, whatever the target is. Computed before the
    # states below return: it holds with no target feeder selected at all, and
    # a rat at the wrong feeder is a thing the experiment wants to know about.
    org = res["origin"]
    res["near_feeder"] = nearest_feeder(data, org, radius, w, h)

    # no feeder selected, or not placed: nothing to face, so nothing is judged
    if res["feeder_px"] is None:
        res["state"] = NO_TARGET
        return res
    f = res["feeder_px"]
    if org is None:
        return res
    distance = math.dist(org, f)
    if distance < radius:
        res["state"] = AT_FEEDER
        return res

    if res["heading"] is None or distance < 1.0:
        return res

    t = bearing(f[0] - org[0], f[1] - org[1])
    d = signed_diff(res["heading"], t)
    # The bearing and the difference are MEASUREMENTS and are reported either
    # way, so the map can still draw what the rat was doing. Whether that
    # difference counts as correct is the protocol's rule, and without one
    # there is no rule - not a lenient one, and not this process's .env.
    res.update(target=t, diff=d,
               state=NO_PROTOCOL if delta is None
               else (CORRECT if abs(d) <= delta else INCORRECT))
    if res["state"] == CORRECT:
        res["correct_reason"] = "direct_heading"
    elif res["state"] == INCORRECT and wall_heading_correct(
            data, back, res["heading"], target.feeder, delta, w, h):
        res.update(state=CORRECT, correct_reason="wall_heading")
    return res
