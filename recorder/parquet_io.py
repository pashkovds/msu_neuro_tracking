"""Parquet chunks: the `frames` and `keypoints` tables of storage_protocol.md S6.

One pair of chunks per video part, so a chunk's time range is exactly a part's
time range and a reader that wants 14:32-14:35 can pick the two objects it
needs without scanning anything.

The single most important rule in this file is about missing data.

A frame where the model found nothing, a frame whose result never arrived, and
a frame where inference raised are three *different* facts, and all three are
written as rows - never omitted, never merged. Their coordinates are stored as
NULL elements, never as 0.0. A zero would land at the top-left corner of the
arena and read downstream as a real observation: `df.fillna(0)` is how a
missing nose becomes a rat that teleported into the corner 400 times.

Coordinates are original-image pixels, top-left origin, x right, y down (S6).
They are tapped before the server normalises them for the wire, because
normalised coordinates lose their meaning the moment anyone crops or rescales.
"""

import hashlib
import json
import os

_pa = None
_pq = None

SCHEMA_VERSION = 1

FRAMES_KIND = "frames"
KEYPOINTS_KIND = "keypoints"

# detection_status that only closure can assign (S4): no result ever arrived
MISSING_RESULT = "missing_result"


def pa():
    global _pa, _pq
    if _pa is None:
        import pyarrow as _p
        import pyarrow.parquet as _q
        _pa, _pq = _p, _q
    return _pa


def pq():
    pa()
    return _pq


def frames_schema(metadata=None):
    p = pa()
    return p.schema([
        p.field("frame_id", p.int64(), nullable=False),
        p.field("capture_rel_ns", p.int64(), nullable=False),
        p.field("capture_utc_ns", p.int64(), nullable=False),
        p.field("video_part_id", p.string()),
        p.field("video_frame_index", p.int64()),
        p.field("video_pts", p.int64()),
        p.field("video_time_ns", p.int64()),
        p.field("recording_status", p.string(), nullable=False),
        p.field("reason", p.string()),
    ], metadata=_encode_meta(metadata))


def keypoints_schema(k, metadata=None):
    p = pa()
    if k < 1:
        raise ValueError("keypoint count must be >= 1")
    return p.schema([
        p.field("frame_id", p.int64(), nullable=False),
        p.field("capture_rel_ns", p.int64(), nullable=False),
        p.field("video_time_ns", p.int64()),
        p.field("track_id", p.int32(), nullable=False),
        p.field("detection_status", p.string(), nullable=False),
        p.field("x", p.list_(p.float32(), k)),
        p.field("y", p.list_(p.float32(), k)),
        p.field("confidence", p.list_(p.float32(), k)),
        p.field("valid", p.list_(p.bool_(), k)),
    ], metadata=_encode_meta(metadata))


def _encode_meta(metadata):
    if not metadata:
        return None
    out = {}
    for key, value in metadata.items():
        if isinstance(value, (str, bytes)):
            raw = value
        else:
            raw = json.dumps(value, separators=(",", ":"))
        out[str(key).encode()] = raw if isinstance(raw, bytes) else raw.encode()
    return out


def chunk_metadata(**kw):
    """The provenance block S6 requires on every chunk."""
    base = {"schema_version": SCHEMA_VERSION,
            "coordinate_convention": "original_image_pixels_top_left_xy",
            "time_base_num": 1, "time_base_den": 1_000_000}
    base.update(kw)
    return base


# ------------------------------------------------------------------ row building

def sort_key(row):
    """S6: sort by mapped video time, then frame, then track.

    Rows with no video mapping are retained (they are still observations) but
    sorted last, because they cannot be drawn on a playback timeline.
    """
    vt = row.get("video_time_ns")
    return (1, 0, row.get("frame_id") or 0, row.get("track_id") or 0) \
        if vt is None else (0, vt, row.get("frame_id") or 0, row.get("track_id") or 0)


def keypoint_row(frame_id, capture_rel_ns, video_time_ns, track_id,
                 detection_status, keypoints_px, k):
    """One keypoints row. `keypoints_px` is [[x_px, y_px, conf], ...] or None.

    A point with confidence <= 0 is stored as NULL, not as (0, 0). The model
    emits exactly that for an occluded joint, and it is the single most
    dangerous value in the whole pipeline to store literally.
    """
    xs = [None] * k
    ys = [None] * k
    cs = [None] * k
    valid = [False] * k
    for i in range(min(k, len(keypoints_px or ()))):
        x, y, conf = keypoints_px[i][0], keypoints_px[i][1], keypoints_px[i][2]
        if conf is None or conf <= 0.0:
            cs[i] = 0.0 if conf is not None else None
            continue
        xs[i], ys[i], cs[i], valid[i] = float(x), float(y), float(conf), True
    return {"frame_id": int(frame_id), "capture_rel_ns": int(capture_rel_ns),
            "video_time_ns": None if video_time_ns is None else int(video_time_ns),
            "track_id": int(track_id), "detection_status": detection_status,
            "x": xs, "y": ys, "confidence": cs, "valid": valid}


# ---------------------------------------------------------------------- writing

def write_chunk(rows, schema, out_dir, part_index, kind):
    """Write .tmp -> validate -> fsync -> rename to {kind}_{part}.parquet.

    The name says what the file is and which part it covers, and nothing
    else. The sha256 lives in the manifest instead of in the name: there is
    exactly one chunk per (kind, part) in a recording, so the part index
    already identifies it, and a name a person can type is worth more than a
    name that doubles as a checksum. `recorder-cli verify` re-hashes against
    the manifest, which is the check that actually gets run.

    The index keeps its zero padding so a lexical listing - `ls`, and more
    importantly an S3 ListObjects response - comes back in part order.
    Without it part 10 sorts before part 2.
    """
    from .layout import atomic_publish, fsync_dir, getsize, long_path, makedirs

    p = pa()
    q = pq()
    makedirs(out_dir)
    columns = {field.name: [r.get(field.name) for r in rows] for field in schema}
    table = p.Table.from_pydict(columns, schema=schema)

    stem = f"{kind}_{part_index:05d}"
    tmp = os.path.join(out_dir, stem + ".parquet.tmp")
    # One row group per chunk: chunks are already bounded by the part duration,
    # so splitting them again would only cost reads. S6's 8-32 MiB guidance is
    # satisfied by the chunking, not by row-group subdivision.
    # Write through a Python file object rather than letting pyarrow open the
    # path itself: pyarrow's filesystem layer does not understand the
    # Windows long-path prefix, and these paths routinely exceed MAX_PATH.
    with open(long_path(tmp), "wb") as sink:
        q.write_table(table, sink, compression="zstd",
                      row_group_size=max(1, table.num_rows), version="2.6")

    # validate the bytes we are about to publish, not the table we held
    with open(long_path(tmp), "rb") as fh:
        meta = q.read_metadata(fh)
    if meta.num_rows != table.num_rows:
        os.unlink(long_path(tmp))
        raise IOError(f"{kind} chunk {part_index}: wrote {table.num_rows} rows, "
                      f"file reports {meta.num_rows}")
    with open(long_path(tmp), "rb") as fh:
        written_schema = q.read_schema(fh)
    if [f.name for f in written_schema] != [f.name for f in schema]:
        os.unlink(long_path(tmp))
        raise IOError(f"{kind} chunk {part_index}: schema changed on write")

    digest = _sha256(tmp)
    # Rewriting a part - recovery rebuilding a chunk that was never
    # published - now replaces the previous file rather than leaving a
    # second copy under a different hash-name. atomic_publish is
    # os.replace, so the swap is still atomic.
    final = os.path.join(out_dir, stem + ".parquet")
    atomic_publish(tmp, final)
    fsync_dir(out_dir)
    return {"kind": kind, "part_index": part_index, "path": final,
            "sha256": digest, "size_bytes": getsize(final),
            "row_count": table.num_rows}


def _sha256(path, chunk=1 << 20):
    from .layout import long_path
    h = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def read_chunk(path):
    """Convenience for the CLI and the tests."""
    from .layout import long_path
    with open(long_path(path), "rb") as fh:
        return pq().read_table(fh)
