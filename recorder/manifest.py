"""The immutable per-recording manifest (storage_protocol.md S6).

This is the document that makes the archive self-describing. It lists every
object that belongs to the recording with its sha256 and byte length, the time
range and frame span of every part, the camera and analysis provenance, and -
just as importantly - every gap: frames that were dropped, parts that failed
validation, results that never arrived, results that arrived too late.

It is written last and it is never edited. If something needs to change, that
is a new recording with a new id (S7). An archive whose manifests can be
rewritten cannot be used as scientific provenance, because "what did this
experiment contain in March" stops having an answer.

The manifest is sufficient to rebuild the catalog on its own - which is why
Stage 4's catalog is a derived index rather than a second source of truth.
"""

import hashlib
import json
import os
import time
from datetime import datetime, timezone

from .journal import DROPPED, ENCODER_ERROR, LOCAL_READY, STORED
from .layout import (MANIFEST_NAME, archive_key, atomic_publish,
                     fsync_dir, long_path)

# 2: the s3_layout.md tree. Object keys moved from experiments/<eid>/recordings/
# to experiment_data/<arena>/<protocol>/<rat>/<session>/video_tracking/, and an
# `identity` block records which ids produced them. A version-1 manifest keeps
# the keys it was written with - they are stored per object, not recomputed.
MANIFEST_SCHEMA_VERSION = 2


def _utc_iso(ns):
    if ns is None:
        return None
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).isoformat()


def _rel(path, root):
    if not path:
        return None
    try:
        return os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return path


def build(journal, rec_dir, capture_status, status_detail=None, extra=None):
    """Assemble the manifest dict from the journal. Pure: writes nothing."""
    meta = journal.meta()
    counts = journal.counts()
    span = journal.frame_span()
    parts = journal.parts()
    chunks = journal.chunks()

    experiment_id = meta.get("experiment_id")
    recording_id = meta.get("recording_id")
    camera_id = meta.get("camera_id")
    # The four registry ids plus the session (recorder/identity.py). Always
    # present: /recording/start resolves it before the session exists and
    # refuses without it, so there is one key scheme and no fallback.
    identity = meta.get("identity")

    objects = []

    def add_object(kind, path, sha256, size_bytes, key_parts):
        if not path or not sha256:
            return None
        entry = {
            "kind": kind,
            "sha256": sha256,
            "size_bytes": size_bytes,
            "local_path": _rel(path, rec_dir),
            "object_key": archive_key(identity, recording_id, *key_parts),
            "content_type": "video/mp4" if kind == "video" else
                            "application/vnd.apache.parquet",
        }
        objects.append(entry)
        return entry["object_key"]

    part_entries = []
    for p in parts:
        key = add_object("video", p["path"], p["sha256"], p["size_bytes"],
                         ("cameras", camera_id, "video",
                          os.path.basename(p["path"] or "")))
        part_entries.append({
            "part_index": p["part_index"],
            "video_part_id": p["video_part_id"],
            "state": p["state"],
            "start_rel_ns": p["start_rel_ns"],
            "end_rel_ns": p["end_rel_ns"],
            "first_frame_id": p["first_frame_id"],
            "last_frame_id": p["last_frame_id"],
            "frame_count": p["frame_count"],
            "probe_frame_count": p["probe_frame_count"],
            "probe_duration_ns": p["probe_duration_ns"],
            # The encoder's timestamp shift, measured against the decoded
            # file and already added to video_pts / video_time_ns in this
            # part's chunks. None: it could not be verified, and the chunks
            # carry the times the encoder was given.
            "presentation_offset_ns": _offset_ns(p),
            "presentation_offset_applied": p.get("pts_offset") is not None,
            "time_base": {"num": p["time_base_num"], "den": p["time_base_den"]},
            "object_key": key,
            "sha256": p["sha256"],
            "reason": p["reason"],
        })

    chunk_entries = []
    for c in chunks:
        sub = ("cameras", camera_id, "frames") if c["kind"] == "frames" else \
              ("cameras", camera_id, "analysis")
        key = add_object(c["kind"], c["path"], c["sha256"], c["size_bytes"],
                         sub + (os.path.basename(c["path"] or ""),))
        chunk_entries.append({
            "id": c["id"], "kind": c["kind"], "part_index": c["part_index"],
            "analysis_run_id": c["analysis_run_id"],
            "start_rel_ns": c["start_rel_ns"], "end_rel_ns": c["end_rel_ns"],
            "row_count": c["row_count"], "state": c["state"],
            "object_key": key, "sha256": c["sha256"], "reason": c["reason"],
        })

    by_status = counts.get("by_recording_status", {})
    gaps = {
        "frames_dropped": by_status.get(DROPPED, 0),
        "frames_encoder_error": by_status.get(ENCODER_ERROR, 0),
        "frames_stored": by_status.get(STORED, 0),
        "missing_result": meta.get("missing_result_total", 0),
        "late_results": meta.get("late_results_total", 0),
        "parts_failed": [p["part_index"] for p in parts
                         if p["state"] not in (LOCAL_READY,)],
        "queue_rejections": meta.get("queue_rejections", {}),
        "fatal": meta.get("fatal"),
    }
    complete = (gaps["frames_dropped"] == 0 and gaps["frames_encoder_error"] == 0
                and not gaps["parts_failed"] and gaps["missing_result"] == 0
                and not gaps["fatal"] and capture_status == "STOPPED")

    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "generated_utc": _utc_iso(time.time_ns()),
        "experiment": {
            "experiment_id": experiment_id,
            "name": meta.get("name"),
            "subject_id": meta.get("subject_id"),
            "notes": meta.get("notes"),
        },
        # Where this recording belongs (s3_layout.md): the four registry ids
        # and the session they were resolved into. `experiment_id` here is the
        # session, and it is the SAME value as `experiment.experiment_id`
        # above - there is one identity now, and the two blocks are kept apart
        # only because one describes the run and the other describes the place.
        "identity": dict(identity) if identity else None,
        "recording": {
            "recording_id": recording_id,
            "capture_status": capture_status,
            "status_detail": status_detail,
            # local completeness only. archive_status is Stage 4's business and
            # is deliberately a separate axis (S7).
            "archive_status": "PENDING",
            "complete": complete,
            "started_utc": meta.get("started_utc"),
            "started_utc_ns": str(meta.get("started_utc_ns")),
            "ended_utc_ns": str(span.get("last_utc_ns")),
            "ended_utc": _utc_iso(span.get("last_utc_ns")),
            "duration_ns": str(span.get("last_rel_ns") or 0),
            "first_frame_id": span.get("first_frame_id"),
            "last_frame_id": span.get("last_frame_id"),
            "frames_journalled": counts.get("frames", 0),
            "results_journalled": counts.get("results", 0),
        },
        "camera": {
            "camera_id": camera_id,
            "width": meta.get("source_width"),
            "height": meta.get("source_height"),
            "nominal_fps": meta.get("nominal_fps"),
            "timestamp_source": meta.get("timestamp_source"),
            "source_mode": meta.get("source_mode"),
            # Provenance beyond the spec: the focus value the panel
            # calibrated. A recording whose focus is unknown is not reproducible.
            "settings": meta.get("camera_settings"),
        },
        # Static keypoints (the feeders) the run was judged against, in
        # normalized and pixel coordinates, with the AT_REWARD_SITE radius. None
        # when the source had no feeders or the recording predates them.
        "arena": meta.get("arena"),
        "analysis": {
            "analysis_run_id": meta.get("analysis_run_id"),
            "model_name": meta.get("model_name"),
            "model_hash": meta.get("model_hash"),
            # the device inference actually ran on, observed rather than
            # configured; None for a recording made before this was recorded
            "infer_device": meta.get("infer_device"),
            "keypoint_names": meta.get("keypoint_names"),
            "skeleton": meta.get("skeleton"),
            "conf_threshold": meta.get("conf_threshold"),
            "primary_selection": meta.get("primary_selection"),
            "coordinate_convention": "original_image_pixels_top_left_xy",
            "detection_status_counts": counts.get("by_detection_status", {}),
        },
        "encoding": {
            "codec": meta.get("video_codec"),
            "preset": meta.get("video_preset"),
            "crf": meta.get("video_crf"),
            "part_seconds": meta.get("part_seconds"),
            "keyframe_seconds": meta.get("keyframe_seconds"),
            "encode_size": meta.get("encode_size"),
            "time_base": {"num": 1, "den": 1_000_000},
            "pts_origin": "part_start",
        },
        "parts": part_entries,
        "chunks": chunk_entries,
        "objects": objects,
        "gaps": gaps,
        "events": journal.events(),
        "recorder": meta.get("recorder_info", {}),
    }
    if extra:
        manifest.update(extra)
    return manifest


def write(manifest, rec_dir):
    """Serialize, hash, publish as manifest.json.

    One manifest per recording, so it gets a fixed name rather than a
    content-addressed one. The sha256 is recorded *inside* the document and
    returned, so `verify` and Stage 4 can still prove the bytes are the ones
    that were published - the name simply stops carrying that proof itself.
    Writing is still atomic (tmp file, fsync, rename, fsync the directory), and
    recovery refuses to touch a recording that already has one.
    """
    manifest = dict(manifest)
    # The manifest's own key, recorded rather than re-derived. Everything else
    # in the archive carries the key it was published under; without this the
    # manifest would be the one object whose location had to be recomputed at
    # read time, so a later change of scheme would look for it in a place it
    # was never put.
    key = archive_key(manifest.get("identity"),
                             manifest["recording"]["recording_id"], MANIFEST_NAME)
    manifest["manifest_object_key"] = key
    manifest["manifest_sha256"] = None          # placeholder; hashed without it
    body = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    manifest["manifest_sha256"] = digest
    body = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")

    tmp = os.path.join(rec_dir, MANIFEST_NAME + ".tmp")
    with open(long_path(tmp), "wb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    final = os.path.join(rec_dir, MANIFEST_NAME)
    atomic_publish(tmp, final)
    fsync_dir(rec_dir)
    return {"path": final, "sha256": digest, "size_bytes": len(body),
            "object_key": key}


def _offset_ns(p):
    off = p.get("pts_offset")
    if off is None:
        return None
    return str(1_000_000_000 * off * (p.get("time_base_num") or 1)
               // (p.get("time_base_den") or 1_000_000))
