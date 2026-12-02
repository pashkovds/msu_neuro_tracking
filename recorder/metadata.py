"""The three metadata documents of s3_layout.md, and where they are written.

    experiment_data/<arena>/<protocol>/protocol_metadata.json
    experiment_data/<arena>/<protocol>/<rat>/<rat>_metadata.json
    experiment_data/<arena>/<protocol>/<rat>/<session>/<session>_metadata.json

They are layered by how fast they change and by what changing them costs:

  protocol    never, within a protocol. Changing one of these values makes the
              experiments run under it incomparable - a rat judged with a 40 px
              approach zone was not doing the same task as one judged with 90.
              It is meant to be AUTHORED before the experiment and uploaded to
              the protocol prefix, which makes it an input here rather than an
              output: it is only ever read and checked, never created or
              rewritten by the recorder. Derived values below are used for
              comparison and session positions only.
  rat         per animal, and only the parts that do not vary between sessions.
              The animal's age is `date_of_birth` against the session date, so
              it is derived rather than stored and can never go stale.
  experiment  per session. This is the only one of the three that is rewritten
              as a session proceeds, because `recordings` grows with it.

None of them is authoritative about what was captured. `manifest.json` is, per
recording, hashed and immutable - these describe the intent, the manifest
describes the event, and a difference between the two is a finding rather than
a conflict to resolve.
"""

import json
import os

from . import identity as ident
from .layout import (atomic_publish, exists, long_path, makedirs)

PROTOCOL_NAME = "protocol_metadata.json"
# Distinguish old journals/callers from a new recording that explicitly has no
# protocol. Only the former may consult the historical local protocol file.
PROTOCOL_UNSET = object()


def _env(name, default=""):
    return os.environ.get(name, "").strip() or default


def _env_num(name, default=None, cast=float):
    """A number from .env, or `default` when it is blank or unusable.

    Unusable is logged rather than raised: a stray character in a numeric setting
    must not stop a recording being described at all, and a null in the
    document is an honest "nobody told us" that a reader can act on.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError):
        print(f"[metadata] {name}={raw!r} is not a number - recording null",
              flush=True)
        return default
    if cast is float and value.is_integer():
        return int(value)
    return value


def _placed(arena):
    """The feeder names the gui placed, in natural order."""
    points = (arena or {}).get("static_keypoints") or []
    return sorted((p.get("name") for p in points if p.get("name")),
                  key=_natural)


def _natural(name):
    """Sort `feeder_2` before `feeder_10`, which plain string order does not."""
    head, _, tail = str(name).rpartition("_")
    return (head, int(tail)) if tail.isdigit() else (str(name), 0)


# ------------------------------------------------------------------- the zones
#
# One entry per KIND of thing in the arena, not one per thing. This replaced
# num_feeders/feeder_ids, which could only ever describe feeders: a protocol
# that adds a lever or a second sound source now says so in the same table.
#
# `margin_param` is a REFERENCE into `thresholds` rather than a number, so the
# threshold is stated once. `margin_type` says which side of the boundary the
# margin sits on, and the two directions are not interchangeable: a feeder's
# approach disc is outside the point, while the near-wall band is the arena
# radius MINUS wall_margin_px, which is how clients/controller_api.py already
# computes it.

ENTITIES = ("static", "reward", "stimulus")
SHAPES = ("circle", "point", "external")
MARGIN_TYPES = ("concentric_inner", "concentric_outer")


def zone_instances(zone):
    """The instance ids one zone entry stands for.

    `quantity` 1 keeps the bare id - there is no `arena_1` when there is only
    one arena - and above 1 the instances are numbered from 1. The bare id goes
    on naming the class, which is what stimulus_params and reward_params key
    against.
    """
    base = str(zone.get("id") or "")
    n = zone.get("quantity")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        n = 1
    return [base] if n == 1 else [f"{base}_{i}" for i in range(1, n + 1)]


def expected_positions(zones):
    """Every instance id that needs a place on the picture.

    Shape `external` is deliberately absent: a speaker or a houselight is a
    real zone with no coordinates, and demanding one would turn "we did not
    draw it" into a fault.
    """
    out = []
    for zone in zones or []:
        if isinstance(zone, dict) and zone.get("shape") != "external":
            out.extend(zone_instances(zone))
    return out


def zone_faults(doc):
    """References inside one protocol document that do not resolve.

    These are faults in the AUTHORED file - a margin that names a threshold
    nobody set, a reward keyed to a zone that does not exist - so they are
    reported rather than repaired. Repairing them would mean guessing which
    half the author meant.
    """
    env = (doc or {}).get("environment_params") or {}
    zones = env.get("zones") or []
    thresholds = (doc or {}).get("thresholds") or {}
    ids, faults, seen = set(), [], set()

    for zone in zones:
        if not isinstance(zone, dict):
            faults.append(f"zones has a {type(zone).__name__}, not an object")
            continue
        zid = zone.get("id")
        if not zid:
            faults.append("a zone has no id")
            continue
        if zid in seen:
            faults.append(f"zone {zid!r} is declared twice")
        seen.add(zid)
        ids.add(zid)
        ids.update(zone_instances(zone))

        if zone.get("entity") not in ENTITIES:
            faults.append(f"zone {zid!r} has entity {zone.get('entity')!r}, "
                          f"not one of {', '.join(ENTITIES)}")
        if zone.get("shape") not in SHAPES:
            faults.append(f"zone {zid!r} has shape {zone.get('shape')!r}, "
                          f"not one of {', '.join(SHAPES)}")
        param = zone.get("margin_param")
        if param is not None:
            if param not in thresholds:
                faults.append(f"zone {zid!r} takes its margin from "
                              f"{param!r}, which is not in thresholds")
            if zone.get("margin_type") not in MARGIN_TYPES:
                faults.append(
                    f"zone {zid!r} has margin_type "
                    f"{zone.get('margin_type')!r}, not one of "
                    f"{', '.join(MARGIN_TYPES)} - which side of the boundary "
                    f"the margin occupies cannot be guessed")
        quantity = zone.get("quantity")
        if quantity is not None and (not isinstance(quantity, int)
                                     or isinstance(quantity, bool)
                                     or quantity < 1):
            faults.append(f"zone {zid!r} has quantity {quantity!r}, "
                          f"which is not a count")

    for block in ("stimulus_params", "reward_params"):
        for entry in env.get(block) or []:
            if not isinstance(entry, dict):
                faults.append(f"{block} has a {type(entry).__name__}, "
                              f"not an object")
            elif entry.get("id") not in ids:
                faults.append(f"{block} is keyed to {entry.get('id')!r}, "
                              f"which is not a declared zone")
    from shared.experiment_config import protocol_device_faults
    return faults + protocol_device_faults(doc or {})


def zone_positions(zones, arena):
    """Where each declared zone actually sat, in SOURCE pixels.

    One entry per INSTANCE, against the protocol's declared set: a `point` zone
    carries `center` alone - its extent is the protocol's margin - and a
    `circle` zone carries `center` and `radius`.

    An instance the protocol declares but that nobody placed is OMITTED rather
    than written with a null, so every entry a reader finds here is a real
    measurement. That the count is short is said in the mismatch report
    instead, where it reads as the sentence it is.
    """
    circle = (arena or {}).get("circle_px") or {}
    points = {p.get("name"): p
              for p in ((arena or {}).get("static_keypoints") or [])
              if p.get("name")}
    out = []
    for zone in zones or []:
        if not isinstance(zone, dict) or zone.get("shape") == "external":
            continue
        for zid in zone_instances(zone):
            if zone.get("shape") == "circle":
                if circle.get("x") is None or circle.get("r") is None:
                    continue
                out.append({"id": zid,
                            "center": [circle["x"], circle["y"]],
                            "radius": circle["r"]})
                continue
            point = points.get(zid) or {}
            if point.get("x_px") is None or point.get("y_px") is None:
                continue
            out.append({"id": zid, "center": [point["x_px"], point["y_px"]]})
    return out


def missing_positions(zones, arena):
    """Declared instances with nowhere on the picture, as one sentence or ''."""
    want = expected_positions(zones)
    have = {entry["id"] for entry in zone_positions(zones, arena)}
    short = [zid for zid in want if zid not in have]
    if not short:
        return ""
    return (f"the protocol declares {len(want)} placed zones and this session "
            f"has {len(have)}: nothing was placed for "
            + ", ".join(short[:6]) + (" ..." if len(short) > 6 else ""))


# ------------------------------------------------------------------ documents

def _applied(arena, name, env_name, default):
    """The number in force for `name`: the arena's own, else .env's.

    Zero is a value, not a missing one - a feeder zone of 0 px is the rule
    "nothing is ever at a feeder" - so this tests for None rather than for
    falsiness, which is the difference between recording the rule somebody set
    and recording the default they overrode.
    """
    value = ((arena or {}).get("settings") or {}).get(name)
    return _env_num(env_name, default) if value is None else value


def derived_zones(arena):
    """A zone table inferred from what this rig has on screen.

    The fallback, and only the fallback. A protocol is meant to be authored and
    uploaded before the experiment; this exists so a rig that has never had one
    authored still writes a document of the right shape rather than none, and
    so the shape can be compared against an authored file when one appears.

    What it can infer is bounded by what the rig knows: a circle if one was
    drawn, one feeder class sized by the feeders placed, and a stimulus zone if
    .env names one. It cannot invent a lever or a nose-poke, which is precisely
    why authoring beats inferring.
    """
    zones = []
    if ((arena or {}).get("circle_px") or {}).get("r") is not None:
        zones.append({"id": "arena", "entity": "static", "shape": "circle",
                      "margin_param": "wall_margin_px",
                      # The near-wall band is the radius MINUS the margin.
                      "margin_type": "concentric_inner", "quantity": 1})
    placed = _placed(arena)
    if placed:
        zones.append({"id": "feeder", "entity": "reward", "shape": "point",
                      "margin_param": "feeder_radius_approach_px",
                      "margin_type": "concentric_outer",
                      "quantity": len(placed)})
    stimulus = _env("STIMULUS_TYPE", "sound")
    if stimulus:
        zones.append({"id": stimulus, "entity": "stimulus",
                      "shape": "external", "quantity": 1})
    return zones


def derived_environment(arena):
    """An environment_params block inferred from this rig. The fallback only."""
    zones = derived_zones(arena)
    stimulus = _env("STIMULUS_TYPE", "sound")
    return {
        "zones": zones,
        # Keyed to the zone CLASS, not to an instance: what the stimulus is is
        # a property of all of them, while where each one sits belongs in the
        # session's zone_positions.
        #
        # An entry with a null in it rather than no entry: the zone exists, and
        # "nobody told us what it delivers" is a fact a reader can act on,
        # while silence would read as "this protocol has no reward".
        "stimulus_params": [{
            "id": stimulus,
            "duration": _env("STIMULUS_DURATION", "adaptable"),
            "power_db": _env_num("STIMULUS_POWER_DB"),
        }] if stimulus else [],
        "reward_params": [{
            "id": zone["id"],
            "reward_type": _env("REWARD_TYPE") or None,
        } for zone in zones if zone.get("entity") == "reward"],
    }


def protocol_document(identity, camera, arena=None, environment=None):
    """The values a protocol fixes. `camera` is {width, height, fps}.

    `environment` is the authored environment_params block when there is one,
    and is then used VERBATIM. Nothing in it can be checked against this rig,
    because nothing in it is observable here: a protocol that declares a lever
    or names its stimulus `houselight` is making a claim about the apparatus,
    not about the camera. Re-deriving it would report a mismatch on every
    recording forever, and a report that is always wrong stops being read.

    What IS re-derived - camera_params, services_params, thresholds - is
    exactly what the running rig can observe, so a disagreement there is a real
    one: a changed approach zone, a camera at a different resolution.
    """
    return {
        "protocol_id": identity["protocol_id"],
        "arena_id": identity["arena_id"],
        "description": _env("PROTOCOL_DESCRIPTION") or None,
        # No pixels_per_cm here: the scale is measured per session on the
        # picture as it stands that day, so it lives in the experiment
        # document. What a protocol fixes is the geometry in pixels.
        "camera_params": {
            "width": camera.get("width"),
            "height": camera.get("height"),
            "fps": camera.get("fps"),
        },
        "services_params": {
            "controller_window_ms": _env_num("CONTROLLER_PUBLISH_MS", 100, int),
        },
        "environment_params": (derived_environment(arena)
                               if environment is None else environment),
        "thresholds": {
            # Each of these is the number that was ACTUALLY APPLIED: the
            # arena's own setting when it has one, .env otherwise - resolved by
            # the capture server, so the protocol and the recording cannot
            # disagree. Already done by arena.manifest_section for the radius.
            "feeder_radius_approach_px": (arena or {}).get("feeder_radius_px"),
            # Applied by the controller rather than the server, but a protocol
            # document that left them out would not describe the task.
            "delta_correct_angle_deg": _applied(arena, "delta_angle",
                                                "DELTA_ANGLE", 20),
            "wall_margin_px": _applied(arena, "wall_margin_px",
                                       "WALL_MARGIN_PX", 40),
        },
    }


def rat_document(identity):
    return {
        "id": identity["rat_id"],
        "date_of_birth": _env("RAT_DATE_OF_BIRTH") or None,
    }


def experiment_document(identity, tracking, recordings, arena=None,
                        zones=None, smart_target_selection=False):
    return {
        "experiment_id": identity["experiment_id"],
        "rat_id": identity["rat_id"],
        "protocol_id": identity["protocol_id"],
        "arena_id": identity["arena_id"],
        "operator": identity["operator_id"],
        "smart_target_selection": smart_target_selection,
        "tracking_params": {
            "yolo_model_path": tracking.get("model_name"),
            "yolo_conf": tracking.get("yolo_conf"),
            "yolo_vis_min": tracking.get("vis_min"),
            "primary_conf_margin": _env_num("PRIMARY_CONF_MARGIN", 0.1),
            # Per session, because it is measured on the picture as it stands
            # today, by drawing a segment of known length on the running
            # source. Missing measurements stay null; there is no rig-wide
            # environment fallback for a camera that may have moved.
            "pixels_per_cm": (arena or {}).get("pixels_per_cm"),
        },
        # Where the protocol's declared zones actually sat, in SOURCE pixels.
        # This is the half the operator may change: the protocol says four
        # feeders exist, this says where those four were on the day.
        "zone_positions": zone_positions(zones, arena),
        "recordings": list(recordings),
    }


# --------------------------------------------------------------------- on disk

def _read(path):
    if not exists(path):
        return None
    try:
        with open(long_path(path), "rb") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        print(f"[metadata] {path} is unreadable ({e}) - leaving it alone",
              flush=True)
        return False          # distinct from "absent": do not overwrite it


def _write(path, doc):
    body = json.dumps(doc, indent=2, sort_keys=True).encode("utf-8")
    makedirs(os.path.dirname(path))
    tmp = path + ".tmp"
    with open(long_path(tmp), "wb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    atomic_publish(tmp, path)
    return path


def _differences(stored, fresh, prefix=""):
    """Which leaves disagree, as 'a.b.c: stored != fresh' lines."""
    out = []
    for key in sorted(set(stored) | set(fresh)):
        here = f"{prefix}{key}"
        out.extend(_leaf(here, stored.get(key), fresh.get(key)))
    return out


def _leaf(here, a, b):
    """One value pair, descending into dicts and into lists alike.

    Lists matter now that `zones` is one: comparing two of them whole would
    report the entire table as changed because one quantity moved, which buries
    the one sentence a reader needs under two screens of JSON.
    """
    if isinstance(a, dict) and isinstance(b, dict):
        return _differences(a, b, here + ".")
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{here}: stored has {len(a)} entries, this run {len(b)}"]
        out = []
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(_leaf(f"{here}[{i}]", x, y))
        return out
    return [] if a == b else [f"{here}: stored {a!r} != this run {b!r}"]


def write_all(root, identity, camera, tracking, recording_id, arena=None,
              log=print, protocol_snapshot=PROTOCOL_UNSET, smart_target_selection=False):
    """Check the recorded protocol and write rat/session metadata.

    New recordings supply the adopted protocol from their journal. No protocol
    file or remote service is read in that case. Omitted snapshots retain the
    local-file fallback for historical journals and standalone callers only;
    explicit None derives positions from the recorded arena instead.

    Returns {"paths": {...}, "protocol_mismatch": [...], "recordings": [...]}.

    Never raises on a metadata problem. A recording whose bytes are on disk and
    whose manifest is written is a successful recording; failing it now, over a
    descriptive document that can be regenerated, would destroy the one thing
    that cannot be.
    """
    result = {"paths": {}, "protocol_mismatch": [], "protocol_faults": [],
              "recordings": []}
    try:
        rat_dir = ident.local_dir(root, identity)   # .../<arena>/<protocol>/<rat>
        protocol_dir = os.path.dirname(rat_dir)
        session_dir = os.path.join(rat_dir, identity["experiment_id"])
        makedirs(session_dir)

        # --- protocol: the recording's adopted snapshot wins -----------------
        #
        # A protocol is an INPUT. It was authored before the experiment
        # and says how many feeders exist and what each zone is for, so the
        # zone table it carries - not the one inferred from what is on screen -
        # is what this session is measured against and what zone_positions is
        # built from. Derived values are never written as a protocol: the
        # protocol file is maintained by hand, locally and in S3.
        if protocol_snapshot is PROTOCOL_UNSET:
            # Older journals predate snapshots. Preserve their existing local
            # read without allowing that file to override a new recording.
            ppath = os.path.join(protocol_dir, PROTOCOL_NAME)
            stored = _read(ppath)
            authored = stored if isinstance(stored, dict) else None
            if stored is not None:
                result["paths"]["protocol"] = ppath
        else:
            authored = protocol_snapshot
        environment = (authored or {}).get("environment_params")
        fresh = protocol_document(identity, camera, arena, environment)
        # Whichever block is in force is what the session's positions are
        # placed against. When nothing was authored - or the file would not
        # parse - the derived table is all there is.
        zones = fresh["environment_params"].get("zones")
        if authored is not None:
            result["protocol_faults"] = zone_faults(authored)
            if result["protocol_faults"]:
                log(f"[metadata] {identity['protocol_id']}'s recorded protocol "
                    f"has references that do not resolve: "
                    + "; ".join(result["protocol_faults"][:4])
                    + (" ..." if len(result["protocol_faults"]) > 4 else "")
                    + " - this is a fault in the authored file, so it is "
                      "reported rather than repaired")
            result["protocol_mismatch"] = _differences(authored, fresh)
            short = missing_positions(zones, arena)
            if short:
                result["protocol_mismatch"].append(short)
            if result["protocol_mismatch"]:
                log(f"[metadata] this recording does not match "
                    f"{identity['protocol_id']}'s recorded protocol: "
                    + "; ".join(result["protocol_mismatch"][:4])
                    + (" ..." if len(result["protocol_mismatch"]) > 4 else "")
                    + f" - {PROTOCOL_NAME} is left as it is, because changing "
                      f"it would silently redefine every session already "
                      f"recorded under this protocol")
        # --- rat: one file per animal ----------------------------------------
        rpath = os.path.join(rat_dir, f"{identity['rat_id']}_metadata.json")
        if _read(rpath) is None:
            _write(rpath, rat_document(identity))
        result["paths"]["rat"] = rpath

        # --- experiment: rewritten as the session grows ----------------------
        epath = os.path.join(session_dir,
                             f"{identity['experiment_id']}_metadata.json")
        previous = _read(epath)
        recordings = list((previous or {}).get("recordings") or []) \
            if previous not in (None, False) else []
        if recording_id not in recordings:
            recordings.append(recording_id)
        recordings.sort()
        if previous is not False:
            _write(epath, experiment_document(identity, tracking, recordings,
                                              arena, zones, smart_target_selection))
        result["paths"]["experiment"] = epath
        result["recordings"] = recordings
    except (OSError, ValueError, KeyError) as e:
        log(f"[metadata] could not write the session metadata: {e!r} - the "
            f"recording itself is unaffected")
    return result


def object_keys(identity):
    """Where the three documents belong in the bucket, by local path.

    Same prefix as the recordings, so publishing them is the same path -> key
    mapping and not a second scheme to keep in step.
    """
    prefix = ident.archive_prefix(identity)
    session = identity["experiment_id"]
    protocol_prefix = prefix.rsplit("/", 1)[0]          # drop the rat level
    return {
        "protocol": f"{protocol_prefix}/{PROTOCOL_NAME}",
        "rat": f"{prefix}/{identity['rat_id']}_metadata.json",
        "experiment": f"{prefix}/{session}/{session}_metadata.json",
    }
