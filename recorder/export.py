"""Bulk export: a recording, or a window of one, into a plain folder.

    python -m recorder export experiment_openfield-7 --kinds keypoints --format csv

This is the workflow the lab actually has - whole-session keypoints in one file
for analysis - which S8's 120 s overlay cap is deliberately wrong for. The
archive web UI runs this same function through the API. API video exports use
video_mode=merged by default; the CLI keeps original parts. Explicitly equal
selections write equal outputs.

Output, one folder per selection:

    exports/<session>/<rig>/<recording>/<camera>[_<from>-<to>]/
        video/vid_00000.mp4 ...        whole parts, byte-identical to the archive
        video/video.mp4               instead, for video_mode=merged
        keypoints.parquet | .csv       every overlapping chunk, merged, trimmed
        frames.parquet    | .csv       to [from, to)
        export.json                    the selection, and the sha256 of every file

The window suffix appears only for a partial window, so two different windows
of one recording never overwrite each other's merged files.

Resumable by hash. Every source object is fetched to its final name only after
its sha256 matches the manifest; a rerun finds it there, re-hashes it, and
skips the transfer. Video parts are the expensive objects and they are output
files directly for original-part exports. Merged exports stage video parts
alongside Parquet chunks in `.sources/`, keeping them for retry if encoding
fails and removing them once the final outputs are written.

Nothing here decides *what* to fetch - that is `retrieval.plan`, the same
function behind the panel's size estimate.
"""

import csv
import hashlib
import json
import os
import shutil

from . import retrieval as rt
from .layout import long_path, safe_id

EXPORT_SCHEMA_VERSION = 1


def default_export_dir():
    return os.environ.get("EXPORT_DIR", "").strip() or \
        os.path.join(os.getcwd(), "exports")


def output_dir(out_root, p):
    rec, sel = p["recording"], p["selection"]
    cam = safe_id(p["camera"]["camera_id"], "camera_id")
    cov, win = p["coverage"], p["window"]
    if (win["from_ns"], win["to_ns"]) != (cov["start_ns"], cov["end_ns"]):
        cam += "_" + _stamp(win["from_ns"]) + "-" + _stamp(win["to_ns"])
    if "video" in sel["kinds"] and sel.get("video_mode") == "merged":
        cam += "_merged" + ("_controller" if sel.get("controller_overlay") else "")
        if sel.get("keypoints_overlay"):
            cam += "_keypoints_" + safe_id(sel["analysis_run_id"], "analysis_run_id")
    return os.path.join(out_root, safe_id(rec["experiment_id"], "experiment_id"),
                        safe_id(rec["recorder_id"] or "local", "recorder_id"),
                        safe_id(sel["recording_id"], "recording_id"), cam)


def _stamp(ns):
    """00:01:30.250 -> 000130.250 : sortable and legal in any filename."""
    return rt.fmt_hms(ns).replace(":", "")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _copy_verified(src, dest, sha256, progress):
    tmp = dest + ".part"
    h = hashlib.sha256()
    with open(long_path(src), "rb") as fin, open(long_path(tmp), "wb") as fout:
        for block in iter(lambda: fin.read(1 << 20), b""):
            fout.write(block)
            h.update(block)
            progress(len(block))
    if h.hexdigest() != sha256:
        os.unlink(long_path(tmp))
        raise rt.ArchiveInconsistent(f"{src} no longer hashes to the manifest's "
                                     f"sha256 - the local copy is damaged")
    os.replace(long_path(tmp), long_path(dest))


def run_export(catalog, selection, out_root=None, store=None, progress=None,
               log=print, p=None):
    """Plan, fetch, merge, describe. Returns a summary dict.

    `progress(state)` receives {objects_done, objects_total, bytes_done,
    bytes_total, phase} as work happens. Raises `retrieval.RetrievalError`
    subclasses, whose `.status` is the S8 code for the failure.
    """
    from s3_routines import s3_store
    p = p or rt.plan(catalog, selection)
    merged = "video" in p["selection"]["kinds"] and p["selection"].get("video_mode") == "merged"
    out_root = out_root or default_export_dir()
    out = output_dir(out_root, p)
    staging = os.path.join(out, ".sources")
    os.makedirs(long_path(staging), exist_ok=True)
    if "video" in p["selection"]["kinds"]:
        os.makedirs(long_path(os.path.join(out, "video")), exist_ok=True)

    state = {"objects_done": 0, "objects_total": p["objects_total"],
             "bytes_done": 0, "bytes_total": p["bytes_total"],
             "resumed": 0, "phase": "fetching", "path": out}

    def tick(n=0):
        state["bytes_done"] += n
        if progress:
            progress(dict(state))

    tick()
    fetched = {}
    for item in p["items"]:
        if item["kind"] == "video":
            dest = os.path.join(staging if merged else os.path.join(out, "video"),
                                f"vid_{item['part_index']:05d}.mp4")
        else:
            dest = os.path.join(staging,
                                f"{item['kind']}_{item['part_index']:05d}.parquet")
        if os.path.exists(long_path(dest)) and _sha256_file(dest) == item["sha256"]:
            state["resumed"] += 1
            state["bytes_done"] += item["size_bytes"]
        elif item["source"] == "local":
            _copy_verified(item["local_path"], dest, item["sha256"], tick)
        else:
            if store is None:
                raise rt.ArchiveUnavailable(
                    f"{item['object_key']} is only in the bucket, and no bucket is "
                    f"configured here (S3_BUCKET)")
            try:
                store.download_to(item["object_key"], dest, item["sha256"],
                                  item["size_bytes"], progress=tick)
            except s3_store.ObjectMissing as e:
                raise rt.ArchiveInconsistent(f"archive inconsistent: {e}")
            except s3_store.IntegrityError as e:
                raise rt.ArchiveInconsistent(f"archive inconsistent: {e}")
            except s3_store.S3ConfigError as e:
                raise rt.ArchiveUnavailable(
                    f"the bucket refused this service's credentials: {e}")
            except s3_store.S3Error as e:
                raise rt.ArchiveUnavailable(
                    f"archive temporarily unreachable ({e}) - run the export "
                    f"again to resume; finished files are kept")
        fetched[(item["kind"], item["part_index"])] = dest
        state["objects_done"] += 1
        tick()

    state["phase"] = "writing"
    tick()
    files = []
    for item in p["items"]:
        if item["kind"] == "video" and not merged:
            files.append({"path": f"video/vid_{item['part_index']:05d}.mp4",
                          "kind": "video", "sha256": item["sha256"],
                          "size_bytes": item["size_bytes"],
                          "part_index": item["part_index"],
                          "part_start_ns": str(item["start_ns"]),
                          "part_end_ns": str(item["end_ns"])})
    if merged:
        from .video_export import write_video
        state["phase"] = "encoding"
        tick()
        dest = os.path.join(out, "video", "video.mp4")
        info = write_video(catalog, p, fetched, dest, store=store, progress=tick)
        files.append({"path": "video/video.mp4", "kind": "video",
                      "sha256": _sha256_file(dest),
                      "size_bytes": os.path.getsize(long_path(dest)), **info})
        state["phase"] = "writing"
        tick()
    fmt = p["selection"]["format"]
    for kind in rt.TABLE_KINDS:
        if kind not in p["selection"]["kinds"]:
            continue
        sources = [fetched[(i["kind"], i["part_index"])] for i in p["items"]
                   if i["kind"] == kind]
        dest = os.path.join(out, f"{kind}.{fmt}")
        rows = _write_table(kind, sources, dest, fmt, p)
        files.append({"path": f"{kind}.{fmt}", "kind": kind,
                      "sha256": _sha256_file(dest),
                      "size_bytes": os.path.getsize(long_path(dest)),
                      "rows": rows,
                      "parts": [i["part_index"] for i in p["items"]
                                if i["kind"] == kind]})

    doc = describe(p, files)
    body = json.dumps(doc, indent=2, sort_keys=True).encode("utf-8")
    tmp = os.path.join(out, "export.json.tmp")
    with open(long_path(tmp), "wb") as f:
        f.write(body)
    os.replace(long_path(tmp), long_path(os.path.join(out, "export.json")))
    shutil.rmtree(long_path(staging), ignore_errors=True)

    state["phase"] = "done"
    tick()
    log(f"[export] {p['recording']['experiment_id']}/{p['selection']['recording_id']} "
        f"-> {out} ({len(files)} file(s), {rt.human_bytes(p['bytes_total'])} "
        f"transferred, {state['resumed']} already present)")
    return {"path": out, "files": files, "bytes_total": p["bytes_total"],
            "objects_total": p["objects_total"], "resumed": state["resumed"],
            "missing": p["missing"]}


def describe(p, files):
    """export.json. Deterministic apart from nothing: no wall-clock stamp, so
    the same selection exported twice describes itself identically."""
    sel, win, cov = p["selection"], p["window"], p["coverage"]
    return {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "selection": {
            "experiment_id": sel["experiment_id"], "recording_id": sel["recording_id"],
            "recorder_id": sel["recorder_id"], "camera_id": sel["camera_id"],
            "analysis_run_id": sel["analysis_run_id"], "kinds": sel["kinds"],
            "format": sel["format"],
            "video_mode": sel.get("video_mode", "parts"),
            "controller_overlay": sel.get("controller_overlay", False),
            "keypoints_overlay": sel.get("keypoints_overlay", False),
            "from_ns": str(win["from_ns"]), "to_ns": str(win["to_ns"]),
            "from": rt.fmt_hms(win["from_ns"]), "to": rt.fmt_hms(win["to_ns"]),
        },
        "time_axis": ("nanoseconds since capture started (capture_rel_ns); "
                     "tables and merged video are trimmed to [from_ns, to_ns); "
                     "merged video starts at zero, available parts concatenated, gaps omitted"
                     if sel.get("video_mode") == "merged" else
                     "nanoseconds since capture started (capture_rel_ns); "
                     "tables are trimmed to [from_ns, to_ns), video parts are "
                     "whole and each lists its own start"),
        "coverage": {"start_ns": str(cov["start_ns"]), "end_ns": str(cov["end_ns"])},
        "recording": {k: p["recording"][k] for k in (
            "experiment_id", "experiment_name", "subject_id", "recording_id",
            "recorder_id", "archive_status", "capture_status", "complete",
            "started_at", "gaps")} | {"duration_ns": str(p["recording"]["duration_ns"])},
        "camera": p["camera"],
        "analysis": p["analysis"],
        "parts_without_data": p["missing"],
        "video_timing": {
            "note": "video_time_ns + presentation_offset_ns = the frame's timestamp in its "
                    "MP4 part, unless presentation_offset_applied is true (then it already "
                    "is). null offset: not measured - run `recorder probe-offsets`",
            "parts": {str(k): v for k, v in sorted(p.get("video_timing", {}).items())},
        },
        "sources": [{"object_key": i["object_key"], "kind": i["kind"],
                     "sha256": i["sha256"], "size_bytes": i["size_bytes"]}
                    for i in p["items"]],
        "bytes_transferred": p["bytes_total"],
        "files": files,
    }


def _write_table(kind, sources, dest, fmt, p):
    from . import parquet_io as pqio
    pa, pq = pqio.pa(), pqio.pq()
    lo, hi = p["window"]["from_ns"], p["window"]["to_ns"]
    tables = []
    for path in sources:
        with open(long_path(path), "rb") as f:
            t = pq.read_table(f)
        tables.append(t.replace_schema_metadata(None))
    if tables:
        table = pa.concat_tables(tables)
    else:
        names = (p["analysis"] or {}).get("keypoint_names") or ["kp"]
        table = (pqio.keypoints_schema(len(names)) if kind == "keypoints"
                 else pqio.frames_schema()).empty_table()
    import pyarrow.compute as pc
    mask = pc.and_(pc.greater_equal(table["capture_rel_ns"], lo),
                   pc.less(table["capture_rel_ns"], hi))
    table = table.filter(mask)
    # S6 order: capture time, then frame, then track. Parts are already in
    # order, but a window that spans a part boundary must not depend on it.
    sort = [("capture_rel_ns", "ascending"), ("frame_id", "ascending")]
    if "track_id" in table.column_names:
        sort.append(("track_id", "ascending"))
    table = table.take(pc.sort_indices(table, sort_keys=sort))

    meta = {"schema_version": str(EXPORT_SCHEMA_VERSION), "kind": kind,
            "experiment_id": p["recording"]["experiment_id"],
            "recording_id": p["selection"]["recording_id"],
            "recorder_id": p["selection"]["recorder_id"] or "",
            "camera_id": p["camera"]["camera_id"],
            "from_ns": str(lo), "to_ns": str(hi),
            "coordinate_convention": "original_image_pixels_top_left_xy"}
    if kind == "keypoints" and p["analysis"]:
        meta["analysis_run_id"] = p["analysis"]["analysis_run_id"]
        meta["keypoint_names"] = json.dumps(p["analysis"]["keypoint_names"])
        meta["source_width"] = str(p["camera"]["width"])
        meta["source_height"] = str(p["camera"]["height"])

    tmp = dest + ".tmp"
    if fmt == "parquet":
        table = table.replace_schema_metadata(meta)
        with open(long_path(tmp), "wb") as f:
            pq.write_table(table, f, compression="zstd", version="2.6")
    else:
        _write_csv(kind, table, tmp, p)
    os.replace(long_path(tmp), long_path(dest))
    return table.num_rows


def _write_csv(kind, table, path, p):
    """Flat CSV: one column per keypoint coordinate, nulls as empty cells.

    Empty, never 0 - the parquet_io docstring explains why a zero coordinate
    is the most dangerous value in this pipeline, and CSV is exactly where a
    careless writer would turn None into one.
    """
    rows = table.to_pylist()
    with open(long_path(path), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        if kind == "frames":
            cols = table.column_names
            w.writerow(cols)
            for r in rows:
                w.writerow(["" if r[c] is None else r[c] for c in cols])
            return
        names = (p["analysis"] or {}).get("keypoint_names") or []
        k = len(rows[0]["x"]) if rows and rows[0]["x"] is not None else len(names)
        names = list(names) + [f"kp{i}" for i in range(len(names), k)]
        head = ["frame_id", "capture_rel_ns", "video_time_ns", "track_id",
                "detection_status"]
        for n in names[:k]:
            head += [f"{n}_x", f"{n}_y", f"{n}_confidence", f"{n}_valid"]
        w.writerow(head)
        for r in rows:
            line = ["" if r[c] is None else r[c] for c in head[:5]]
            for i in range(k):
                for col in ("x", "y", "confidence", "valid"):
                    vals = r.get(col)
                    v = None if vals is None or i >= len(vals) else vals[i]
                    if isinstance(v, float) and v != v:
                        v = None
                    if v is None:
                        line.append("")
                    elif isinstance(v, bool):
                        line.append(int(v))
                    else:
                        # float32 carries ~7 significant digits; printing the
                        # float64 expansion would write 0.8999999761581421
                        line.append(repr(float(format(v, ".7g"))))
            w.writerow(line)
