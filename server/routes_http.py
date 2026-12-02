"""HTTP control & status API: source config, static keypoints (the feeders),
health, metrics, and the recording lifecycle (storage_plan.md Stages 1-3)."""

import time
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import config
import infer_device
import source
import state
import static_points
from camera import CAMERA_CONFIG, load_camera_config
import protocol_state
import experiment_state
from experiment_config import validate as validate_configuration, realize_zones
from experiment_config_request import ExperimentConfigurationRequest
from recorder import identity, layout, protocols
from session import SessionError

router = APIRouter()

# how long POST /recording/stop waits for the in-flight frame's result
STOP_RESULT_WAIT_S = config.RECORD_STOP_RESULT_WAIT_S


class SourceConfig(BaseModel):
    mode: Optional[str] = None          # camera | file | idle
    video_path: Optional[str] = None
    video_loop: Optional[bool] = None
    video_realtime: Optional[bool] = None
    yolo_conf: Optional[float] = None   # detector threshold, 0.0 - 1.0
    vis_min: Optional[float] = None     # clients' keypoint floor, 0.0 - 1.0
    upload_to_s3: Optional[bool] = None # publish finished recordings to S3


def _detection_block():
    """The live detector threshold, next to the one .env booted with.

    Both, because they diverge the moment anyone tunes: the pair is what
    tells the operator their change is live but will not survive a restart
    unless they also save it.
    """
    return {"yolo_conf": state.runtime["yolo_conf"],
            "boot_yolo_conf": config.YOLO_CONF,
            "vis_min": state.runtime["vis_min"],
            "boot_vis_min": config.VIS_MIN}


def _archive_block():
    """Whether a recording finishing now would be uploaded, and why not.

    Three separate things have to be true, and an operator who ticks the box
    and sees nothing upload needs to know which one is missing - the switch,
    the bucket, or the machine id.
    """
    store_ready = bool(state.publisher is not None
                       and getattr(state.publisher, "_store", None) is not None)
    return {"upload_to_s3": state.runtime["upload_to_s3"],
            "boot_upload_to_s3": config.UPLOAD_TO_S3_DEFAULT,
            # the capability, set up at startup from the credentials in .env
            "store_configured": store_ready,
            "recorder_id": config.RECORDER_ID,
            "bucket": config.S3_BUCKET,
            "uploading": bool(state.publisher is not None
                              and state.publisher.uploading)}


def _camera_block():
    """What camera.json asks for, and what the driver actually took.

    `live` is the one the panel acts on: it means a change to camera.json
    would reach the lens right now, so the sliders are worth enabling. Three
    conditions, and all three are the capture loop's rule restated - capture
    running, on the camera, with no recording open. Reporting it here rather
    than letting the panel assemble it keeps one definition of "can be
    retuned": a slider that writes a file nothing reads is a control that
    appears to work and silently does not.
    """
    cfg = load_camera_config()
    running = state.capture_state.get("state") == "running"
    actual = dict(state.provenance.get("camera_actual") or {})
    return {
        "config": {k: cfg.get(k) for k in ("focus", "brightness", "saturation", "autofocus")},
        "actual": actual,
        "live": (running and state.runtime["mode"] == "camera"
                 and not state.sessions.status()["recording"]),
        "path": CAMERA_CONFIG,
    }


@router.get("/config")
def get_config():
    """Everything the control panel renders.

    `geometry.requested` vs `geometry.actual` is the interesting pair: a
    camera that was asked for 30 fps and delivered 14.94 says so here
    rather than leaving it to be discovered in the recording.
    """
    return {
        "model": dict(state.model_status),
        "source": {"mode": state.runtime["mode"],
                   "video_path": state.runtime["video_path"],
                   "video_loop": bool(state.runtime["video_loop"]),
                   "video_realtime": bool(state.runtime["video_realtime"])},
        "camera": _camera_block(),
        "detection": _detection_block(),
        "archive": _archive_block(),
        "geometry": {
            "requested": {"width": config.CAM_WIDTH, "height": config.CAM_HEIGHT,
                          "fps": config.CAM_FPS},
            "actual": {"width": state.provenance.get("width"),
                       "height": state.provenance.get("height"),
                       "fps": state.provenance.get("nominal_fps")},
        },
        "boot_env": {"SOURCE_MODE": config.SOURCE_MODE, "VIDEO_PATH": config.VIDEO_PATH,
                     "CAM_WIDTH": config.CAM_WIDTH, "CAM_HEIGHT": config.CAM_HEIGHT,
                     "CAM_FPS": config.CAM_FPS, "CAM_DEVICE": config.CAM_DEVICE,
                     "YOLO_CONF": config.YOLO_CONF,
                     "VIS_MIN": config.VIS_MIN},
        "capture": dict(state.capture_state),
        "recording": bool(state.sessions.status()["recording"]),
        "modes": list(source.MODES),
        "video_dir_container": config.VIDEO_DIR_CONTAINER,
    }


@router.post("/config")
def post_config(req: SourceConfig):
    """Select the capture source and the detector threshold. Takes effect
    immediately.

    Every field is optional and only the ones present are touched, so the
    panel can retune yolo_conf without naming - and so without disturbing -
    the running source.

    This is the *running* half of a two-part change - it does not touch
    .env, which Compose already read at container-create time and will
    read again on the next boot. The panel writes both, deliberately and
    visibly, because collapsing them is the mistake that only shows up
    after a restart.
    """
    # What a live recording forbids, and why. A source change would make the
    # manifest describe a camera that stopped being the source halfway
    # through; a yolo_conf change would make its conf_threshold describe only
    # the first part of the run. Neither is recoverable after the fact.
    #
    # vis_min is deliberately NOT in this list. The server never applies it -
    # it republishes it for the clients to draw and judge with - so it changes
    # nothing that is captured or archived, and there is no reason an operator
    # should not retune what their own windows show mid-run.
    # upload_to_s3 is locked too: it decides where the recording in progress
    # ends up, and flipping it halfway would mean the run was neither reliably
    # published nor reliably local.
    locked = [name for name in ("mode", "video_path", "video_loop",
                                "video_realtime", "yolo_conf", "upload_to_s3")
              if getattr(req, name) is not None]
    if locked and state.sessions.status()["recording"]:
        raise HTTPException(status_code=409,
                            detail="stop the recording before changing "
                                   + ", ".join(locked)
                                   + " (vis_min can be changed while "
                                     "recording - it only affects what the "
                                     "client windows draw)")

    mode = req.mode
    if mode is not None:
        mode = mode.strip().lower()
        if mode in ("", "idle", "none", "off"):
            mode = None
        elif mode not in source.MODES:
            raise HTTPException(
                status_code=400,
                detail=f"unknown mode {req.mode!r} - one of {list(source.MODES)} "
                       f"or 'idle'")

    for field in ("yolo_conf", "vis_min"):
        raw = getattr(req, field)
        if raw is None:
            continue
        val = float(raw)
        if not 0.0 <= val <= 1.0:
            raise HTTPException(
                status_code=400,
                detail=f"{field} must be between 0.0 and 1.0, got {val}")
        state.runtime[field] = val

    if req.upload_to_s3 is not None:
        state.runtime["upload_to_s3"] = bool(req.upload_to_s3)

    if req.video_path is not None:
        state.runtime["video_path"] = req.video_path.strip()
    if req.video_loop is not None:
        state.runtime["video_loop"] = bool(req.video_loop)
    if req.video_realtime is not None:
        state.runtime["video_realtime"] = bool(req.video_realtime)

    # Validate before committing, so a typo leaves the running capture
    # alone instead of taking it down and idling.
    if mode == "file":
        try:
            source.open_video(state.runtime["video_path"]).release()
        except RuntimeError as e:
            raise HTTPException(status_code=400, detail=str(e))

    # Only when a mode was actually named. Restarting capture is the one
    # expensive thing this endpoint does, and a request that says nothing
    # about the mode - tuning yolo_conf alone, say - must not idle a running
    # camera just because `mode` defaulted to None.
    if req.mode is not None:
        state.runtime["mode"] = mode
        state.capture_state.update(state="starting" if mode else "idle",
                             detail="")
        state.mode_change.set()       # the loop returns; the lifecycle reopens
    return get_config()


class StaticKeypoints(BaseModel):
    # validated by shared/arena.py rather than by pydantic, so the API and
    # the file loader give the same answers to the same mistakes.
    # Both fields are optional and mean "leave this alone" when absent: the
    # gui edits feeders and the arena circle separately, and a client that
    # knows only about feeders must not delete a circle by omission.
    # `"circle": null` removes the circle; `"points": []` clears the feeders.
    # Unknown fields are refused rather than ignored: both fields being
    # optional means a body of {"feeders": [...]} would otherwise be a
    # successful request that changed nothing, which reads as success.
    model_config = {"extra": "forbid"}

    points: Optional[List[dict]] = None
    circle: Optional[dict] = None
    # Measured by drawing a segment of known length on the picture (the gui's
    # "set meterage"), in SOURCE pixels per centimetre. `null` forgets it.
    pixels_per_cm: Optional[float] = None
    # DEPRECATED AND REFUSED. Nothing stores these any more - the judging
    # thresholds come from the authored protocol - but the field is kept so
    # the refusal can be a sentence that says why. Without it `extra: forbid`
    # would answer "extra fields not permitted", which tells somebody whose
    # script broke nothing at all about what to do instead.
    settings: Optional[Dict[str, Optional[float]]] = None


@router.get("/static_keypoints")
def get_static_keypoints():
    """The feeders of the running source (static_keypoints.md)."""
    return static_points.document()


@router.put("/static_keypoints")
@experiment_state.serialized
def put_static_keypoints(req: StaticKeypoints):
    """Replace the running source's feeders, arena circle and/or scale.

    `points: []` clears the feeders, `circle: null` removes the circle,
    `pixels_per_cm: null` forgets the measured scale, and a field left out is
    kept as it is. `settings` is refused - see the model.

    Refused while recording: the manifest takes the set in force at the
    start, and a moved feeder would make it wrong for the rest of the run.
    """
    if state.sessions.status()["recording"]:
        raise HTTPException(status_code=409,
                            detail="stop the recording before moving feeders "
                                   "- the manifest stores the set in force at "
                                   "its start")
    if state.capture_state.get("state") != "running" \
            or static_points.current["source_key"] is None:
        raise HTTPException(status_code=409,
                            detail="no source is running - feeders are stored "
                                   "per source, so choose one first")
    # The judging numbers belong to the PROTOCOL, which is authored before the
    # experiment and read rather than written. Letting an operator retune one
    # mid-study is precisely what protocol_metadata.json exists to prevent: a
    # rat judged with a 40 px approach zone was not doing the same task as one
    # judged with 90, and the two sessions would still claim one protocol_id.
    #
    # There is no longer anywhere to put them even if this allowed it - the
    # arena file stores feeders, a circle and a scale, and nothing else.
    # GET /protocol reports the thresholds for display.
    # `settings` is None when absent and {} is a no-op, so truthiness is the
    # whole test - and it does not need `sent`, which is computed below.
    if req.settings:
        raise HTTPException(
            status_code=409,
            detail="the judging thresholds (" + ", ".join(sorted(req.settings))
                   + ") are fixed by the protocol and are not stored here any "
                     "more - author them in protocol_metadata.json before the "
                     "experiment, because changing one would redefine every "
                     "session already recorded under this protocol. "
                     "GET /protocol reports the values in force")
    # "circle": null removes the circle; no `circle` key at all keeps it. The
    # two are different requests and pydantic tells them apart only by which
    # fields the client actually sent.
    sent = getattr(req, "model_fields_set", None)
    if sent is None:                                  # pydantic v1
        sent = getattr(req, "__fields_set__", set())
    circle = req.circle if "circle" in sent else static_points.KEEP
    scale = (req.pixels_per_cm if "pixels_per_cm" in sent
             else static_points.KEEP)
    if req.points is None and circle is static_points.KEEP             and scale is static_points.KEEP:
        raise HTTPException(status_code=422,
                            detail="nothing to change - send 'points', "
                                   "'circle', 'pixels_per_cm', or several")
    try:
        return static_points.replace(req.points, circle, scale)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=500,
                            detail=f"could not save the feeders: {e}")


class Identity(BaseModel):
    """The registry ids that decide where a recording is archived.

    Every field is optional and means "leave this one alone" when absent, so the
    registry can push a new rat without restating the arena it is standing in.
    Unknown fields are refused rather than ignored: with all four optional, a
    body of {"rat": "KK3"} would otherwise be a successful request that changed
    nothing, which reads as success.
    """
    model_config = {"extra": "forbid"}

    arena_id: Optional[str] = None
    protocol_id: Optional[str] = None
    rat_id: Optional[str] = None
    operator_id: Optional[str] = None


@router.get("/identity")
def get_identity():
    """The four ids in force, where each came from, and the archive prefix
    they produce (s3_layout.md)."""
    doc = identity.document()
    doc["next_experiment_id"] = identity.format_session_id(
        identity.next_session_number(config.RECORD_DIR, doc["ids"]))
    return doc


@router.put("/identity")
@experiment_state.serialized
def put_identity(req: Identity):
    """Retired: identity is adopted with the hub configuration snapshot."""
    raise HTTPException(409, "set experiment identity through control_hub /v1/experiment/identity")


@router.post("/model/reload", status_code=202)
def reload_model():
    """Retry a failed model load on the existing capture worker."""
    with state.model_lock:
        if state.shutting_down.is_set():
            raise HTTPException(status_code=409, detail="server is shutting down")
        if state.sessions.status()["recording"] or state.recorder.running:
            raise HTTPException(status_code=409, detail="stop recording before reloading the model")
        if state.model_status["state"] != "error":
            raise HTTPException(status_code=409, detail="model reload is available after a model load failure")
        state.model_status.update(state="loading", detail="Retrying YOLO model load")
        state.capture_state.update(state="starting", mode=None, detail="loading model")
        state.model_retry.set()
        return dict(state.model_status)


@router.get("/healthz")
def healthz():
    fid, payload, _, _ = state.store.snapshot()
    return {
        "frame_id": fid,
        "has_data": payload is not None,
        "model": dict(state.model_status),
        "capture": dict(state.capture_state),
        "recording": state.sessions.status()["recording"],
        "fps": state.metrics.fps.fps(),
    }


@router.get("/metrics")
def metrics_endpoint():
    """Throughput, for the Stage 3 go/no-go gate: run it with recording off,
    then on, and compare fps and submit_ms.p95 on the same host."""
    return {
        "capture": state.metrics.snapshot(),
        "model": dict(state.model_status),
        "recorder": state.recorder.status(),
        "recording": state.sessions.status()["recording"],
        "source": state.capture_state.get("mode"),
        "storage": {"dir": config.RECORD_DIR, "sink": config.RECORD_SINK,
                    "ownership": layout.ownership(),
                    "session_id": identity.current_session(),
                    "encoder": state.provenance.get("encoder"),
                    "model_hash": state.provenance.get("model_hash"),
                    "nominal_fps": state.provenance.get("nominal_fps")},
        # Publication backlog, per S11. Deliberately the cheap view - the full
        # one, with a catalog query behind it, is GET /archive/status.
        "archive": {"uploads_enabled": config.LOAD_RECORDS_TO_S3,
                    "recorder_id": config.RECORDER_ID or None,
                    "publisher": (state.publisher.status()
                                  if state.publisher is not None else None)},
        # what the timings were measured with (tests/bench_pipeline.py)
        "pipeline": {"model_name": state.provenance.get("model_name"),
                     "infer_device": config.INFER_DEVICE or "auto",
                     # requested vs actually in use - see infer_device.py.
                     # `active` is null until the first frame is inferred.
                     "gpu": infer_device.block(
                         config.INFER_DEVICE,
                         state.provenance.get("infer_device")),
                     "yolo_conf": state.runtime["yolo_conf"],
                     "width": state.provenance.get("width"),
                     "height": state.provenance.get("height"),
                     "nominal_fps": state.provenance.get("nominal_fps"),
                     "gui_frame_width": config.GUI_FRAME_WIDTH,
                     "gui_jpeg_quality": config.GUI_JPEG_QUALITY,
                     "gui_max_fps": config.GUI_MAX_FPS},
    }


@router.post("/metrics/reset")
def metrics_reset():
    """Start a new measurement window for the capture timings: the means,
    counts and percentiles in /metrics then cover only what happened since.
    Touches nothing but the meters - not capture, not the recorder."""
    state.metrics.reset()
    return {"ok": True, "capture": state.metrics.snapshot()}


class StartRecording(BaseModel):
    config_revision: Optional[str] = None
    name: Optional[str] = None          # blank -> experiment-<timestamp>
    subject_id: Optional[str] = None    # which animal
    notes: Optional[str] = None


@router.post("/recording/start")
@experiment_state.serialized
def recording_start(req: Optional[StartRecording] = None):
    """Begin an experiment. Stage 1: assigns IDs and a t-zero, stores nothing.

    Refused without a measured `pixels_per_cm` for the running source - see
    the guard below.
    """
    req = req or StartRecording()

    st = state.capture_state["state"]
    if st != "running":
        raise HTTPException(
            status_code=409,
            detail=f"capture is not running (state={st!r}"
                   + (f": {state.capture_state['detail']}" if state.capture_state["detail"] else "")
                   + ") - nothing to record"
                   + (" - choose a source first" if st == "idle" else ""))
    if static_points.current["pixels_per_cm"] is None:
        # Every distance a protocol fixes - the approach zone, the wall
        # margin, the feeder radius - is in camera pixels, and nothing in the
        # recording says how big a pixel was. Without the scale the numbers
        # can never be converted back to centimetres, and the omission is
        # unrecoverable: the camera will have moved by the time anyone
        # notices, and remeasuring then measures a different rig.
        #
        # The scale must be measured for this source, rather than supplied
        # as a rig-wide default that does not move when the camera does.
        raise HTTPException(
            status_code=409,
            detail="this source has no scale - open the gui, press 'set "
                   "meterage', draw a segment across something of known "
                   "length and give that length in cm. Every px threshold in "
                   "the protocol metadata is meaningless without it, and it "
                   "cannot be measured after the camera has moved")
    if req.config_revision != experiment_state.status()["config_revision"] or not experiment_state.status()["ready"]:
        raise HTTPException(409, "experiment is not ready: prepare it through control_hub")
    adopted = protocol_state.adopted()
    if not (adopted or {}).get("found"):
        # The protocol says what this experiment counts as correct. Without
        # one there is nothing to judge against and nothing to compare the
        # session with afterwards, and a recording made now would be
        # indistinguishable from a pinned one in the archive. Refusing is
        # recoverable in a minute; an unpinned session in the bucket is not.
        reason = (adopted or {}).get("reason") or "none has been adopted"
        raise HTTPException(
            status_code=409,
            detail=f"no protocol is in force ({reason}) - author one for this "
                   f"arena and protocol, then press 'set experiment' again. "
                   f"The judging thresholds come from it, so nothing can be "
                   f"recorded until it loads")
    enc = state.provenance.get("encoder") or {}
    if config.RECORD_SINK == "disk" and enc.get("error"):
        # Refuse rather than start a recording that will store nothing. A run
        # that silently produced no video is worse than one that never began.
        raise HTTPException(status_code=503,
                            detail=f"recording is unavailable: {enc['error']}")
    # Where this recording belongs, claimed in one step: the session directory
    # and then recording_<n> inside it. Both are mkdir claims, so this runs
    # INSIDE the session lock (see SessionManager.start) - every refusal above
    # and inside it happens first, and nothing here can race a second start.
    #
    # Resolved once and then carried unchanged, so a later PUT /identity cannot
    # move a run that is already being written.
    def _claim():
        ident = identity.resolve(config.RECORD_DIR,
                                 claim=config.RECORD_SINK == "disk")
        rec_dir = layout.recordings_dir(config.RECORD_DIR, ident)
        if config.RECORD_SINK == "disk":
            return ident, layout.allocate_recording_id(rec_dir)
        # Nothing is stored, so there is no directory to claim - but the id
        # keeps the same shape so payloads and logs look identical either way.
        return ident, layout.format_recording_id(
            layout.next_recording_number(rec_dir))

    try:
        info = state.sessions.start(
            _claim,
            name=req.name, subject_id=req.subject_id, notes=req.notes,
            camera_id=config.CAMERA_ID,
            source_mode=state.capture_state["mode"] or "camera",
            allow_file=config.ALLOW_RECORD_FROM_FILE,
        )
    except SessionError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except (OSError, ValueError, RuntimeError) as e:
        raise HTTPException(
            status_code=500,
            detail=f"could not claim a recording identity under "
                   f"{config.RECORD_DIR}: {e}")

    archive_identity = info["identity"]

    try:
        state.recorder.start(
            info,
            source_width=state.provenance["width"], source_height=state.provenance["height"],
            nominal_fps=state.provenance["nominal_fps"],
            model_name=state.provenance["model_name"], model_hash=state.provenance["model_hash"],
            keypoint_names=config.KEYPOINT_NAMES, skeleton=config.SKELETON,
            conf_threshold=state.runtime["yolo_conf"],
            camera_settings=state.provenance["camera_settings"],
            primary_selection=config.PRIMARY_SELECTION,
            source_mode=state.capture_state.get("mode"),
            # the feeders in force now; PUT is refused until the stop, so
            # this stays true for the whole recording
            arena=static_points.manifest_section(),
            # Use the protocol already adopted for judging, without another S3
            # read. The recorder freezes it in the journal at recording start.
            protocol_snapshot=adopted.get("protocol"),
            smart_target_selection=adopted.get("session_params", {}).get("smart_target_selection", False),
            identity=archive_identity,
            # observed, not requested - None if no frame has been inferred
            # yet, which /recording/start already refuses on other grounds
            infer_device=state.provenance.get("infer_device"),
            vis_min=state.runtime["vis_min"])
    except Exception as e:
        # The session is already open; end it rather than leave a recording
        # that is counting frames it will never store.
        state.sessions.interrupt(f"recorder failed to start: {e!r}")
        print(f"[server] recorder failed to start: {e!r}", flush=True)
        raise HTTPException(status_code=500,
                            detail=f"recorder failed to start: {e}")

    print(f"[server] recording started: {info['name']} "
          f"experiment_id={info['experiment_id']} recording={info['recording_id']} "
          f"archive={archive_identity.get('archive_prefix')}", flush=True)
    info["recorder"] = state.recorder.status()
    info["identity"] = archive_identity
    return info


@router.post("/recording/stop")
def recording_stop():
    try:
        info = state.sessions.stop()
    except SessionError as e:
        raise HTTPException(status_code=409, detail=str(e))
    # The session no longer claims new frames, but the capture loop may be
    # inside inference for the last one it claimed: its image is already with
    # the recorder, its result is not. Closing the recorder now would store
    # that frame without a result and mark every such recording INCOMPLETE.
    # Wait for the hand-off - one inference, normally - bounded, so a capture
    # thread that died mid-frame costs a short delay and an honest gap.
    last = info.get("last_frame_id")
    if last is not None:
        with state.recorded_cv:
            done = state.recorded_cv.wait_for(
                lambda: state.recorded_through[0] >= last, timeout=STOP_RESULT_WAIT_S)
        if not done:
            print(f"[server] frame {last} was not handed over within "
                  f"{STOP_RESULT_WAIT_S:.1f}s of stop - it will be recorded "
                  f"without a result", flush=True)
    # Stop drains the queues, closes the open video part, waits out the result
    # grace interval, writes the last Parquet chunks and the manifest. It is
    # bounded by RECORD_STOP_DEADLINE_S, but at 60 s parts it is normally a few
    # seconds - the HTTP client is kept waiting on purpose, because "stopped"
    # should mean the bytes are on disk, not that they were promised.
    summary = state.recorder.stop(capture_status=info["capture_status"])
    rec_status = state.recorder.status()
    info["recorder"] = rec_status
    info["archive"] = summary
    # local capture completion is reported separately from archive state
    # (storage_protocol.md S11) - they are different facts
    manifest_info = (summary or {}).get("manifest") or {}
    info["complete"] = bool(manifest_info.get("complete", rec_status["complete"]))
    print(f"[server] recording stopped: {info['name']} "
          f"{info['duration_s']}s, {info['frames_seen']} frames, "
          f"complete={info['complete']}", flush=True)
    if summary and summary.get("dir"):
        print(f"[server]   stored in {summary['dir']}", flush=True)
    if not info["complete"]:
        print(f"[server]   INCOMPLETE: {rec_status['fatal'] or manifest_info.get('gaps')}",
              flush=True)

    # Stage 4 begins here, on a worker thread. The response has already
    # promised that the bytes are on disk; publication is a separate fact with
    # its own status, and making the operator wait for an upload before
    # "stopped" comes back would conflate the two (S11).
    if (config.ARCHIVE_ON_STOP and state.publisher is not None
            and summary and summary.get("dir") and manifest_info.get("path")):
        state.publisher.submit(summary["dir"])
        info["archive_queued"] = True
    return info


@router.get("/archive/status")
def archive_status():
    """Local capture completion and remote publication are different facts
    (S11). This route reports the second one only."""
    pub = state.publisher
    out = {
        "uploads_enabled": config.LOAD_RECORDS_TO_S3,
        "recorder_id": config.RECORDER_ID or None,
        "bucket": config.S3_BUCKET or None,
        "prefix": config.S3_PREFIX or None,
        "archive_on_stop": config.ARCHIVE_ON_STOP,
        "publisher": pub.status() if pub is not None else None,
    }
    if pub is None:
        out["detail"] = ("no publisher: RECORD_SINK is not 'disk', or it "
                         "failed to start - see the server log")
        return out
    try:
        from recorder import catalog as cat
        c = cat.Catalog(record_dir=config.RECORD_DIR)
        try:
            out["backlog"] = cat.backlog(c)
            out["recent"] = cat.list_recordings(c, limit=10)
        finally:
            c.dispose()
    except Exception as e:                              # noqa: BLE001
        out["catalog_error"] = repr(e)
    return out


_latest_catalog = {"c": None}


@router.get("/archive/known")
def archive_known(arena_id: str = "", protocol_id: str = ""):
    """Is there anything in the bucket under this arena and protocol?

    One LIST, stopped at the first key. The caller is a page asking "is this a
    pair somebody has used before, or am I about to invent one", and a single
    object under the prefix answers it.

    **`checked` is the field that matters.** False means the question could
    not be put - no store configured on this machine, an id that is not usable
    as a key, or S3 itself refusing - and a caller must then let the operator
    through. Treating "I could not ask" as "it does not exist" would make a
    rig with no credentials unable to start any experiment at all, which is a
    far worse failure than the typo this is here to catch.

    Read-only: it lists, and nothing else. Nothing here creates the prefix -
    that happens when a recording is published, which is the point at which
    the pair becomes real.
    """
    out = {"checked": False, "exists": False, "prefix": "", "reason": ""}
    try:
        prefix = "/".join([layout.ARCHIVE_ROOT,
                           layout.safe_id(arena_id, "arena_id"),
                           layout.safe_id(protocol_id, "protocol_id")]) + "/"
    except ValueError as e:
        # An unusable id. Not this route's refusal to make: PUT /identity
        # says it better, and in a sentence the operator can act on.
        out["reason"] = str(e)
        return out
    out["prefix"] = prefix
    # The same private handle _archive_block() reads. The store is built at
    # startup from the credentials and is None on a machine that has none.
    store = getattr(state.publisher, "_store", None) \
        if state.publisher is not None else None
    if store is None:
        out["reason"] = ("no object store on this machine - nothing to check "
                         "the pair against")
        return out
    try:
        # The TRAILING SLASH on the prefix above is what makes this a question
        # about one protocol. Without it `open` would match `openfield` and a
        # typo that drops the tail would look like a pair that exists.
        out["exists"] = bool(store.list_keys(prefix, limit=1))
        out["checked"] = True
    except Exception as e:                              # noqa: BLE001
        out["reason"] = f"{type(e).__name__}: {e}"
    return out


@router.get("/protocol")
def get_protocol(arena_id: str = "", protocol_id: str = ""):
    """The authored protocol for one pair, and the thresholds it fixes.

    A protocol is an INPUT: it is written before the experiment by whoever
    defines the task, and the rig obeys it. Nothing here authors one, and
    nothing here edits one.

    Read from the bucket, or from demo_protocols/ when PROTOCOL_SOURCE=local -
    which is for debugging and the test suites, and which every container
    overrides to `s3` so that reaching a demo protocol during real work takes
    going out of one's way (demo_protocols/README.md says why).

    `found` false always comes with a `reason`, because a caller that gates on
    this has to tell apart "nobody authored one" from "the bucket would not
    answer", and a bare no is what makes an operator distrust a gate.

    `faults` is a protocol that parsed but says something that does not
    resolve - a margin naming a threshold nobody set, a reward keyed to a zone
    that does not exist. Reported, never repaired: which half the author meant
    is not ours to guess.
    """
    # The same private handle /archive/known reads; None on a machine with no
    # credentials, which in s3 mode is itself the answer.
    # Through the cache the judging path uses, so the panel and the verdicts
    # cannot be describing two different protocols, and so a page polling this
    # every few seconds is not a bucket request every few seconds.
    found = protocol_state.result(arena_id, protocol_id)
    return {
        "source": protocols.source(),
        "found": found["found"],
        "protocol": found["protocol"],
        # Flat, and empty when there is no protocol: a panel showing these
        # wants either the real numbers or nothing, never a half-filled form
        # that invites typing into it.
        "thresholds": protocols.thresholds(found["protocol"]),
        "reason": found["reason"],
        "faults": found["faults"],
        "where": found["where"].replace("\\", "/"),
    }


# One LIST of the archive root is cheap, but it is still a bucket request,
# and the page that asks re-asks whenever a dropdown is opened. Thirty seconds
# is long enough that an operator clicking between the two fields pays for one
# listing, and short enough that a protocol uploaded while the page is open
# shows up by the time they go looking for it.
_CATALOG_TTL_S = 30.0
_catalog = {}


@router.get("/protocol/catalog")
def protocol_catalog(arena_id: str = "", refresh: int = 0):
    raise HTTPException(410, "protocol catalog is served by control_hub /v1/protocol/catalog")


@router.get("/archive/latest")
def archive_latest():
    """The upload status of this machine's newest recording - one word, for
    the gui's `s3 loading status:` line. Polled every few seconds, so it keeps
    one catalog open instead of building an engine per request.

    A recording that has just been handed to the publisher may not be in the
    catalog yet (the worker catalogues it when it reaches it). That gap is
    reported as what it is - PENDING, or LOCAL_ONLY when nothing will be
    uploaded - rather than falling back to the previous recording's status,
    which would show COMPLETE for a run that has not started uploading.
    """
    pub = state.publisher
    if pub is None:
        return {"archive_status": None, "recording_id": None,
                "detail": "no publisher running"}
    try:
        from recorder import catalog as cat
        if _latest_catalog["c"] is None:
            _latest_catalog["c"] = cat.Catalog(record_dir=config.RECORD_DIR)
        c = _latest_catalog["c"]
        if pub.latest_submitted:
            row = cat.latest_local(c, pub.latest_submitted)
            if row is None:
                import os
                return {"archive_status": (cat.PENDING if pub.uploading
                                           else cat.LOCAL_ONLY),
                        "recording_id": os.path.basename(pub.latest_submitted),
                        "detail": "queued for the publisher"}
            return row
        return cat.latest_local(c) or {"archive_status": None,
                                       "recording_id": None,
                                       "detail": "no recordings yet"}
    except Exception as e:                              # noqa: BLE001
        return {"archive_status": None, "recording_id": None,
                "detail": f"catalog unavailable: {e!r}"}


@router.post("/archive/sync")
def archive_sync():
    """Hand the publisher everything unpublished on disk.

    The same job the CLI's `sync` does, for when the server is the only thing
    running. It returns immediately - publication happens on the worker.
    """
    pub = state.publisher
    if pub is None:
        raise HTTPException(status_code=503,
                            detail="no publisher is running (RECORD_SINK is "
                                   "not 'disk', or it failed to start)")
    if pub.fatal:
        raise HTTPException(
            status_code=409,
            detail=f"the publisher stopped and will not retry until the "
                   f"server restarts: {pub.fatal}")
    before = pub.status()["queued"]
    pub.submit_backlog()
    after = pub.status()
    return {"queued_before": before, "queued": after["queued"],
            "uploads_enabled": config.LOAD_RECORDS_TO_S3}


@router.get("/recording/status")
def recording_status():
    st = state.sessions.status()
    st["capture"] = dict(state.capture_state)
    st["recorder"] = state.recorder.status()
    st["fps"] = state.metrics.fps.fps()
    st['finalizing'] = st['recorder'].get('finalizing', False)
    st['smart_target_selection'] = (experiment_state.configuration or {}).get("session_params", {}).get("smart_target_selection", False)
    return st


@router.get("/experiment/configuration")
def experiment_configuration_status():
    return experiment_state.status()


@router.put("/experiment/configuration")
@experiment_state.serialized
def configure_experiment(configuration: ExperimentConfigurationRequest):
    if state.sessions.status()["recording"]:
        raise HTTPException(409, "stop recording before configuring the experiment")
    try:
        value = validate_configuration(configuration.wire_body)
        # Resolve identity as one update, using existing validation/persistence.
        identity.replace(**value["identity"])
    except (ValueError, TypeError, KeyError) as error:
        raise HTTPException(422, str(error)) from None
    previous_smart = (experiment_state.configuration or {}).get("session_params", {}).get("smart_target_selection", False)
    if previous_smart != value.get("session_params", {}).get("smart_target_selection", False):
        # A session can span recordings. Changing this session-level option
        # must not relabel recordings already written under the old mode.
        identity.end_session()
    experiment_state.adopt(value)
    protocol_state.adopt({"found": True, "protocol": value["protocol"],
                          "reason": "", "faults": [], "where": "control_hub"},
                         key=(value["identity"]["arena_id"], value["identity"]["protocol_id"]))
    static_points.republish()
    return {**identity.document(), **experiment_state.status()}


@router.post("/experiment/activate")
@experiment_state.serialized
def activate_experiment(request: dict):
    if state.sessions.status()["recording"]:
        raise HTTPException(409, "cannot activate during recording")
    value = experiment_state.configuration
    if not value or request.get("config_revision") != value["config_revision"]:
        raise HTTPException(409, "configuration revision mismatch")
    try:
        validate_configuration(value, require_geometry=True)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    scene = static_points.current
    context = {key: scene.get(key) for key in ("source_key", "source_size", "pixels_per_cm")}
    if (scene.get("mismatch") or context != value["source_context"]
            or realize_zones(value["protocol"], scene) != value["zones"]):
        raise HTTPException(409, "source/geometry changed; prepare again")
    camera = value["protocol"].get("camera_params", {})
    size = scene.get("source_size") or [None, None]
    for key, actual in (("width", size[0]), ("height", size[1])):
        if camera.get(key) is not None and camera[key] != actual:
            raise HTTPException(409, f"camera {key} does not match protocol requirement")
    experiment_state.ready = True
    return experiment_state.status()
