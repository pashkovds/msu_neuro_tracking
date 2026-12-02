"""Crash recovery (storage_protocol.md S5).

Run after any unclean exit. The governing assumption is that **the active tail
did not survive**. Everything else is checked, never assumed:

  * A part already `LOCAL_READY` is re-verified by hashing the file on disk. A
    sha mismatch demotes it rather than being ignored.
  * A part left `OPEN` or `CLOSED` still has its fragmented .mp4. Fragmented
    MP4 carries an index per fragment, so it decodes up to the last complete
    fragment - that video is real and worth salvaging. How much of the tail is
    missing is computed by comparing the decode against what the journal
    expected, and the difference is recorded as a gap, not smoothed over.
  * Parquet chunks are regenerated from the journal for every part that has
    none. The journal holds every frame and every result, so the tables are
    reproducible even though the process that was going to write them died.
  * The recording is published as `INTERRUPTED` with `complete=false`. It is
    never promoted to a clean terminal state just because it stopped.

A recording that already has a manifest is left alone: manifests are immutable,
and re-running recovery must be safe.
"""

import glob
import os

from . import chunks as chunk_builder
from . import encoding, manifest, metadata
from .journal import CLOSED, FAILED, Journal, LOCAL_READY, OPEN
from .layout import (ARCHIVE_ROOT, DEFAULT_RECORD_DIR, MANIFEST_NAME,
                     VIDEOTRACKING, adopt_tree, camera_dir,
                     configure_ownership, exists, legacy_video_fragment_name,
                     makedirs, record_root_of, recording_number,
                     video_fragment_name)


def find_recordings(root=None):
    """Every recording directory under the record root that has a journal.

    Sorted by session, then by recording NUMBER. The five-digit padding makes
    text order correct already; sorting on the number keeps it correct for a
    name that came from somewhere else and lacks it.
    """
    root = root or DEFAULT_RECORD_DIR
    # experiment_data/<arena>/<protocol>/<rat>/<session>/video_tracking/<recording>
    # Four wildcards for the registry levels, one for the recording. Built from
    # ARCHIVE_ROOT and VIDEOTRACKING so a change to the layout breaks the scan
    # loudly rather than silently finding nothing.
    pattern = os.path.join(root, ARCHIVE_ROOT, "*", "*", "*", "*",
                           VIDEOTRACKING, "*", "journal.sqlite")
    dirs = [os.path.dirname(p) for p in glob.glob(pattern)]
    return sorted(dirs, key=lambda d: (os.path.dirname(os.path.dirname(d)),
                                       recording_number(os.path.basename(d)) or 0,
                                       os.path.basename(d)))


def needs_recovery(rec_dir):
    """A recording with no manifest never reached a clean stop."""
    return not exists(os.path.join(rec_dir, MANIFEST_NAME))


def recover_recording(rec_dir, log=print, validate_decode=True):
    """Salvage one recording. Returns a report dict."""
    report = {"dir": rec_dir, "parts_verified": 0, "parts_salvaged": 0,
              "parts_failed": 0, "chunks_written": 0, "lost_tail_frames": 0,
              "manifest": None, "skipped": False}

    if not needs_recovery(rec_dir):
        report["skipped"] = True
        report["reason"] = "manifest already present - nothing to recover"
        return report

    journal = Journal(os.path.join(rec_dir, "journal.sqlite"))
    try:
        meta = journal.meta()
        camera_id = meta.get("camera_id")
        analysis_run_id = meta.get("analysis_run_id")
        keypoint_names = meta.get("keypoint_names") or []
        cam = camera_dir(rec_dir, camera_id)
        dirs = {"recording": rec_dir, "camera": cam,
                "video": os.path.join(cam, "video"),
                "frames": os.path.join(cam, "frames"),
                "analysis": os.path.join(cam, "analysis")}
        configure_ownership(record_root_of(rec_dir), log=log)
        for d in dirs.values():
            makedirs(d)
        ctx = {"experiment_id": meta.get("experiment_id"),
               "recording_id": meta.get("recording_id"),
               "camera_id": camera_id, "analysis_run_id": analysis_run_id,
               "source_width": meta.get("source_width"),
               "source_height": meta.get("source_height"),
               "nominal_fps": meta.get("nominal_fps"),
               "model_hash": meta.get("model_hash"),
               "model_name": meta.get("model_name"),
               "timestamp_source": meta.get("timestamp_source")}

        for part in journal.parts():
            idx = part["part_index"]
            if part["state"] == LOCAL_READY and part["path"]:
                # verify rather than trust: the rename may have been the thing
                # that did not survive
                if exists(part["path"]) and \
                        encoding.sha256_file(part["path"]) == part["sha256"]:
                    report["parts_verified"] += 1
                else:
                    journal.update_part(idx, state=FAILED,
                                        reason="file missing or sha256 mismatch "
                                               "at recovery")
                    journal.event("error", f"part {idx} failed sha verification")
                    report["parts_failed"] += 1
                continue

            if part["state"] in (OPEN, CLOSED):
                frag = os.path.join(dirs["video"], video_fragment_name(idx))
                if not exists(frag):
                    # interrupted before the vid_ naming existed
                    old = os.path.join(dirs["video"], legacy_video_fragment_name(idx))
                    frag = old if exists(old) else frag
                rows = journal.frames_for_part(idx)
                expected = sum(1 for r in rows if r["video_frame_index"] is not None)
                info = encoding.salvage(frag, dirs["video"], idx,
                                        expected_frames=expected)
                if info.get("state") == LOCAL_READY:
                    lost = info.get("lost_tail_frames", 0) or 0
                    report["parts_salvaged"] += 1
                    report["lost_tail_frames"] += lost
                    journal.update_part(
                        idx, state=LOCAL_READY, path=info["path"],
                        sha256=info["sha256"], size_bytes=info["size_bytes"],
                        frame_count=info.get("probe_frame_count"),
                        probe_frame_count=info.get("probe_frame_count"),
                        probe_duration_ns=info.get("probe_duration_ns"),
                        end_rel_ns=part["end_rel_ns"],
                        reason=f"salvaged after unclean exit; "
                               f"{lost} tail frame(s) not in the file")
                    offset, why = chunk_builder.pts_offset(
                        rows, (info.get("probe") or {}).get("pts"))
                    journal.update_part(idx, pts_offset=offset)
                    if offset is None:
                        journal.event("warning", f"part {idx}: {why}")
                    journal.event("warning",
                                  f"part {idx} salvaged, {lost} tail frames lost")
                    if lost:
                        _mark_lost_tail(journal, rows, info.get("probe_frame_count"))
                    log(f"[recover] part {idx} salvaged ({lost} tail frames lost)")
                else:
                    report["parts_failed"] += 1
                    journal.update_part(idx, state=FAILED,
                                        reason=info.get("reason"))
                    journal.event("error", f"part {idx} unsalvageable: "
                                           f"{info.get('reason')}")
                    log(f"[recover] part {idx} unsalvageable: {info.get('reason')}")

        # regenerate any chunk the dead process never got to write
        have = {(c["kind"], c["part_index"]) for c in journal.chunks()
                if c["state"] == LOCAL_READY}
        for part in journal.parts():
            idx = part["part_index"]
            if ("frames", idx) in have and ("keypoints", idx) in have:
                continue
            f_chunk, k_chunk, stats = chunk_builder.build_part_chunks(
                journal, idx, dirs, ctx, keypoint_names)
            if f_chunk:
                report["chunks_written"] += 2
                log(f"[recover] part {idx} chunks rebuilt: {stats}")

        doc = manifest.build(
            journal, rec_dir, capture_status="INTERRUPTED",
            status_detail="recovered after an unclean exit",
            extra={"recovery": report})
        # recovery never claims a clean recording, whatever the counters say
        doc["recording"]["complete"] = False
        written = manifest.write(doc, rec_dir)
        report["manifest"] = written["path"]
        report["complete"] = False
        # The session documents too, so a salvaged recording still appears in
        # its session's `recordings`. Leaving it out would make the session
        # claim fewer recordings than the archive actually holds - and the one
        # it omitted would be precisely the one that went wrong.
        if doc.get("identity"):
            meta = journal.meta()
            metadata.write_all(
                record_root_of(rec_dir), doc["identity"],
                camera={"width": meta.get("source_width"),
                        "height": meta.get("source_height"),
                        "fps": meta.get("nominal_fps")},
                tracking={"model_name": meta.get("model_name"),
                          "yolo_conf": meta.get("conf_threshold"),
                          "vis_min": meta.get("vis_min")},
                recording_id=meta.get("recording_id"),
                arena=meta.get("arena"), log=log,
                protocol_snapshot=meta.get("protocol_snapshot", metadata.PROTOCOL_UNSET),
                smart_target_selection=meta.get("smart_target_selection", False))
        # a salvaged recording is no use if the host cannot open it either
        adopt_tree(rec_dir)
        log(f"[recover] {rec_dir}: {os.path.basename(written['path'])}")
        return report
    finally:
        journal.close()


def _mark_lost_tail(journal, rows, decoded_frames):
    """Frames the journal mapped into the part that the file does not contain."""
    if decoded_frames is None:
        return
    mapped = sorted((r for r in rows if r["video_frame_index"] is not None),
                    key=lambda r: r["video_frame_index"])
    for row in mapped[int(decoded_frames):]:
        journal.add_frame(row["frame_id"], row["capture_rel_ns"],
                          row["capture_utc_ns"], "dropped",
                          part_index=row["part_index"],
                          reason="lost in the unwritten tail of an interrupted part")
    journal.flush()


def recover_all(root=None, log=print):
    reports = []
    for rec_dir in find_recordings(root):
        reports.append(recover_recording(rec_dir, log=log))
    return reports
