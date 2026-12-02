"""Closing a part: join results to frames by frame_id, then write both chunks.

Association is by **frame_id**, never by arrival order (storage_protocol.md S4).
Arrival order appears to work right up until inference is slow, batched, or
retried on one frame - and then every row is silently off by a frame or two,
which is far worse than a missing row because nothing about it looks wrong.

Closure waits a grace interval after the last frame of a part before it joins.
Inference runs behind capture, so at the instant a part rotates, the results
for its final frames are still in flight. Without the grace they would be
recorded as `missing_result` and the real result would arrive a moment later
with nowhere to go.

A result that arrives *after* closure is journalled as `late` and reported. It
never rewrites the published chunk: those bytes are immutable and already
hashed. Re-joining it is a job for a future analysis recording, which gets a new
analysis_run_id and its own objects (S7).
"""

import os

from . import parquet_io as pqio
from .journal import DROPPED, LOCAL_READY, STORED


def pts_offset(frames, probe_pts):
    """How far the file's presentation timestamps sit from the journal's.

    The encoder is handed pts = video_time_ns // 1000 for every frame, but
    libx264 with B-frames shifts every output timestamp by its reorder delay
    (0.1-0.15 s at 15 fps, different per part under a variable frame rate),
    so the file presents frame N at a later time than the journal recorded.
    A viewer that matches keypoints to the displayed frame by timestamp would
    then draw a frame or two late. S6 asks for the stored mapping to be
    reconciled with the actual presentation timestamps; this measures it.

    Returns (offset, reason): offset in time_base units when every decoded
    timestamp differs from the journal's by the same amount (0 without
    B-frames), else None with the reason. A salvaged part may have lost its
    tail, so only the frames the file still holds are compared.
    """
    stored = sorted(f["video_pts"] for f in frames if f.get("video_pts") is not None)
    decoded = list(probe_pts or [])
    if not stored or not decoded:
        return None, "no decoded timestamps to reconcile against"
    if len(decoded) > len(stored):
        return None, (f"the file presents {len(decoded)} frames, the journal "
                      f"encoded {len(stored)}")
    diffs = {d - s for d, s in zip(decoded, stored)}
    if len(diffs) != 1:
        return None, (f"presentation timestamps differ from the journal's by "
                      f"varying amounts ({min(diffs)}..{max(diffs)} units)")
    return diffs.pop(), None


def build_part_chunks(journal, part_index, dirs, ctx, keypoint_names):
    """Write the frames + keypoints Parquet chunks for one closed part.

    `ctx` carries the provenance every chunk must embed: experiment/recording/
    camera/analysis ids, source dimensions, model hash.
    Returns (frames_chunk, keypoints_chunk, stats).
    """
    k = len(keypoint_names)
    frames = journal.frames_for_part(part_index)
    if not frames:
        return None, None, {"frames": 0, "keypoints": 0, "missing_result": 0}

    frame_ids = [f["frame_id"] for f in frames]
    results = journal.results_for_frames(frame_ids)

    # Stored video times are the file's presentation times (see pts_offset):
    # the measured encoder shift is applied here, once, so every reader of the
    # chunks - export, API, viewer - gets timestamps that match the video.
    part = journal.part(part_index) or {}
    shift = part.get("pts_offset") or 0
    if shift:
        tb_ns = 1_000_000_000 * (part.get("time_base_num") or 1) // (part.get("time_base_den") or 1_000_000)
        frames = [dict(f, video_pts=f["video_pts"] + shift,
                       video_time_ns=f["video_time_ns"] + shift * tb_ns)
                  if f.get("video_pts") is not None else f for f in frames]

    meta = pqio.chunk_metadata(
        experiment_id=ctx["experiment_id"], recording_id=ctx["recording_id"],
        camera_id=ctx["camera_id"], analysis_run_id=ctx["analysis_run_id"],
        part_index=part_index,
        keypoint_names=keypoint_names,
        source_width=ctx["source_width"], source_height=ctx["source_height"],
        model_hash=ctx.get("model_hash"), model_path=ctx.get("model_name"),
        timestamp_source=ctx.get("timestamp_source"),
        # How track 0 was chosen when the model offered more than one
        # animal. Without it, a reader cannot tell an arena that held one
        # rat from one where the runners-up were ranked away.
        primary_selection=ctx.get("primary_selection"),
        nominal_fps=ctx.get("nominal_fps"))

    # ---------------------------------------------------------- frames chunk
    frame_rows = [{
        "frame_id": f["frame_id"],
        "capture_rel_ns": f["capture_rel_ns"],
        "capture_utc_ns": f["capture_utc_ns"],
        "video_part_id": f["video_part_id"],
        "video_frame_index": f["video_frame_index"],
        "video_pts": f["video_pts"],
        "video_time_ns": f["video_time_ns"],
        "recording_status": f["recording_status"],
        "reason": f["reason"],
    } for f in frames]
    frame_rows.sort(key=pqio.sort_key)

    # -------------------------------------------------------- keypoints chunk
    kp_rows = []
    missing = 0
    for f in frames:
        fid = f["frame_id"]
        vt = f["video_time_ns"]
        rel = f["capture_rel_ns"]
        res = results.get(fid)
        if res is None:
            # No result ever arrived for a frame we definitely captured. That
            # is a fact about the pipeline, not about the animal, and it gets
            # its own status so nobody can mistake it for "the rat was absent".
            missing += 1
            kp_rows.append(pqio.keypoint_row(fid, rel, vt, 0,
                                             pqio.MISSING_RESULT, None, k))
            continue
        objects = _objects(res)
        if not objects:
            # no_detection / inference_error / skipped: one row, no coordinates
            kp_rows.append(pqio.keypoint_row(fid, rel, vt, 0,
                                             res["detection_status"], None, k))
            continue
        for track_id, obj in enumerate(objects):
            kp_rows.append(pqio.keypoint_row(
                fid, rel, vt, track_id, res["detection_status"],
                obj.get("keypoints_px"), k))
    kp_rows.sort(key=pqio.sort_key)

    span = _span(frames, journal.part(part_index))
    frames_chunk = pqio.write_chunk(
        frame_rows, pqio.frames_schema(meta), dirs["frames"], part_index,
        pqio.FRAMES_KIND)
    kp_chunk = pqio.write_chunk(
        kp_rows, pqio.keypoints_schema(k, meta), dirs["analysis"], part_index,
        pqio.KEYPOINTS_KIND)

    # Chunk ids are derived, not random: `frames_00007` says what the row
    # describes, and re-running closure for a part - which recovery does -
    # lands on the same id and replaces the row instead of leaving a second
    # one behind under a fresh uuid. The keypoints id carries its analysis
    # run because a later re-analysis (S7) writes its own chunk for the same
    # part, and the two must not share a primary key.
    journal.record_chunk(f"{pqio.FRAMES_KIND}_{part_index:05d}",
                         pqio.FRAMES_KIND, part_index, None,
                         LOCAL_READY, start_rel_ns=span[0], end_rel_ns=span[1],
                         **_chunk_fields(frames_chunk))
    run = ctx["analysis_run_id"]
    journal.record_chunk(f"{run}_{pqio.KEYPOINTS_KIND}_{part_index:05d}",
                         pqio.KEYPOINTS_KIND, part_index, run, LOCAL_READY,
                         start_rel_ns=span[0], end_rel_ns=span[1],
                         **_chunk_fields(kp_chunk))

    stats = {"frames": len(frame_rows), "keypoints": len(kp_rows),
             "missing_result": missing,
             "dropped": sum(1 for f in frames if f["recording_status"] == DROPPED),
             "stored": sum(1 for f in frames if f["recording_status"] == STORED)}
    return frames_chunk, kp_chunk, stats


def _objects(res):
    import json
    try:
        return json.loads(res["objects"]) or []
    except (ValueError, TypeError):
        return []


def _chunk_fields(chunk):
    return {"path": chunk["path"], "sha256": chunk["sha256"],
            "size_bytes": chunk["size_bytes"], "row_count": chunk["row_count"]}


def _span(frames, part=None):
    """Chunk time range: from the part's first frame to its exclusive end.

    Taken from the part row wherever possible so the chunk covers EXACTLY the
    same interval as the video it describes. A query for 14:32-14:35 then hits
    one video part and one chunk pair; if the two disagreed by even one frame
    interval, a timestamp in the seam would select a chunk whose video is not
    there, or video whose keypoints are in the neighbouring file.

    Falls back to the frames themselves when the part row has no end yet, which
    is the case during recovery of a part that was never closed.
    """
    rels = [f["capture_rel_ns"] for f in frames]
    start = min(rels)
    end = max(rels) + 1
    if part:
        if part.get("start_rel_ns") is not None:
            start = min(start, part["start_rel_ns"])
        if part.get("end_rel_ns") is not None:
            end = max(end, part["end_rel_ns"])
    return start, end


def relpath(path, root):
    try:
        return os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return path
