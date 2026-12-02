"""The local catalog: a derived index, not a second source of truth.

storage_plan.md diverges from the spec here and the divergence is the whole
design. The spec wants PostgreSQL; we run per-machine SQLite behind SQLAlchemy,
because three rigs writing **disjoint, immutable** facts is not concurrent
mutation and needs no lock server. The manifests on S3 are the shared truth.
This file is a fast local answer to "what do we have", rebuildable at any time:

    stale   -> sync-catalog
    corrupt -> delete it and rebuild

That is why it is safe to keep it on the recordings volume next to the data,
and why `synchronous=NORMAL` is right here while the recording journal insists
on FULL. Losing the last catalog commit to a power cut costs one re-ingest of a
manifest that is still sitting there; losing a journal commit costs frames that
cannot be re-recorded.

**Never put this file on S3.** S3 replaces whole objects and has no locking, so
two machines doing download-edit-upload would silently discard one of them -
no error, no corruption, just missing experiments.

Identity is derived, never generated. Every primary key is a UUID5 over the
natural key, so ingesting the same manifest twice produces byte-identical ids
and the second ingest is a no-op. That is what makes the Stage 4 exit criterion
- "crash after upload before catalog commit, retries produce no duplicate
identities" - a property of the schema rather than a promise about sequencing.

The migration path to PostgreSQL stays a connection-string change: everything
goes through SQLAlchemy, and no data is at risk, because the manifests were the
source of truth all along.
"""

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, Column, DateTime, Float,
                        ForeignKey, Index, Integer, String, UniqueConstraint,
                        create_engine, event, select)
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, relationship, sessionmaker


# Namespace for every derived id in this file. Fixed forever: change it and
# every id changes, which would make one archive look like two.
NS = uuid.UUID("6f0f3d2e-7a1b-5c4d-9e8f-000000000001")

# 2: one layout. The session row is keyed on the registry identity rather than
# a machine's EXPERIMENT_NAME, and `revision_<n>` is gone. A catalog written by
# version 1 describes a tree that no longer exists on disk - delete it and let
# `python -m recorder sync` rebuild from the bucket.
SCHEMA_VERSION = 2

# capture_status (session.py owns these) -------------------------------------
RECORDING, STOPPED, INTERRUPTED = "RECORDING", "STOPPED", "INTERRUPTED"

# archive_status, kept on a SEPARATE axis from capture (S7). A stopped
# experiment can still be uploading, and conflating the two is how "we have it"
# and "it is safe" stop being distinguishable.
PENDING = "PENDING"
UPLOADING = "UPLOADING"
COMPLETE = "COMPLETE"
INCOMPLETE = "INCOMPLETE"
FAILED = "FAILED"
# Our addition, not in S7: uploads are switched off (LOAD_RECORDS_TO_S3=0) and
# this recording lives only on this machine. It is deliberately NOT spelled
# PENDING - pending means "on its way", and a local-only recording is not on
# its way anywhere. Somebody reading the catalog a year from now must be able
# to tell "we chose not to upload this" from "the upload never finished".
LOCAL_ONLY = "LOCAL_ONLY"

VIEWABLE = (COMPLETE, INCOMPLETE, LOCAL_ONLY)

# per-object job states (S5)
LOCAL_READY = "LOCAL_READY"
JOB_UPLOADING = "UPLOADING"
REMOTE_VERIFIED = "REMOTE_VERIFIED"
CATALOGED = "CATALOGED"
LOCAL_GC_ELIGIBLE = "LOCAL_GC_ELIGIBLE"
JOB_FAILED = "FAILED"

# where a recording was learned from
LOCAL = "local"
SYNCED = "synced"


def _uuid(*parts):
    """A stable id for a natural key. Same inputs, same id, forever."""
    return str(uuid.uuid5(NS, "|".join("" if p is None else str(p) for p in parts)))


def _utc(ns):
    if ns in (None, "", "None"):
        return None
    try:
        return datetime.fromtimestamp(int(ns) / 1e9, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Base(DeclarativeBase):
    pass


class Experiment(Base):
    """One SESSION: the level s3_layout.md calls `experiment_id`.

    <date>_session_<n>, which is unique only within one rat - KK3 and KK4 both
    have a session_1 - so the row is keyed on the three ids above it as well.
    That is also what makes the merged catalog useful rather than two parallel
    lists: two rigs recording the same rat in the same session write rows of
    ONE session here, because the natural key is the registry's, not a
    machine's.
    """
    __tablename__ = "experiments"
    id = Column(String(36), primary_key=True)
    experiment_id = Column(String(128), nullable=False)
    # The three levels above the session. Denormalized here for the same reason
    # they are denormalized onto Recording: the catalog is a derived index,
    # rebuilt from the manifests, so there is nothing to normalize away.
    arena_id = Column(String(64))
    protocol_id = Column(String(64))
    rat_id = Column(String(64))
    name = Column(String(256))
    subject_id = Column(String(128))
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    started_at = Column(DateTime(timezone=True))
    published_recording_id = Column(String(36))
    recordings = relationship("Recording", back_populates="experiment")
    __table_args__ = (
        UniqueConstraint("arena_id", "protocol_id", "rat_id", "experiment_id",
                         name="ux_session_identity"),
    )


class Recording(Base):
    __tablename__ = "recordings"
    id = Column(String(36), primary_key=True)
    experiment_pk = Column(String(36), ForeignKey("experiments.id"), nullable=False)
    recording_id = Column(String(128), nullable=False)
    # Which machine recorded it. Required before anything is published: three
    # rigs share one bucket, and an object nobody can attribute is an object
    # nobody can trust.
    recorder_id = Column(String(64))
    # local  = this machine recorded it and holds the bytes
    # synced = learned from a manifest on S3; the bytes live only there
    origin = Column(String(16), nullable=False, default=LOCAL)
    synced_at = Column(DateTime(timezone=True))

    capture_status = Column(String(16), nullable=False)
    archive_status = Column(String(16), nullable=False, default=PENDING)
    published = Column(Boolean, nullable=False, default=False)
    published_at = Column(DateTime(timezone=True))
    complete = Column(Boolean, nullable=False, default=False)

    started_at = Column(DateTime(timezone=True))
    ended_at = Column(DateTime(timezone=True))
    duration_ns = Column(BigInteger)
    frames_journalled = Column(Integer)
    results_journalled = Column(Integer)

    manifest_object_pk = Column(String(36))
    manifest_sha256 = Column(String(64))
    gaps = Column(JSON)
    schema_version = Column(Integer, default=SCHEMA_VERSION)

    # The archive identity (s3_layout.md), copied out of the manifest so the
    # catalog can be browsed by the tree the bucket is actually organised by:
    # arena -> protocol -> rat -> session -> recording. Denormalized onto the
    # recording rather than given tables of its own, because the catalog is a
    # derived index - it is rebuilt from the manifests, so there is nothing to
    # normalize away and a join per filter level would buy nothing.
    #
    arena_id = Column(String(64))
    protocol_id = Column(String(64))
    rat_id = Column(String(64))
    operator_id = Column(String(64))
    session_id = Column(String(64))

    # local-side bookkeeping. None on a synced recording: the bytes were never
    # here, so there is nothing to retain and nothing to collect.
    local_dir = Column(String(1024))
    local_state = Column(String(32))
    last_error = Column(String(2000))

    experiment = relationship("Experiment", back_populates="recordings")
    __table_args__ = (
        # One recording per (machine, session, recording name). The id is a
        # UUID5 of exactly this triple, so the constraint and the key agree.
        UniqueConstraint("recorder_id", "experiment_pk", "recording_id",
                         name="ux_recording_identity"),
        Index("ix_recording_listing", "started_at", "id"),
    )


class Camera(Base):
    __tablename__ = "cameras"
    recording_pk = Column(String(36), ForeignKey("recordings.id"), primary_key=True)
    camera_id = Column(String(64), primary_key=True)
    width = Column(Integer)
    height = Column(Integer)
    nominal_fps = Column(Float)
    timestamp_source = Column(String(32))
    settings = Column(JSON)


class AnalysisRun(Base):
    __tablename__ = "analysis_runs"
    id = Column(String(36), primary_key=True)
    recording_pk = Column(String(36), ForeignKey("recordings.id"), nullable=False)
    analysis_run_id = Column(String(64), nullable=False)
    model_name = Column(String(512))
    model_hash = Column(String(64))
    keypoint_names = Column(JSON)
    # [[a, b], ...] index pairs into keypoint_names; null for recordings made
    # before Stage 6 stored it (viewers fall back to shared/skeleton.py)
    skeleton = Column(JSON)
    conf_threshold = Column(Float)
    primary_selection = Column(String(128))
    run_metadata = Column(JSON)
    __table_args__ = (UniqueConstraint("recording_pk", "analysis_run_id",
                                       name="ux_analysis_identity"),)


class ArchiveObject(Base):
    __tablename__ = "objects"
    id = Column(String(36), primary_key=True)
    recording_pk = Column(String(36), ForeignKey("recordings.id"), nullable=False)
    kind = Column(String(32), nullable=False)      # video / frames / keypoints / manifest
    bucket = Column(String(256))
    object_key = Column(String(1024), nullable=False)
    provider_version = Column(String(128))
    sha256 = Column(String(64), nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    content_type = Column(String(128))
    local_path = Column(String(1024))

    # S5 job state, with everything needed to resume without inventing a new
    # identity: the key and hash ARE the identity, so a process that died in
    # UPLOADING comes back to the same row and re-checks the same key.
    job_state = Column(String(32), nullable=False, default=LOCAL_READY)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String(2000))
    uploaded_at = Column(DateTime(timezone=True))
    verified_at = Column(DateTime(timezone=True))
    verified_by = Column(String(32))
    cataloged_at = Column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("bucket", "object_key", name="ux_object_location"),
        # S7 warns against relying on a nullable UNIQUE key, and `bucket` is
        # null for every local-only object - SQLite happily stores a thousand
        # (NULL, key) rows. This second constraint is the one that actually
        # holds while uploads are switched off.
        UniqueConstraint("recording_pk", "local_path", name="ux_object_local"),
    )


class VideoPart(Base):
    __tablename__ = "video_parts"
    id = Column(String(36), primary_key=True)
    recording_pk = Column(String(36), ForeignKey("recordings.id"), nullable=False)
    camera_id = Column(String(64), nullable=False)
    part_index = Column(Integer, nullable=False)
    state = Column(String(16))
    start_ns = Column(BigInteger)
    end_ns = Column(BigInteger)                    # exclusive
    time_base_num = Column(Integer)
    time_base_den = Column(Integer)
    frame_count = Column(Integer)
    object_pk = Column(String(36), ForeignKey("objects.id"))
    # The encoder's timestamp shift for this part: the file presents its first
    # frame this long after 0 (libx264's B-frame delay). Recorded by the
    # recorder for new parts, measured by `recorder probe-offsets` for older
    # ones, NULL while unknown.
    presentation_offset_ns = Column(BigInteger)
    # True when the chunks' video times already include that shift (parts
    # recorded since Stage 6). False: a reader must add it itself.
    presentation_offset_applied = Column(Boolean)
    __table_args__ = (
        UniqueConstraint("recording_pk", "camera_id", "part_index",
                         name="ux_part_identity"),
        Index("ix_parts_interval", "recording_pk", "camera_id", "start_ns"),
    )


class Chunk(Base):
    __tablename__ = "chunks"
    id = Column(String(36), primary_key=True)
    recording_pk = Column(String(36), ForeignKey("recordings.id"), nullable=False)
    camera_id = Column(String(64), nullable=False)
    part_pk = Column(String(36), ForeignKey("video_parts.id"))
    part_index = Column(Integer, nullable=False)
    analysis_run_id = Column(String(64))
    # S7: "use a non-null discriminator ... do not assume a nullable UNIQUE key
    # prevents duplicates". A frames chunk has no analysis run, so its
    # discriminator is the empty string rather than NULL.
    analysis_key = Column(String(64), nullable=False, default="")
    kind = Column(String(16), nullable=False)      # frames | keypoints
    start_ns = Column(BigInteger)
    end_ns = Column(BigInteger)                    # exclusive
    row_count = Column(Integer)
    state = Column(String(16))
    object_pk = Column(String(36), ForeignKey("objects.id"))
    __table_args__ = (
        UniqueConstraint("recording_pk", "camera_id", "kind", "analysis_key",
                         "part_index", name="ux_chunk_identity"),
        Index("ix_chunks_interval", "recording_pk", "camera_id", "kind",
              "analysis_key", "start_ns"),
    )


class CatalogSync(Base):
    """One row per `sync-catalog` run, successful or not (Stage 5).

    "When did we last check the bucket" cannot be derived from the recordings:
    `max(recordings.synced_at)` only moves when something new arrives, so a
    sync that found nothing would look exactly like one that never ran. The
    panel's "catalog up to date, checked 14:32" reads this table instead.

    An event log rather than an identity, so the key is a plain counter - the
    derived-UUID rule above is about facts that must not be duplicated, and
    two syncs are two different facts.
    """
    __tablename__ = "catalog_syncs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    started_at = Column(DateTime(timezone=True), nullable=False)
    finished_at = Column(DateTime(timezone=True))
    # running | ok | partial | failed
    state = Column(String(16), nullable=False)
    trigger = Column(String(16))                   # cli | api
    pointers = Column(Integer)
    added = Column(Integer)
    known = Column(Integer)
    # [[recorder_id, experiment_id, recording_id], ...] - what this run added,
    # so the panel can mark those as new until the next refresh
    added_recordings = Column(JSON)
    errors = Column(JSON)
    error = Column(String(2000))
    __table_args__ = (Index("ix_catalog_syncs_started", "started_at"),)


SYNC_RUNNING, SYNC_OK, SYNC_PARTIAL, SYNC_FAILED = "running", "ok", "partial", "failed"


class CatalogMissing(RuntimeError):
    """A read-only open found no catalog file. Says where it looked, because
    an empty list here reads as "no recordings" when the truth is usually
    "RECORD_DIR points somewhere else"."""

    def __init__(self, path):
        super().__init__(f"no catalog at {path}")
        self.path = path


class CatalogSchemaMismatch(RuntimeError):
    """An older catalog needs a backed-up rebuild, not additive columns."""


def _check_schema(engine):
    from sqlalchemy import inspect
    inspector = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        have = {column["name"] for column in inspector.get_columns(table.name)}
        missing = [column.name for column in table.columns
                   if column.name not in have and (column.primary_key or not column.nullable)]
        if missing:
            legacy = " The catalog uses the old revisions schema." if "revision_pk" in have else ""
            raise CatalogSchemaMismatch(
                f"Catalog schema is incompatible: {table.name} is missing "
                f"{', '.join(missing)}.{legacy} Back up the catalog and rebuild "
                "it from recording manifests, then refresh from bucket. "
                "Adding nullable columns cannot migrate primary keys.")


def default_url(record_dir=None):
    """Where the catalog lives. Next to the recordings, on the same volume.

    CATALOG_URL wins if set (that is the PostgreSQL escape hatch, and the only
    change the migration in storage_plan.md actually needs).
    """
    url = os.environ.get("CATALOG_URL", "").strip()
    if url:
        return url
    path = os.environ.get("CATALOG_DB", "").strip()
    if not path:
        root = record_dir or os.environ.get("RECORD_DIR", "/app/recordings")
        path = os.path.join(root, "catalog.sqlite")
    # URL.create handles Windows drive letters and spaces; hand-built
    # sqlite:/// strings do not.
    return URL.create("sqlite", database=os.path.abspath(path)).render_as_string()


def journal_mode():
    """CATALOG_JOURNAL_MODE: WAL (the default) or DELETE.

    WAL keeps readers and the writer out of each other's way, but every process
    touching the database must share the memory-mapped `-shm` index. Processes
    on different kernels cannot: a panel running on Windows and a container
    writing through Docker Desktop's file share each see their own index, and
    the container fails with "disk I/O error". DELETE (a rollback journal)
    coordinates through file locks alone, which do cross that boundary.
    """
    mode = os.environ.get("CATALOG_JOURNAL_MODE", "").strip().upper() or "WAL"
    if mode not in ("WAL", "DELETE"):
        raise ValueError(f"CATALOG_JOURNAL_MODE must be WAL or DELETE, not {mode!r}")
    return mode


def _add_missing_columns(engine):
    """Bring an existing database up to the models, one nullable column at a time.

    `create_all` makes missing tables but never alters existing ones, so a
    catalog created before a column was added would fail every query naming it.
    Only additive, nullable columns are handled - that is the only kind of
    schema change this catalog makes. Anything else needs a rebuild, which is
    always safe: the catalog is derived from the manifests.
    """
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have or not col.nullable or col.primary_key:
                continue
            ddl = col.type.compile(dialect=engine.dialect)
            with engine.begin() as conn:
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {ddl}'))


class Catalog:
    """Engine + sessions. One per process is plenty; it is cheap to make more."""

    def __init__(self, url=None, record_dir=None, echo=False, adopt=True,
                 readonly=False):
        self.url = url or default_url(record_dir)
        self.is_sqlite = self.url.startswith("sqlite")
        self.readonly = bool(readonly)
        kw = {"echo": echo, "future": True}
        if self.readonly and self.is_sqlite:
            self._open_readonly(kw)
            return
        if self.is_sqlite:
            path = self.url.split("///", 1)[-1]
            if path and path != ":memory:":
                from .layout import makedirs
                makedirs(os.path.dirname(os.path.abspath(path)) or ".")
            # The server writes while a CLI `sync` may be reading, so the
            # connection must be willing to wait rather than raise "database
            # is locked" at the first contention.
            kw["connect_args"] = {"check_same_thread": False, "timeout": 30.0}
        self.engine = create_engine(self.url, **kw)
        if self.is_sqlite:
            @event.listens_for(self.engine, "connect")
            def _pragmas(dbapi_conn, _record):          # noqa: ANN001
                cur = dbapi_conn.cursor()
                cur.execute(f"PRAGMA journal_mode={journal_mode()}")
                # NORMAL, not FULL: see the module docstring. This index is
                # derived from manifests and can always be rebuilt.
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()
        try:
            _check_schema(self.engine)
        except CatalogSchemaMismatch:
            self.engine.dispose()
            raise
        Base.metadata.create_all(self.engine)
        _add_missing_columns(self.engine)
        self._sessions = sessionmaker(bind=self.engine, future=True,
                                      expire_on_commit=False)
        if adopt and self.is_sqlite:
            self._adopt()

    @property
    def path(self):
        """The SQLite file, or None for any other database."""
        if not self.is_sqlite:
            return None
        p = self.url.split("///", 1)[-1]
        return None if not p or p == ":memory:" else p

    def _open_readonly(self, kw):
        """For readers that must never write: the control panel.

        `mode=ro` on the connection is the guarantee, not the mount. A WAL
        database is not readable through a read-only bind mount - SQLite has to
        map the `-shm` index beside it - so the panel mounts the recordings
        directory read-write and relies on this instead. Nothing here creates
        tables, sets the journal mode or chowns a file, and a missing database
        is an error naming the path rather than a fresh empty catalog.
        """
        import sqlite3
        from urllib.request import pathname2url

        path = self.path
        if path is None or not os.path.isfile(path):
            raise CatalogMissing(path or self.url)
        uri = "file:" + pathname2url(os.path.abspath(path)) + "?mode=ro"

        def connect():
            return sqlite3.connect(uri, uri=True, check_same_thread=False,
                                   timeout=30.0)

        # QueuePool, explicitly. Given a bare "sqlite://" URL SQLAlchemy
        # assumes an in-memory database and picks SingletonThreadPool, which
        # closes other threads' connections when it trims itself - and the
        # panel reads from several worker threads. Closing a sqlite3
        # connection another thread is executing on is a segfault, not an
        # exception.
        from sqlalchemy.pool import QueuePool
        self.engine = create_engine("sqlite://", creator=connect,
                                    poolclass=QueuePool, pool_size=4,
                                    max_overflow=8, **kw)

        @event.listens_for(self.engine, "connect")
        def _pragmas(dbapi_conn, _record):              # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA query_only=ON")
            cur.close()

        self._sessions = sessionmaker(bind=self.engine, future=True,
                                      expire_on_commit=False)

    def _adopt(self):
        """The catalog lands on the host bind mount like everything else."""
        from .layout import adopt
        path = self.url.split("///", 1)[-1]
        for suffix in ("", "-wal", "-shm"):
            if path and path != ":memory:" and os.path.exists(path + suffix):
                adopt(path + suffix)

    @contextmanager
    def session(self):
        s = self._sessions()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def dispose(self):
        self.engine.dispose()
        if self.is_sqlite and not self.readonly:
            self._adopt()


# ------------------------------------------------------------------- ingest

def _upsert(session, model, pk, values):
    """Idempotent by construction: the pk is derived from the natural key."""
    row = session.get(model, pk)
    if row is None:
        row = model(id=pk, **values)
        session.add(row)
        return row, True
    for k, v in values.items():
        if v is not None:
            setattr(row, k, v)
    return row, False


def ingest_manifest(catalog, doc, recorder_id=None, origin=LOCAL, local_dir=None,
                    bucket=None, archive_status=None):
    """Write one manifest into the catalog. Safe to run repeatedly.

    The manifest is the input and the authority. Nothing here interprets or
    recomputes it - the numbers in the catalog are the numbers in the document,
    so a disagreement between them is always a bug here and never a judgement
    call that happened at ingest time.
    """
    exp = doc.get("experiment", {}) or {}
    rec = doc.get("recording", {}) or {}
    cam = doc.get("camera", {}) or {}
    ana = doc.get("analysis", {}) or {}

    experiment_id = exp.get("experiment_id")
    recording_id = rec.get("recording_id")
    if not experiment_id or not recording_id:
        raise ValueError("manifest has no experiment_id/recording_id")

    rid = recorder_id or (doc.get("recorder", {}) or {}).get("recorder_id") or None
    ident = doc.get("identity") or {}
    # The session's natural key is the registry's, not this machine's: the same
    # session recorded from two rigs must land on ONE row.
    exp_pk = _uuid("experiment", ident.get("arena_id"), ident.get("protocol_id"),
                   ident.get("rat_id"), experiment_id)
    rec_pk = _uuid("recording", rid, exp_pk, recording_id)
    started = _utc(rec.get("started_utc_ns"))

    with catalog.session() as s:
        _upsert(s, Experiment, exp_pk, {
            "experiment_id": experiment_id,
            "arena_id": ident.get("arena_id"),
            "protocol_id": ident.get("protocol_id"),
            "rat_id": ident.get("rat_id"),
            "name": exp.get("name"),
            "subject_id": exp.get("subject_id"),
            "started_at": started,
        })
        status = archive_status or (PENDING if bucket else LOCAL_ONLY)
        # session_id repeats the experiment row's experiment_id. Denormalized
        # so every browse filter reads one table - see the column comment.
        row, created = _upsert(s, Recording, rec_pk, {
            "experiment_pk": exp_pk,
            "recording_id": recording_id,
            "arena_id": ident.get("arena_id"),
            "protocol_id": ident.get("protocol_id"),
            "rat_id": ident.get("rat_id"),
            "operator_id": ident.get("operator_id"),
            "session_id": ident.get("experiment_id"),
            "recorder_id": rid,
            "origin": origin,
            "capture_status": rec.get("capture_status") or INTERRUPTED,
            "complete": bool(rec.get("complete")),
            "started_at": started,
            "ended_at": _utc(rec.get("ended_utc_ns")),
            "duration_ns": _int(rec.get("duration_ns")),
            "frames_journalled": rec.get("frames_journalled"),
            "results_journalled": rec.get("results_journalled"),
            "manifest_sha256": doc.get("manifest_sha256"),
            "gaps": doc.get("gaps"),
            "schema_version": doc.get("schema_version", SCHEMA_VERSION),
            "local_dir": local_dir,
        })
        if created:
            row.archive_status = status
            row.synced_at = datetime.now(timezone.utc) if origin == SYNCED else None
        elif origin == SYNCED:
            row.synced_at = datetime.now(timezone.utc)

        camera_id = cam.get("camera_id") or "cam0"
        c = s.get(Camera, {"recording_pk": rec_pk, "camera_id": camera_id})
        if c is None:
            c = Camera(recording_pk=rec_pk, camera_id=camera_id)
            s.add(c)
        c.width, c.height = cam.get("width"), cam.get("height")
        c.nominal_fps = cam.get("nominal_fps")
        c.timestamp_source = cam.get("timestamp_source")
        c.settings = cam.get("settings")

        analysis_run_id = ana.get("analysis_run_id") or "analysis_1"
        ana_pk = _uuid("analysis", rec_pk, analysis_run_id)
        _upsert(s, AnalysisRun, ana_pk, {
            "recording_pk": rec_pk, "analysis_run_id": analysis_run_id,
            "model_name": ana.get("model_name"), "model_hash": ana.get("model_hash"),
            "keypoint_names": ana.get("keypoint_names"),
            "skeleton": ana.get("skeleton"),
            "conf_threshold": ana.get("conf_threshold"),
            "primary_selection": ana.get("primary_selection"),
            "run_metadata": {"coordinate_convention": ana.get("coordinate_convention"),
                             "detection_status_counts":
                                 ana.get("detection_status_counts")},
        })

        by_key = {}
        for obj in doc.get("objects", []) or []:
            key = obj.get("object_key")
            if not key:
                continue
            obj_pk = _uuid("object", rec_pk, key)
            _upsert(s, ArchiveObject, obj_pk, {
                "recording_pk": rec_pk, "kind": obj.get("kind"),
                "bucket": bucket, "object_key": key,
                "sha256": obj.get("sha256"), "size_bytes": obj.get("size_bytes"),
                "content_type": obj.get("content_type"),
                "local_path": obj.get("local_path"),
                "job_state": LOCAL_READY,
            })
            by_key[key] = obj_pk

        # The manifest is an archive object too, and it is the one object that
        # does not appear in its own object list. Registered here when the file
        # is at hand, so `rebuild-catalog` on a directory reproduces exactly
        # what publication produced rather than a list that is one short.
        if local_dir and doc.get("manifest_sha256"):
            from .layout import MANIFEST_NAME, getsize
            mpath = os.path.join(local_dir, MANIFEST_NAME)
            try:
                msize = getsize(mpath)
            except OSError:
                msize = None
            # The key the manifest itself records, so a recording keeps the
            # location it was published under even if the scheme changes later.
            # Every manifest has carried this since s3_layout.md; one without
            # it is from before that, and is left out rather than given a
            # guessed key - a row pointing at an object nobody wrote is worse
            # than a row that is missing.
            mkey = doc.get("manifest_object_key")
            if msize is not None and mkey:
                _upsert(s, ArchiveObject, _uuid("object", rec_pk, mkey), {
                    "recording_pk": rec_pk, "kind": "manifest", "bucket": bucket,
                    "object_key": mkey, "sha256": doc["manifest_sha256"],
                    "size_bytes": msize, "content_type": "application/json",
                    "local_path": MANIFEST_NAME, "job_state": LOCAL_READY,
                })

        for p in doc.get("parts", []) or []:
            part_pk = _uuid("part", rec_pk, camera_id, p.get("part_index"))
            tb = p.get("time_base") or {}
            fields = {
                "recording_pk": rec_pk, "camera_id": camera_id,
                "part_index": p.get("part_index"), "state": p.get("state"),
                "start_ns": _int(p.get("start_rel_ns")),
                "end_ns": _int(p.get("end_rel_ns")),
                "time_base_num": tb.get("num"), "time_base_den": tb.get("den"),
                "frame_count": p.get("frame_count"),
                "object_pk": by_key.get(p.get("object_key")),
            }
            # Only a manifest that says its chunks are reconciled sets the
            # offset (to 0). An older manifest says nothing, and re-ingesting
            # it must not wipe a value `probe-offsets` measured.
            if p.get("presentation_offset_applied"):
                fields["presentation_offset_ns"] = _int(p.get("presentation_offset_ns"))
                fields["presentation_offset_applied"] = True
            _upsert(s, VideoPart, part_pk, fields)

        for ch in doc.get("chunks", []) or []:
            akey = ch.get("analysis_run_id") or ""
            chunk_pk = _uuid("chunk", rec_pk, camera_id, ch.get("kind"), akey,
                             ch.get("part_index"))
            _upsert(s, Chunk, chunk_pk, {
                "recording_pk": rec_pk, "camera_id": camera_id,
                "part_pk": _uuid("part", rec_pk, camera_id, ch.get("part_index")),
                "part_index": ch.get("part_index"),
                "analysis_run_id": ch.get("analysis_run_id"),
                "analysis_key": akey, "kind": ch.get("kind"),
                "start_ns": _int(ch.get("start_rel_ns")),
                "end_ns": _int(ch.get("end_rel_ns")),
                "row_count": ch.get("row_count"), "state": ch.get("state"),
                "object_pk": by_key.get(ch.get("object_key")),
            })

    return {"experiment_pk": exp_pk, "recording_pk": rec_pk, "created": created,
            "objects": len(by_key), "archive_status": status}


# -------------------------------------------------------------- job updates

def objects_of(catalog, recording_pk, kinds=None, exclude_kinds=None):
    with catalog.session() as s:
        q = select(ArchiveObject).where(ArchiveObject.recording_pk == recording_pk)
        rows = list(s.scalars(q))
    if kinds:
        rows = [r for r in rows if r.kind in kinds]
    if exclude_kinds:
        rows = [r for r in rows if r.kind not in exclude_kinds]
    # Deterministic order: video first (the big ones, so a slow link shows
    # progress on what matters), then metadata, then by key.
    order = {"video": 0, "frames": 1, "keypoints": 2, "manifest": 9}
    return sorted(rows, key=lambda r: (order.get(r.kind, 5), r.object_key))


def set_object_state(catalog, object_pk, state, error=None, bucket=None,
                     provider_version=None, verified_by=None, bump_attempt=False):
    now = datetime.now(timezone.utc)
    with catalog.session() as s:
        row = s.get(ArchiveObject, object_pk)
        if row is None:
            return None
        row.job_state = state
        if bump_attempt:
            row.attempts = (row.attempts or 0) + 1
        row.last_error = None if error is None else str(error)[:2000]
        if bucket:
            row.bucket = bucket
        if provider_version:
            row.provider_version = provider_version
        if state == JOB_UPLOADING:
            row.uploaded_at = None
        if state == REMOTE_VERIFIED:
            row.uploaded_at = row.uploaded_at or now
            row.verified_at = now
            row.verified_by = verified_by
        if state == CATALOGED:
            row.cataloged_at = now
        return row.job_state


def set_recording_status(catalog, recording_pk, archive_status=None, error=None,
                        published=None, local_state=None):
    with catalog.session() as s:
        row = s.get(Recording, recording_pk)
        if row is None:
            return None
        if archive_status:
            row.archive_status = archive_status
        if error is not None:
            row.last_error = str(error)[:2000] or None
        if published is not None:
            row.published = bool(published)
            if published:
                row.published_at = datetime.now(timezone.utc)
        if local_state:
            row.local_state = local_state
        return row.archive_status


# ------------------------------------------------------------- publication

class PublicationError(RuntimeError):
    """Validation refused the recording. Never partially published."""


def validate_for_publication(catalog, recording_pk, doc, require_remote=True):
    """Everything S7 says publication must check, before anything commits.

    Returns the archive status the recording has EARNED - COMPLETE or
    INCOMPLETE - or raises. The distinction matters: an interrupted recording
    with real data in it is worth publishing and must never be labelled
    COMPLETE, and a recording whose objects do not add up must not be published
    at all rather than quietly published as incomplete.
    """
    problems = []
    with catalog.session() as s:
        rec = s.get(Recording, recording_pk)
        if rec is None:
            raise PublicationError("recording is not in the catalog")
        objects = list(s.scalars(select(ArchiveObject).where(
            ArchiveObject.recording_pk == recording_pk)))
        parts = list(s.scalars(select(VideoPart).where(
            VideoPart.recording_pk == recording_pk)))
        chunks = list(s.scalars(select(Chunk).where(
            Chunk.recording_pk == recording_pk)))

    # 1. every referenced object is actually there
    if require_remote:
        unverified = [o for o in objects
                      if o.job_state not in (REMOTE_VERIFIED, CATALOGED,
                                             LOCAL_GC_ELIGIBLE)]
        if unverified:
            problems.append(
                f"{len(unverified)} object(s) not verified remotely: "
                + ", ".join(o.object_key for o in unverified[:3])
                + ("..." if len(unverified) > 3 else ""))
    manifest_objs = [o for o in objects if o.kind == "manifest"]
    if require_remote and not manifest_objs:
        problems.append("no manifest object - it is uploaded and verified last")

    # 2. expected part coverage. A hole in the part sequence is only
    #    acceptable if the manifest declared it.
    declared_failed = set((doc.get("gaps", {}) or {}).get("parts_failed", []) or [])
    indexes = sorted(p.part_index for p in parts)
    if indexes:
        missing = [i for i in range(0, max(indexes) + 1) if i not in indexes]
        undeclared = [i for i in missing if i not in declared_failed]
        if undeclared:
            problems.append(f"part index {undeclared} missing and not declared "
                            f"as a gap")

    # 3. row counts. One keypoints row per frame at minimum (a frame with no
    #    detection still gets a row), so fewer means rows were lost.
    by_part_kind = {(c.part_index, c.kind): c for c in chunks}
    ready = [p for p in parts if p.state == "LOCAL_READY"]
    for p in ready:
        f = by_part_kind.get((p.part_index, "frames"))
        k = by_part_kind.get((p.part_index, "keypoints"))
        if f is None or k is None:
            problems.append(f"part {p.part_index} is published but its "
                            f"{'frames' if f is None else 'keypoints'} chunk "
                            f"is missing")
            continue
        if (f.row_count or 0) < (p.frame_count or 0):
            problems.append(f"part {p.part_index}: frames chunk has "
                            f"{f.row_count} rows for {p.frame_count} encoded "
                            f"frames")
        if (k.row_count or 0) < (f.row_count or 0):
            problems.append(f"part {p.part_index}: {k.row_count} keypoint rows "
                            f"for {f.row_count} frames - every frame gets a row, "
                            f"even one with no detection")

    # 4. gaps must be declared, not inferred
    if doc.get("gaps") is None:
        problems.append("manifest declares no gaps block")

    if problems:
        raise PublicationError("; ".join(problems))

    rec_doc = doc.get("recording", {}) or {}
    return COMPLETE if (rec_doc.get("complete")
                        and rec_doc.get("capture_status") == STOPPED) else INCOMPLETE


def publish_recording(catalog, recording_pk, doc, manifest_object_pk=None,
                     require_remote=True, pointer_key=None):
    """Validate and publish, in one transaction.

    Nothing is marked published until every check above passes, so a half
    published recording is not a state this can produce. Re-running it on an
    already published recording is a no-op that returns the same answer.
    """
    status = validate_for_publication(catalog, recording_pk, doc,
                                      require_remote=require_remote)
    now = datetime.now(timezone.utc)
    with catalog.session() as s:
        rec = s.get(Recording, recording_pk)
        # LOCAL_ONLY counts as a match: validation still answers COMPLETE or
        # INCOMPLETE for an un-uploaded recording (it is judging the recording,
        # not the upload), and without this a repeated `sync` would keep
        # re-stamping published_at and so keep resetting the retention clock.
        if rec.published and rec.archive_status in (status, LOCAL_ONLY):
            return {"recording_pk": recording_pk,
                    "archive_status": rec.archive_status,
                    "published": True, "already": True}
        for obj in s.scalars(select(ArchiveObject).where(
                ArchiveObject.recording_pk == recording_pk)):
            if obj.job_state == REMOTE_VERIFIED:
                obj.job_state = CATALOGED
                obj.cataloged_at = now
        rec.archive_status = status
        rec.published = True
        rec.published_at = now
        rec.last_error = None
        rec.local_state = rec.local_state or "retained"
        if manifest_object_pk:
            rec.manifest_object_pk = manifest_object_pk
        if pointer_key:
            rec.gaps = dict(rec.gaps or {}, publication_pointer=pointer_key)
        exp = s.get(Experiment, rec.experiment_pk)
        if exp is not None and status == COMPLETE:
            exp.published_recording_id = rec.id
    return {"recording_pk": recording_pk, "archive_status": status,
            "published": True, "already": False}


# ------------------------------------------------------------------ queries

def list_recordings(catalog, limit=200, experiment=None, origin=None,
                   published_only=False):
    """Newest first, per S7's `(started_at DESC, id DESC)` listing index."""
    with catalog.session() as s:
        q = select(Recording, Experiment).join(
            Experiment, Recording.experiment_pk == Experiment.id)
        if experiment:
            q = q.where(Experiment.experiment_id == experiment)
        if origin:
            q = q.where(Recording.origin == origin)
        if published_only:
            q = q.where(Recording.published.is_(True),
                        Recording.archive_status.in_(VIEWABLE))
        q = q.order_by(Recording.started_at.desc(), Recording.id.desc()).limit(limit)
        return [{
            "recording_pk": r.id, "recording_id": r.recording_id,
            "experiment_id": e.experiment_id, "name": e.name,
            "subject_id": e.subject_id, "recorder_id": r.recorder_id,
            "origin": r.origin, "capture_status": r.capture_status,
            "archive_status": r.archive_status, "published": bool(r.published),
            "complete": bool(r.complete),
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "duration_s": round((r.duration_ns or 0) / 1e9, 1),
            "local_dir": r.local_dir, "local_state": r.local_state,
            "last_error": r.last_error,
        } for r, e in s.execute(q).all()]


def recording_detail(catalog, recording_pk):
    with catalog.session() as s:
        rec = s.get(Recording, recording_pk)
        if rec is None:
            return None
        exp = s.get(Experiment, rec.experiment_pk)
        objects = list(s.scalars(select(ArchiveObject).where(
            ArchiveObject.recording_pk == recording_pk)))
        parts = list(s.scalars(select(VideoPart).where(
            VideoPart.recording_pk == recording_pk).order_by(VideoPart.part_index)))
        return {
            "recording_id": rec.recording_id,
            "experiment_id": exp.experiment_id if exp else None,
            "recorder_id": rec.recorder_id, "origin": rec.origin,
            "capture_status": rec.capture_status,
            "archive_status": rec.archive_status,
            "published": bool(rec.published), "complete": bool(rec.complete),
            "local_dir": rec.local_dir, "local_state": rec.local_state,
            "gaps": rec.gaps, "last_error": rec.last_error,
            "objects": [{"kind": o.kind, "key": o.object_key, "bucket": o.bucket,
                         "state": o.job_state, "attempts": o.attempts,
                         "size_bytes": o.size_bytes, "sha256": o.sha256,
                         "last_error": o.last_error} for o in objects],
            "parts": [{"part_index": p.part_index, "state": p.state,
                       "frame_count": p.frame_count, "start_ns": p.start_ns,
                       "end_ns": p.end_ns} for p in parts],
        }


def find_recording(catalog, experiment_id=None, recording_id=None, recorder_id=None):
    with catalog.session() as s:
        q = select(Recording, Experiment).join(
            Experiment, Recording.experiment_pk == Experiment.id)
        if experiment_id:
            q = q.where(Experiment.experiment_id == experiment_id)
        if recording_id:
            q = q.where(Recording.recording_id == recording_id)
        if recorder_id:
            q = q.where(Recording.recorder_id == recorder_id)
        row = s.execute(q).first()
        return None if row is None else row[0].id


def latest_local(catalog, local_dir=None):
    """The archive status of this machine's newest recording, or of the
    recording at `local_dir`. None if the catalog has not seen it (yet)."""
    with catalog.session() as s:
        q = select(Recording).where(Recording.origin == LOCAL)
        if local_dir:
            q = q.where(Recording.local_dir == os.path.abspath(local_dir))
        q = q.order_by(Recording.started_at.desc(), Recording.id.desc()).limit(1)
        rec = s.scalars(q).first()
        if rec is None:
            return None
        return {"recording_id": rec.recording_id,
                "archive_status": rec.archive_status,
                "last_error": rec.last_error}


def known_recording_ids(catalog):
    """(recorder_id, experiment_id, recording_id) already in the catalog."""
    with catalog.session() as s:
        q = select(Recording.recorder_id, Experiment.experiment_id,
                   Recording.recording_id).join(
            Experiment, Recording.experiment_pk == Experiment.id)
        return {(r[0], r[1], r[2]) for r in s.execute(q).all()}


def start_sync(catalog, trigger="cli"):
    with catalog.session() as s:
        row = CatalogSync(started_at=datetime.now(timezone.utc),
                          state=SYNC_RUNNING, trigger=trigger)
        s.add(row)
        s.flush()
        return row.id


def finish_sync(catalog, sync_id, state, summary=None, error=None):
    summary = summary or {}
    with catalog.session() as s:
        row = s.get(CatalogSync, sync_id)
        if row is None:
            return None
        row.finished_at = datetime.now(timezone.utc)
        row.state = state
        row.pointers = summary.get("pointers")
        row.added = summary.get("ingested")
        row.known = summary.get("known")
        row.added_recordings = [list(x) for x in summary.get("added_recordings", [])]
        row.errors = list(summary.get("errors", []))[:50]
        row.error = None if error is None else str(error)[:2000]
        return sync_doc(row)


def sync_doc(row):
    if row is None:
        return None

    def iso(dt):
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()

    return {"sync_id": row.id, "state": row.state, "trigger": row.trigger,
            "started_at": iso(row.started_at), "finished_at": iso(row.finished_at),
            "pointers": row.pointers, "added": row.added, "known": row.known,
            "added_recordings": row.added_recordings or [],
            "errors": row.errors or [], "error": row.error}


def sync_status(catalog):
    """{'latest': last run of any outcome, 'last_success': last ok/partial}.

    Tolerates a catalog written before the table existed - a read-only
    reader cannot create it, and "never synced" is the right answer there.
    """
    from sqlalchemy.exc import OperationalError
    try:
        with catalog.session() as s:
            latest = s.scalars(select(CatalogSync).order_by(
                CatalogSync.id.desc()).limit(1)).first()
            good = s.scalars(select(CatalogSync).where(
                CatalogSync.state.in_([SYNC_OK, SYNC_PARTIAL])).order_by(
                CatalogSync.id.desc()).limit(1)).first()
            return {"latest": sync_doc(latest), "last_success": sync_doc(good)}
    except OperationalError:
        return {"latest": None, "last_success": None}


def backlog(catalog):
    """What still owes the archive something - the S11 observability figure."""
    with catalog.session() as s:
        pending = list(s.scalars(select(Recording).where(
            Recording.origin == LOCAL,
            Recording.published.is_(False),
            Recording.archive_status.notin_([LOCAL_ONLY]))))
        failed_objs = s.scalars(select(ArchiveObject).where(
            ArchiveObject.job_state == JOB_FAILED)).all()
        oldest = min((r.started_at for r in pending if r.started_at),
                     default=None)
        return {
            "recordings_pending": len(pending),
            "oldest_pending_utc": oldest.isoformat() if oldest else None,
            "objects_failed": len(failed_objs),
            "last_errors": [o.last_error for o in failed_objs[:3] if o.last_error],
        }
