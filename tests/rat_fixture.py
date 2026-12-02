"""Synthetic /control payloads: a straight rat on a non-square frame.

Used by the controller tests. The rat lies along `bearing` (compass, 0 = up,
clockwise) with its centre at (cx, cy) in PIXELS of a W x H frame:

    tail ---- back ---- neck -- nose
    -L         0         0.55L    L

`back` sits at the centre, which is what the heading API reports as the rat's
position.

Keypoints are normalized, as the server sends them, so a test that forgot to
scale by source_size would see the wrong angle on this 16:9 frame.
"""
import math

W, H = 1280, 720
KP_NAMES = ["nose", "l_eye", "r_eye", "neck", "back", "tail", "f_l_paw", "f_r_paw"]
FEEDERS = [{"name": "feeder_1", "x": 0.15, "y": 0.2},
           {"name": "feeder_2", "x": 0.85, "y": 0.25},
           {"name": "feeder_3", "x": 0.5, "y": 0.88}]


def bearing_px(dx, dy):
    return (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0


def feeder_px(n, feeders=FEEDERS):
    p = next(f for f in feeders if f["name"] == "feeder_%d" % n)
    return p["x"] * W, p["y"] * H


def toward(cx, cy, n, feeders=FEEDERS):
    """Bearing from (cx, cy) to feeder n, in pixels."""
    fx, fy = feeder_px(n, feeders)
    return bearing_px(fx - cx, fy - cy)


def rat(cx, cy, bearing, L=60, nose=0.9, neck=0.9, tail=0.9, back=0.9, pad=20):
    a = math.radians(bearing - 90.0)
    ux, uy = math.cos(a), math.sin(a)
    pts = {"nose": (cx + ux * L, cy + uy * L, nose),
           "neck": (cx + ux * L * 0.55, cy + uy * L * 0.55, neck),
           "back": (cx, cy, back),
           "tail": (cx - ux * L, cy - uy * L, tail)}
    kps = [[0.0, 0.0, 0.0] for _ in KP_NAMES]
    for name, (x, y, v) in pts.items():
        kps[KP_NAMES.index(name)] = [x / W, y / H, v]
    xs = [pts["nose"][0], pts["tail"][0]]
    ys = [pts["nose"][1], pts["tail"][1]]
    bbox = [(min(xs) - pad) / W, (min(ys) - pad) / H,
            (max(xs) + pad) / W, (max(ys) + pad) / H]
    return {"keypoints": kps, "bbox": bbox, "score": 0.9}


def neck_px(cx, cy, bearing, L=60):
    a = math.radians(bearing - 90.0)
    return cx + math.cos(a) * L * 0.55, cy + math.sin(a) * L * 0.55


def back_px(cx, cy, *_a, **_kw):
    """Where rat() puts the back keypoint: the centre it was built around."""
    return cx, cy


def nose_px(cx, cy, bearing, L=60):
    a = math.radians(bearing - 90.0)
    return cx + math.cos(a) * L, cy + math.sin(a) * L


def origin_px(cx, cy, bearing, L=60, nose=0.9, vis_min=0.25):
    """Where the judge starts the target vector: the nose, or the neck
    when the nose is below vis_min."""
    return (nose_px if nose >= vis_min else neck_px)(cx, cy, bearing, L)


def payload(obj=None, feeders=FEEDERS, radius=90, frame_id=1, vis_min=0.25,
            arena_circle=None, delta_angle=None):
    d = {"type": "pose", "frame_id": frame_id, "source_size": [W, H],
         "keypoint_names": KP_NAMES, "vis_min": vis_min,
         "capture_utc_ns": str(1_700_000_000_000_000_000 + frame_id),
         "recording": None, "infer_ms": 5.0,
         "objects": [obj] if obj else []}
    if feeders:
        d["static_keypoints"] = feeders
        d["feeder_radius_px"] = radius
    if arena_circle:
        # as the server publishes it: normalized centre, radius by the WIDTH
        d["arena_circle"] = arena_circle
    # Omitted by default, because its absence is a REAL state with its own
    # meaning: no protocol is in force on the rig, so nothing is judged. A
    # caller that wants frames judged has to say what they are judged against,
    # exactly as the capture server does once it has adopted a protocol.
    if delta_angle is not None:
        d["delta_angle"] = delta_angle
    return d


def facing(cx, cy, n, off=0.0, **kw):
    """A rat at (cx, cy) facing feeder n, turned by `off` degrees.

    Solved iteratively because the origin of the target vector - the nose,
    or the neck when the nose is hidden - moves with the bearing.
    """
    b = toward(cx, cy, n)
    for _ in range(20):
        nx, ny = origin_px(cx, cy, b, kw.get("L", 60), kw.get("nose", 0.9))
        fx, fy = feeder_px(n)
        b = bearing_px(fx - nx, fy - ny)
    return rat(cx, cy, b + off, **kw), b


def off_by(cx, cy, n, diff, **kw):
    """A rat at (cx, cy) whose judged diff to feeder n is exactly `diff`.

    Unlike facing(off=...), which turns the rat and so also moves the origin
    (and the target), this solves for the heading whose own target is `diff`
    away - for tests about averaging, where the per-frame diff must be known.
    """
    fx, fy = feeder_px(n)
    h = toward(cx, cy, n) + diff
    for _ in range(50):
        ox, oy = origin_px(cx, cy, h, kw.get("L", 60), kw.get("nose", 0.9))
        h = bearing_px(fx - ox, fy - oy) + diff
    return rat(cx, cy, h, **kw)
