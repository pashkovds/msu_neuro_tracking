"""Measured scene geometry and canonical frame configuration fields.

Frames carry authored `thresholds`, generic realized `zones`, and the hub's
`config_revision`. Zone centers are normalized by image width/height; circle
radii use width alone. A geometry/source change invalidates readiness and
removes the frame revision until the hub distributes the new configuration.

The editing API retains points/circle storage; navigation-specific projections
are private to consumers. Recording manifests retain historical geometry fields
and also store the complete effective experiment configuration.
"""

import os
import threading

import arena
import config
import protocol_state

_lock = threading.Lock()

# "the caller said nothing about this field", which is not the same as null
KEEP = object()

# what GET /static_keypoints describes
# No judging thresholds here. A source owns where its feeders are, where its
# boundary is and how big a centimetre is on its picture; what counts as
# correct belongs to the authored protocol and is read from there.
current = {"source_key": None, "source_size": None, "points": [],
           "circle": None, "pixels_per_cm": None, "updated_utc": None,
           "stored_size": None, "mismatch": None, "owner_warning": None}

# the fields every frame carries; {} when nothing is published
_payload = {}


def _log(msg):
    print(f"[server] {msg}", flush=True)


def in_force(name):
    """What `name` is, per the adopted protocol - or None, meaning NOTHING.

    There is no fallback, and that is the whole design. These three numbers
    say what the experiment counts as correct, so a rig that could not read
    its protocol does not have a quieter, more local answer to fall back on -
    it has no answer. Returning .env here would produce verdicts pinned to
    nothing while looking exactly like verdicts pinned to a protocol, which is
    the one failure this cannot allow: it is invisible in the data afterwards.

    None therefore propagates all the way out. The field is omitted from the
    frame header, the controller reports NO PROTOCOL rather than judging, the
    gui shows a dash, and POST /recording/start refuses. An inert rig is a
    problem somebody fixes in a minute; a session of unpinned verdicts is a
    problem nobody finds.

    This is the only resolution step there is. Neither the arena file nor .env
    holds a copy of these any more, so there is nowhere else for an answer to
    come from and nothing to fall out of step with.
    """
    return protocol_state.threshold(name)


def republish():
    """Rebuild the published fields - the protocol in force has changed."""
    with _lock:
        _republish()


def _republish():
    global _payload
    from experiment_config import realize_zones
    import experiment_state
    fields = {}
    adopted = protocol_state.adopted() or {}
    protocol = adopted.get("protocol") or {}
    if current["source_key"] and not current["mismatch"]:
        fields["thresholds"] = dict(protocol.get("thresholds", {}))
        fields["zones"] = realize_zones(protocol, current)
        configuration = experiment_state.configuration or {}
        context = {key: current.get(key) for key in ("source_key", "source_size", "pixels_per_cm")}
        matched = configuration.get("zones") == fields["zones"] and configuration.get("source_context") == context
        fields["config_revision"] = configuration.get("config_revision") if matched else None

    _payload = fields


def payload_fields():
    return _payload


def activate(mode, video_path, source_size):
    """A source has opened: publish its set, if it has one that fits."""
    import experiment_state
    experiment_state.invalidate()
    key = arena.source_key(mode, video_path, config.CAMERA_ID)
    size = [int(source_size[0]), int(source_size[1])] if source_size else None
    with _lock:
        entry = arena.load(config.ARENA_CONFIG)["sets"].get(key) or {}
        current.update(source_key=key, source_size=size,
                       points=entry.get("points") or [],
                       circle=entry.get("circle"),
                       pixels_per_cm=entry.get("pixels_per_cm"),
                       updated_utc=entry.get("updated_utc"),
                       stored_size=entry.get("source_size"), mismatch=None)
        # C12: feeders placed on a picture of another shape are in the wrong
        # places. Not publishing them is the only safe answer; the operator
        # re-places them (a PUT stores the current size).
        if (current["points"] or current["circle"])                 and not arena.same_aspect(current["stored_size"], size):
            sw, sh = current["stored_size"]
            current["mismatch"] = (
                f"the feeders for {key} were placed on a {sw}x{sh} picture, "
                f"but the source is {size[0]}x{size[1]} - re-place them")
            _log("static keypoints NOT published: " + current["mismatch"])
        elif current["points"] or current["circle"]:
            named = ", ".join(p["name"] for p in current["points"]) or "no feeders"
            _log(f"static keypoints for {key}: {named}"
                 + (", arena circle" if current["circle"] else ""))
        try:
            dir_ok = arena.ensure_dir(_arena_dir())
        except OSError as e:
            dir_ok = True
            _log(f"cannot create {_arena_dir()}: {e}")
        current["owner_warning"] = None
        if not dir_ok:
            current["owner_warning"] = (
                f"{_arena_dir()} is root-owned - set RECORD_UID/RECORD_GID in "
                f".env so the feeder file can be edited without sudo")
            _log(current["owner_warning"])
        _republish()


def deactivate():
    import experiment_state
    experiment_state.invalidate()
    """The source closed: nothing to publish, nothing to edit."""
    with _lock:
        current.update(source_key=None, source_size=None, points=[],
                       circle=None, pixels_per_cm=None, updated_utc=None,
                       stored_size=None, mismatch=None)
        _republish()


def _arena_dir():
    return os.path.dirname(os.path.abspath(config.ARENA_CONFIG))


def document():
    """GET /static_keypoints."""
    with _lock:
        doc = {"source_key": current["source_key"],
               "source_size": current["source_size"],
               "points": [dict(p) for p in current["points"]],
               "circle": dict(current["circle"]) if current["circle"] else None,
               "pixels_per_cm": current["pixels_per_cm"],
               "updated_utc": current["updated_utc"],
               "published": bool(_payload)}
        # ONE number per threshold, because there is only one: what the
        # adopted protocol fixes it at, or null when no protocol is in force.
        # There used to be a second - what this source had set for itself -
        # and a reader had to know the precedence rule to tell which applied.
        # There is no precedence now and nothing to resolve.
        protocol = (protocol_state.adopted() or {}).get("protocol") or {}
        from experiment_config import realize_zones
        doc["thresholds"] = dict(protocol.get("thresholds", {}))
        doc["zones"] = realize_zones(protocol, current)
        if current["mismatch"]:
            doc["mismatch"] = current["mismatch"]
        if current["owner_warning"]:
            doc["owner_warning"] = current["owner_warning"]
        return doc


def replace(points=None, circle=KEEP, pixels_per_cm=KEEP):
    """Store a new set for the running source. ValueError on bad input.

    `points=None` keeps the feeders as they are, and `circle=KEEP` /
    `pixels_per_cm=KEEP` (the default, what an absent field means) keep those:
    the gui edits one at a time, and a client that only knows about feeders
    must not wipe a circle - or a measured scale - it never heard of.
    `circle=None` removes the circle; `pixels_per_cm=None` forgets the scale.

    There is no `settings` any more: the judging thresholds are the authored
    protocol's and this file no longer keeps a copy of them.

    The caller has already refused while recording or with no source.
    """
    import experiment_state
    experiment_state.invalidate()
    points = current["points"] if points is None else arena.validate_points(points)
    circle = current["circle"] if circle is KEEP else arena.validate_circle(circle)
    scale = (current["pixels_per_cm"] if pixels_per_cm is KEEP
             else arena.validate_scale(pixels_per_cm))
    with _lock:
        key = current["source_key"]
        if key is None:
            raise RuntimeError("no source is running")
        doc = arena.load(config.ARENA_CONFIG)
        entry = arena.put_set(doc, key, points, current["source_size"],
                              circle, scale)
        warning = arena.save(config.ARENA_CONFIG, doc)
        current.update(points=entry["points"], circle=entry["circle"],
                       pixels_per_cm=entry["pixels_per_cm"],
                       updated_utc=entry["updated_utc"],
                       stored_size=entry["source_size"], mismatch=None,
                       owner_warning=warning)
        if warning:
            _log(warning)
        _republish()
    return document()


def manifest_section():
    """What a recording starting now stores in its manifest (or None)."""
    with _lock:
        # Is there a source worth describing at all? A measured scale counts
        # even when no feeders are published: it describes the SOURCE, not the
        # feeder set, and a protocol that records distances still wants it.
        #
        # Deliberately not asking the protocol. Its thresholds are a property
        # of the EXPERIMENT, not of this source, so they are no reason to
        # describe a source that has nothing to describe - and one is in force
        # for the whole session, which would make this never return None.
        if not _payload and current["pixels_per_cm"] is None:
            return None
        # What the recording was actually judged with, resolved here because
        # this is where in_force lives. The frame header the controller judged
        # from carries these same values - one number everywhere.
        applied = {name: in_force(name) for name in protocol_state.FROM_PROTOCOL}
        result = arena.manifest_section(current["points"], current["source_size"],
                                      in_force("feeder_radius_px"),
                                      current["circle"],
                                      current["pixels_per_cm"],
                                      applied)

        import copy
        import experiment_state
        result["experiment_configuration"] = copy.deepcopy(experiment_state.configuration)
        return result
