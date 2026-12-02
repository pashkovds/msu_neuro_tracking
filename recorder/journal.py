"""The local write-ahead journal: SQLite, one file per recording.

Everything the recorder learns is written here FIRST, while the experiment is
still running. The Parquet chunks and the manifest are then derived from it.
That ordering is the whole point of storage_protocol.md S5: if the process dies
mid-part, the journal still knows every frame that was captured, which part it
went into, and where the encoder had got to - so recovery can rebuild the
metadata instead of guessing.

Two rules this module exists to enforce:

  * Commits happen on a worker thread, never on the capture thread and never
    inside an asyncio loop (S5). Capture hands over packets and returns.
  * `synchronous=FULL` in WAL mode. The default (NORMAL) lets a commit be
    acknowledged before it reaches the disk, which is fine for a cache and
    wrong for the only record of an experiment that cannot be re-run.

Rows are batched for ~1 s before committing. A commit per frame at 30 fps is
30 fsyncs a second for no benefit: losing the last second of *metadata* after a
power cut is recoverable (the frames are in the journal's own WAL or simply
absent, and either way recovery reports the gap), while the fsync storm is not
free on the same disk the video is being written to.
"""

import json
import os
import sqlite3
import threading
import time

SCHEMA_VERSION = 1

# part / chunk lifecycle. LOCAL_READY is the S5 handoff state: validated,
# fsynced and renamed into place. Stage 4's uploader starts from there.
OPEN = "OPEN"
CLOSED = "CLOSED"
LOCAL_READY = "LOCAL_READY"
FAILED = "FAILED"

# per-frame recording_status, storage_protocol.md S6
STORED = "stored"
DROPPED = "dropped"
ENCODER_ERROR = "encoder_error"

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS frames (
    frame_id          INTEGER PRIMARY KEY,
    capture_rel_ns    INTEGER NOT NULL,
    capture_utc_ns    INTEGER NOT NULL,
    part_index        INTEGER,
    video_part_id     TEXT,
    video_frame_index INTEGER,
    video_pts         INTEGER,
    video_time_ns     INTEGER,
    recording_status  TEXT NOT NULL,
    reason            TEXT
);
CREATE INDEX IF NOT EXISTS ix_frames_part ON frames(part_index);
CREATE TABLE IF NOT EXISTS results (
    frame_id         INTEGER PRIMARY KEY,
    capture_rel_ns   INTEGER NOT NULL,
    detection_status TEXT NOT NULL,
    infer_ms         REAL,
    objects          TEXT NOT NULL,
    late             INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS parts (
    part_index        INTEGER PRIMARY KEY,
    video_part_id     TEXT NOT NULL,
    state             TEXT NOT NULL,
    path              TEXT,
    sha256            TEXT,
    size_bytes        INTEGER,
    start_rel_ns      INTEGER,
    end_rel_ns        INTEGER,
    first_frame_id    INTEGER,
    last_frame_id     INTEGER,
    frame_count       INTEGER,
    probe_frame_count INTEGER,
    probe_duration_ns INTEGER,
    time_base_num     INTEGER,
    time_base_den     INTEGER,
    pts_offset        INTEGER,
    reason            TEXT
);
CREATE TABLE IF NOT EXISTS chunks (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    part_index      INTEGER,
    analysis_run_id TEXT,
    path            TEXT,
    sha256          TEXT,
    size_bytes      INTEGER,
    start_rel_ns    INTEGER,
    end_rel_ns      INTEGER,
    row_count       INTEGER,
    state           TEXT NOT NULL,
    reason          TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_chunk_kind_part
    ON chunks(kind, part_index, IFNULL(analysis_run_id, ''));
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    utc_ns  INTEGER,
    rel_ns  INTEGER,
    level   TEXT,
    message TEXT
);
"""


class Journal:
    """One SQLite file per recording. Thread-safe; batched commits."""

    def __init__(self, path, batch_seconds=1.0, batch_rows=200):
        self.path = path
        self._batch_seconds = float(batch_seconds)
        self._batch_rows = int(batch_rows)
        self._lock = threading.RLock()
        self._frames = []
        self._results = []
        self._last_flush = time.monotonic()

        from .layout import long_path, makedirs
        makedirs(os.path.dirname(path) or ".")
        self._adopt_paths = [path, path + "-wal", path + "-shm"]
        path = long_path(path)
        # check_same_thread=False: the sink threads and the finalizer share it,
        # and every access is already serialized by self._lock.
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(_DDL)
        # journals written before a column existed (recovery reopens old ones)
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(parts)")}
        if "pts_offset" not in have:
            self._conn.execute("ALTER TABLE parts ADD COLUMN pts_offset INTEGER")
        self._conn.commit()
        # WAL mode creates two sibling files; all three belong to the host user
        self._adopt()

    def _adopt(self):
        from .layout import adopt
        for p in getattr(self, "_adopt_paths", ()):
            if os.path.exists(p):
                adopt(p)

    # ------------------------------------------------------------------- meta
    def set_meta(self, **kv):
        with self._lock:
            self._conn.executemany(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(k, json.dumps(v)) for k, v in kv.items()])
            self._conn.commit()

    def meta(self, key=None, default=None):
        with self._lock:
            if key is None:
                return {r["key"]: json.loads(r["value"])
                        for r in self._conn.execute("SELECT key, value FROM meta")}
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return default if row is None else json.loads(row["value"])

    def event(self, level, message, rel_ns=None):
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(utc_ns, rel_ns, level, message) VALUES(?,?,?,?)",
                (time.time_ns(), rel_ns, level, str(message)[:2000]))
            self._conn.commit()

    def events(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT utc_ns, rel_ns, level, message FROM events ORDER BY id")]

    # ------------------------------------------------------- buffered appends
    def add_frame(self, frame_id, capture_rel_ns, capture_utc_ns, recording_status,
                  part_index=None, video_part_id=None, video_frame_index=None,
                  video_pts=None, video_time_ns=None, reason=None):
        with self._lock:
            self._frames.append((frame_id, capture_rel_ns, capture_utc_ns,
                                 part_index, video_part_id, video_frame_index,
                                 video_pts, video_time_ns, recording_status, reason))
            self._maybe_flush()

    def add_result(self, frame_id, capture_rel_ns, detection_status, objects,
                   infer_ms=None, late=False):
        with self._lock:
            self._results.append((frame_id, capture_rel_ns, detection_status,
                                  infer_ms, json.dumps(objects,
                                                       separators=(",", ":")),
                                  1 if late else 0))
            self._maybe_flush()

    def _maybe_flush(self):
        if (len(self._frames) + len(self._results) >= self._batch_rows
                or time.monotonic() - self._last_flush >= self._batch_seconds):
            self.flush()

    def flush(self):
        with self._lock:
            if not self._frames and not self._results:
                self._last_flush = time.monotonic()
                return 0
            n = len(self._frames) + len(self._results)
            if self._frames:
                # INSERT OR REPLACE: a frame_id is only ever written once by the
                # sink, but recovery re-runs the same rows and must be idempotent
                self._conn.executemany(
                    "INSERT OR REPLACE INTO frames(frame_id, capture_rel_ns, "
                    "capture_utc_ns, part_index, video_part_id, video_frame_index, "
                    "video_pts, video_time_ns, recording_status, reason) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)", self._frames)
                self._frames = []
            if self._results:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO results(frame_id, capture_rel_ns, "
                    "detection_status, infer_ms, objects, late) VALUES(?,?,?,?,?,?)",
                    self._results)
                self._results = []
            self._conn.commit()
            self._last_flush = time.monotonic()
            return n

    # ------------------------------------------------------------------ parts
    def open_part(self, part_index, video_part_id, start_rel_ns, first_frame_id,
                  time_base_num=1, time_base_den=1_000_000):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO parts(part_index, video_part_id, state, "
                "start_rel_ns, first_frame_id, time_base_num, time_base_den) "
                "VALUES(?,?,?,?,?,?,?)",
                (part_index, video_part_id, OPEN, start_rel_ns, first_frame_id,
                 time_base_num, time_base_den))
            self._conn.commit()

    def update_part(self, part_index, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(f"UPDATE parts SET {cols} WHERE part_index=?",
                               list(fields.values()) + [part_index])
            self._conn.commit()

    def parts(self, state=None):
        with self._lock:
            if state:
                rows = self._conn.execute(
                    "SELECT * FROM parts WHERE state=? ORDER BY part_index", (state,))
            else:
                rows = self._conn.execute("SELECT * FROM parts ORDER BY part_index")
            return [dict(r) for r in rows]

    def part(self, part_index):
        with self._lock:
            r = self._conn.execute("SELECT * FROM parts WHERE part_index=?",
                                   (part_index,)).fetchone()
            return dict(r) if r else None

    # ----------------------------------------------------------------- chunks
    def record_chunk(self, chunk_id, kind, part_index, analysis_run_id, state,
                     **fields):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO chunks(id, kind, part_index, "
                "analysis_run_id, path, sha256, size_bytes, start_rel_ns, "
                "end_rel_ns, row_count, state, reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (chunk_id, kind, part_index, analysis_run_id,
                 fields.get("path"), fields.get("sha256"), fields.get("size_bytes"),
                 fields.get("start_rel_ns"), fields.get("end_rel_ns"),
                 fields.get("row_count"), state, fields.get("reason")))
            self._conn.commit()

    def chunks(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM chunks ORDER BY part_index, kind")]

    # ------------------------------------------------------------------ reads
    def frames_for_part(self, part_index):
        self.flush()
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM frames WHERE part_index=? ORDER BY frame_id",
                (part_index,))]

    def results_for_frames(self, frame_ids):
        """frame_id -> result row, for the frames of one part."""
        if not frame_ids:
            return {}
        self.flush()
        lo, hi = min(frame_ids), max(frame_ids)
        wanted = set(frame_ids)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM results WHERE frame_id BETWEEN ? AND ?", (lo, hi))
            return {r["frame_id"]: dict(r) for r in rows if r["frame_id"] in wanted}

    def counts(self):
        self.flush()
        with self._lock:
            c = self._conn.execute
            out = {
                "frames": c("SELECT COUNT(*) FROM frames").fetchone()[0],
                "results": c("SELECT COUNT(*) FROM results").fetchone()[0],
                "parts": c("SELECT COUNT(*) FROM parts").fetchone()[0],
                "chunks": c("SELECT COUNT(*) FROM chunks").fetchone()[0],
            }
            out["by_recording_status"] = {
                r[0]: r[1] for r in c("SELECT recording_status, COUNT(*) FROM frames "
                                      "GROUP BY recording_status")}
            out["by_detection_status"] = {
                r[0]: r[1] for r in c("SELECT detection_status, COUNT(*) FROM results "
                                      "GROUP BY detection_status")}
            return out

    def frame_span(self):
        self.flush()
        with self._lock:
            r = self._conn.execute(
                "SELECT MIN(frame_id), MAX(frame_id), MIN(capture_rel_ns), "
                "MAX(capture_rel_ns), MIN(capture_utc_ns), MAX(capture_utc_ns) "
                "FROM frames").fetchone()
            return {"first_frame_id": r[0], "last_frame_id": r[1],
                    "first_rel_ns": r[2], "last_rel_ns": r[3],
                    "first_utc_ns": r[4], "last_utc_ns": r[5]}

    def close(self):
        with self._lock:
            try:
                self.flush()
            finally:
                self._conn.close()
                self._adopt()
