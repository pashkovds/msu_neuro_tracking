"""Getting recordings back out: the catalog queries Stage 5 is built on.

One module, two callers, on purpose:

    data_retrieval_api/  the HTTP service (S8), the export / sync jobs, and
                         everything the archive web UI asks: which fields to
                         offer, what a selection will cost, what to play
    recorder export      the CLI

The web UI's estimate and the export that follows it run *the same* `plan()`,
so "you are about to pull 14 GB" is the number the export then transfers, not
a second calculation that can drift from it.

Everything here reads the catalog; nothing here talks to S3 except
`load_chunk`. The module imports without boto3 or pyarrow installed.

Time throughout is the recording's own axis: nanoseconds since capture started,
the same `start_rel_ns` / `end_rel_ns` the manifest gives each part. Intervals
are half-open, `[from_ns, to_ns)`, and overlap is the S7 test
`start_ns < to_ns AND end_ns > from_ns` - which is what keeps a 30 s request
from reading every chunk of a two-hour session.

Errors carry their S8 status code, so the API maps them without a lookup table
and the CLI can print the same sentence:

    NotFound             404  no such experiment / recording / camera / run
    NotRetrievable       409  exists, but its publication state forbids it
    InvalidRequest       422  bad window, oversized window, unknown kind
    ArchiveUnavailable   503  the bucket is unreachable right now - retry
    ArchiveInconsistent  500  the catalog names an object the archive lacks
"""

import io
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone

KINDS = ("video", "frames", "keypoints")
TABLE_KINDS = ("frames", "keypoints")
FORMATS = ("parquet", "csv")

# archive_status values, repeated so this module's pure functions work without
# importing SQLAlchemy through catalog.py
COMPLETE, INCOMPLETE, LOCAL_ONLY = "COMPLETE", "INCOMPLETE", "LOCAL_ONLY"
PENDING, UPLOADING, FAILED = "PENDING", "UPLOADING", "FAILED"
NS = 1_000_000_000


# ------------------------------------------------------------------- errors

class RetrievalError(Exception):
    status = 500

    def __init__(self, detail):
        super().__init__(detail)
        self.detail = str(detail)


class NotFound(RetrievalError):
    status = 404


class NotRetrievable(RetrievalError):
    status = 409


class InvalidRequest(RetrievalError):
    status = 422


class ArchiveUnavailable(RetrievalError):
    status = 503


class ArchiveInconsistent(RetrievalError):
    status = 500


# ------------------------------------------------------------------ helpers

def iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def fmt_hms(ns):
    """ns -> 'hh:mm:ss', or 'hh:mm:ss.fff' when there is a fraction."""
    if ns is None:
        return ""
    ns = int(ns)
    sign = "-" if ns < 0 else ""
    ns = abs(ns)
    whole, frac = divmod(ns, NS)
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    out = f"{sign}{h:02d}:{m:02d}:{s:02d}"
    if frac:
        out += f".{frac // 1_000_000:03d}"
    return out


_HMS = re.compile(r"^\s*(?:(\d+):)?(?:(\d+):)?(\d+(?:\.\d+)?)\s*$")


def parse_hms(text):
    """'1:02:03.5', '02:03', '93' -> nanoseconds. ValueError otherwise."""
    m = _HMS.match(str(text or ""))
    if not m:
        raise ValueError(f"{text!r} is not a time - use hh:mm:ss, mm:ss or seconds")
    a, b, sec = m.group(1), m.group(2), m.group(3)
    if a is not None and b is not None:
        h, mnt = int(a), int(b)
    elif a is not None:
        h, mnt = 0, int(a)
    else:
        h, mnt = 0, 0
    whole, _, frac = sec.partition(".")
    if mnt >= 60 and h:
        raise ValueError(f"{text!r}: minutes must be below 60")
    frac_ns = int((frac + "000000000")[:9]) if frac else 0
    return (h * 3600 + mnt * 60 + int(whole)) * NS + frac_ns


def to_ns(value, what):
    """Accept an int, or a decimal string (S8: int64 travels as a string)."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise InvalidRequest(f"{what} must be an integer number of nanoseconds, "
                             f"got {value!r}")


def human_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000.0
    return f"{n:.1f} TB"


def local_copy(local_dir, obj):
    """The object's file on this machine's disk, if it is there with the
    catalogued size - otherwise None. Size, not hash: hashing a video part on
    every listing would read gigabytes to draw a timeline. Readers that use
    the bytes (exports, keypoint windows) verify the hash themselves."""
    if not (local_dir and getattr(obj, "local_path", None)):
        return None
    candidate = os.path.join(local_dir, str(obj.local_path).replace("/", os.sep))
    try:
        from .layout import getsize
        return candidate if getsize(candidate) == obj.size_bytes else None
    except OSError:
        return None


def playback_sources(archive_status, local_dir, obj):
    """Where a video part can be played from, bucket first.

    Bucket first because a viewer on another machine should not stream from
    the rig's disk when the archive has the same bytes. This is independent of
    the export preference (`plan` takes a local copy first, to save transfer):
    a part that is in the bucket AND still on disk is playable either way.
    """
    if obj is None:
        return []
    out = []
    if obj.bucket and archive_status in (COMPLETE, INCOMPLETE):
        out.append("bucket")
    if local_copy(local_dir, obj):
        out.append("local")
    return out


def default_skeleton():
    """shared/skeleton.py, wherever this process can see it: flat on sys.path
    in the images, or the repo's shared/ directory natively."""
    try:
        import skeleton
        return skeleton
    except ImportError:
        pass
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, os.pardir, "shared", "skeleton.py"),
                 os.path.join(here, os.pardir, "skeleton.py")):
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("skeleton", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


def skeleton_for(keypoint_names, stored):
    """(edges, source) for drawing an analysis run.

    `recorded` when the run stored its own skeleton. Otherwise the current
    model definition, labelled as such, and only if the keypoint count
    matches it - a 17-keypoint person model gets no lines rather than a rat
    shape drawn through the wrong joints.
    """
    n = len(keypoint_names or [])
    if stored:
        return ([[int(a), int(b)] for a, b in stored
                 if 0 <= int(a) < n and 0 <= int(b) < n], "recorded")
    mod = default_skeleton()
    edges = mod.edges_for(n) if mod is not None else []
    return edges, ("current_model_definition" if edges else "none")


# ------------------------------------------------------ what can be fetched

def retrievability(archive_status, published, local_dir=None, last_error=None):
    """(retrievable, reason, marker) for one recording.

    Every recording is *listed* - hiding the ones still uploading would make a
    recording look lost - but only published ones can be requested, which is
    exactly what the API's 409 enforces. `marker` is the short word the panel
    puts next to the name.
    """
    status = archive_status or ""
    if status in (COMPLETE, INCOMPLETE) and published:
        return True, None, ("incomplete" if status == INCOMPLETE else "")
    if status == LOCAL_ONLY and published:
        if local_dir and os.path.isdir(local_dir):
            return True, None, "local"
        return (False, f"local only, and its folder is gone ({local_dir}) - "
                       f"there is no other copy", "local, missing")
    if status in (PENDING, UPLOADING):
        return False, f"not published yet ({status})", "in progress"
    if status == FAILED:
        return (False, "publication failed" + (f": {last_error}" if last_error
                                                else ""), "failed")
    return (False, f"not published ({status or 'unknown status'})",
            (status or "unpublished").lower())


# --------------------------------------------------------- panel: snapshot

def session_key(arena_id, protocol_id, rat_id, session_id, experiment_id):
    """The identity of one browsable session, as one string.

    `<arena>/<protocol>/<rat>/<session>` - the archive path, which is what
    makes it unique. The session id alone is not: it restarts at _session_1
    for every animal, so two rats recorded on the same day both own a
    `2026_10_15_session_1`.

    The fallback is defensive, not a second scheme: nothing this system records
    can lack the ids any more - a recording cannot start without them - but a
    catalog row learned from a malformed pointer, or one truncated by a failed
    ingest, still has to appear somewhere. It gets a key of its own under its
    experiment_id so it is visibly a different kind of thing rather than
    silently mixed in, and the browse cascade degrades instead of crashing.
    """
    if arena_id and protocol_id and rat_id and session_id:
        return "/".join((arena_id, protocol_id, rat_id, session_id))
    return f"experiment:{experiment_id}"


def load_snapshot(catalog):
    """Every recording, flattened for the panel's filters, plus sync status.

    One query, a few hundred rows at this scale: filtering happens in memory
    in `options()`, so moving a dropdown never waits on the disk.
    """
    from sqlalchemy import select

    from . import catalog as cat
    recs = []
    with catalog.session() as s:
        q = select(cat.Recording, cat.Experiment).join(
            cat.Experiment, cat.Recording.experiment_pk == cat.Experiment.id
        ).order_by(cat.Recording.started_at.desc(), cat.Recording.id.desc())
        for r, e in s.execute(q).all():
            started = r.started_at
            if started is not None and started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            ok, reason, marker = retrievability(r.archive_status, r.published,
                                                r.local_dir, r.last_error)
            recs.append({
                "recording_pk": r.id, "recording_id": r.recording_id,
                "experiment_id": e.experiment_id, "experiment_name": e.name,
                "subject_id": e.subject_id, "recorder_id": r.recorder_id or "",
                # the archive identity (s3_layout.md), "" when the recording
                # predates it
                "arena_id": r.arena_id or "", "protocol_id": r.protocol_id or "",
                "rat_id": r.rat_id or "", "operator_id": r.operator_id or "",
                "session_id": r.session_id or "",
                "session_key": session_key(r.arena_id, r.protocol_id, r.rat_id,
                                           r.session_id, e.experiment_id),
                "origin": r.origin, "capture_status": r.capture_status,
                "archive_status": r.archive_status,
                "published": bool(r.published), "complete": bool(r.complete),
                "started_at": iso(started),
                "started_date": started.strftime("%Y-%m-%d") if started else "",
                "duration_ns": int(r.duration_ns or 0),
                "local_dir": r.local_dir, "last_error": r.last_error,
                "retrievable": ok, "reason": reason, "marker": marker,
            })
    return {"recordings": recs, "sync": cat.sync_status(catalog)}


def options(recordings, rig=None, arena=None, protocol=None, rat=None,
            date_from=None, date_to=None, session=None):
    """The cascade: each field's choices, given the fields above it.

    The levels are the archive tree of s3_layout.md - arena, protocol, rat,
    then the sessions those produced and the recordings inside one - with the
    rig on top, because "which machine wrote this" cuts across the tree rather
    than sitting anywhere in it.

    None means "any" and does not narrow. Returns the choices for every level
    at once, so the caller can re-fill every dropdown below whichever one
    changed and keep any selection that is still valid.

    A recording made before the ids existed has none of the three middle
    levels. It is not dropped: it stays visible whenever those levels are
    "any", and is its own session keyed by experiment_id (see `session_key`).
    Narrowing to a specific arena, protocol or rat is what hides it - which is
    correct, because it genuinely does not claim to be any of them.
    """
    def narrow(rows, field, value):
        return rows if value is None else [r for r in rows if r[field] == value]

    def choices(rows, field):
        return sorted({r[field] for r in rows if r[field]})

    rigs = sorted({r["recorder_id"] for r in recordings})
    by_rig = narrow(recordings, "recorder_id", rig)
    arenas = choices(by_rig, "arena_id")
    by_arena = narrow(by_rig, "arena_id", arena)
    protocols = choices(by_arena, "protocol_id")
    by_protocol = narrow(by_arena, "protocol_id", protocol)
    rats = choices(by_protocol, "rat_id")
    by_rat = narrow(by_protocol, "rat_id", rat)

    dates = sorted({r["started_date"] for r in by_rat if r["started_date"]})
    by_date = [r for r in by_rat
               if (date_from is None or (r["started_date"] or "") >= date_from)
               and (date_to is None or (r["started_date"] or "") <= date_to)]

    sessions = OrderedDict()
    for r in by_date:                     # already newest first
        # the first row per session is its newest recording, so "latest_*"
        # describe what a list row shows: date, animal, duration, status
        s = sessions.setdefault(r["session_key"], {
            "session_key": r["session_key"], "session_id": r["session_id"],
            "arena_id": r["arena_id"], "protocol_id": r["protocol_id"],
            "rat_id": r["rat_id"], "operator_id": r["operator_id"],
            # kept so a legacy session still has something to show, and so the
            # per-recording API calls have the id they are addressed by
            "experiment_id": r["experiment_id"], "name": r["experiment_name"],
            "subject_id": r["subject_id"],
            "recordings": 0, "retrievable_recordings": 0,
            "latest_started": r["started_at"],
            "latest_duration_ns": str(r["duration_ns"]),
            "latest_archive_status": r["archive_status"],
            "latest_marker": r["marker"]})
        s["recordings"] += 1
        s["retrievable_recordings"] += 1 if r["retrievable"] else 0

    recs = [r for r in by_date if r["session_key"] == session] \
        if session is not None else []
    return {"rigs": rigs, "arenas": arenas, "protocols": protocols,
            "rats": rats, "dates": dates,
            "sessions": list(sessions.values()), "recordings": recs}


# ------------------------------------------------- one recording, in detail

def part_timing(part):
    """A part's presentation offset, as the web UI needs it.

    presentation_offset_ns   the file presents its first frame this long
                             after 0 (the encoder's B-frame delay); None if
                             nobody has measured it (`recorder probe-offsets`)
    presentation_offset_applied  the chunks' video times already include it
    timing_verified          False only when the offset is unknown: then the
                             file's frame times do not equal the stored ones
                             (B-frames: off by 0.1-0.15 s), and an exact
                             frame match finds almost nothing
    """
    off = part.presentation_offset_ns
    return {"presentation_offset_ns": off,
            "presentation_offset_applied": bool(part.presentation_offset_applied),
            "timing_verified": off is not None}


def media_shift_ns(part):
    """What to add to a stored video time to get the file's media time."""
    if part.presentation_offset_applied or part.presentation_offset_ns is None:
        return 0
    return int(part.presentation_offset_ns)


def _run_info(a):
    edges, source = skeleton_for(a.keypoint_names, a.skeleton)
    return {"analysis_run_id": a.analysis_run_id, "model_name": a.model_name,
            "conf_threshold": a.conf_threshold,
            "keypoint_names": a.keypoint_names or [],
            "skeleton": edges, "skeleton_source": source}


def recording_options(catalog, recording_pk):
    """Cameras, analysis runs, parts and available kinds for one recording."""
    from sqlalchemy import select

    from . import catalog as cat
    with catalog.session() as s:
        rec = s.get(cat.Recording, recording_pk)
        if rec is None:
            raise NotFound(f"recording {recording_pk} is not in the catalog")
        cams = list(s.scalars(select(cat.Camera).where(
            cat.Camera.recording_pk == recording_pk).order_by(cat.Camera.camera_id)))
        runs = list(s.scalars(select(cat.AnalysisRun).where(
            cat.AnalysisRun.recording_pk == recording_pk).order_by(
            cat.AnalysisRun.analysis_run_id)))
        parts = list(s.scalars(select(cat.VideoPart).where(
            cat.VideoPart.recording_pk == recording_pk).order_by(
            cat.VideoPart.camera_id, cat.VideoPart.part_index)))
        chunks = list(s.scalars(select(cat.Chunk).where(
            cat.Chunk.recording_pk == recording_pk)))
        pks = [p.object_pk for p in parts if p.object_pk]
        part_objs = {o.id: o for o in s.scalars(select(cat.ArchiveObject).where(
            cat.ArchiveObject.id.in_(pks)))} if pks else {}
        gaps = rec.gaps or {}
        status, local_dir = rec.archive_status, rec.local_dir

    cameras = []
    for c in cams:
        cparts = [p for p in parts if p.camera_id == c.camera_id]
        starts = [p.start_ns for p in cparts if p.start_ns is not None]
        ends = [p.end_ns for p in cparts if p.end_ns is not None]
        cchunks = [ch for ch in chunks if ch.camera_id == c.camera_id
                   and ch.object_pk]
        cameras.append({
            "camera_id": c.camera_id, "width": c.width, "height": c.height,
            "nominal_fps": c.nominal_fps,
            "coverage": {"start_ns": min(starts) if starts else 0,
                         "end_ns": max(ends) if ends else int(rec.duration_ns or 0)},
            "parts": [{"part_id": p.id, "part_index": p.part_index,
                       "state": p.state,
                       "start_ns": p.start_ns, "end_ns": p.end_ns,
                       "frame_count": p.frame_count,
                       "has_video": bool(p.object_pk),
                       "size_bytes": int(part_objs[p.object_pk].size_bytes or 0)
                       if p.object_pk in part_objs else 0,
                       "playback_sources": playback_sources(
                           status, local_dir, part_objs.get(p.object_pk)),
                       **part_timing(p)}
                      for p in cparts],
            "kinds": {
                "video": any(p.object_pk for p in cparts),
                "frames": any(ch.kind == "frames" for ch in cchunks),
                "keypoints": sorted({ch.analysis_key for ch in cchunks
                                     if ch.kind == "keypoints"}),
            },
        })
    return {
        "recording_pk": recording_pk,
        "cameras": cameras,
        "analysis_runs": [_run_info(a) for a in runs],
        "gaps": gaps,
    }


# -------------------------------------------------------------- resolution

def resolve_recording(catalog, experiment_id, recording_id=None, recorder_id=None,
                     require_retrievable=True):
    """The Recording a request names, or the S8 error that explains why not.

    Session IDs repeat across rats. Search all matching sessions before
    resolving the recording, and refuse a request that still matches multiple
    sessions. Within one session, an omitted recording_id means the newest
    retrievable recording.
    """
    from sqlalchemy import select

    from . import catalog as cat
    with catalog.session() as s:
        session_matches = cat.Experiment.experiment_id == experiment_id
        q = select(cat.Recording, cat.Experiment).join(
            cat.Experiment, cat.Recording.experiment_pk == cat.Experiment.id
        ).where(session_matches)
        if recording_id:
            q = q.where(cat.Recording.recording_id == recording_id)
        if recorder_id:
            q = q.where(cat.Recording.recorder_id == recorder_id)
        q = q.order_by(cat.Recording.started_at.desc(), cat.Recording.id.desc())
        rows = list(s.execute(q))
        if not rows:
            session = s.scalar(select(cat.Experiment.id).where(session_matches).limit(1))
            if session is None:
                raise NotFound(f"experiment {experiment_id!r} is not in the catalog")
    if not rows:
        what = f"recording {recording_id!r}" if recording_id else "any recording"
        rig = f" from rig {recorder_id!r}" if recorder_id else ""
        raise NotFound(f"{what}{rig} of {experiment_id} is not in the catalog")
    if len({exp.id for _, exp in rows}) > 1:
        raise InvalidRequest(f"the request for {experiment_id!r} matches multiple sessions")
    if recording_id and len(rows) > 1:
        rigs = ", ".join(sorted(r.recorder_id or "(none)" for r, _ in rows))
        raise InvalidRequest(f"{recording_id} exists on more than one rig ({rigs}) "
                             f"- say which with recorder_id")
    if not recording_id:
        good = [(r, exp) for r, exp in rows
                if retrievability(r.archive_status, r.published, r.local_dir, r.last_error)[0]]
        if require_retrievable and not good:
            raise NotRetrievable(f"{experiment_id} has no published recording yet")
        rows = good or rows
    rec, exp = rows[0]
    ok, reason, _ = retrievability(rec.archive_status, rec.published,
                                   rec.local_dir, rec.last_error)
    if require_retrievable and not ok:
        raise NotRetrievable(f"{rec.recording_id}: {reason}")
    return rec, exp


def _one_or_choose(values, what, given):
    if given:
        if given not in values:
            raise NotFound(f"{what} {given!r} is not in this recording "
                           f"(has: {', '.join(values) or 'none'})")
        return given
    if len(values) == 1:
        return values[0]
    if not values:
        raise NotFound(f"this recording has no {what}")
    raise InvalidRequest(f"this recording has several of {what} "
                         f"({', '.join(values)}) - choose one")


# ------------------------------------------------ web UI: detail, playback

def recording_detail(catalog, experiment_id, recording_id=None, recorder_id=None):
    """Everything the archive page shows for one recording - including one
    that cannot be retrieved, with the reason, so the page can say why
    *Request* is disabled instead of showing nothing.

    With no `recording_id`, the newest retrievable recording (or the newest at
    all). A named recording on two rigs without a rig is still the 422.
    """
    rec, exp = resolve_recording(catalog, experiment_id, recording_id, recorder_id,
                                require_retrievable=False)
    ok, reason, marker = retrievability(rec.archive_status, rec.published,
                                        rec.local_dir, rec.last_error)
    d = recording_options(catalog, rec.id)
    for c in d["cameras"]:
        c["coverage"] = {k: str(v) for k, v in c["coverage"].items()}
        for part in c["parts"]:
            for k in ("start_ns", "end_ns", "presentation_offset_ns"):
                part[k] = None if part[k] is None else str(part[k])
            part["size_bytes"] = str(part["size_bytes"])
    d.update(experiment_id=exp.experiment_id, experiment_name=exp.name,
             subject_id=exp.subject_id, recording_id=rec.recording_id,
             recorder_id=rec.recorder_id, archive_status=rec.archive_status,
             capture_status=rec.capture_status, complete=bool(rec.complete),
             published=bool(rec.published), started_at=iso(rec.started_at),
             duration_ns=str(int(rec.duration_ns or 0)),
             retrievable=ok, reason=reason, marker=marker,
             last_error=rec.last_error)
    d.pop("recording_pk", None)
    return d


def part_for_playback(catalog, experiment_id, part_id, recording_id=None,
                      recorder_id=None):
    """The part a playback request names, after the ownership check.

    The request names a part id; the bucket, key and file path all come from
    the catalog. A part of any other recording is a 404, exactly as if it did
    not exist - the API never confirms ids it will not serve.
    """
    from . import catalog as cat
    rec, _ = resolve_recording(catalog, experiment_id, recording_id, recorder_id,
                              require_retrievable=False)
    with catalog.session() as s:
        part = s.get(cat.VideoPart, part_id)
        if part is None or part.recording_pk != rec.id:
            raise NotFound(f"part {part_id} is not part of "
                           f"{experiment_id}/{rec.recording_id}")
        obj = s.get(cat.ArchiveObject, part.object_pk) if part.object_pk else None
    if obj is None:
        raise NotFound(f"part {part.part_index} has no stored video "
                       f"(state {part.state})")
    ok, reason, _ = retrievability(rec.archive_status, rec.published,
                                   rec.local_dir, rec.last_error)
    sources = playback_sources(rec.archive_status, rec.local_dir, obj)
    if not ok or not sources:
        raise NotRetrievable(f"{rec.recording_id}: " + (
            reason or f"part {part.part_index} is neither in the bucket nor on "
                      f"this machine's disk"))
    return {"recording": rec, "part": part, "object": obj, "sources": sources,
            "local_path": local_copy(rec.local_dir, obj)}


# -------------------------------------------------------------------- plan

def normalize_selection(sel):
    sel = dict(sel or {})
    kinds = sel.get("kinds")
    if isinstance(kinds, str):
        kinds = [k.strip() for k in kinds.split(",") if k.strip()]
    kinds = list(dict.fromkeys(kinds or ["keypoints"]))
    bad = [k for k in kinds if k not in KINDS]
    if bad:
        raise InvalidRequest(f"unknown kind(s) {bad} - choose from {list(KINDS)}")
    fmt = (sel.get("format") or "parquet").lower()
    if fmt not in FORMATS:
        raise InvalidRequest(f"format must be one of {list(FORMATS)}, got {fmt!r}")
    if not sel.get("experiment_id"):
        raise InvalidRequest("experiment_id is required")
    video_mode = sel.get("video_mode", "parts")
    if video_mode not in ("parts", "merged"):
        raise InvalidRequest("video_mode must be parts or merged")
    overlay = sel.get("controller_overlay", False)
    if not isinstance(overlay, bool):
        raise InvalidRequest("controller_overlay must be a boolean")
    if overlay and ("video" not in kinds or video_mode != "merged"):
        raise InvalidRequest("controller_overlay requires merged video")
    keypoints_overlay = sel.get("keypoints_overlay", False)
    if not isinstance(keypoints_overlay, bool):
        raise InvalidRequest("keypoints_overlay must be a boolean")
    if keypoints_overlay and ("video" not in kinds or video_mode != "merged"):
        raise InvalidRequest("keypoints_overlay requires merged video")
    return {
        "experiment_id": sel["experiment_id"],
        "recording_id": sel.get("recording_id") or None,
        "recorder_id": sel.get("recorder_id") or None,
        "camera_id": sel.get("camera_id") or None,
        "analysis_run_id": sel.get("analysis_run_id") or None,
        "from_ns": to_ns(sel.get("from_ns"), "from_ns"),
        "to_ns": to_ns(sel.get("to_ns"), "to_ns"),
        "kinds": kinds,
        "format": fmt,
        "video_mode": video_mode,
        "controller_overlay": overlay,
        "keypoints_overlay": keypoints_overlay,
    }


def plan(catalog, selection, max_window_ns=None):
    """Exactly which objects a selection needs, where each one comes from,
    and what it costs. Raises the S8 error for anything unfulfillable.

    The window picks whole objects: a part or chunk is in if it overlaps
    `[from_ns, to_ns)` at all. So `bytes_total` is what will be *transferred*
    - the panel's estimate. Exports trim table rows and merged video to the
    window; original-part exports keep the whole MP4 objects.
    """
    from sqlalchemy import select

    from . import catalog as cat
    sel = normalize_selection(selection)
    required_kinds = list(sel["kinds"])
    if sel["keypoints_overlay"] and "keypoints" not in required_kinds:
        required_kinds.append("keypoints")
    if "video" in required_kinds and sel["video_mode"] == "merged" and "frames" not in required_kinds:
        required_kinds.append("frames")
    rec, exp = resolve_recording(catalog, sel["experiment_id"], sel["recording_id"],
                                sel["recorder_id"])
    with catalog.session() as s:
        cams = [c.camera_id for c in s.scalars(select(cat.Camera).where(
            cat.Camera.recording_pk == rec.id).order_by(cat.Camera.camera_id))]
        camera_id = _one_or_choose(cams, "camera", sel["camera_id"])
        camera = s.get(cat.Camera, {"recording_pk": rec.id, "camera_id": camera_id})

        analysis = None
        if "keypoints" in required_kinds:
            runs = [a.analysis_run_id for a in s.scalars(select(cat.AnalysisRun).where(
                cat.AnalysisRun.recording_pk == rec.id).order_by(
                cat.AnalysisRun.analysis_run_id))]
            run_id = _one_or_choose(runs, "analysis run", sel["analysis_run_id"])
            analysis = s.scalars(select(cat.AnalysisRun).where(
                cat.AnalysisRun.recording_pk == rec.id,
                cat.AnalysisRun.analysis_run_id == run_id)).first()
            sel["analysis_run_id"] = run_id

        all_parts = list(s.scalars(select(cat.VideoPart).where(
            cat.VideoPart.recording_pk == rec.id,
            cat.VideoPart.camera_id == camera_id).order_by(cat.VideoPart.part_index)))
        starts = [p.start_ns for p in all_parts if p.start_ns is not None]
        ends = [p.end_ns for p in all_parts if p.end_ns is not None]
        coverage = (min(starts) if starts else 0,
                    max(ends) if ends else int(rec.duration_ns or 0))

        lo = coverage[0] if sel["from_ns"] is None else sel["from_ns"]
        hi = coverage[1] if sel["to_ns"] is None else sel["to_ns"]
        if lo < 0:
            raise InvalidRequest(f"the window cannot start before 00:00:00 "
                                 f"(from_ns={lo})")
        if hi <= lo:
            raise InvalidRequest(f"the window must end after it starts "
                                 f"({fmt_hms(lo)} - {fmt_hms(hi)})")
        if max_window_ns is not None and hi - lo > max_window_ns:
            raise InvalidRequest(f"window {fmt_hms(hi - lo)} is longer than the "
                                 f"{fmt_hms(max_window_ns)} this request allows - "
                                 f"ask for a shorter interval, or use an export")
        if hi <= coverage[0] or lo >= coverage[1]:
            raise InvalidRequest(f"window {fmt_hms(lo)} - {fmt_hms(hi)} is outside "
                                 f"the recording ({fmt_hms(coverage[0])} - "
                                 f"{fmt_hms(coverage[1])})")
        sel["from_ns"], sel["to_ns"], sel["camera_id"] = lo, hi, camera_id
        sel["recording_id"] = rec.recording_id
        sel["recorder_id"] = rec.recorder_id

        # S7's interval test, in SQL, against the (recording, camera, start)
        # index - never "load every part and filter in Python".
        parts = list(s.scalars(select(cat.VideoPart).where(
            cat.VideoPart.recording_pk == rec.id,
            cat.VideoPart.camera_id == camera_id,
            cat.VideoPart.start_ns < hi, cat.VideoPart.end_ns > lo).order_by(
            cat.VideoPart.part_index)))
        chunk_rows = []
        for kind in TABLE_KINDS:
            if kind not in required_kinds:
                continue
            akey = sel["analysis_run_id"] if kind == "keypoints" else ""
            chunk_rows += list(s.scalars(select(cat.Chunk).where(
                cat.Chunk.recording_pk == rec.id, cat.Chunk.camera_id == camera_id,
                cat.Chunk.kind == kind, cat.Chunk.analysis_key == akey,
                cat.Chunk.start_ns < hi, cat.Chunk.end_ns > lo).order_by(
                cat.Chunk.part_index)))
        part_timing_rows = {p.part_index: {
            "presentation_offset_ns": None if p.presentation_offset_ns is None
            else str(p.presentation_offset_ns),
            "presentation_offset_applied": bool(p.presentation_offset_applied)}
            for p in parts}
        object_pks = {p.object_pk for p in parts if p.object_pk} | \
                     {c.object_pk for c in chunk_rows if c.object_pk}
        objects = {o.id: o for o in s.scalars(select(cat.ArchiveObject).where(
            cat.ArchiveObject.id.in_(object_pks)))} if object_pks else {}

        rec_info = {
            "recording_pk": rec.id, "recording_id": rec.recording_id,
            "experiment_id": exp.experiment_id, "experiment_name": exp.name,
            "subject_id": exp.subject_id, "recorder_id": rec.recorder_id,
            "origin": rec.origin, "archive_status": rec.archive_status,
            "capture_status": rec.capture_status, "complete": bool(rec.complete),
            "started_at": iso(rec.started_at), "duration_ns": int(rec.duration_ns or 0),
            "local_dir": rec.local_dir, "gaps": rec.gaps or {},
        }
        camera_info = {"camera_id": camera_id, "width": camera.width,
                       "height": camera.height, "nominal_fps": camera.nominal_fps}
        analysis_info = None if analysis is None else {
            "analysis_run_id": analysis.analysis_run_id,
            "model_name": analysis.model_name, "model_hash": analysis.model_hash,
            "keypoint_names": analysis.keypoint_names or [],
            "skeleton": analysis.skeleton,
            "conf_threshold": analysis.conf_threshold}

    items, missing = [], []

    def add(kind, part_index, start_ns, end_ns, obj, row_count=None):
        local = local_copy(rec.local_dir, obj)
        if local:
            source = "local"
        elif obj.bucket and rec.archive_status in (COMPLETE, INCOMPLETE):
            source = "bucket"
        else:
            raise NotRetrievable(
                f"{obj.object_key} is not on this machine's disk and was never "
                f"uploaded - it cannot be retrieved from here")
        items.append({"kind": kind, "part_index": part_index,
                      "start_ns": start_ns, "end_ns": end_ns,
                      "object_key": obj.object_key, "bucket": obj.bucket,
                      "sha256": obj.sha256, "size_bytes": int(obj.size_bytes or 0),
                      "local_path": local, "source": source,
                      "row_count": row_count})

    if "video" in sel["kinds"]:
        for p in parts:
            obj = objects.get(p.object_pk)
            if obj is None:
                missing.append({"kind": "video", "part_index": p.part_index,
                                "state": p.state})
                continue
            add("video", p.part_index, p.start_ns, p.end_ns, obj)
    for c in chunk_rows:
        obj = objects.get(c.object_pk)
        if obj is None:
            missing.append({"kind": c.kind, "part_index": c.part_index,
                            "state": c.state})
            continue
        add(c.kind, c.part_index, c.start_ns, c.end_ns, obj, c.row_count)
    # a part in the window with no chunk at all (it failed before closure)
    for kind in [k for k in TABLE_KINDS if k in required_kinds]:
        have = {i["part_index"] for i in items if i["kind"] == kind} | \
               {m["part_index"] for m in missing if m["kind"] == kind}
        for p in parts:
            if p.part_index not in have:
                missing.append({"kind": kind, "part_index": p.part_index,
                                "state": p.state})

    order = {"video": 0, "frames": 1, "keypoints": 2}
    items.sort(key=lambda i: (order[i["kind"]], i["part_index"]))
    local_items = [i for i in items if i["source"] == "local"]
    return {
        "selection": sel,
        "recording": rec_info,
        "camera": camera_info,
        "analysis": analysis_info,
        "window": {"from_ns": lo, "to_ns": hi},
        "coverage": {"start_ns": coverage[0], "end_ns": coverage[1]},
        # per part in the window: the encoder's timestamp shift, and whether
        # the tables' video_time_ns already include it (see chunks.pts_offset)
        "video_timing": part_timing_rows,
        "items": items,
        "missing": missing,
        "objects_total": len(items),
        "bytes_total": sum(i["size_bytes"] for i in items),
        "objects_local": len(local_items),
        "bytes_local": sum(i["size_bytes"] for i in local_items),
        "objects_bucket": len(items) - len(local_items),
        "bytes_bucket": sum(i["size_bytes"] for i in items
                            if i["source"] == "bucket"),
    }


def describe_estimate(p):
    """One line for the panel: what a plan will transfer, and from where."""
    by_kind = {}
    for i in p["items"]:
        n, b = by_kind.get(i["kind"], (0, 0))
        by_kind[i["kind"]] = (n + 1, b + i["size_bytes"])
    kinds = ", ".join(f"{k} {n}x {human_bytes(b)}" for k, (n, b) in by_kind.items())
    where = []
    if p["objects_local"]:
        where.append(f"{p['objects_local']} on this disk")
    if p["objects_bucket"]:
        where.append(f"{p['objects_bucket']} from the bucket "
                     f"({human_bytes(p['bytes_bucket'])})")
    line = (f"{p['objects_total']} object(s), {human_bytes(p['bytes_total'])}"
            + (f" - {kinds}" if kinds else "")
            + (f"; {', '.join(where)}" if where else ""))
    if p["missing"]:
        line += f"; {len(p['missing'])} part(s) in the window have no data (gaps)"
    return line


# ------------------------------------------------------- chunk reads (API)

class ChunkCache:
    """Decoded Parquet chunks, keyed by content hash + recording, under a byte
    budget, with concurrent loads of one object coalesced into one read.

    Content-addressed keys make invalidation a non-question: a chunk's bytes
    can never change under its sha256. The recording is in the key anyway, as
    S8 asks, so two recordings that happen to share a byte-identical chunk
    are still accounted separately.
    """

    def __init__(self, budget_bytes=256 * 1024 * 1024):
        self.budget = int(budget_bytes)
        self._items = OrderedDict()          # key -> (table, nbytes)
        self._inflight = {}                  # key -> threading.Event
        self._lock = threading.Lock()
        self.bytes = 0
        self.hits = self.misses = self.loads = self.evictions = 0

    def get(self, key, loader):
        while True:
            with self._lock:
                if key in self._items:
                    self._items.move_to_end(key)
                    self.hits += 1
                    return self._items[key][0]
                ev = self._inflight.get(key)
                if ev is None:
                    ev = threading.Event()
                    self._inflight[key] = ev
                    self.misses += 1
                    owner = True
                else:
                    owner = False
            if not owner:
                ev.wait()
                with self._lock:
                    if key in self._items:
                        self._items.move_to_end(key)
                        self.hits += 1
                        return self._items[key][0]
                # the owner failed; take our own turn at loading it
                continue
            try:
                table = loader()
                self.loads += 1
                nbytes = int(getattr(table, "nbytes", 0) or 0)
                with self._lock:
                    if nbytes <= self.budget:
                        self._items[key] = (table, nbytes)
                        self.bytes += nbytes
                        while self.bytes > self.budget and self._items:
                            _, (_, n) = self._items.popitem(last=False)
                            self.bytes -= n
                            self.evictions += 1
                return table
            finally:
                with self._lock:
                    self._inflight.pop(key, None)
                ev.set()

    def stats(self):
        with self._lock:
            return {"entries": len(self._items), "bytes": self.bytes,
                    "budget": self.budget, "hits": self.hits,
                    "misses": self.misses, "loads": self.loads,
                    "evictions": self.evictions}


def load_chunk_bytes(item, store=None):
    """The verified bytes of one planned object: local file, else the bucket."""
    import hashlib

    from s3_routines import s3_store
    if item["source"] == "local" and item["local_path"]:
        from .layout import long_path
        with open(long_path(item["local_path"]), "rb") as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ArchiveInconsistent(f"{item['local_path']} no longer hashes to "
                                      f"the manifest's sha256")
        return data
    if store is None:
        raise ArchiveUnavailable("this service has no bucket configured "
                                 "(S3_BUCKET), and the object is not on local disk")
    try:
        return store.get_verified(item["object_key"], item["sha256"],
                                  item["size_bytes"])
    except s3_store.ObjectMissing as e:
        raise ArchiveInconsistent(f"archive inconsistent: {e}")
    except s3_store.IntegrityError as e:
        raise ArchiveInconsistent(f"archive inconsistent: {e}")
    except s3_store.S3ConfigError as e:
        raise ArchiveUnavailable(f"the archive refused this service's credentials: "
                                 f"{e}")
    except s3_store.S3Error as e:
        raise ArchiveUnavailable(f"archive temporarily unreachable: {e}")


def load_table(item, store=None, cache=None, recording_pk=""):
    def loader():
        from . import parquet_io as pqio
        data = load_chunk_bytes(item, store)
        try:
            return pqio.pq().read_table(io.BytesIO(data))
        except Exception as e:                          # noqa: BLE001
            raise InvalidRequest(f"unsupported chunk schema in {item['object_key']}: "
                                 f"{e}")
    if cache is None:
        return loader()
    return cache.get((item["sha256"], recording_pk), loader)


# ---------------------------------------------------------- keypoints (S8)

def keypoints_window(catalog, selection, store=None, cache=None,
                     max_window_ns=120 * NS, max_rows=20000, touched=None):
    """S8 GET .../keypoints: exact half-open interval, grouped by frame.

    Reads only the keypoints chunks that overlap the window (via `plan`), and
    refuses with 422 rather than truncating when the result is too large - a
    silently shortened overlay is indistinguishable from the rat stopping.
    """
    sel = dict(selection, kinds=["keypoints"])
    p = plan(catalog, sel, max_window_ns=max_window_ns)
    lo, hi = p["window"]["from_ns"], p["window"]["to_ns"]
    names = (p["analysis"] or {}).get("keypoint_names") or []
    edges, edges_source = skeleton_for(names, (p["analysis"] or {}).get("skeleton"))
    parts_by_index = _parts(catalog, p["recording"]["recording_pk"],
                            p["camera"]["camera_id"])
    frames, unmapped, rows = [], 0, 0
    for item in p["items"]:
        if touched is not None:
            touched.append(item["object_key"])
        table = load_table(item, store, cache, p["recording"]["recording_pk"])
        for r in table.to_pylist():
            t = r.get("capture_rel_ns")
            if t is None or not (lo <= t < hi):
                continue
            if r.get("video_time_ns") is None:
                unmapped += 1                  # S6: kept, but not drawable
                continue
            rows += 1
            if rows > max_rows:
                raise InvalidRequest(f"more than {max_rows} rows in "
                                     f"{fmt_hms(lo)} - {fmt_hms(hi)} - ask for a "
                                     f"shorter interval")
            part = parts_by_index.get(item["part_index"])
            frames.append({
                "frame_id": str(r["frame_id"]),
                "part_id": part.id if part else None,
                "part_index": item["part_index"],
                "experiment_time_s": t / NS,
                # the file's media time for this frame: what the browser's
                # frame callback reports, so the overlay matches by it
                "part_time_s": (r["video_time_ns"]
                                + (media_shift_ns(part) if part else 0)) / NS,
                "capture_rel_ns": str(t),
                "status": r["detection_status"],
                "track_id": r["track_id"],
                "x": _nan_to_none(r.get("x")), "y": _nan_to_none(r.get("y")),
                "confidence": _nan_to_none(r.get("confidence")),
                "valid": r.get("valid"),
            })
    frames.sort(key=lambda f: (int(f["capture_rel_ns"]), int(f["frame_id"]),
                               f["track_id"]))
    gaps = [m for m in p["missing"]]
    return {
        "experiment_id": p["recording"]["experiment_id"],
        "recording_id": p["recording"]["recording_id"],
        "recorder_id": p["recording"]["recorder_id"],
        "camera_id": p["camera"]["camera_id"],
        "analysis_run_id": (p["analysis"] or {}).get("analysis_run_id"),
        "keypoint_names": names,
        # drawn by the web UI; `skeleton_source` says whether the recording
        # stored it or it is today's model definition applied to old data
        "skeleton": edges, "skeleton_source": edges_source,
        "source_width": p["camera"]["width"], "source_height": p["camera"]["height"],
        "start_ns": str(lo), "end_ns": str(hi),
        "frames": frames,
        "gaps": {"parts_without_data": gaps,
                 "recording": p["recording"]["gaps"],
                 "rows_without_video_mapping": unmapped},
        # parts whose encoder shift is unknown: their overlay may lag
        "timing_unverified_parts": sorted({
            i["part_index"] for i in p["items"]
            if (parts_by_index.get(i["part_index"]) is not None
                and parts_by_index[i["part_index"]].presentation_offset_ns is None)}),
        "chunks_read": len(p["items"]),
    }


def _nan_to_none(values):
    if values is None:
        return None
    out = []
    for v in values:
        out.append(None if v is None or (isinstance(v, float) and v != v) else v)
    return out


def _parts(catalog, recording_pk, camera_id):
    from sqlalchemy import select

    from . import catalog as cat
    with catalog.session() as s:
        return {p.part_index: p for p in s.scalars(select(cat.VideoPart).where(
            cat.VideoPart.recording_pk == recording_pk,
            cat.VideoPart.camera_id == camera_id))}


def _manifest_offset(cache, local_dir, part_index):
    """The offset a recording's own manifest says its chunks already carry."""
    import json
    if not local_dir:
        return None
    if local_dir not in cache:
        try:
            from .layout import long_path
            with open(long_path(os.path.join(local_dir, "manifest.json")),
                      encoding="utf-8") as f:
                cache[local_dir] = {p["part_index"]: p for p in json.load(f).get("parts", [])}
        except (OSError, ValueError):
            cache[local_dir] = {}
    p = cache[local_dir].get(part_index) or {}
    if p.get("presentation_offset_applied") and p.get("presentation_offset_ns") is not None:
        return int(p["presentation_offset_ns"])
    return None


def probe_offsets(catalog, store=None, log=print, force=False, part_ids=None):
    """Measure the encoder shift of parts recorded before the recorder did.

    Reads only the first packets of each file - the moov is at the front, so
    over a signed URL that is a few ranged requests, not the whole part: from
    this machine's disk when the part is here, else from the bucket. Stored
    video times of those parts start at 0 by construction (a part starts at
    its first frame), so the first presented timestamp IS the shift.

    Writes the catalog only; the archived objects are never touched.
    `part_ids` limits it to those parts (the API measures a part when it is
    first opened). Returns {"measured", "skipped", "failed": [(part, reason)]}.
    """
    from sqlalchemy import select

    from . import catalog as cat
    from . import encoding
    with catalog.session() as s:
        q = select(cat.VideoPart, cat.Recording, cat.ArchiveObject).join(
            cat.Recording, cat.VideoPart.recording_pk == cat.Recording.id).join(
            cat.ArchiveObject, cat.VideoPart.object_pk == cat.ArchiveObject.id)
        if part_ids is not None:
            q = q.where(cat.VideoPart.id.in_(list(part_ids)))
        rows = [(p.id, p.part_index, r.recording_id, r.experiment_pk, r.archive_status,
                 r.local_dir, o, p.presentation_offset_ns, p.presentation_offset_applied)
                for p, r, o in s.execute(q).all()]
    out = {"measured": 0, "skipped": 0, "from_manifest": 0, "failed": []}
    manifests = {}
    for pid, idx, rid, _exp, status, local_dir, obj, known, applied in rows:
        if applied or (known is not None and not force):
            out["skipped"] += 1
            continue
        # A part whose chunks were written reconciled must never be measured
        # and marked "not applied": the API would then add the shift a second
        # time. The catalog says so when it ingested a new manifest; a catalog
        # created before the column existed does not, so ask the manifest.
        recorded = _manifest_offset(manifests, local_dir, idx)
        if recorded is not None:
            with catalog.session() as s:
                part = s.get(cat.VideoPart, pid)
                part.presentation_offset_ns = recorded
                part.presentation_offset_applied = True
            out["from_manifest"] += 1
            continue
        src = local_copy(local_dir, obj)
        if src is None:
            if not (obj.bucket and status in (COMPLETE, INCOMPLETE)) or store is None:
                out["failed"].append((f"{rid} part {idx}", "not on this disk, and no "
                                      "bucket to read it from"))
                continue
            src = store.presign_get(obj.object_key, 600)
        try:
            first = encoding.first_presented_pts_ns(src)
        except Exception as e:                          # noqa: BLE001
            out["failed"].append((f"{rid} part {idx}", repr(e)[:200]))
            continue
        with catalog.session() as s:
            part = s.get(cat.VideoPart, pid)
            part.presentation_offset_ns = first
            part.presentation_offset_applied = False
        out["measured"] += 1
        log(f"[probe-offsets] {rid} part {idx}: {first / 1e6:.3f} ms")
    return out


def now_iso():
    return datetime.now(timezone.utc).isoformat()
