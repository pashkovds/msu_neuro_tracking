"""Publication: local bytes become archive objects, then become findable.

The order is the contract (storage_protocol.md S5.5), and every step of it is
there to make a specific failure survivable:

    1. ingest the manifest into the local catalog      (identity exists first)
    2. upload every object except the manifest         (bounded, concurrent)
    3. verify each one by streaming it back and hashing (Stage 0: no native
                                                         checksum here)
    4. upload and verify the manifest LAST             (it names the others)
    5. publish in one catalog transaction after validating coverage
    6. write the publication pointer                   (the visibility switch)

Step 6 is what other machines see. A recording that is still uploading has no
pointer and is correctly invisible; a pointer that exists always refers to a
manifest that is already verified in the bucket. There is no window in which
machine B can learn about a recording it cannot fetch.

There is no transaction spanning S3 and the catalog, so every step is made
idempotent instead: object identity is (bucket, key) with the content hash
recorded, recording identity is a UUID5 of (recorder, experiment, recording).
Re-running after a crash at any point re-derives the same identities, finds
the work that is already done, and continues. That is the whole answer to "no
duplicate identities".

Uploads are optional. With LOAD_RECORDS_TO_S3=0 the same pipeline runs with
steps 2-4 and 6 removed: the catalog is still populated, the recording is still
validated, and it is published locally as LOCAL_ONLY. Local-only is a
supported destination, not a degraded one.
"""

import json
import os
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from recorder import catalog as cat
from recorder.layout import (ARCHIVE_ROOT, DEFAULT_RECORD_DIR, MANIFEST_NAME,
                     VIDEOTRACKING, exists, getsize, long_path)
from . import s3_store
from .s3_store import (CONTENT_TYPES, KeyCollision, ObjectStore, S3ConfigError,
                       S3Error)

# The pointers live INSIDE the archive tree, not beside it: one `experiment_data/`
# is the whole of what this project writes to a bucket, so a lifecycle rule, a
# replication rule or a `aws s3 sync` written against that one prefix cannot
# miss the index that makes the rest findable.
#
# `_catalog` cannot collide with an arena id. identity._ID_RE requires the first
# character to be a letter or a digit, so no registry id can ever be named
# `_catalog` and land a recording on top of the pointers. The leading underscore
# is the guard, not decoration.
POINTER_PREFIX = ARCHIVE_ROOT + "/_catalog/published/"
LOCK_NAME = ".publish.lock"
LOCK_STALE_S = float(os.environ.get("S3_LOCK_STALE_S", "3600"))
UPLOAD_CONCURRENCY = int(os.environ.get("S3_UPLOAD_CONCURRENCY", "2") or 2)
# 0 = keep local bytes forever (the default, and the right default for a lab
# whose recordings are irreplaceable). Anything else is hours after publication.
RETENTION_HOURS = float(os.environ.get("RECORD_RETENTION_HOURS", "0") or 0)

_SAFE = re.compile(r"[^A-Za-z0-9._-]")


class PublishError(RuntimeError):
    pass


class LockHeld(PublishError):
    """Another process is already publishing this recording."""


# ------------------------------------------------------------------- locking

class RecordingLock:
    """One claimant per recording (S5), as a file, so it works across processes.

    The server's background publisher and a hand-run `sync` are the two things
    that would otherwise upload the same objects at the same time. They would
    not corrupt anything - the keys and hashes are the same - but they would
    double the bandwidth and produce a confusing pair of logs.
    """

    def __init__(self, rec_dir, stale_s=LOCK_STALE_S):
        self.path = os.path.join(rec_dir, LOCK_NAME)
        self.stale_s = stale_s
        self._fd = None

    def __enter__(self):
        self._break_if_stale()
        try:
            self._fd = os.open(long_path(self.path),
                               os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise LockHeld(f"{self.path} exists - another publisher holds this "
                           f"recording. If you are sure nothing is running, "
                           f"delete it.")
        os.write(self._fd, json.dumps({
            "pid": os.getpid(), "host": os.environ.get("HOSTNAME", ""),
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "mono": time.time(),
        }).encode("utf-8"))
        os.fsync(self._fd)
        return self

    def _break_if_stale(self):
        if not exists(self.path):
            return
        try:
            age = time.time() - os.path.getmtime(long_path(self.path))
        except OSError:
            return
        if age > self.stale_s:
            try:
                os.unlink(long_path(self.path))
            except OSError:
                pass

    def __exit__(self, *exc):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
        try:
            os.unlink(long_path(self.path))
        except OSError:
            pass
        return False


# ------------------------------------------------------------------ helpers

def read_manifest(rec_dir):
    path = os.path.join(rec_dir, MANIFEST_NAME)
    if not exists(path):
        raise PublishError(f"{rec_dir} has no {MANIFEST_NAME} - it never reached "
                           f"a clean stop. Run `python -m recorder recover` first.")
    with open(long_path(path), "rb") as f:
        return json.load(f)


def manifest_key(doc):
    """Where this manifest goes in the bucket.

    Taken from the document, not re-derived: a recording is published under the
    keys it recorded at finalization, which is what makes an already-published
    recording immune to a later change of scheme.

    Required rather than defaulted. There used to be a fallback for manifests
    written before s3_layout.md; guessing a key for a manifest that never
    recorded one is how an object gets written twice, in two places, with
    nothing pointing at the first.
    """
    key = doc.get("manifest_object_key")
    if not key:
        raise PublishError(
            f"{doc.get('experiment', {}).get('experiment_id')}/"
            f"{doc.get('recording', {}).get('recording_id')} has no "
            f"manifest_object_key. Every manifest records its own key at "
            f"finalization; one without it was written by a version from "
            f"before that, and is not publishable by this one.")
    return key


def _compact_stamp(iso):
    """'2026-09-15T12:33:04+00:00' -> '20260915T123304Z'.

    The plan's pointer name used the raw ISO string. Colons are legal in an S3
    key and awkward everywhere else - in a URL, on a Windows filesystem, in a
    shell - and the sort order is identical either way, which is the only
    property the name has to have.
    """
    if not iso:
        return "00000000T000000Z"
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    except ValueError:
        return _SAFE.sub("-", str(iso))[:24]


def pointer_key(doc, recorder_id):
    """experiment_data/_catalog/published/
       <time>-<rig>-<arena>-<protocol>-<operator>-<rat>-<session>.json

    The four registry ids plus the time and the rig, which is everything it
    takes to say which recording this is without opening it. The ids are the
    same ones that build the object key, so a pointer and the objects it points
    at cannot disagree about who they belong to.

    Arena is in the name although it is not in the path's leaf: session numbers
    are allocated per (arena, protocol, rat), so one rat on one protocol can
    reach `session_1` in two different arenas on the same day, and without the
    arena those two recordings would want the same pointer.

    The recording number is NOT in the name - `<time>` separates recordings
    within a session, to the second. `write_pointer` refuses to overwrite a
    pointer that names a different recording rather than trusting that.
    """
    rec, ident = doc["recording"], doc.get("identity") or {}
    parts = [_compact_stamp(rec.get("started_utc")),
             recorder_id or "unknown",
             ident.get("arena_id") or "unknown",
             ident.get("protocol_id") or "unknown",
             ident.get("operator_id") or "unknown",
             ident.get("rat_id") or "unknown",
             ident.get("experiment_id") or "unknown"]
    return POINTER_PREFIX + "-".join(_SAFE.sub("-", str(p)) for p in parts) + ".json"


def write_pointer(store, key, body, doc):
    """Write the publication pointer, refusing to bury a different recording.

    put_bytes overwrites, which is right for a pointer being rewritten for its
    own recording - a re-publish after an interrupted one has to be able to
    land. It is wrong when the key resolves to a DIFFERENT recording: that one
    would silently stop being visible to every other machine, which is the one
    failure this object exists to prevent. Two recordings in one session would
    have to start inside the same second to get here, so the check costs one
    HEAD-sized read on a path that is already doing uploads.
    """
    existing = store.get_bytes(key, missing_ok=True)
    if existing:
        try:
            was = json.loads(existing.decode("utf-8")).get("recording_id")
        except (ValueError, UnicodeDecodeError):
            was = None
        mine = doc["recording"]["recording_id"]
        if was and was != mine:
            raise KeyCollision(
                f"the publication pointer {key} already names "
                f"{was!r}, and this is {mine!r}. Two recordings in one session "
                f"started inside the same second; overwriting it would make "
                f"{was!r} invisible to every other machine. Publish it again "
                f"once the clock has moved on.")
    return store.put_bytes(key, body, CONTENT_TYPES["pointer"])


def pointer_document(doc, recorder_id, bucket, manifest_object_key,
                     archive_status):
    """A few hundred bytes: enough to list an experiment without fetching its
    manifest, and enough to find the manifest when you want the detail."""
    rec, exp = doc["recording"], doc["experiment"]
    return {
        "schema_version": 1,
        "recorder_id": recorder_id,
        "experiment_id": exp["experiment_id"],
        "recording_id": rec["recording_id"],
        "name": exp.get("name"),
        "subject_id": exp.get("subject_id"),
        "started_utc": rec.get("started_utc"),
        "ended_utc": rec.get("ended_utc"),
        "duration_ns": rec.get("duration_ns"),
        "capture_status": rec.get("capture_status"),
        "archive_status": archive_status,
        "complete": bool(rec.get("complete")),
        "manifest": {"bucket": bucket, "key": manifest_object_key,
                     "sha256": doc.get("manifest_sha256")},
        "published_utc": datetime.now(timezone.utc).isoformat(),
    }


def _as_utc(dt):
    """SQLite has no timezone type, so a stored aware datetime comes back
    naive. Everything this project writes is UTC, so say so rather than
    comparing a naive value against an aware one and crashing."""
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=timezone.utc)


def local_path_of(rec_dir, obj):
    return os.path.join(rec_dir, str(obj.local_path or "").replace("/", os.sep))


# --------------------------------------------------------------- one recording

def publish_recording(rec_dir, catalog=None, store=None, recorder_id=None,
                     log=print, concurrency=UPLOAD_CONCURRENCY, doc=None):
    """Take one finished recording all the way. Idempotent; safe to re-run.

    Returns a report dict. Raises only for things a retry cannot fix
    (configuration, collision, validation) - transient trouble leaves the
    recording PENDING with `last_error` set and comes back next time.
    """
    own_catalog = catalog is None
    catalog = catalog or cat.Catalog(record_dir=_root_of(rec_dir))
    doc = doc or read_manifest(rec_dir)
    uploading = store is not None
    recorder_id = recorder_id or s3_store.recorder_id() or \
        (doc.get("recorder", {}) or {}).get("recorder_id") or None

    if uploading and not recorder_id:
        raise PublishError(
            "RECORDER_ID is not set. Three rigs share one bucket, so an "
            "uploaded experiment that does not say which machine recorded it "
            "cannot be attributed later. Set RECORDER_ID=rig-a (or similar) in "
            ".env. Local recording does not need it.")

    report = {"dir": rec_dir, "recorder_id": recorder_id,
              "uploaded": 0, "already_present": 0, "verified": 0, "failed": 0,
              "bytes": 0, "archive_status": None, "published": False,
              "pointer": None, "errors": []}

    ingested = cat.ingest_manifest(
        catalog, doc, recorder_id=recorder_id, origin=cat.LOCAL,
        local_dir=os.path.abspath(rec_dir),
        bucket=store.bucket if uploading else None)
    rec_pk = ingested["recording_pk"]

    try:
        with RecordingLock(rec_dir):
            if uploading:
                cat.set_recording_status(catalog, rec_pk,
                                        archive_status=cat.UPLOADING)
                _upload_objects(catalog, store, rec_dir, rec_pk, report,
                                concurrency, log)
                if report["failed"]:
                    cat.set_recording_status(
                        catalog, rec_pk, archive_status=cat.PENDING,
                        error="; ".join(report["errors"][:3]))
                    log(f"[archive] {report['failed']} object(s) still owed - "
                        f"leaving {doc['recording']['recording_id']} PENDING")
                    return report
                _upload_manifest(catalog, store, rec_dir, rec_pk, doc, report, log)
                _upload_session_metadata(store, rec_dir, doc, report, log)

            manifest_pk = cat._uuid("object", rec_pk, manifest_key(doc))
            status = cat.publish_recording(
                catalog, rec_pk, doc,
                manifest_object_pk=manifest_pk if uploading else None,
                require_remote=uploading)
            report["archive_status"] = status["archive_status"]
            report["published"] = True

            if uploading:
                # LAST. Its presence is the definition of "visible to the other
                # machines", so it must not exist until everything it points at
                # is verified and the local publication has committed.
                key = pointer_key(doc, recorder_id)
                body = json.dumps(
                    pointer_document(doc, recorder_id, store.bucket,
                                     store.key_for(manifest_key(doc)),
                                     status["archive_status"]),
                    indent=2, sort_keys=True).encode("utf-8")
                write_pointer(store, key, body, doc)
                report["pointer"] = store.key_for(key)
                cat.set_recording_status(catalog, rec_pk, local_state="retained")
                log(f"[archive] published {doc['recording']['recording_id']} "
                    f"as {status['archive_status']} -> {report['pointer']}")
            else:
                cat.set_recording_status(catalog, rec_pk,
                                        archive_status=cat.LOCAL_ONLY,
                                        local_state="retained")
                report["archive_status"] = cat.LOCAL_ONLY
                log(f"[archive] catalogued {doc['recording']['recording_id']} "
                    f"locally (uploads off - nothing sent to S3)")
    except LockHeld as e:
        report["errors"].append(str(e))
        log(f"[archive] {e}")
    except (cat.PublicationError, KeyCollision, S3ConfigError) as e:
        # Loud, and it stays loud: these are the three failures that a retry
        # cannot fix, so the recording is parked as FAILED with the reason
        # rather than being tried again on the next tick.
        cat.set_recording_status(catalog, rec_pk, archive_status=cat.FAILED,
                                error=str(e))
        report["errors"].append(str(e))
        log(f"[archive] PUBLICATION REFUSED for {rec_dir}: {e}")
        raise
    finally:
        if own_catalog:
            catalog.dispose()
    return report


def _upload_session_metadata(store, rec_dir, doc, report, log):
    """Publish only rat/session documents above the recording.

    These are the one part of the archive that is deliberately NOT immutable:
    a session's `recordings` list grows as it proceeds, so the document has to
    be replaceable. They are therefore uploaded with put_bytes rather than
    put_verified, and they are NOT catalogued as archive objects - the
    collision guard exists to protect recorded bytes, and applying it to a
    document whose whole purpose is to be updated would wedge the second
    recording of every session.

    Unchanged content is not re-uploaded. Protocol metadata is a manually
    maintained input and must never be uploaded, even when a local copy exists.

    Never fatal. The recording and its manifest are already verified in the
    bucket by the time this runs; a metadata document that failed to upload is
    regenerated from the local copy on the next publish.
    """
    identity = doc.get("identity")
    if not identity:
        return
    from recorder.metadata import object_keys
    root = _root_of(rec_dir)
    if not root:
        return
    try:
        local = rec_metadata_paths(root, identity)
        keys = object_keys(identity)
    except (KeyError, ValueError) as e:
        log(f"[archive] could not place the session metadata: {e}")
        return
    for what in ("rat", "experiment"):
        key = keys[what]
        path = local.get(what)
        if not path or not exists(path):
            continue
        try:
            with open(long_path(path), "rb") as f:
                body = f.read()
            remote = store.get_bytes(key, missing_ok=True)
            if remote == body:
                continue
            store.put_bytes(key, body, CONTENT_TYPES["manifest"])
            report.setdefault("metadata", []).append(store.key_for(key))
        except Exception as e:                              # noqa: BLE001
            report["errors"].append(f"{key}: {e}")
            log(f"[archive] session metadata {key} failed: {s3_store.redact(e)}")


def rec_metadata_paths(root, identity):
    """Local paths of the two publishable documents, matching their keys."""
    from recorder import identity as ident
    rat_dir = ident.local_dir(root, identity)
    session = identity["experiment_id"]
    return {
        "rat": os.path.join(rat_dir, f"{identity['rat_id']}_metadata.json"),
        "experiment": os.path.join(rat_dir, session, f"{session}_metadata.json"),
    }


def _root_of(rec_dir):
    from recorder.layout import record_root_of
    try:
        return record_root_of(rec_dir)
    except Exception:                                   # noqa: BLE001
        return DEFAULT_RECORD_DIR


def _upload_objects(catalog, store, rec_dir, rec_pk, report, concurrency, log):
    """Everything but the manifest, at bounded concurrency."""
    todo = [o for o in cat.objects_of(catalog, rec_pk, exclude_kinds=("manifest",))
            if o.job_state not in (cat.REMOTE_VERIFIED, cat.CATALOGED,
                                   cat.LOCAL_GC_ELIGIBLE)]
    if not todo:
        return
    log(f"[archive] {len(todo)} object(s) to upload for "
        f"{os.path.basename(rec_dir)}")
    lock = threading.Lock()
    # Set by the first worker that hits something a retry cannot fix. Every
    # other worker checks it before starting, so a wrong secret key produces
    # one failed request per thread already in flight rather than one per
    # object in the recording.
    fatal = {"exc": None}

    def one(obj):
        if fatal["exc"] is not None:
            return None
        path = local_path_of(rec_dir, obj)
        if not exists(path):
            raise PublishError(
                f"{obj.object_key} is in the manifest but its local file is "
                f"gone ({path}). The manifest is immutable, so this recording "
                f"cannot be published without it.")
        size = getsize(path)
        if size != obj.size_bytes:
            # The manifest recorded the length at finalization. A different
            # length now means the file was truncated or rewritten, and
            # publishing it would archive bytes no manifest describes.
            raise PublishError(
                f"{obj.local_path} is {size} bytes on disk but the manifest "
                f"says {obj.size_bytes} - refusing to upload it")
        cat.set_object_state(catalog, obj.id, cat.JOB_UPLOADING,
                             bump_attempt=True)
        try:
            result = store.put_verified(
                obj.object_key, path,
                obj.content_type or CONTENT_TYPES.get(obj.kind,
                                                      "application/octet-stream"),
                obj.sha256, obj.size_bytes)
        except (KeyCollision, S3ConfigError) as e:
            with lock:
                fatal["exc"] = fatal["exc"] or e
            raise
        cat.set_object_state(catalog, obj.id, cat.REMOTE_VERIFIED,
                             bucket=store.bucket,
                             verified_by=result.get("verified"))
        with lock:
            report["verified"] += 1
            report["bytes"] += obj.size_bytes or 0
            if result.get("action") == "uploaded":
                report["uploaded"] += 1
            else:
                report["already_present"] += 1
        return obj.object_key

    with ThreadPoolExecutor(max_workers=max(1, int(concurrency)),
                            thread_name_prefix="archive-up") as pool:
        futures = {pool.submit(one, o): o for o in todo}
        for fut, obj in futures.items():
            try:
                fut.result()
            except (KeyCollision, S3ConfigError):
                raise
            except Exception as e:                      # noqa: BLE001
                with lock:
                    report["failed"] += 1
                    report["errors"].append(f"{obj.object_key}: {e}")
                cat.set_object_state(catalog, obj.id, cat.JOB_FAILED, error=e)
                log(f"[archive] {obj.object_key} failed: {s3_store.redact(e)}")


def _upload_manifest(catalog, store, rec_dir, rec_pk, doc, report, log):
    """The manifest goes last, and it is verified like anything else.

    It names every other object, so a manifest in the bucket is a promise that
    those objects are there. Uploading it first would make that promise before
    it was true, and a reader has no way to tell the difference.
    """
    key = manifest_key(doc)
    path = os.path.join(rec_dir, MANIFEST_NAME)
    from recorder.encoding import sha256_file
    digest = sha256_file(path)
    size = getsize(path)
    obj_pk = cat._uuid("object", rec_pk, key)
    with catalog.session() as s:
        row = s.get(cat.ArchiveObject, obj_pk)
        if row is None:
            s.add(cat.ArchiveObject(
                id=obj_pk, recording_pk=rec_pk, kind="manifest",
                bucket=store.bucket, object_key=key, sha256=digest,
                size_bytes=size, content_type=CONTENT_TYPES["manifest"],
                local_path=MANIFEST_NAME, job_state=cat.LOCAL_READY))
        else:
            row.sha256, row.size_bytes, row.bucket = digest, size, store.bucket
    cat.set_object_state(catalog, obj_pk, cat.JOB_UPLOADING, bump_attempt=True)
    result = store.put_verified(key, path, CONTENT_TYPES["manifest"], digest, size)
    cat.set_object_state(catalog, obj_pk, cat.REMOTE_VERIFIED,
                         bucket=store.bucket, verified_by=result.get("verified"))
    report["verified"] += 1
    report["bytes"] += size
    if result.get("action") == "uploaded":
        report["uploaded"] += 1
    else:
        report["already_present"] += 1


# ------------------------------------------------------------------- sync all

def publishable_recordings(root=None):
    """Every recording directory that has a manifest.

    Keyed on the manifest rather than the journal (which is what
    recover.find_recordings looks for), because the manifest is exactly what
    makes a recording publishable: written last, immutable, and the document
    every later step reads. A recording with a journal and no manifest never
    reached a clean stop and belongs to `recover`, not to this module.
    """
    import glob
    root = root or DEFAULT_RECORD_DIR
    from recorder.layout import recording_number
    # experiment_data/<arena>/<protocol>/<rat>/<session>/video_tracking/<recording>
    # Four wildcards for the registry levels, one for the recording. Built from
    # ARCHIVE_ROOT and VIDEOTRACKING so a change to the layout breaks the scan
    # loudly rather than silently finding nothing.
    pattern = os.path.join(root, ARCHIVE_ROOT, "*", "*", "*", "*",
                           VIDEOTRACKING, "*", MANIFEST_NAME)
    dirs = [os.path.dirname(p) for p in glob.glob(pattern)]
    return sorted(dirs, key=lambda d: (os.path.dirname(os.path.dirname(d)),
                                       recording_number(os.path.basename(d)) or 0,
                                       os.path.basename(d)))


def pending_recordings(root=None, catalog=None):
    """Local recordings with a manifest that are not published yet."""
    root = root or DEFAULT_RECORD_DIR
    own = catalog is None
    catalog = catalog or cat.Catalog(record_dir=root)
    try:
        published = set()
        for row in cat.list_recordings(catalog, limit=100000,
                                      published_only=False):
            if row["published"]:
                published.add((row["experiment_id"], row["recording_id"]))
        out = []
        for rec_dir in publishable_recordings(root):
            try:
                doc = read_manifest(rec_dir)
            except Exception:                           # noqa: BLE001
                continue
            ident = (doc["experiment"]["experiment_id"],
                     doc["recording"]["recording_id"])
            if ident not in published:
                out.append((rec_dir, doc))
        return out
    finally:
        if own:
            catalog.dispose()


def sync(root=None, catalog=None, store=None, log=print, until_idle=True,
         recorder_id=None, local_only=False):
    """Drain everything that is owed. The resume path after any outage.

    With uploads enabled this is the command that turns "we recorded through
    an S3 outage" into "it is published, exactly once". With them disabled it
    still walks the local recordings into the catalog, which is what makes
    `recorder catalog` useful on a machine that never uploads.
    """
    root = root or DEFAULT_RECORD_DIR
    own_catalog = catalog is None
    catalog = catalog or cat.Catalog(record_dir=root)
    # `local_only` is how a caller says "None means local", as opposed to
    # "None means I did not look one up". Without the distinction, `sync
    # --local` on a machine with LOAD_RECORDS_TO_S3=1 would quietly build a
    # store here and upload anyway - the exact opposite of what was asked.
    if store is None and not local_only and s3_store.uploads_enabled():
        store = ObjectStore.from_env(log=log)
    reports = []
    try:
        while True:
            todo = pending_recordings(root, catalog)
            if not todo:
                break
            for rec_dir, doc in todo:
                try:
                    reports.append(publish_recording(
                        rec_dir, catalog=catalog, store=store,
                        recorder_id=recorder_id, log=log, doc=doc))
                except (PublishError, S3Error, cat.PublicationError) as e:
                    reports.append({"dir": rec_dir, "published": False,
                                    "errors": [str(e)]})
                    log(f"[archive] {rec_dir}: {s3_store.redact(e)}")
            if not until_idle:
                break
            # Anything still unpublished at this point failed for a reason
            # that another immediate pass will not change.
            if all(not r.get("published") for r in reports[-len(todo):]):
                break
    finally:
        if own_catalog:
            catalog.dispose()
    return reports


# ----------------------------------------------------------- catalog sync-in

def sync_catalog(catalog=None, store=None, root=None, log=print):
    """Learn about the other machines' experiments from the pointer prefix.

    One full listing, never an incremental resume - see
    `ObjectStore.list_keys` for why a drifting clock makes StartAfter a silent
    data-loss bug. A pointer whose manifest is missing or unreadable is
    reported and skipped; one bad object never aborts the whole sync.
    """
    root = root or DEFAULT_RECORD_DIR
    own = catalog is None
    catalog = catalog or cat.Catalog(record_dir=root)
    if store is None:
        if not s3_store.uploads_enabled():
            raise PublishError(
                "LOAD_RECORDS_TO_S3=0 - there is no bucket to sync from. The "
                "local catalog already lists this machine's own recordings.")
        store = ObjectStore.from_env(log=log)
    me = s3_store.recorder_id()
    summary = {"pointers": 0, "ingested": 0, "known": 0, "skipped": [],
               "errors": [], "added_recordings": []}
    try:
        known = cat.known_recording_ids(catalog)
        for item in store.list_keys(POINTER_PREFIX):
            summary["pointers"] += 1
            try:
                ptr = json.loads(store.get_bytes(item["key"]).decode("utf-8"))
            except Exception as e:                      # noqa: BLE001
                summary["errors"].append(f"{item['key']}: unreadable ({e})")
                continue
            ident = (ptr.get("recorder_id"), ptr.get("experiment_id"),
                     ptr.get("recording_id"))
            if not all(ident):
                summary["errors"].append(f"{item['key']}: incomplete pointer")
                continue
            if ident in known:
                summary["known"] += 1
                continue
            key = (ptr.get("manifest") or {}).get("key") or ""
            if store.prefix and key.startswith(store.prefix + "/"):
                key = key[len(store.prefix) + 1:]
            try:
                doc = json.loads(store.get_bytes(key).decode("utf-8"))
            except Exception as e:                      # noqa: BLE001
                summary["errors"].append(f"{ident[2]}: manifest {key} "
                                         f"unreadable ({e})")
                continue
            if not _looks_like_manifest(doc):
                summary["errors"].append(f"{ident[2]}: manifest {key} failed "
                                         f"schema validation")
                continue
            # Our own pointer, read back from the bucket: this machine holds
            # the bytes, so it is local however we learned about it.
            origin = cat.LOCAL if (me and ptr.get("recorder_id") == me) \
                else cat.SYNCED
            res = cat.ingest_manifest(
                catalog, doc, recorder_id=ptr["recorder_id"], origin=origin,
                bucket=(ptr.get("manifest") or {}).get("bucket") or store.bucket,
                archive_status=ptr.get("archive_status") or cat.COMPLETE)
            # It is in the bucket by definition - the pointer is written after
            # the manifest verifies - so its objects are remote-verified facts,
            # not work this machine has to do.
            for obj in cat.objects_of(catalog, res["recording_pk"]):
                cat.set_object_state(catalog, obj.id, cat.CATALOGED,
                                     bucket=(ptr.get("manifest") or {}).get("bucket"))
            cat.set_recording_status(
                catalog, res["recording_pk"],
                archive_status=ptr.get("archive_status") or cat.COMPLETE,
                published=True)
            summary["ingested"] += 1
            summary["added_recordings"].append(list(ident))
            known.add(ident)
            log(f"[archive] learned {ptr['experiment_id']}/{ptr['recording_id']} "
                f"from {ptr['recorder_id']}")
    finally:
        if own:
            catalog.dispose()
    return summary


def recorded_sync_catalog(catalog=None, store=None, root=None, log=print,
                          trigger="cli", sync_id=None):
    """`sync_catalog`, with the outcome written to `catalog_syncs` (Stage 5).

    Every run leaves a row - including one that found nothing and one that
    failed - because "last checked" has to advance on a no-op and has to stay
    put on a failure. Both the CLI and the API go through here, so a sync run
    from a terminal shows up in the panel too.

    Returns the finished row as a dict; re-raises nothing. A failure is a
    `state='failed'` row with the reason, which is what a caller needs to show.
    """
    root = root or DEFAULT_RECORD_DIR
    own = catalog is None
    catalog = catalog or cat.Catalog(record_dir=root)
    # The API allocates the row itself, so it can answer POST with its id
    # before the listing starts.
    sync_id = sync_id or cat.start_sync(catalog, trigger=trigger)
    try:
        try:
            summary = sync_catalog(catalog=catalog, store=store, root=root, log=log)
        except Exception as e:                          # noqa: BLE001
            return cat.finish_sync(catalog, sync_id, cat.SYNC_FAILED,
                                   error=s3_store.redact(e))
        state = cat.SYNC_PARTIAL if summary["errors"] else cat.SYNC_OK
        return cat.finish_sync(catalog, sync_id, state, summary)
    finally:
        if own:
            catalog.dispose()


def _looks_like_manifest(doc):
    return (isinstance(doc, dict) and isinstance(doc.get("experiment"), dict)
            and isinstance(doc.get("recording"), dict)
            and doc["experiment"].get("experiment_id")
            and doc["recording"].get("recording_id")
            and isinstance(doc.get("objects"), list))


def rebuild_catalog(manifest_ref, catalog=None, store=None, root=None, log=print):
    """Recover one recording's catalog rows from its manifest (S6).

    `manifest_ref` is a local path, a recording directory, or an s3:// URI.
    """
    root = root or DEFAULT_RECORD_DIR
    own = catalog is None
    catalog = catalog or cat.Catalog(record_dir=root)
    try:
        local_dir = None
        if str(manifest_ref).startswith("s3://"):
            _, _, rest = str(manifest_ref).partition("s3://")
            bucket, _, key = rest.partition("/")
            store = store or ObjectStore(bucket, prefix=os.environ.get("S3_PREFIX", ""),
                                         log=log)
            doc = json.loads(store.get_bytes(key).decode("utf-8"))
            bucket_name = bucket
        else:
            path = manifest_ref
            if os.path.isdir(long_path(path)):
                local_dir = os.path.abspath(path)
                path = os.path.join(path, MANIFEST_NAME)
            if not exists(path):
                raise PublishError(
                    f"{path} does not exist. Point --manifest at a "
                    f"manifest.json, at the recording directory that contains "
                    f"one, or at an s3:// key.")
            try:
                with open(long_path(path), "rb") as f:
                    doc = json.load(f)
            except (OSError, ValueError) as e:
                raise PublishError(f"{path} could not be read as JSON: {e}")
            local_dir = local_dir or os.path.dirname(os.path.abspath(path))
            bucket_name = os.environ.get("S3_BUCKET", "").strip() or None
        if not _looks_like_manifest(doc):
            raise PublishError(f"{manifest_ref} is not a recorder manifest")
        rid = (doc.get("recorder", {}) or {}).get("recorder_id") \
            or s3_store.recorder_id() or None
        res = cat.ingest_manifest(catalog, doc, recorder_id=rid,
                                  origin=cat.LOCAL if local_dir else cat.SYNCED,
                                  local_dir=local_dir, bucket=bucket_name)
        log(f"[archive] rebuilt {doc['experiment']['experiment_id']}/"
            f"{doc['recording']['recording_id']} from {manifest_ref}")
        return res
    finally:
        if own:
            catalog.dispose()


# ----------------------------------------------------------------------- gc

def gc_candidates(catalog, retention_hours=None):
    """Published recordings whose local bytes are past the retention grace.

    Default retention is "forever" (RECORD_RETENTION_HOURS=0). Local disk
    buffering protects against a remote outage, not against losing this
    machine - so deleting the only copy on the machine that recorded it is
    something an operator has to ask for twice.
    """
    hours = RETENTION_HOURS if retention_hours is None else float(retention_hours)
    if hours <= 0:
        return []
    now = datetime.now(timezone.utc)
    out = []
    with catalog.session() as s:
        from sqlalchemy import select
        for rec in s.scalars(select(cat.Recording).where(
                cat.Recording.published.is_(True),
                cat.Recording.origin == cat.LOCAL,
                cat.Recording.archive_status.in_([cat.COMPLETE, cat.INCOMPLETE]))):
            if not rec.published_at or not rec.local_dir:
                continue
            age_h = (now - _as_utc(rec.published_at)).total_seconds() / 3600.0
            if age_h >= hours and rec.local_state != "collected":
                out.append({"recording_pk": rec.id, "recording_id": rec.recording_id,
                            "local_dir": rec.local_dir,
                            "age_hours": round(age_h, 1)})
    return out


def gc(catalog, retention_hours=None, apply=False, log=print):
    """Delete local video/Parquet for published recordings. Keeps the paper trail.

    The journal and the manifest stay: they are kilobytes, they are what
    `verify` and `rebuild-catalog` read, and a tree that still explains itself
    is worth far more than the space it costs.
    """
    freed = 0
    done = []
    for cand in gc_candidates(catalog, retention_hours):
        rec_dir = cand["local_dir"]
        rec_pk = cand["recording_pk"]
        objs = [o for o in cat.objects_of(catalog, rec_pk)
                if o.kind != "manifest" and o.local_path]
        for obj in objs:
            path = local_path_of(rec_dir, obj)
            if not exists(path):
                continue
            size = getsize(path)
            if apply:
                try:
                    os.unlink(long_path(path))
                except OSError as e:
                    log(f"[archive] could not remove {path}: {e}")
                    continue
                cat.set_object_state(catalog, obj.id, cat.LOCAL_GC_ELIGIBLE)
            freed += size
        if apply:
            cat.set_recording_status(catalog, rec_pk, local_state="collected")
        done.append({**cand, "objects": len(objs)})
    return {"recordings": done, "bytes": freed, "applied": bool(apply)}


# --------------------------------------------------- background publisher

class BackgroundPublisher:
    """One worker thread, so /recording/stop returns as soon as the bytes are
    local and the upload happens behind it.

    Deliberately a single thread: publication is already concurrent *inside* a
    recording, and two recordings publishing at once would just contend for the
    same uplink while making the log unreadable. The queue is unbounded because
    its items are directory names - a backlog of a thousand recordings is a few
    kilobytes of strings, and the real backlog lives on disk anyway.
    """

    def __init__(self, root=None, log=print, catalog=None, store=None,
                 gate=None):
        self.root = root or DEFAULT_RECORD_DIR
        self._log = log
        self._q = queue.Queue()
        self._thread = None
        self._stop = threading.Event()
        self._catalog = catalog
        self._store = store
        # Asked once per recording, immediately before it is published, or None
        # for "whenever a store exists". The server passes the operator's own
        # switch here so uploading can be turned on and off while it runs
        # without rebuilding the S3 client, which needs credentials and is
        # built once at startup. Consulted late on purpose: a backlog queued
        # while the switch was on must not upload if it has since gone off.
        self._gate = gate
        self.last = None
        # The most recent recording handed over, so a status display can speak
        # about it even before the worker has reached it and catalogued it.
        self.latest_submitted = None
        self.fatal = None

    def start(self):
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="archive-publish")
        self._thread.start()
        return self

    def submit(self, rec_dir):
        if rec_dir:
            self.latest_submitted = os.path.abspath(rec_dir)
            self._q.put(self.latest_submitted)

    def _active_store(self):
        """The store to publish with, or None to keep this recording local.

        None is not a failure: publish_recording's local branch is the ordinary
        LOCAL_ONLY path, and a recording that stays local can still be
        uploaded later by `python -m recorder sync`.
        """
        if self._store is None:
            return None
        try:
            return self._store if (self._gate is None or self._gate()) else None
        except Exception as e:                          # noqa: BLE001
            # A switch that cannot be read is not permission to upload.
            self._log(f"[archive] upload switch unreadable ({e!r}) - keeping "
                      f"this recording local")
            return None

    @property
    def uploading(self):
        """True when publication would really go to S3 right now: a store was
        built at startup AND the operator's switch is on. False covers a
        missing bucket or RECORDER_ID as well as the switch being off - either
        way recordings end up LOCAL_ONLY."""
        return self._active_store() is not None

    @property
    def enabled(self):
        """Kept as an attribute name for the status document. Now dynamic: it
        used to be read from the environment once, which cannot answer a
        question the operator can change while the server runs."""
        return self.uploading

    def submit_backlog(self):
        """Everything unpublished on disk. Run at startup: this is how a
        recording made during an S3 outage publishes itself later without
        anyone remembering to type `sync`."""
        try:
            for rec_dir, _doc in pending_recordings(self.root, self._catalog):
                self.submit(rec_dir)
        except Exception as e:                          # noqa: BLE001
            self._log(f"[archive] could not scan for pending recordings: {e!r}")

    def stop(self, timeout=5.0):
        self._stop.set()
        self._q.put(None)
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _run(self):
        while not self._stop.is_set():
            rec_dir = self._q.get()
            if rec_dir is None:
                return
            try:
                self.last = publish_recording(
                    rec_dir, catalog=self._catalog, store=self._active_store(),
                    log=self._log)
            except (S3ConfigError, KeyCollision) as e:
                # Configuration is wrong, or two machines are colliding.
                # Neither improves by trying the next recording, and repeating
                # it per recording buries the message.
                self.fatal = str(e)
                self._log(f"[archive] STOPPING PUBLISHER - {s3_store.redact(e)}")
                return
            except Exception as e:                      # noqa: BLE001
                self.last = {"dir": rec_dir, "published": False,
                             "errors": [str(e)]}
                self._log(f"[archive] {rec_dir}: {s3_store.redact(e)}")

    def status(self):
        return {"enabled": self.enabled, "queued": self._q.qsize(),
                "running": self._thread is not None and self._thread.is_alive(),
                "fatal": self.fatal, "last": self.last}
