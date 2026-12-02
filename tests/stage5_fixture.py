"""Stage 5 fixture: recordings whose Parquet chunks are REAL Parquet.

The Stage 4 fixture writes placeholder bytes, which is all publication needs.
Retrieval reads the tables, trims them and merges them, so these have to be the
recorder's own schemas written by the recorder's own writer.
"""

import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
for p in (HERE, REPO, os.path.join(REPO, "shared")):
    if p not in sys.path:
        sys.path.insert(0, p)

from stage4_fixture import FakeS3, client_error  # noqa: E402,F401

NS = 1_000_000_000
PART_S = 60
FPS = 5
NAMES = ["nose", "tail"]


def frame_time(i):
    return i * NS // FPS


def make_real_recording(root, experiment="experiment_openfield", recording=None,
                       n_parts=3, recorder_id="rig-a", started=None, camera="cam0",
                       video_bytes=20000, subject="rat-7", capture_status="STOPPED",
                       complete=True, identity=None):
    from recorder import manifest as manifest_mod
    from recorder import parquet_io as pqio
    from recorder.layout import archive_key, makedirs
    from stage4_fixture import DEFAULT_IDENTITY

    # Every recording has one now; see stage4_fixture.DEFAULT_IDENTITY.
    identity = identity or DEFAULT_IDENTITY

    def object_key(exp, rec, *parts):
        return archive_key(identity, rec, *parts)

    started = started or datetime(2026, 9, 15, 10, 0, tzinfo=timezone.utc)
    recording = recording or f"recording_00001_{started.strftime('%Y.%m.%d_%H.%M')}"
    rec_dir = os.path.join(root, "experiments", experiment, "recordings", recording)
    cam_dir = os.path.join(rec_dir, "cameras", camera)
    dirs = {k: os.path.join(cam_dir, k) for k in ("video", "frames", "analysis")}
    for d in dirs.values():
        makedirs(d)
    open(os.path.join(rec_dir, "journal.sqlite"), "ab").close()
    started_ns = int(started.timestamp() * NS)
    per_part = PART_S * FPS
    objects, parts, chunks = [], [], []

    def obj(kind, path, digest, size, key_parts):
        objects.append({"kind": kind, "sha256": digest, "size_bytes": size,
                        "local_path": os.path.relpath(path, rec_dir).replace(os.sep, "/"),
                        "object_key": object_key(experiment, recording, *key_parts),
                        "content_type": "video/mp4" if kind == "video"
                        else "application/vnd.apache.parquet"})
        return objects[-1]["object_key"]

    for pi in range(n_parts):
        body = (f"{recorder_id}-{recording}-video-part-{pi}-".encode()
                * (video_bytes // 20 + 2))[:video_bytes]
        name = f"vid_{pi:05d}.mp4"
        vpath = os.path.join(dirs["video"], name)
        with open(vpath, "wb") as f:
            f.write(body)
        vdig = hashlib.sha256(body).hexdigest()
        vkey = obj("video", vpath, vdig, len(body), ("cameras", camera, "video", name))
        start, end = pi * PART_S * NS, (pi + 1) * PART_S * NS
        parts.append({"part_index": pi, "video_part_id": f"part-{pi}",
                      "state": "LOCAL_READY", "start_rel_ns": start, "end_rel_ns": end,
                      "first_frame_id": pi * per_part,
                      "last_frame_id": (pi + 1) * per_part - 1,
                      "frame_count": per_part, "probe_frame_count": per_part,
                      "probe_duration_ns": PART_S * NS,
                      "time_base": {"num": 1, "den": 1_000_000},
                      "object_key": vkey, "sha256": vdig, "reason": None})

        frows, krows = [], []
        for j in range(per_part):
            fid = pi * per_part + j
            t = frame_time(fid)
            vt = t - start
            unmapped = (j == 7)                      # one frame with no video
            frows.append({"frame_id": fid, "capture_rel_ns": t,
                          "capture_utc_ns": started_ns + t,
                          "video_part_id": None if unmapped else f"part-{pi}",
                          "video_frame_index": None if unmapped else j,
                          "video_pts": None if unmapped else vt // 1000,
                          "video_time_ns": None if unmapped else vt,
                          "recording_status": "dropped" if unmapped else "stored",
                          "reason": None})
            status = "no_detection" if j % 50 == 3 else "detected"
            kps = None if status == "no_detection" else \
                [[100.0 + j, 200.0 + pi, 0.9], [110.0 + j, 210.0, 0.0 if j % 10 == 0 else 0.8]]
            krows.append(pqio.keypoint_row(fid, t, None if unmapped else vt, 0,
                                           status, kps, len(NAMES)))
        fw = pqio.write_chunk(frows, pqio.frames_schema({"part": pi}), dirs["frames"],
                              pi, "frames")
        kw = pqio.write_chunk(krows, pqio.keypoints_schema(len(NAMES), {"part": pi}),
                              dirs["analysis"], pi, "keypoints")
        fkey = obj("frames", fw["path"], fw["sha256"], fw["size_bytes"],
                   ("cameras", camera, "frames", os.path.basename(fw["path"])))
        kkey = obj("keypoints", kw["path"], kw["sha256"], kw["size_bytes"],
                   ("cameras", camera, "analysis", os.path.basename(kw["path"])))
        for kind, w, key, run in (("frames", fw, fkey, None),
                                  ("keypoints", kw, kkey, "analysis_1")):
            chunks.append({"id": f"{kind[0]}{pi}", "kind": kind, "part_index": pi,
                           "analysis_run_id": run, "start_rel_ns": start,
                           "end_rel_ns": end, "row_count": w["row_count"],
                           "state": "LOCAL_READY", "object_key": key,
                           "sha256": w["sha256"], "reason": None})

    dur = n_parts * PART_S * NS
    doc = {
        "schema_version": 1, "generated_utc": started.isoformat(),
        "experiment": {"experiment_id": experiment, "name": experiment.replace(
            "experiment_", ""), "subject_id": subject, "notes": None},
        "identity": dict(identity) if identity else None,
        "recording": {"recording_id": recording, "capture_status": capture_status,
                     "status_detail": None, "archive_status": "PENDING",
                     "complete": complete, "started_utc": started.isoformat(),
                     "started_utc_ns": str(started_ns),
                     "ended_utc_ns": str(started_ns + dur),
                     "ended_utc": (started + timedelta(seconds=dur / NS)).isoformat(),
                     "duration_ns": str(dur), "first_frame_id": 0,
                     "last_frame_id": n_parts * per_part - 1,
                     "frames_journalled": n_parts * per_part,
                     "results_journalled": n_parts * per_part},
        "camera": {"camera_id": camera, "width": 1280, "height": 720,
                   "nominal_fps": float(FPS), "timestamp_source": "host_receive",
                   "source_mode": "camera", "settings": {"focus": 40}},
        "analysis": {"analysis_run_id": "analysis_1", "model_name": "best.pt",
                     "model_hash": "abc123", "keypoint_names": NAMES,
                     "conf_threshold": 0.3, "primary_selection": "x",
                     "coordinate_convention": "original_image_pixels_top_left_xy",
                     "detection_status_counts": {}},
        "encoding": {}, "parts": parts, "chunks": chunks, "objects": objects,
        "gaps": {"frames_dropped": n_parts, "frames_encoder_error": 0,
                 "frames_stored": n_parts * (per_part - 1), "missing_result": 0,
                 "late_results": 0, "parts_failed": [], "queue_rejections": {},
                 "fatal": None},
        "events": [], "recorder": {"recorder_id": recorder_id},
    }
    written = manifest_mod.write(doc, rec_dir)
    doc["manifest_sha256"] = written["sha256"]
    return rec_dir, doc
