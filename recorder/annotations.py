"""Read-only playback annotations, joined to captured frames by ID.

Behavior exports live beside video_tracking, independently of its immutable
manifest. Recording IDs and capture-start timestamps select the right export;
filenames and local time never participate in the join.
"""

import bisect
import json
import math
import os
import threading
import time
from collections import OrderedDict

from . import retrieval as rt
from .layout import long_path

MAX_JSON_BYTES = 64 * 1024 * 1024
MAX_BEHAVIOR_FILES = 64


def _json(data, name):
    if len(data) > MAX_JSON_BYTES:
        raise rt.InvalidRequest(f"annotation JSON is too large: {name}")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as e:
        raise rt.ArchiveInconsistent(f"invalid annotation JSON: {name}") from e
    if not isinstance(value, dict):
        raise rt.ArchiveInconsistent(f"annotation JSON must be an object: {name}")
    return value


def _local_json(path):
    try:
        with open(long_path(path), "rb") as f:
            return _json(f.read(MAX_JSON_BYTES + 1), os.path.basename(path))
    except FileNotFoundError:
        return None


def _remote_json(store, key):
    if store is None:
        return None
    from s3_routines import s3_store
    try:
        info = store.head(key)
        if info is None:
            return None
        if info["size_bytes"] > MAX_JSON_BYTES:
            raise rt.InvalidRequest(f"annotation JSON is too large: {key}")
        data = store.get_bytes(key, missing_ok=True)
        return None if data is None else _json(data, key)
    except s3_store.S3Error as e:
        raise rt.ArchiveUnavailable(f"annotations unavailable: {s3_store.redact(e)}") from e


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


def arena_geometry(manifest, protocol=None):
    """Prefer historical pixel geometry/thresholds; protocol is a fallback."""
    arena = manifest.get("arena") or {}
    camera = manifest.get("camera") or {}
    size = arena.get("source_size") or [camera.get("width"), camera.get("height")]
    width, height = (_number(v) for v in (list(size) + [None, None])[:2])
    settings = arena.get("settings") or {}
    thresholds = (protocol or {}).get("thresholds") or {}
    radius = _number(arena.get("feeder_radius_px"))
    radius_source = "recording manifest"
    if radius is None:
        radius = _number(settings.get("feeder_radius_px",
                                      settings.get("feeder_radius_approach_px")))
    if radius is None:
        radius = _number(thresholds.get("feeder_radius_approach_px",
                                       thresholds.get("feeder_radius_px")))
        radius_source = "current protocol"
    points = []
    for point in arena.get("static_keypoints") or []:
        x, y = _number(point.get("x_px")), _number(point.get("y_px"))
        if x is None and width and _number(point.get("x")) is not None:
            x = float(point["x"]) * width
        if y is None and height and _number(point.get("y")) is not None:
            y = float(point["y"]) * height
        if x is None or y is None:
            continue
        name = str(point.get("name") or point.get("id") or "zone")
        # New protocols may give individual zones their own margin parameter.
        zone_radius = _number(point.get("radius_px"))
        zone_source = "recording manifest"
        if zone_radius is None and name.startswith("feeder"):
            zone_radius, zone_source = radius, radius_source
        for zone in ((protocol or {}).get("environment_params") or {}).get("zones") or []:
            zone_id = str(zone.get("id") or "")
            if zone_id and (name == zone_id or name.startswith(zone_id + "_")):
                if zone_radius is None:
                    param = zone.get("margin_param")
                    historic = _number(settings.get(param)) if param else None
                    current = _number(thresholds.get(param)) if param else None
                    zone_radius = historic if historic is not None else current
                    zone_source = "recording manifest" if historic is not None else "current protocol"
                break
        points.append({"name": name, "x": x, "y": y,
                       "radius_px": zone_radius if zone_radius is not None and zone_radius >= 0 else None,
                       "radius_source": zone_source if zone_radius is not None else None})
    circle = arena.get("circle_px")
    if circle is None and arena.get("circle") and width and height:
        c = arena["circle"]
        circle = {"x": c["x"] * width, "y": c["y"] * height, "r": c["r"] * width}
    margin = _number(settings.get("wall_margin_px"))
    if margin is None:
        margin = _number(thresholds.get("wall_margin_px"))
    return {"source_width": width, "source_height": height, "zones": points,
            "circle": circle, "wall_margin_px": margin}


class BehaviorIndex:
    def __init__(self, doc):
        self.samples = []
        self.empty_windows = []
        sequences = set()
        for row in doc.get("samples") or []:
            if not isinstance(row, dict) or not isinstance(row.get("sample"), dict):
                raise rt.ArchiveInconsistent("behavior sample has no valid frame window")
            sample = row["sample"]
            try:
                first, last = sample["first_frame_id"], sample["last_frame_id"]
                empty = first is None and last is None
                seq = str(int(sample["seq"]))
                rel = None if empty and row["rel_ns"] is None else int(row["rel_ns"])
                if not empty:
                    first, last = int(first), int(last)
            except (KeyError, TypeError, ValueError) as e:
                raise rt.ArchiveInconsistent("behavior sample has no valid frame window") from e
            if not empty and first > last:
                raise rt.ArchiveInconsistent("behavior sample has a reversed frame window")
            for field in ("recording_id", "experiment_id", "started_utc_ns"):
                if field in sample and str(sample[field]) != str(doc.get(field)):
                    raise rt.ArchiveInconsistent("behavior sample belongs to another recording")
            if seq in sequences:
                raise rt.ArchiveInconsistent("behavior sequence numbers are duplicated")
            sequences.add(seq)
            entry = {
                "seq": seq, "first_frame_id": None if empty else str(first),
                "last_frame_id": None if empty else str(last),
                "rel_ns": None if rel is None else str(rel),
                "capture_utc_ns_first": None if sample.get("capture_utc_ns_first") is None else str(sample["capture_utc_ns_first"]),
                "capture_utc_ns_last": None if sample.get("capture_utc_ns_last") is None else str(sample["capture_utc_ns_last"]),
                "trial_id": sample.get("session_id"),
                "state": sample.get("state"),
                "target_reward_site": sample.get("target_reward_site"),
                "stimulus_recommendation": sample.get("stimulus_recommendation"),
                "reward_recommendation": sample.get("reward_recommendation")}
            if empty:
                # The controller publishes on a timer, even when it received
                # no frames. These are diagnostics, never frame annotations:
                # an export may repeat the previous frame's rel_ns here.
                entry.update(published_utc_ns=sample.get("published_utc_ns"),
                             window_ms=sample.get("window_ms"))
                self.empty_windows.append(entry)
            else:
                self.samples.append(entry)
        self.samples.sort(key=lambda s: int(s["first_frame_id"]))
        self.starts = [int(s["first_frame_id"]) for s in self.samples]
        for a, b in zip(self.samples, self.samples[1:]):
            if int(a["last_frame_id"]) >= int(b["first_frame_id"]):
                raise rt.ArchiveInconsistent("behavior frame windows overlap")

    def at(self, frame_id):
        i = bisect.bisect_right(self.starts, int(frame_id)) - 1
        if i < 0 or int(frame_id) > int(self.samples[i]["last_frame_id"]):
            return None
        return self.samples[i]


class AnnotationReader:
    """Small TTL cache; finalized video and later behavior uploads are independent."""

    def __init__(self, ttl_s=60, max_recordings=8):
        self.ttl_s, self.max_recordings = ttl_s, max_recordings
        self.cache = OrderedDict()
        self.lock = threading.Lock()

    def read(self, catalog, rec, camera_id, store=None):
        key = (rec.id, camera_id)
        with self.lock:
            found = self.cache.get(key)
            if found and time.monotonic() - found[0] < self.ttl_s:
                self.cache.move_to_end(key)
                return found[1]
            result = self._read(catalog, rec, camera_id, store)
            self.cache[key] = (time.monotonic(), result)
            self.cache.move_to_end(key)
            while len(self.cache) > self.max_recordings:
                self.cache.popitem(last=False)
            return result

    def _read(self, catalog, rec, camera_id, store):
        from . import catalog as cat
        objects = cat.objects_of(catalog, rec.id)
        manifest_key = next((o.object_key for o in objects if o.kind == "manifest"), None)
        if manifest_key is None:
            base = next((o.object_key.split("/cameras/")[0] for o in objects
                         if "/cameras/" in o.object_key), None)
            manifest_key = base + "/manifest.json" if base else None
        manifest = _local_json(os.path.join(rec.local_dir, "manifest.json")) if rec.local_dir else None
        if manifest is None and manifest_key:
            manifest = _remote_json(store, manifest_key)
        if manifest is None:
            raise rt.ArchiveUnavailable("recording manifest unavailable for zone annotations")
        if (manifest.get("recording") or {}).get("recording_id") != rec.recording_id:
            raise rt.ArchiveInconsistent("annotation manifest belongs to another recording")
        identity = manifest.get("identity") or {}
        prefix = manifest_key.split("/video_tracking/")[0] if manifest_key and "/video_tracking/" in manifest_key else identity.get("archive_prefix")
        protocol_key = "/".join(prefix.split("/")[:3]) + "/protocol_metadata.json" if prefix else None
        local_session = os.path.dirname(os.path.dirname(rec.local_dir)) if rec.local_dir else None
        protocol = None
        arena = manifest.get("arena") or {}
        # Current protocols are never allowed to replace recorded feeder radii.
        recorded_radius = arena.get("feeder_radius_px")
        if recorded_radius is None:
            recorded_radius = (arena.get("settings") or {}).get("feeder_radius_px")
        needs_protocol = recorded_radius is None or any(
            not str(p.get("name", "")).startswith("feeder") and p.get("radius_px") is None
            for p in arena.get("static_keypoints") or [])
        geometry_warning = None
        if arena.get("static_keypoints") and needs_protocol:
            try:
                if local_session:
                    protocol = _local_json(os.path.join(os.path.dirname(os.path.dirname(local_session)), "protocol_metadata.json"))
                if protocol is None and protocol_key:
                    protocol = _remote_json(store, protocol_key)
            except rt.RetrievalError as e:
                geometry_warning = e.detail
        geometry = arena_geometry(manifest, protocol)
        if any(z["radius_source"] == "current protocol" for z in geometry["zones"]):
            geometry_warning = "Some zone radii come from the current protocol; historical radii were not recorded."
        status, message, index = "missing", "No behavior analysis archived for this recording.", None

        def matches_recording(doc):
            return (doc is not None and isinstance(doc.get("samples"), list)
                    and doc.get("recording_id") == rec.recording_id
                    and doc.get("experiment_id") == (manifest.get("experiment") or {}).get("experiment_id")
                    and all((doc.get("identity") or {}).get(k) == identity.get(k)
                            for k in ("arena_id", "protocol_id", "rat_id"))
                    and str(doc.get("started_utc_ns")) == str((manifest.get("recording") or {}).get("started_utc_ns"))
                    and (not doc.get("camera_id") or doc["camera_id"] == camera_id))

        try:
            paths = []
            if rec.local_dir:
                dirs = {os.path.join(rec.local_dir, "behavior_analysis"),
                        os.path.join(local_session, "behavior_analysis")}
                for directory in sorted(dirs):
                    if os.path.isdir(directory):
                        paths.extend(("local", os.path.join(directory, n)) for n in sorted(os.listdir(directory)) if n.endswith(".json"))
            if len(paths) > MAX_BEHAVIOR_FILES:
                raise rt.InvalidRequest("too many local behavior exports in this session")
            matches = []
            for _, path in paths:
                doc = _local_json(path)
                if matches_recording(doc) and not any(doc == old for old in matches):
                    matches.append(doc)
            # A verified local recording/export remains usable without a bucket.
            paths = []
            if not matches and store is not None and prefix:
                from s3_routines import s3_store
                try:
                    paths.extend(("bucket", o["key"]) for o in store.list_keys(prefix + "/behavior_analysis/", limit=MAX_BEHAVIOR_FILES + 1)
                                 if o["key"].endswith(".json"))
                except s3_store.S3Error as e:
                    raise rt.ArchiveUnavailable(f"behavior archive unavailable: {s3_store.redact(e)}") from e
            if len(paths) > MAX_BEHAVIOR_FILES:
                raise rt.InvalidRequest("too many behavior exports in this session")
            for source, path in paths:
                doc = _remote_json(store, path)
                if not matches_recording(doc):
                    continue
                # A local copy of the same export should not make it ambiguous.
                if not any(doc == old for old in matches):
                    matches.append(doc)
            if len(matches) > 1:
                raise rt.ArchiveInconsistent("multiple behavior exports match this recording")
            if matches:
                if not matches[0].get("camera_id") and (manifest.get("camera") or {}).get("camera_id") != camera_id:
                    raise rt.ArchiveInconsistent("behavior export has no provenance for the selected camera")
                index = BehaviorIndex(matches[0])
                status, message = "available", "Behavior labels describe recorded frame windows."
                if index.empty_windows:
                    message += (f" {len(index.empty_windows)} empty publishing windows "
                                "retained as diagnostics, excluded from frame matching.")
        except rt.RetrievalError as e:
            status, message = "error", e.detail
        return {"arena": geometry, "behavior_status": status, "message": message,
                "geometry_warning": geometry_warning, "index": index,
                "behavior_diagnostics": {
                    "empty_window_count": len(index.empty_windows) if index else 0,
                    "empty_windows": index.empty_windows if index else []}}


def annotations_window(catalog, selection, store=None, cache=None, reader=None,
                       max_window_ns=120 * rt.NS, max_rows=20000):
    p = rt.plan(catalog, dict(selection, kinds=["frames"]), max_window_ns=max_window_ns)
    rec, _ = rt.resolve_recording(catalog, p["selection"]["experiment_id"],
                                  p["selection"]["recording_id"], p["selection"]["recorder_id"])
    doc = (reader or AnnotationReader()).read(catalog, rec, p["camera"]["camera_id"], store)
    parts = rt._parts(catalog, rec.id, p["camera"]["camera_id"])
    lo, hi = p["window"]["from_ns"], p["window"]["to_ns"]
    frames, samples = [], {}
    for item in p["items"]:
        for row in rt.load_table(item, store, cache, rec.id).to_pylist():
            t = row["capture_rel_ns"]
            if not (lo <= t < hi) or row.get("video_time_ns") is None:
                continue
            if len(frames) >= max_rows:
                raise rt.InvalidRequest(f"more than {max_rows} annotation frames; ask for a shorter interval")
            sample = doc["index"].at(row["frame_id"]) if doc["index"] else None
            if sample and int(sample["last_frame_id"]) == row["frame_id"] and int(sample["rel_ns"]) != t:
                raise rt.ArchiveInconsistent("behavior endpoint capture time disagrees with its frame")
            if sample:
                for endpoint in ("first", "last"):
                    utc = sample.get(f"capture_utc_ns_{endpoint}")
                    if utc is not None and int(sample[f"{endpoint}_frame_id"]) == row["frame_id"]:
                        if str(utc) != str(row["capture_utc_ns"]):
                            raise rt.ArchiveInconsistent("behavior capture UTC disagrees with its frame")
            if sample:
                samples[sample["seq"]] = sample
            part = parts.get(item["part_index"])
            frames.append({"frame_id": str(row["frame_id"]), "part_id": part.id if part else None,
                           "part_time_s": (row["video_time_ns"] + (rt.media_shift_ns(part) if part else 0)) / rt.NS,
                           "capture_rel_ns": str(t), "behavior_seq": sample["seq"] if sample else None})
    frames.sort(key=lambda f: int(f["capture_rel_ns"]))
    return {"recording_id": rec.recording_id, "camera_id": p["camera"]["camera_id"],
            "source_width": p["camera"]["width"], "source_height": p["camera"]["height"],
            "frames": frames, "samples": list(samples.values()),
            "annotations": {k: doc[k] for k in ("arena", "behavior_status", "message", "geometry_warning",
                                                "behavior_diagnostics")}}
