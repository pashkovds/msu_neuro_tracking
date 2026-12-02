"""Static zone points: validation and persistent measured geometry.

The operator places zone points on the camera picture (gui edit mode, or
PUT /static_keypoints); the server keeps them here and publishes them with
every frame. Points are normalized 0..1 of the analysed frame, like
objects[].keypoints, and named by protocol instance ID, such as feeder_1 or pedal_12.

One set per source, because the camera's arena and a replayed video's arena
are different pictures:

    {"schema": 1,
     "sets": {"camera:cam0": {"source_size": [1280, 720],
                              "updated_utc": "2026-09-17T10:12:03Z",
                              "points": [{"name": "feeder_1", "x": 0.212, "y": 0.781}],
                              "circle": {"x": 0.5, "y": 0.52, "r": 0.44}}}}

The optional `circle` is the arena's boundary, drawn in the gui the same way
the feeders are placed. Its centre is normalized like a point (x by the frame's
width, y by its height), but its radius is normalized by the WIDTH ALONE:
dividing it by two different numbers is what would turn a circle into an
ellipse on a 16:9 frame. In pixels it is (x*w, y*h) with radius r*w.

Nothing judges anything by the circle - it is drawn by the gui, the controller
and whatever reads the controller's messages, and stored with a recording so
the arena a session used is known afterwards.

No cv2, no server imports: the server, the tests and a script can all use it.
"""

import json
import math
import os
import re
import tempfile
import time

import ownership

SCHEMA = 1
MAX_FEEDERS = 10000
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# A radius is normalized by the frame width, so 0.5 spans the frame and
# anything past 2 is a misclick rather than an arena.
MAX_CIRCLE_R = 2.0
FILE_MODE = 0o644
DIR_MODE = 0o755
# A scale measured by drawing a segment on the picture. The bounds are
# deliberately wide - a macro view of a maze corner and a ceiling camera over a
# 2 m arena are both real - and only exist to catch the two mistakes that
# produce a number rather than an error: a length typed in metres (100x too
# small) and a segment drawn as a double-click (enormous).
MIN_PIXELS_PER_CM = 0.01
MAX_PIXELS_PER_CM = 10000.0
# how far two aspect ratios may differ before a stored set is treated as
# belonging to another picture (1 % - a crop or a different sensor mode)
ASPECT_TOLERANCE = 0.01


def feeder_name(n):
    return f"feeder_{int(n)}"


def validate_points(points):
    """Checked, normalized copy of a point list, sorted by name.

    Raises ValueError with a sentence the API can return as-is.
    """
    if not isinstance(points, (list, tuple)):
        raise ValueError("points must be a list")
    if len(points) > MAX_FEEDERS:
        raise ValueError(f"at most {MAX_FEEDERS} points")
    out, seen = [], set()
    for i, p in enumerate(points):
        if not isinstance(p, dict):
            raise ValueError(f"point {i} must be an object with name, x, y")
        name = p.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ValueError(f"point {i}: name must be a stable zone instance id, "
                             f"got {name!r}")
        if name in seen:
            raise ValueError(f"{name} appears twice")
        seen.add(name)
        xy = []
        for axis in ("x", "y"):
            v = p.get(axis)
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                raise ValueError(f"{name}: {axis} must be a number in 0..1, got {v!r}")
            xy.append(round(float(v), 6))
        out.append({"name": name, "x": xy[0], "y": xy[1]})
    out.sort(key=lambda p: p["name"])
    return out


def validate_circle(circle):
    """Checked copy of an arena circle, or None.

    None and "no circle" are the same thing: a set simply has no boundary
    drawn yet. The centre may sit outside the frame (an arena that runs off the
    edge of the picture is still an arena), but the radius may not be zero,
    negative or absurd - each of those is a misclick, and a stored one would
    draw a dot or swallow the picture.
    """
    if circle is None:
        return None
    if not isinstance(circle, dict):
        raise ValueError("circle must be an object with x, y, r - or null")
    out = {}
    for axis in ("x", "y", "r"):
        v = circle.get(axis)
        if isinstance(v, bool) or not isinstance(v, (int, float))                 or not math.isfinite(v):
            raise ValueError(f"circle: {axis} must be a number, got {v!r}")
        out[axis] = round(float(v), 6)
    if not 0.0 < out["r"] <= MAX_CIRCLE_R:
        raise ValueError(f"circle: r must be in (0, {MAX_CIRCLE_R}] of the frame "
                         f"width, got {out['r']}")
    for axis in ("x", "y"):
        if not -1.0 <= out[axis] <= 2.0:
            raise ValueError(f"circle: {axis} is nowhere near the picture "
                             f"({out[axis]})")
    return out


def validate_scale(value):
    """Checked pixels_per_cm, or None.

    None means "nobody has measured this source", which is not the same as a
    scale of nothing: every distance in a protocol is in camera pixels, so a
    reader that finds null knows the thresholds cannot be converted, while a
    reader that finds 9.6 can. Zero and negatives are refusals rather than
    nulls - they are a misclick or a typo, and storing one would silently
    turn every converted distance into nonsense.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise ValueError(f"pixels_per_cm must be a number or null, got {value!r}")
    v = round(float(value), 4)
    if not MIN_PIXELS_PER_CM <= v <= MAX_PIXELS_PER_CM:
        raise ValueError(f"pixels_per_cm must be in "
                         f"[{MIN_PIXELS_PER_CM}, {MAX_PIXELS_PER_CM}], got {v} "
                         f"- check the segment was drawn across the picture "
                         f"and the length was given in CENTIMETRES")
    return v


# The judging numbers an arena can fix for itself, beside the feeders.
#
# Each is None until somebody sets it for this source, and None means "use the
# default" - the .env variable named here, read by whichever process cares.
# That is the same contract as pixels_per_cm, and for the same reason: two of
# the three are distances in CAMERA PIXELS, so they describe this camera in
# this position rather than the experiment in general, and a rig that moves
# its camera invalidates them exactly as it invalidates the feeders.
#
# This file once stored three judging numbers per source as well -
# delta_angle, feeder_radius_px and wall_margin_px. It does not any more.
#
# They belong to the authored protocol, which is written before the experiment
# and read by the rig, and a per-source copy of them was a second place for
# the same fact to live: a rat judged with a 40 px approach zone was not doing
# the same task as one judged with 90, and nothing about that is a property of
# which camera is open. Keeping a local copy meant a file on one rig could
# disagree with the protocol every session was claiming.
#
# Old files may still carry those keys. They are ignored on load rather than
# rejected: an arena file is a record of feeders and a scale, and a stale key
# in it is not a reason to lose them.


def source_key(mode, video_path=None, camera_id="cam0"):
    """The set a source uses.

    Anything that is not a file is the camera - which also means an arena
    saved under the retired "maintenance" mode still resolves to the same
    key, so a rig's existing feeders and scale survive the mode going away.
    """
    if mode == "file":
        return f"file:{video_path or ''}"
    return f"camera:{camera_id}"


def same_aspect(a, b, tol=ASPECT_TOLERANCE):
    """Do two [w, h] sizes have the same aspect ratio? Unknown counts as yes."""
    try:
        ra, rb = a[0] / a[1], b[0] / b[1]
    except (TypeError, ZeroDivisionError, IndexError):
        return True
    return abs(ra - rb) <= tol * rb


def empty_doc():
    return {"schema": SCHEMA, "sets": {}}


def load(path):
    """The whole file, or an empty document if missing or unreadable.

    A set with invalid points is dropped rather than failing the load: the
    server must still start, and the operator re-places the feeders.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return empty_doc()
    sets = doc.get("sets") if isinstance(doc, dict) else None
    if not isinstance(sets, dict):
        return empty_doc()
    clean = {}
    for key, entry in sets.items():
        if not isinstance(entry, dict):
            continue
        try:
            points = validate_points(entry.get("points") or [])
        except ValueError:
            continue
        try:
            circle = validate_circle(entry.get("circle"))
        except ValueError:
            # a bad circle costs the circle, not the feeders: they are what an
            # experiment is judged against
            circle = None
        try:
            scale = validate_scale(entry.get("pixels_per_cm"))
        except ValueError:
            scale = None            # as the circle: a bad one costs itself
        size = entry.get("source_size")
        # Only these five. delta_angle, feeder_radius_px and wall_margin_px in
        # an older file are dropped here rather than carried forward - see the
        # note above the validators.
        clean[key] = {
            "source_size": list(size) if isinstance(size, list) else None,
            "updated_utc": entry.get("updated_utc"),
            "points": points, "circle": circle,
            "pixels_per_cm": scale}
    return {"schema": SCHEMA, "sets": clean}


def put_set(doc, key, points, source_size, circle=None, pixels_per_cm=None):
    """Replace one source's set in `doc` (in place) and return that entry.

    What a source owns: where its feeders are, where its boundary is, and how
    big a centimetre is on its picture. All three are properties of THIS
    CAMERA IN THIS POSITION and are invalidated together when it moves. What
    counts as correct is not among them - that is the protocol's.
    """
    entry = {"source_size": list(source_size) if source_size else None,
             "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "points": validate_points(points),
             "circle": validate_circle(circle),
             # Stored with the feeders because it was measured on the same
             # picture: a source re-framed by 10 cm invalidates both.
             "pixels_per_cm": validate_scale(pixels_per_cm)}
    doc.setdefault("sets", {})[key] = entry
    doc["schema"] = SCHEMA
    return entry


def ensure_dir(directory):
    """Create the directory if needed and make sure the user owns it.

    Returns False when it is root-owned and nobody else could be found.
    """
    os.makedirs(directory, exist_ok=True)
    return ownership.adopt_dir(directory, DIR_MODE)


def save(path, doc):
    """Write `doc` atomically, owned by the host user.

    The temp file is given its owner and mode BEFORE the rename, so the final
    path is never root-owned, not even for an instant; a failed save removes
    its temp file. Returns an owner warning (a sentence) or None.
    """
    directory = os.path.dirname(os.path.abspath(path))
    dir_ok = ensure_dir(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".static_keypoints.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")
        file_ok = ownership.adopt_file(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if file_ok and dir_ok:
        return None
    return (f"{os.path.basename(path)} is root-owned - set RECORD_UID/RECORD_GID "
            f"in .env (or chown {directory} on the host) so it can be edited "
            f"without sudo")


def circle_px(circle, source_size):
    """The circle in pixels: {x, y, r}, or None. r is normalized by the width."""
    if not circle:
        return None
    w, h = (source_size or (None, None))[:2]
    if not w or not h:
        return None
    return {"x": round(circle["x"] * w, 1), "y": round(circle["y"] * h, 1),
            "r": round(circle["r"] * w, 1)}


def manifest_section(points, source_size, radius_px, circle=None,
                     pixels_per_cm=None, settings=None):
    """The manifest's `arena` block: normalized and pixel coordinates.

    `radius_px` and `settings` are both resolved by the CALLER, which is the
    only thing that knows the protocol in force. Nothing is decided here: a
    second place that worked out which number applied would be a second place
    for the answer to be wrong.
    """
    w, h = (source_size or (None, None))[:2]
    return {
        "source_size": list(source_size) if source_size else None,
        "feeder_radius_px": radius_px,
        # The judging thresholds that were IN FORCE for this recording,
        # which the caller has already resolved from the authored protocol.
        # The manifest records the ANSWER rather than the rule: a reader
        # asking what the approach zone was during this run gets it here
        # without having to find the protocol and re-resolve anything.
        "settings": dict(settings or {}),
        # In SOURCE pixels, like every other px figure here - the gui measures
        # it on normalized coordinates and multiplies by source_size, so the
        # viewer's own scaling and letterboxing cannot reach this number.
        "pixels_per_cm": pixels_per_cm,
        "circle": dict(circle) if circle else None,
        "circle_px": circle_px(circle, source_size),
        "static_keypoints": [
            dict(p, x_px=None if not w else round(p["x"] * w, 1),
                 y_px=None if not h else round(p["y"] * h, 1))
            for p in points],
    }
