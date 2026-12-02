"""The retrieval API (storage_plan.md Stages 5-6, storage_protocol.md S8).

A separate process from the capture server, on purpose: reading Parquet,
downloading from the bucket and writing exports must never compete with
inference for the capture machine's CPU or the server's event loop.

    GET  /health/live
    GET  /health/ready
    GET  /api/v1/experiments?limit=&cursor=&subject_id=&recorder_id=&date_from=&date_to=
    GET  /api/v1/experiments/{experiment_id}
    GET  /api/v1/experiments/{experiment_id}/parts
    GET  /api/v1/experiments/{experiment_id}/parts/{part_id}/playback
    GET  /api/v1/experiments/{experiment_id}/parts/{part_id}/video   local file, Range
    GET  /api/v1/experiments/{experiment_id}/recording   any recording, with its reason
    GET  /api/v1/experiments/{experiment_id}/keypoints?start_s=&end_s=
    GET  /api/v1/experiments/{experiment_id}/annotations?start_s=&end_s=
    GET  /api/v1/catalog/options   the archive page's filter cascade
    POST /exports/estimate         what a selection would transfer, no job
    POST /exports                  -> 202, a job
    GET  /exports, /exports/{id}, /exports/{id}/files, /exports/{id}/files/{name}
    POST /catalog/sync             -> 202, a job   (Refresh from bucket)
    GET  /catalog/sync

    GET  /                         the archive web UI (Stage 6)

The archive web UI (`data_retrieval_api/static/`) is a static page served by
this process at `/`, after every API route, so it calls these endpoints from
the same origin and the API needs no CORS. ARCHIVE_WEB_STATIC points it at
another directory. Every response carries the page's security headers
(`security_headers`): a Content-Security-Policy whose media-src allows only
this origin and the bucket's endpoint, nosniff and no-referrer.

Status codes are S8's and they come from `recorder.retrieval`'s exception
types, never from a lookup here: 404 absent, 409 publication state, 422 bad or
oversized interval, 503 the archive is unreachable right now (with
Retry-After). There is no code path that turns an S3 error into an empty
success.

Every handler is a plain `def`, so FastAPI runs it on its worker thread pool,
and the blocking work inside is bounded again explicitly: keypoint reads by a
semaphore, exports by a pool of EXPORT_CONCURRENCY (default 1, so a retrieval
cannot starve the publisher's uploads of bandwidth), catalog syncs by one flag.

This service holds the S3 credentials. The web page does not, and never needs
them: it asks here, and the listing or download happens where the keys are.
It gets presigned URLs for bucket video and nothing else.

Every POST must be `application/json` (415 otherwise). With the page on the
same origin that is what stops a plain cross-site HTML form from starting an
export or a sync: a form cannot send that content type without a preflight.
"""

import os
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Union

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from recorder import catalog as cat
from recorder import retrieval as rt
from recorder.annotations import AnnotationReader, annotations_window
from recorder.export import default_export_dir, output_dir, run_export
from s3_routines import publish, s3_store


def _num(name, default, cast=float):
    raw = os.environ.get(name, "").strip()
    try:
        return cast(raw) if raw else default
    except ValueError:
        return default


class ExportRequest(BaseModel):
    experiment_id: str
    recording_id: Optional[str] = None
    recorder_id: Optional[str] = None
    camera_id: Optional[str] = None
    analysis_run_id: Optional[str] = None
    # S8: int64 nanoseconds travel as decimal strings; ints are accepted too
    from_ns: Optional[Union[int, str]] = None
    to_ns: Optional[Union[int, str]] = None
    kinds: List[str] = ["keypoints"]
    format: str = "parquet"
    video_mode: str = "merged"
    controller_overlay: bool = False
    keypoints_overlay: bool = False


STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
API_PREFIXES = ("/api/", "/exports", "/catalog", "/health")


class Service:
    """State that outlives a request: the catalog, the store, the jobs."""

    PROBE_RETRY_S = 300.0

    def __init__(self, catalog=None, store=None, export_dir=None, presign_client=None,
                 log=print):
        self._catalog = catalog
        self._store = store
        self._store_built = store is not None
        self._presign_client = presign_client
        self.log = log
        self.export_dir = export_dir or default_export_dir()
        self.export_dir_host = os.environ.get("EXPORT_DIR_HOST", "").strip()
        self.max_window_ns = int(_num("KEYPOINTS_MAX_WINDOW_S", 120.0) * rt.NS)
        self.max_rows = _num("KEYPOINTS_MAX_ROWS", 20000, int)
        self.presign_ttl_s = _num("PRESIGN_TTL_S", 900, int)
        self.cache = rt.ChunkCache(_num("CHUNK_CACHE_MB", 256.0) * 1024 * 1024)
        self._reads = threading.BoundedSemaphore(_num("API_READ_CONCURRENCY", 4, int))
        self._exports = ThreadPoolExecutor(
            max_workers=max(1, _num("EXPORT_CONCURRENCY", 1, int)),
            thread_name_prefix="export")
        self.jobs = {}
        self._jobs_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self.sync_running = None
        self._ready_cache = (0.0, None)
        self._init_lock = threading.Lock()
        # The page moves a dropdown and asks for options; re-reading every
        # recording for each of those is wasted work. Short-lived, and dropped
        # the moment a sync finishes, so a refresh is visible at once.
        self.snapshot_ttl_s = _num("CATALOG_SNAPSHOT_TTL_S", 5.0)
        self._snapshot = (0.0, None)
        self.default_vis_min = min(1.0, max(0.0, _num("VIS_MIN", 0.25)))
        self._probe_lock = threading.Lock()
        self._probe_failed = {}                 # part_id -> monotonic time
        self.annotations = AnnotationReader()

    def snapshot(self):
        stamp, snap = self._snapshot
        if snap is not None and time.monotonic() - stamp < self.snapshot_ttl_s:
            return snap
        snap = rt.load_snapshot(self.catalog)
        self._snapshot = (time.monotonic(), snap)
        return snap

    def invalidate_snapshot(self):
        self._snapshot = (0.0, None)

    def verify_timing(self, detail):
        """Measure the encoder shift of playable parts nobody has measured.

        Parts recorded before the recorder reconciled its timestamps store
        video times that are off by the B-frame delay; without the shift the
        page's exact frame match draws (almost) nothing. Reading the first
        packets is a few ranged requests, so do it when a recording is opened
        instead of relying on someone running `probe-offsets`. Returns True
        when something was measured (the caller re-reads). A part that could
        not be measured is not retried for RETRY_S.
        """
        now = time.monotonic()
        todo = [p["part_id"] for c in detail.get("cameras", []) for p in c["parts"]
                if not p["timing_verified"] and p["playback_sources"]
                and now - self._probe_failed.get(p["part_id"], -1e9) > self.PROBE_RETRY_S]
        if not todo:
            return False
        with self._probe_lock:
            try:
                out = rt.probe_offsets(self.catalog, store=self.store, part_ids=todo,
                                       log=self.log)
            except Exception as e:                      # noqa: BLE001
                self.log(f"[api] measuring video timing failed: {e!r}")
                out = {"measured": 0, "from_manifest": 0,
                       "failed": [(pid, repr(e)) for pid in todo]}
            for what, why in out["failed"]:
                self.log(f"[api] video timing of {what} not measured: {why}")
            if out["failed"]:
                for pid in todo:
                    self._probe_failed[pid] = now
            return bool(out["measured"] or out["from_manifest"])

    # ------------------------------------------------------------ resources
    @property
    def catalog(self):
        with self._init_lock:
            if self._catalog is None:
                self._catalog = cat.Catalog(
                    record_dir=os.environ.get("RECORD_DIR", "/app/recordings"))
            return self._catalog

    @property
    def store(self):
        """The bucket, or None when S3_BUCKET is unset. Retrieval does not
        care about LOAD_RECORDS_TO_S3 - a machine that never uploads can still
        read what the other rigs published."""
        with self._init_lock:
            if not self._store_built:
                self._store_built = True
                bucket = os.environ.get("S3_BUCKET", "").strip()
                if bucket:
                    self._store = s3_store.ObjectStore.from_env(log=self.log)
            return self._store

    def presign_client(self):
        if self._presign_client is None:
            public = os.environ.get("S3_PUBLIC_ENDPOINT_URL", "").strip()
            self._presign_client = (s3_store.make_client(endpoint_url=public)
                                    if public else self.store.client)
        return self._presign_client

    def host_path(self, path):
        if not path:
            return None
        if not self.export_dir_host:
            return path
        rel = os.path.relpath(path, self.export_dir).replace(os.sep, "/")
        return self.export_dir_host.rstrip("/\\") + "/" + rel

    # --------------------------------------------------------------- exports
    def start_export(self, req):
        selection = req if isinstance(req, dict) else req.model_dump()
        # Planned here, in the request, so 404 / 409 / 422 come back as the
        # response to POST rather than as a job that fails a second later.
        p = rt.plan(self.catalog, selection)
        job_id = uuid.uuid4().hex
        job = {"export_id": job_id, "state": "queued",
               "created_at": rt.now_iso(), "finished_at": None,
               "selection": {k: (str(v) if k in ("from_ns", "to_ns") else v)
                             for k, v in p["selection"].items()},
               "objects_done": 0, "objects_total": p["objects_total"],
               "bytes_done": 0, "bytes_total": p["bytes_total"],
               "estimate": rt.describe_estimate(p),
               "path": output_dir(self.export_dir, p), "host_path": None,
               "resumed": 0, "error": None, "status": None, "phase": "queued"}
        job["host_path"] = self.host_path(job["path"])
        with self._jobs_lock:
            self.jobs[job_id] = job
        self._exports.submit(self._run_export, job_id, selection, p)
        return dict(job)

    def _run_export(self, job_id, selection, p):
        job = self.jobs[job_id]
        job["state"] = job["phase"] = "running"

        def progress(st):
            job.update({k: st[k] for k in ("objects_done", "objects_total",
                                           "bytes_done", "bytes_total", "phase",
                                           "resumed")})

        try:
            res = run_export(self.catalog, selection, out_root=self.export_dir,
                             store=self.store, progress=progress, log=self.log, p=p)
            job.update(state="done", phase="done", path=res["path"],
                       host_path=self.host_path(res["path"]),
                       files=[f["path"] for f in res["files"]])
        except rt.RetrievalError as e:
            job.update(state="failed", error=e.detail, status=e.status)
        except Exception as e:                          # noqa: BLE001
            job.update(state="failed", error=s3_store.redact(e), status=500)
            self.log(f"[api] export {job_id} failed: {s3_store.redact(e)!r}")
        finally:
            job["finished_at"] = rt.now_iso()

    # ------------------------------------------------------------------ sync
    def start_sync(self):
        with self._sync_lock:
            if self.sync_running is not None:
                return self.sync_running, False
            if self.store is None:
                raise rt.ArchiveUnavailable(
                    "no bucket is configured for this service (S3_BUCKET), so "
                    "there is nothing to refresh from")
            sync_id = cat.start_sync(self.catalog, trigger="api")
            self.sync_running = sync_id
        threading.Thread(target=self._run_sync, args=(sync_id,), daemon=True,
                         name="catalog-sync").start()
        return sync_id, True

    def _run_sync(self, sync_id):
        try:
            publish.recorded_sync_catalog(catalog=self.catalog, store=self.store,
                                          log=self.log, trigger="api",
                                          sync_id=sync_id)
        finally:
            with self._sync_lock:
                self.sync_running = None
            self.invalidate_snapshot()

    def sync_state(self):
        st = cat.sync_status(self.catalog)
        return {"running": self.sync_running is not None,
                "running_sync_id": self.sync_running, **st}

    # ----------------------------------------------------------------- ready
    def ready(self):
        from sqlalchemy import text
        out = {"catalog": None, "archive": None}
        try:
            with self.catalog.session() as s:
                s.execute(text("select 1"))
            out["catalog"] = {"ok": True}
        except Exception as e:                          # noqa: BLE001
            out["catalog"] = {"ok": False, "error": str(e)}
        # S8: remote checks bounded and cached - a readiness probe hitting the
        # bucket every second would be its own small outage.
        stamp, cached = self._ready_cache
        if cached is not None and time.monotonic() - stamp < 30:
            out["archive"] = cached
        elif self.store is None:
            out["archive"] = {"ok": None, "note": "no bucket configured"}
        else:
            try:
                self.store.list_keys(publish.POINTER_PREFIX, limit=1)
                archive = {"ok": True, "bucket": self.store.bucket}
            except Exception as e:                      # noqa: BLE001
                archive = {"ok": False, "error": s3_store.redact(e)}
            self._ready_cache = (time.monotonic(), archive)
            out["archive"] = archive
        return out


def media_sources(endpoint):
    """The CSP media-src for presigned bucket video.

    `endpoint` is the S3 endpoint as a browser reaches it (S3_PUBLIC_ENDPOINT_URL,
    else S3_ENDPOINT_URL). Both addressing styles are allowed: path-style URLs
    use the endpoint's host, virtual-hosted ones <bucket>.<host>. With no
    endpoint (AWS default), any https origin, rather than a page that cannot
    play.
    """
    from urllib.parse import urlsplit
    u = urlsplit((endpoint or "").strip())
    if not (u.scheme and u.netloc):
        return "'self' https:"
    return f"'self' {u.scheme}://{u.netloc} {u.scheme}://*.{u.netloc}"


def security_headers(endpoint):
    return {
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; "
            f"media-src {media_sources(endpoint)}; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }


def create_app(service=None):
    svc = service or Service()
    app = FastAPI(title="videoserver archive API",
                  description="Stage 5 retrieval: storage_protocol.md S8")
    app.state.service = svc

    @app.exception_handler(rt.RetrievalError)
    def _retrieval_error(_request: Request, exc: rt.RetrievalError):
        headers = {"Retry-After": "30"} if exc.status == 503 else None
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail},
                            headers=headers)

    @app.exception_handler(cat.CatalogMissing)
    def _no_catalog(_request: Request, exc: cat.CatalogMissing):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.middleware("http")
    async def _json_posts_only(request: Request, call_next):
        # A cross-site <form> can POST text/plain, urlencoded or multipart
        # without a CORS preflight; it cannot send application/json. Refusing
        # everything else is what keeps a page on another origin from
        # starting exports or syncs here.
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            ctype = request.headers.get("content-type", "")
            if ctype.split(";")[0].strip().lower() != "application/json":
                return JSONResponse(status_code=415, content={
                    "detail": "request body must be application/json"})
        return await call_next(request)

    # the bucket's address as a browser reaches it - the same endpoint the
    # playback URLs are signed for
    endpoint = (os.environ.get("S3_PUBLIC_ENDPOINT_URL", "").strip()
                or os.environ.get("S3_ENDPOINT_URL", "").strip())
    headers = security_headers(endpoint)
    svc.log(f"[api] archive page media-src {media_sources(endpoint)}")

    # added last, so it is the outermost: the 415s above get the headers too
    @app.middleware("http")
    async def _headers(request: Request, call_next):
        response = await call_next(request)
        for k, v in headers.items():
            response.headers.setdefault(k, v)
        if not request.url.path.startswith(API_PREFIXES):
            # page modules change with a deploy: revalidate rather than guess
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    # ---------------------------------------------------------------- health
    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        doc = svc.ready()
        ok = bool((doc["catalog"] or {}).get("ok"))
        return JSONResponse(status_code=200 if ok else 503,
                            content={"ready": ok, **doc})

    # ----------------------------------------------------------- experiments
    @app.get("/api/v1/experiments")
    def experiments(limit: int = Query(50, ge=1, le=500), cursor: Optional[str] = None,
                    subject_id: Optional[str] = None,
                    recorder_id: Optional[str] = None,
                    arena_id: Optional[str] = None,
                    protocol_id: Optional[str] = None,
                    rat_id: Optional[str] = None,
                    date_from: Optional[str] = None, date_to: Optional[str] = None,
                    retrievable_only: bool = False):
        """Experiments, still grouped by this machine's experiment_id.

        Deliberately not re-grouped around the session when the archive tree
        arrived: this is the documented listing that scripts page through, and
        `arena_id` / `protocol_id` / `rat_id` are added as filters and as
        fields rather than as a new shape. The web UI browses by session
        instead - that is `GET /api/v1/catalog/options`.

        Grouped here rather than through `retrieval.options()`, so a change to
        the UI's cascade cannot quietly change this endpoint's contract.
        """
        snap = rt.load_snapshot(svc.catalog)
        recs = [r for r in snap["recordings"]
                if (not retrievable_only or r["retrievable"])
                and (recorder_id is None or r["recorder_id"] == recorder_id)
                and (subject_id is None or r["subject_id"] == subject_id)
                and (arena_id is None or r["arena_id"] == arena_id)
                and (protocol_id is None or r["protocol_id"] == protocol_id)
                and (rat_id is None or r["rat_id"] == rat_id)
                and (date_from is None or (r["started_date"] or "") >= date_from)
                and (date_to is None or (r["started_date"] or "") <= date_to)]
        by_exp = OrderedDict()                    # rows are already newest first
        for r in recs:
            by_exp.setdefault(r["experiment_id"], []).append(r)
        items = []
        for experiment_id, rows in by_exp.items():
            items.append({
                "experiment_id": experiment_id, "name": rows[0]["experiment_name"],
                "subject_id": rows[0]["subject_id"],
                "latest_started_at": rows[0]["started_at"],
                "recordings": len(rows),
                "retrievable_recordings": sum(1 for r in rows if r["retrievable"]),
                "rigs": sorted({r["recorder_id"] for r in rows}),
                # the archive identity of the newest recording; "" for one made
                # before the ids existed, and not necessarily the same across
                # every recording of a long-lived experiment name
                "arena_id": rows[0]["arena_id"],
                "protocol_id": rows[0]["protocol_id"],
                "rat_id": rows[0]["rat_id"],
                "sessions": sorted({r["session_id"] for r in rows if r["session_id"]}),
            })
        # stable cursor: (latest_started_at, experiment_id), newest first
        items.sort(key=lambda i: (i["latest_started_at"] or "", i["experiment_id"]),
                   reverse=True)
        if cursor:
            started, _, eid = cursor.partition("|")
            items = [i for i in items
                     if ((i["latest_started_at"] or ""), i["experiment_id"])
                     < (started, eid)]
        page = items[:limit]
        nxt = None
        if len(items) > limit:
            last = page[-1]
            nxt = f"{last['latest_started_at'] or ''}|{last['experiment_id']}"
        return {"items": page, "next_cursor": nxt}

    @app.get("/api/v1/experiments/{experiment_id}")
    def experiment(experiment_id: str, recording_id: Optional[str] = None,
                   recorder_id: Optional[str] = None):
        snap = rt.load_snapshot(svc.catalog)
        recs = [r for r in snap["recordings"] if r["experiment_id"] == experiment_id]
        if not recs:
            raise rt.NotFound(f"experiment {experiment_id!r} is not in the catalog")
        selected, reason = None, None
        try:
            rec, _ = rt.resolve_recording(svc.catalog, experiment_id, recording_id,
                                         recorder_id)
            selected = rt.recording_options(svc.catalog, rec.id)
            selected.update(recording_id=rec.recording_id, recorder_id=rec.recorder_id,
                            archive_status=rec.archive_status,
                            duration_ns=str(rec.duration_ns or 0))
            for c in selected["cameras"]:
                c["coverage"] = {k: str(v) for k, v in c["coverage"].items()}
                for part in c["parts"]:
                    part["start_ns"] = None if part["start_ns"] is None \
                        else str(part["start_ns"])
                    part["end_ns"] = None if part["end_ns"] is None \
                        else str(part["end_ns"])
        except rt.NotRetrievable as e:
            if recording_id:
                raise
            reason = e.detail
        return {"experiment_id": experiment_id, "name": recs[0]["experiment_name"],
                "subject_id": recs[0]["subject_id"],
                "recordings": [{k: (str(v) if k == "duration_ns" else v)
                               for k, v in r.items() if k != "local_dir"}
                              for r in recs],
                "published_recording": selected, "reason": reason}

    @app.get("/api/v1/experiments/{experiment_id}/recording")
    def recording(experiment_id: str, recording_id: Optional[str] = None,
                 recorder_id: Optional[str] = None):
        """Detail for any recording, retrievable or not - the archive page's
        view of one selection. The S8 detail endpoint above keeps its 409 for
        an unpublished recording; this one answers with `retrievable: false`
        and the reason, so the page can explain a disabled button."""
        d = rt.recording_detail(svc.catalog, experiment_id, recording_id, recorder_id)
        if d["retrievable"] and svc.verify_timing(d):
            d = rt.recording_detail(svc.catalog, experiment_id, recording_id, recorder_id)
        return d

    @app.get("/api/v1/experiments/{experiment_id}/parts")
    def parts(experiment_id: str, recording_id: Optional[str] = None,
              recorder_id: Optional[str] = None, camera_id: Optional[str] = None):
        p = rt.plan(svc.catalog, {"experiment_id": experiment_id,
                                  "recording_id": recording_id,
                                  "recorder_id": recorder_id,
                                  "camera_id": camera_id, "kinds": ["video"]})
        d = rt.recording_options(svc.catalog, p["recording"]["recording_pk"])
        cam = next(c for c in d["cameras"]
                   if c["camera_id"] == p["camera"]["camera_id"])
        planned = {i["part_index"] for i in p["items"]}
        return {
            "experiment_id": experiment_id,
            "recording_id": p["selection"]["recording_id"],
            "recorder_id": p["selection"]["recorder_id"],
            "camera_id": p["camera"]["camera_id"],
            "parts": [{"part_id": c["part_id"],
                       "part_index": c["part_index"],
                       "start_ns": str(c["start_ns"]), "end_ns": str(c["end_ns"]),
                       "offset_s": c["start_ns"] / rt.NS,
                       "duration_s": (c["end_ns"] - c["start_ns"]) / rt.NS,
                       "size_bytes": str(c["size_bytes"]),
                       # from what exists, not from the export's preference for
                       # a local copy: in the bucket AND on disk is playable
                       "playable": bool(c["playback_sources"]),
                       "playback_sources": c["playback_sources"],
                       "presentation_offset_ns": None if c["presentation_offset_ns"] is None
                       else str(c["presentation_offset_ns"]),
                       "presentation_offset_applied": c["presentation_offset_applied"],
                       "timing_verified": c["timing_verified"]}
                      for c in cam["parts"] if c["part_index"] in planned],
            "gaps": p["missing"],
        }

    @app.get("/api/v1/experiments/{experiment_id}/parts/{part_id}/playback")
    def playback(experiment_id: str, part_id: str, recording_id: Optional[str] = None,
                 recorder_id: Optional[str] = None):
        # Ownership, server-side: the part must belong to THIS recording of THIS
        # experiment. The request names a part id, never a bucket or a key.
        found = rt.part_for_playback(svc.catalog, experiment_id, part_id,
                                     recording_id, recorder_id)
        rec, part, obj = found["recording"], found["part"], found["object"]
        doc = {"part_id": part_id, "part_index": part.part_index,
               "start_ns": str(part.start_ns),
               "duration_s": ((part.end_ns or 0) - (part.start_ns or 0)) / rt.NS}
        # Bucket first: a viewer elsewhere should not stream from the rig's
        # disk when the archive has the same bytes.
        if "bucket" in found["sources"] and svc.store is not None:
            try:
                url = svc.store.presign_get(obj.object_key, svc.presign_ttl_s,
                                            client=svc.presign_client())
            except Exception as e:                      # noqa: BLE001
                # signing is local (no request), so this is configuration -
                # missing credentials - and must not look like a server bug
                raise rt.ArchiveUnavailable(f"cannot sign a playback URL: "
                                            f"{s3_store.redact(e)}")
            expires = datetime.now(timezone.utc) + timedelta(seconds=svc.presign_ttl_s)
            return dict(doc, source="bucket", url=url, expires_at=expires.isoformat())
        if "local" in found["sources"]:
            return dict(doc, source="local", expires_at=None,
                        url=f"/api/v1/experiments/{experiment_id}/parts/{part_id}/video"
                            f"?recording_id={rec.recording_id}"
                            f"&recorder_id={rec.recorder_id or ''}")
        raise rt.ArchiveUnavailable("no bucket is configured for this service, and "
                                    "the part is not on this machine's disk")

    @app.get("/api/v1/experiments/{experiment_id}/parts/{part_id}/video")
    def video(experiment_id: str, part_id: str, recording_id: Optional[str] = None,
              recorder_id: Optional[str] = None):
        """A local video part, streamed with Range/206/416.

        The S8 streaming proxy, scoped to local files: bucket video never
        comes through here. FileResponse reads in chunks and stops when the
        client goes away, so a seek or a closed tab costs nothing further.
        """
        found = rt.part_for_playback(svc.catalog, experiment_id, part_id,
                                     recording_id, recorder_id)
        if not found["local_path"]:
            raise rt.NotRetrievable(f"part {found['part'].part_index} is not on this "
                                    f"machine's disk - use /playback for its URL")
        from recorder.layout import long_path
        return FileResponse(long_path(found["local_path"]), media_type="video/mp4",
                            headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/v1/experiments/{experiment_id}/keypoints")
    def keypoints(experiment_id: str, start_s: float = 0.0, end_s: float = 30.0,
                  recording_id: Optional[str] = None,
                  recorder_id: Optional[str] = None,
                  camera_id: Optional[str] = None,
                  analysis_run_id: Optional[str] = None):
        if not svc._reads.acquire(timeout=30):
            raise rt.ArchiveUnavailable("too many keypoint reads in progress")
        try:
            return rt.keypoints_window(
                svc.catalog,
                {"experiment_id": experiment_id, "recording_id": recording_id,
                 "recorder_id": recorder_id, "camera_id": camera_id,
                 "analysis_run_id": analysis_run_id,
                 "from_ns": int(round(start_s * rt.NS)),
                 "to_ns": int(round(end_s * rt.NS))},
                store=svc.store, cache=svc.cache,
                max_window_ns=svc.max_window_ns, max_rows=svc.max_rows) | {
                    # where the page's visibility slider starts: the same
                    # VIS_MIN the live windows use
                    "default_vis_min": svc.default_vis_min}
        finally:
            svc._reads.release()

    @app.get("/api/v1/experiments/{experiment_id}/annotations")
    def annotations(experiment_id: str, start_s: float = 0.0, end_s: float = 30.0,
                    recording_id: Optional[str] = None,
                    recorder_id: Optional[str] = None,
                    camera_id: Optional[str] = None):
        if not svc._reads.acquire(timeout=30):
            raise rt.ArchiveUnavailable("too many annotation reads in progress")
        try:
            return annotations_window(
                svc.catalog, {"experiment_id": experiment_id, "recording_id": recording_id,
                              "recorder_id": recorder_id, "camera_id": camera_id,
                              "from_ns": int(round(start_s * rt.NS)),
                              "to_ns": int(round(end_s * rt.NS))},
                store=svc.store, cache=svc.cache, reader=svc.annotations,
                max_window_ns=svc.max_window_ns, max_rows=svc.max_rows)
        finally:
            svc._reads.release()

    # --------------------------------------------------------------- catalog
    @app.get("/api/v1/catalog/options")
    def catalog_options(recorder_id: Optional[str] = None,
                        arena_id: Optional[str] = None,
                        protocol_id: Optional[str] = None,
                        rat_id: Optional[str] = None,
                        date_from: Optional[str] = None,
                        date_to: Optional[str] = None,
                        session_key: Optional[str] = None):
        """The filter cascade, exactly `retrieval.options()`: each level's
        choices given the levels above it.

        The levels are the archive tree of s3_layout.md - arena, protocol, rat,
        date, session, recording - with the rig on top. `local_dir` never
        leaves the API.
        """
        snap = svc.snapshot()
        added = ((snap["sync"] or {}).get("last_success") or {}).get(
            "added_recordings") or []
        new = {tuple(x) for x in added}
        opts = rt.options(snap["recordings"], rig=recorder_id, arena=arena_id,
                          protocol=protocol_id, rat=rat_id,
                          date_from=date_from, date_to=date_to,
                          session=session_key)
        recordings = []
        for r in opts["recordings"]:
            row = {k: v for k, v in r.items() if k not in ("local_dir", "recording_pk")}
            row["duration_ns"] = str(r["duration_ns"])
            row["new"] = (r["recorder_id"], r["experiment_id"], r["recording_id"]) in new \
                or [r["recorder_id"], r["experiment_id"], r["recording_id"]] in added
            recordings.append(row)
        return {"rigs": opts["rigs"], "arenas": opts["arenas"],
                "protocols": opts["protocols"], "rats": opts["rats"],
                "dates": opts["dates"], "sessions": opts["sessions"],
                "recordings": recordings, "recording_count": len(snap["recordings"]),
                "sync": snap["sync"], "sync_running": svc.sync_running is not None,
                "new_recordings": [list(x) for x in added]}

    # --------------------------------------------------------------- exports
    @app.post("/exports/estimate")
    def estimate_export(req: ExportRequest):
        """What `POST /exports` would transfer, from the catalog alone. Same
        plan, same errors - the number shown is the number fetched."""
        p = rt.plan(svc.catalog, req.model_dump())
        by_kind = {}
        for i in p["items"]:
            k = by_kind.setdefault(i["kind"], {"objects": 0, "bytes": 0})
            k["objects"] += 1
            k["bytes"] += i["size_bytes"]
        return {"estimate": rt.describe_estimate(p),
                "objects_total": p["objects_total"],
                "bytes_total": str(p["bytes_total"]),
                "objects_local": p["objects_local"], "bytes_local": str(p["bytes_local"]),
                "objects_bucket": p["objects_bucket"],
                "bytes_bucket": str(p["bytes_bucket"]),
                "by_kind": {k: {"objects": v["objects"], "bytes": str(v["bytes"])}
                            for k, v in by_kind.items()},
                "missing": p["missing"],
                "window": {"from_ns": str(p["window"]["from_ns"]),
                           "to_ns": str(p["window"]["to_ns"])},
                "path": output_dir(svc.export_dir, p),
                "host_path": svc.host_path(output_dir(svc.export_dir, p))}

    @app.post("/exports", status_code=202)
    def create_export(req: ExportRequest):
        return svc.start_export(req)

    @app.get("/exports")
    def list_exports():
        with svc._jobs_lock:
            jobs = sorted(svc.jobs.values(), key=lambda j: j["created_at"],
                          reverse=True)
        return {"exports": [dict(j) for j in jobs[:50]]}

    @app.get("/exports/{export_id}")
    def get_export(export_id: str):
        job = svc.jobs.get(export_id)
        if job is None:
            raise rt.NotFound(f"no export {export_id} - jobs are kept in memory "
                              f"and forgotten when the API restarts; the files "
                              f"are not")
        return dict(job)

    def _export_files(export_id):
        """The files an export produced, from its own export.json - the only
        names /files will serve. Never a path taken from the request."""
        import json
        job = svc.jobs.get(export_id)
        if job is None:
            raise rt.NotFound(f"no export {export_id} - jobs are kept in memory "
                              f"and forgotten when the API restarts; the files "
                              f"are not")
        if job["state"] != "done":
            raise rt.NotRetrievable(f"export {export_id} is {job['state']} - its "
                                    f"files are not ready")
        from recorder.layout import long_path
        root = job["path"]
        try:
            with open(long_path(os.path.join(root, "export.json")),
                      encoding="utf-8") as f:
                doc = json.load(f)
        except OSError:
            raise rt.ArchiveInconsistent(f"export {export_id}: export.json is gone "
                                         f"from {root}")
        files = [{"name": x["path"], "kind": x.get("kind"),
                  "size_bytes": str(x.get("size_bytes") or 0),
                  "sha256": x.get("sha256")} for x in doc.get("files", [])]
        files.append({"name": "export.json", "kind": "manifest",
                      "size_bytes": str(os.path.getsize(long_path(
                          os.path.join(root, "export.json")))), "sha256": None})
        return root, files

    @app.get("/exports/{export_id}/files")
    def export_files(export_id: str):
        _, files = _export_files(export_id)
        return {"export_id": export_id,
                "files": [dict(f, url=f"/exports/{export_id}/files/{f['name']}")
                          for f in files]}

    @app.get("/exports/{export_id}/files/{name:path}")
    def export_file(export_id: str, name: str):
        root, files = _export_files(export_id)
        if name not in {f["name"] for f in files}:
            raise rt.NotFound(f"{name!r} is not a file of export {export_id}")
        from recorder.layout import long_path
        path = os.path.join(root, name.replace("/", os.sep))
        if not os.path.isfile(long_path(path)):
            raise rt.ArchiveInconsistent(f"export {export_id}: {name} is listed in "
                                         f"export.json but missing from {root}")
        media = {".mp4": "video/mp4", ".json": "application/json",
                 ".csv": "text/csv",
                 ".parquet": "application/vnd.apache.parquet"}.get(
            os.path.splitext(name)[1].lower(), "application/octet-stream")
        return FileResponse(long_path(path), media_type=media,
                            filename=os.path.basename(name))

    # ------------------------------------------------------------------ sync
    @app.post("/catalog/sync", status_code=202)
    def start_sync():
        sync_id, started = svc.start_sync()
        return {"sync_id": sync_id, "started": started}

    @app.get("/catalog/sync")
    def sync_state():
        return svc.sync_state()

    # The archive page, mounted after every API route, so a static file can
    # never shadow an endpoint.
    static = os.environ.get("ARCHIVE_WEB_STATIC", "").strip() or STATIC_DIR
    if os.path.isdir(static):
        from fastapi.staticfiles import StaticFiles
        app.mount("/", StaticFiles(directory=static, html=True), name="archive_web")
    else:
        svc.log(f"[api] no archive page at {static}; serving the API only")

    return app


app = create_app()
