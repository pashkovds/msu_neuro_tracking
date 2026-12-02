"""The capture thread: own the source for the life of the server, run
inference per frame, feed the recorder and the live-preview store."""

import os
import time
import traceback

import cv2
from ultralytics import YOLO

import config
import detection
import infer_device
import source
import state
import static_points
from camera import (apply_camera_config, config_mtime as camera_cfg_mtime,
                    get_controls, load_camera_config)
from model_loader import get_model_path
from recorder import FramePacket, ResultPacket
from recorder.packets import DETECTED, INFERENCE_ERROR, NO_DETECTION


def capture_worker():
    """Own the capture for as long as the server lives.

    Idle until a source is chosen, run it, return to idle when it changes. The
    distinction that makes this a lifecycle rather than a swap:

        _run_source returning  ->  a requested stop (mode change, end of file)
        _run_source raising    ->  a crash

    Only the second marks a live recording INTERRUPTED. With those two apart
    there is no third "was that deliberate?" case to disambiguate, which is why
    nothing here needs to reopen a running capture in place.
    """
    while not state.shutting_down.is_set():
        try:
            print("[server] loading model ...", flush=True)
            model_path = get_model_path()
            model = YOLO(model_path)
            state.provenance["model_name"] = os.path.basename(model_path)
            state.provenance["model_hash"] = detection.model_hash(model_path)
            # Requested only. What it actually resolves to is unknown until a
            # frame has been through the model, and is logged there.
            print(f"[server] inference device requested: "
                  f"{config.INFER_DEVICE or 'auto'}", flush=True)
            print(f"[server] model sha256 {state.provenance['model_hash']}", flush=True)
        except Exception:
            tb = traceback.format_exc()
            print("[server] model load failed:\n" + tb, flush=True)
            state.capture_state.update(state="error", mode=None,
                                 detail=tb.strip().splitlines()[-1])
            with state.model_lock:
                state.model_status.update(state="error", detail=state.capture_state["detail"])
            while not state.shutting_down.is_set():
                if state.model_retry.wait(timeout=0.5):
                    state.model_retry.clear()
                    break
            continue
        with state.model_lock:
            state.model_status.update(state="ready", detail="YOLO model loaded")
        state.capture_state.update(state="idle", mode=None, detail="no source selected")
        break

    while not state.shutting_down.is_set():
        mode = state.runtime["mode"]
        if mode is None:
            if state.capture_state.get("state") not in ("error", "stopped"):
                state.capture_state.update(state="idle", mode=None,
                                     detail="no source selected")
            state.mode_change.wait(timeout=1.0)
            state.mode_change.clear()
            continue

        state.mode_change.clear()
        state.capture_state.update(state="starting", mode=mode, detail="")
        try:
            reason = _run_source(model, mode)
        except Exception:
            tb = traceback.format_exc()
            line = tb.strip().splitlines()[-1]
            print("[server] capture failed:\n" + tb, flush=True)
            state.capture_state.update(state="error", mode=None, detail=line)
            # a recording that was running when capture died is INTERRUPTED,
            # not STOPPED - it must never look like a clean finish
            ended = state.sessions.interrupt("capture failed")
            state.recorder.stop(capture_status="INTERRUPTED",
                          status_detail="capture failed")
            if ended:
                print(f"[server] recording {ended['experiment_id']} marked "
                      f"INTERRUPTED after {ended['duration_s']}s / "
                      f"{ended['frames_seen']} frames", flush=True)
            # Back to idle rather than straight round again: retrying a source
            # that just failed would spin, and the operator needs to see why.
            state.runtime["mode"] = None
            continue

        print(f"[server] capture stopped: {reason}", flush=True)
        if state.runtime["mode"] == mode:
            # stopped for a reason of its own (end of file), not a mode change
            state.runtime["mode"] = None
            state.capture_state.update(state="stopped", mode=None, detail=reason)


def _run_source(model, mode):
    """Open the selected source, run the loop, always release the capture.

    Returns a human-readable reason when it stops on purpose; raises when the
    source cannot be opened or the loop dies. The caller tells those apart.
    """
    state.resolved_mode = mode
    state.capture_state["mode"] = mode
    video_path = state.runtime["video_path"]

    if mode == "file":
        print(f"[server] opening video file {video_path} "
              f"(loop={'on' if state.runtime['video_loop'] else 'off'}, "
              f"realtime={'on' if state.runtime['video_realtime'] else 'off'}) ...",
              flush=True)
        cap = source.open_video(video_path)
    else:
        print(f"[server] opening {source.describe_camera()}"
              " ...",
              flush=True)
        cap = source.open_camera()

    # a dropped frame can swap the capture mid-loop, so release what is current
    live = {"cap": cap}
    try:
        if not cap.isOpened():
            what = f"video {video_path}" if mode == "file" else (
                f"{source.describe_camera()} (CAM_DEVICE={config.CAM_DEVICE!r})")
            raise RuntimeError(f"could not open {what}")
        return _capture_loop(model, live, mode)
    finally:
        # the feeders belong to this source; none are published while idle
        static_points.deactivate()
        try:
            live["cap"].release()
        except Exception:
            pass
        print("[server] capture released", flush=True)


def _capture_loop(model, live, mode):
    """The frame loop. Returns when the selected source changes."""
    cap = live["cap"]
    video_path = state.runtime["video_path"]
    loop_file = state.runtime["video_loop"]
    realtime = state.runtime["video_realtime"]

    # file playback pacing (native fps, clamped to something sane)
    src_fps = cap.get(cv2.CAP_PROP_FPS) if mode == "file" else 0.0
    if not (0 < src_fps < 240):
        src_fps = float(config.CAM_FPS)
    frame_period = 1.0 / src_fps if (mode == "file" and realtime) else 0.0
    next_t = time.monotonic()

    # honest label for the clock we can actually offer (storage_protocol S4):
    # a replayed file is paced by the player, not stamped by a camera.
    ts_source = "synthetic_replay" if mode == "file" else "host_receive"

    # Provenance for the archive, read from the capture we actually opened
    # rather than from the .env we asked for: a camera that silently gave
    # us 1280x720 at 15 fps instead of 30 must be recorded as what it gave.
    state.provenance["width"] = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or config.CAM_WIDTH
    state.provenance["height"] = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or config.CAM_HEIGHT
    state.provenance["nominal_fps"] = round(src_fps, 3)
    # the settings the panel calibrated - a recording whose focus is
    # unknown is not reproducible, so they travel with the manifest
    state.provenance["camera_settings"] = {
        **load_camera_config(),
        "requested": {"width": config.CAM_WIDTH, "height": config.CAM_HEIGHT,
                      "fps": config.CAM_FPS},
        "device": config.CAM_DEVICE if mode != "file" else video_path,
        # which OpenCV backend opened it - the same camera answers controls
        # differently under V4L2, DirectShow or Media Foundation
        "backend": source.camera_backend() if mode != "file" else None,
    }
    static_points.activate(mode, video_path, (state.provenance["width"],
                                              state.provenance["height"]))
    # what the driver actually holds, not what we asked it for - the panel
    # shows the two side by side so a clamped value is visible
    state.provenance["camera_actual"] = get_controls(cap) if mode != "file" else {}
    print(f"[server] capture provenance: {state.provenance['width']}x"
          f"{state.provenance['height']} @ {state.provenance['nominal_fps']} fps "
          f"({ts_source})", flush=True)

    # config/camera.json is re-read while running, so focus and brightness can
    # be changed without a restart. Polled on mtime rather than re-parsed: the
    # path is almost always in page cache, so "nothing changed" costs one stat.
    # Fast when the lens is the one that can be retuned, so a slider drag in
    # the panel feels live; a file source has no lens to retune. 0.2s is a
    # floor, not a promise: the check happens once per loop iteration, so the
    # real cadence is one frame period - 33ms on a GPU rig, and whole seconds
    # on a CPU-only machine, where a slider takes that long to bite.
    cfg_mtime = camera_cfg_mtime()
    cfg_period = 0.2 if mode == "camera" else 1.0
    next_cfg = time.monotonic() + cfg_period

    print("[server] capture loop running", flush=True)
    state.capture_state.update(state="running", detail="")
    frame_id = state.frame_seq[0]
    while not state.mode_change.is_set():
        t_read = time.perf_counter()
        ok, frame = cap.read()
        read_ms = (time.perf_counter() - t_read) * 1000.0
        if not ok:
            if mode == "file":
                if loop_file:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    next_t = time.monotonic()
                    continue
                print("[server] end of video file - capture loop stopping",
                      flush=True)
                state.capture_state.update(state="stopped", detail="end of video file")
                ended = state.sessions.interrupt("capture ended: end of video file")
                state.recorder.stop(capture_status="INTERRUPTED",
                              status_detail="end of video file")
                if ended:
                    print(f"[server] recording {ended['experiment_id']} marked "
                          f"INTERRUPTED", flush=True)
                return "end of video file"
            # A camera can drop a frame and come back; reconnect in place.
            # `live` is what _run_source releases, so it has to be updated
            # too - otherwise the reconnected capture leaks and the dead one
            # gets closed.
            print("[server] frame grab failed; reopening in 1s", flush=True)
            cap.release()
            time.sleep(1.0)
            cap = live["cap"] = source.open_camera()
            continue

        # identity and timing are assigned here, BEFORE inference, so a
        # frame is named and timed independently of what the model does
        # with it (storage_protocol.md S4)
        frame_id = state.frame_seq[0] = state.frame_seq[0] + 1
        capture_mono_ns = time.monotonic_ns()   # ordering / relative time
        capture_utc_ns = time.time_ns()         # cataloging only
        t_capture = capture_utc_ns / 1e9        # legacy float field, kept
        rec = state.sessions.observe(frame_id, capture_mono_ns)
        h, w = frame.shape[:2]
        state.metrics.read.add(read_ms)

        t_loop0 = time.perf_counter()

        # Frames reach the recorder BEFORE inference runs: a model failure
        # must not also cost us the picture. The copy is mandatory - the
        # driver reuses `frame`'s buffer, so handing over the original
        # would hand over a window onto a later moment.
        if state.recorder.running and rec is not None:
            t_s = time.perf_counter()
            state.recorder.submit_frame(FramePacket(
                experiment_id=rec["experiment_id"],
                recording_id=rec["recording_id"],
                camera_id=config.CAMERA_ID, frame_id=frame_id,
                capture_mono_ns=capture_mono_ns,
                capture_utc_ns=capture_utc_ns,
                timestamp_source=ts_source,
                image=frame.copy()))
            state.metrics.submit_frame.add((time.perf_counter() - t_s) * 1000.0)

        t0 = time.perf_counter()
        # the live value, not config.YOLO_CONF: the panel can retune this
        # between frames and the next predict should already use it
        predict_kw = {"conf": state.runtime["yolo_conf"], "verbose": False}
        if config.INFER_DEVICE:
            predict_kw["device"] = config.INFER_DEVICE
        try:
            res = model.predict(frame, **predict_kw)[0]
            objects, objects_px = detection.extract_objects(res, w, h)
            det_status = DETECTED if objects else NO_DETECTION
            if state.provenance.get("infer_device") is None:
                # First successful inference: now the weights are where they
                # are going to stay, so the answer is real. Once, not per
                # frame - this walks the model's parameters.
                seen = infer_device.observe(model)
                if seen:
                    state.provenance["infer_device"] = seen
                    want = config.INFER_DEVICE or "auto"
                    note = "" if infer_device.is_gpu(seen) else \
                        "  <- CPU: pose inference will be ~10-30x slower"
                    print(f"[server] inference device in use: {seen} "
                          f"(requested {want}){note}", flush=True)
        except Exception as e:
            # One bad frame must not kill capture. 'inference failed' and
            # 'no rat present' are different facts and are recorded as such
            # (storage_protocol.md S4) - conflating them would let a crash
            # masquerade as an observation about the animal.
            res, objects, objects_px = None, [], []
            det_status = INFERENCE_ERROR
            state.infer_errors[0] += 1
            if state.infer_errors[0] <= 5 or state.infer_errors[0] % 100 == 0:
                print(f"[server] inference failed on frame {frame_id} "
                      f"(#{state.infer_errors[0]}): {e!r}", flush=True)
        infer_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        state.metrics.infer.add(infer_ms)

        if state.recorder.running and rec is not None:
            t_s = time.perf_counter()
            state.recorder.submit_result(ResultPacket(
                experiment_id=rec["experiment_id"],
                recording_id=rec["recording_id"],
                camera_id=config.CAMERA_ID, frame_id=frame_id,
                capture_mono_ns=capture_mono_ns,
                detection_status=det_status, objects=objects_px,
                infer_ms=infer_ms))
            state.metrics.submit_result.add((time.perf_counter() - t_s) * 1000.0)
        if rec is not None:
            # this frame is fully handed over (or the recorder already
            # stopped): a stop waiting for it may close the recorder now
            with state.recorded_cv:
                state.recorded_through[0] = frame_id
                state.recorded_cv.notify_all()

        t_pack = time.perf_counter()
        control_payload = {
            "type": "pose", "v": 1, "frame_id": frame_id,
            "camera_id": config.CAMERA_ID,
            "t_capture": t_capture, "infer_ms": infer_ms,
            "capture_mono_ns": str(capture_mono_ns),
            "capture_utc_ns": str(capture_utc_ns),
            "timestamp_source": ts_source,
            "recording": rec,
            "source": mode,
            "source_size": [w, h], "coords": "normalized",
            "keypoint_names": config.KEYPOINT_NAMES, "objects": objects,
            # the clients' keypoint-confidence floor, theirs to apply
            "vis_min": state.runtime["vis_min"],
        }
        # the feeders (static_keypoints + feeder_radius_px), when the source
        # has any; the same dict for both sockets
        arena_fields = static_points.payload_fields()
        control_payload.update(arena_fields)
        pack_ms = (time.perf_counter() - t_pack) * 1000.0

        t_rs = time.perf_counter()
        if config.GUI_FRAME_WIDTH and w > config.GUI_FRAME_WIDTH:
            small = cv2.resize(frame, (config.GUI_FRAME_WIDTH,
                                       int(h * config.GUI_FRAME_WIDTH / w)))
        else:
            small = frame
        state.metrics.resize.add((time.perf_counter() - t_rs) * 1000.0)
        t_j = time.perf_counter()
        ok_enc, buf = cv2.imencode(
            ".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), config.GUI_JPEG_QUALITY])
        jpeg = buf.tobytes() if ok_enc else b""
        state.metrics.encode.add((time.perf_counter() - t_j) * 1000.0)

        t_pack = time.perf_counter()
        stream_header = {
            "type": "frame", "v": 1, "frame_id": frame_id,
            "camera_id": config.CAMERA_ID,
            "t_capture": t_capture, "encoding": "jpeg",
            "capture_mono_ns": str(capture_mono_ns),
            "capture_utc_ns": str(capture_utc_ns),
            "timestamp_source": ts_source,
            "recording": rec,
            "source": mode,
            "image_size": [small.shape[1], small.shape[0]],
            "source_size": [w, h], "coords": "normalized",
            "objects": objects,
            # same floor the controller gets, so the two windows agree about
            # which keypoints count as found
            "vis_min": state.runtime["vis_min"],
            # so the gui can name a joint when it reports why one was
            # dropped, instead of printing "kp5"
            "keypoint_names": config.KEYPOINT_NAMES,
            **arena_fields,
        }

        state.store.publish(frame_id, control_payload, stream_header, jpeg)
        # the two dict builds and the publish; the resize and JPEG between
        # them are metered on their own
        state.metrics.pack.add(pack_ms + (time.perf_counter() - t_pack) * 1000.0)

        state.metrics.fps.tick()
        state.metrics.loop.add((time.perf_counter() - t_loop0) * 1000.0)

        if frame_period:
            next_t += frame_period
            dt = next_t - time.monotonic()
            if dt > 0:
                time.sleep(dt)
            else:
                next_t = time.monotonic()   # fell behind; resync

        if time.monotonic() >= next_cfg:
            next_cfg = time.monotonic() + cfg_period
            try:
                mt = camera_cfg_mtime()
                if mt != cfg_mtime:
                    cfg_mtime = mt
                    # The rule, in one place. A file source has no lens. And
                    # NOT while a recording is open: the manifest records the
                    # focus and brightness the run started with and has
                    # nowhere to say they changed, so refocusing mid-run would
                    # change the data without changing anything that says the
                    # data changed. (This used to be a whole capture mode -
                    # see source.py.)
                    recording = state.sessions.status()["recording"]
                    if mode == "camera" and not recording:
                        applied = apply_camera_config(
                            cap, log=lambda m: print(f"[server] {m}",
                                                     flush=True))
                        state.provenance["camera_settings"].update(
                            load_camera_config())
                        state.provenance["camera_actual"] = get_controls(cap)
                        print(f"[server] camera.json reloaded: "
                              f"{ {k: v['actual'] for k, v in applied.items()} }",
                              flush=True)
                    elif recording:
                        print("[server] camera.json changed - ignored while "
                              "recording: the manifest already names the "
                              "settings this run was made with", flush=True)
                    else:
                        print(f"[server] camera.json changed - ignored in "
                              f"{mode} mode: no camera to apply it to",
                              flush=True)
            except Exception as e:
                # a config poll must never be able to kill capture
                print(f"[server] camera.json poll failed: {e!r}", flush=True)

    return "source changed"
