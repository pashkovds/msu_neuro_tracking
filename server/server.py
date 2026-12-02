"""MWE pose server: USB camera or video file -> YOLO
pose -> WebSocket.

Endpoints
---------
  GET  /config              source/camera/geometry status; what the panel renders
  POST /config               select the capture source, takes effect immediately
  GET  /healthz              liveness + last frame id + capture state
  POST /recording/start      begin an experiment recording  -> ids
  POST /recording/stop       end it                         -> summary
  GET  /recording/status     is it recording, for how long, how many frames
  GET  /metrics               fps + p50/p95/mean per step: read, inference, submit,
                              pack, resize, jpeg, send, loop
  POST /metrics/reset         restart those meters (tests/bench_pipeline.py)
  WS   /control   JSON, keypoints only, pushed on every new frame  (experiment_controller)
  WS   /stream    binary [uint32 header_len][JSON header][JPEG]     (experiment_gui)

Coordinates in both payloads are normalized to [0, 1] against `source_size`.
This is a first-look MWE: one capture thread writes a single "latest" slot
and wakes the WS connections, which send from it. No reconnect finesse, no auth.

Recording (storage_plan.md Stages 1-3)
--------------------------------------
Every frame carries `camera_id`, `frame_id`, a monotonic `capture_mono_ns` and a
wall-clock `capture_utc_ns`, plus the active experiment/recording IDs while
recording. Nanosecond fields are decimal STRINGS - they exceed the JavaScript
safe-integer range.

Frames and results go to bounded queues that are independent of the live-preview
slot, so a slow viewer cannot punch a hole in a recording. Behind those queues
the recorder writes H.264 video in ~60 s parts, keypoints in Parquet, and a
manifest listing every object and every gap. See recorder/.

Capture source
--------------
The server boots idle unless SOURCE_MODE says otherwise, and stays on the
selected source until POST /config or the console picks another:
  camera        - USB / UVC camera at CAM_DEVICE (MJPG, 1-frame buffer; V4L2 on
                  Linux, DirectShow on Windows - CAM_BACKEND overrides)
  file          - the pre-recorded video at VIDEO_PATH (VIDEO_LOOP / VIDEO_REALTIME)
  blank / "ask" - prompt on the console if attached to a TTY, otherwise idle
                  until a source is chosen (SOURCE_MODE in .env, or clients/panel.py)

Module layout
-------------
This file is the composition root: it wires the sys.path shims for the
sibling packages (shared/, recorder/), builds the FastAPI app, mounts the
routers and registers the startup/shutdown hooks. The actual jobs live in
sibling modules, all imported flat (same convention as session.py/metrics.py):

  config.py          env-derived settings
  store.py            the LatestStore single-slot live-preview buffer
  state.py            shared mutable state (recorder, sessions, metrics,
                       provenance, capture_state, runtime, ...)
  source.py            capture source selection / opening
  detection.py         pose result -> wire/archive objects, primary-animal pick
  capture_loop.py       the capture thread itself
  lifecycle.py          startup/shutdown hooks, crash recovery
  routes_http.py        /config, /healthz, /metrics, /recording/*
  routes_ws.py           /control, /stream
"""

import os
import sys

# shared/ (camera.py, model_loader.py) - added when running natively from the
# repo; inside the container these are copied next to this file so it's a
# no-op. Must run before any sibling module below imports `camera` or
# `model_loader`.
_shared = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)

# recorder/ is a package at the repo root natively; flattened into /app in the
# image, where `recorder` is still an importable package directory. Must run
# before any sibling module below imports `recorder`.
_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir)
if os.path.isdir(os.path.join(_root, "recorder")):
    sys.path.insert(0, os.path.abspath(_root))

# The repo's .env, for a native run. Compose reads that same file itself and
# passes the result in, and the image has no .env beside this script, so this
# does nothing in a container. Must run before `import config` below, which
# reads the environment at import - and anything already set wins, so an
# explicit SOURCE_MODE=... on the command line still beats the file.
try:
    import envfile
    envfile.autoload(__file__, log=lambda m: print(f"[server] {m}", flush=True))
except ImportError:                  # an image without envfile.py: env is set
    pass

from fastapi import FastAPI

import lifecycle
import routes_http
import routes_ws
import source
import state

app = FastAPI(title="videoserver-mwe")
app.include_router(routes_http.router)
app.include_router(routes_ws.router)

# app.on_event(...) rather than a decorator on lifecycle.startup/shutdown
# directly - registering them here (not inside lifecycle.py) keeps lifecycle.py
# from needing to import `app` back out of this module, which would be circular.
app.on_event("startup")(lifecycle.startup)
app.on_event("shutdown")(lifecycle.shutdown)


if __name__ == "__main__":
    import uvicorn
    state.resolved_mode = source.resolve_source_mode()
    state.mode_resolved = True
    print(f"[server] capture source: {state.resolved_mode}", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=8000)
