"""Process-wide mutable state shared across the capture loop, the lifecycle
hooks and the HTTP/WS routes.

Nothing here has behavior beyond simple reads/writes - this is the shared
memory the other modules coordinate through, not logic. Centralizing it here
(rather than passing objects through several layers of function arguments)
matches the single-process, single-capture-thread design: there is exactly
one of each of these for the life of the server. Other modules mutate these
by attribute/item assignment (`state.runtime["mode"] = ...`,
`state.resolved_mode = ...`) - no `global` declarations needed anywhere,
since a plain `state.x = y` from outside this module always rebinds the
module attribute.
"""

import threading

import config
from metrics import CaptureMetrics
from recorder import Recorder
from session import SessionManager
from store import LatestStore

store = LatestStore()
sessions = SessionManager()
metrics = CaptureMetrics(config.METRICS_WINDOW_S)
recorder = Recorder(config.RECORD_QUEUE_BYTES, config.RECORD_RESULT_QUEUE_BYTES,
                    sink_delay_s=config.RECORD_SINK_DELAY_S,
                    record_dir=config.RECORD_DIR, sink=config.RECORD_SINK,
                    log=lambda m: print(m, flush=True))

# Stage 4 publisher. Created by the lifecycle at startup rather than here,
# because building it imports SQLAlchemy and opens the catalog - work that
# has no business happening at module-import time, and that must not run at
# all on a machine where recording is disabled.
publisher = None

# provenance the recorder embeds in every Parquet chunk and in the manifest.
# Filled in by capture_loop once the model and the camera are actually open -
# guessing any of it would put a wrong model hash on real data.
provenance = {"model_name": None, "model_hash": None, "width": None,
              "height": None, "nominal_fps": None, "camera_settings": {},
              "encoder": None,
              # Where inference actually runs, read off the model after the
              # first frame - not what INFER_DEVICE asked for. None until
              # then, because the weights move lazily.
              "infer_device": None}

# capture loop health, so /recording/start can refuse when there is no capture
# to record. Plain dict: single writer (the capture thread), readers tolerate a
# stale read.
capture_state = {"state": "starting", "detail": "", "mode": None}

# What the capture loop actually uses, seeded from .env and then owned by
# POST /config. Camera driver settings are NOT here - those live in
# config/camera.json and reach the camera through the poll inside the
# capture loop.
#
# yolo_conf is here rather than read from config on each frame because it
# is tunable while the server runs: the capture loop reads it per predict
# call, so a change takes effect on the next frame with no capture restart.
# /recording/start copies the value in force at that moment into the
# manifest, so the archive records the threshold actually used rather than
# whatever .env happened to say at boot.
#
# vis_min rides along for a different reason: the server never applies it,
# it only republishes it to the clients in every payload. Keeping it here
# means the panel tunes it through the same POST /config as everything else.
#
# upload_to_s3 is the operator's switch for the archive. It starts OFF and is
# turned on from the gui for a run that should be published, rather than being
# a property of the machine set once in .env - the same rig records throwaway
# tests and real sessions on the same day, and only one of those belongs in a
# shared bucket. .env still holds the bucket and the credentials, which are
# what the machine IS; this is what the operator wants doing with them, so it
# is refused mid-recording like the other things that decide an artifact.
runtime = {"mode": None, "video_path": config.VIDEO_PATH,
           "video_loop": config.VIDEO_LOOP,
           "video_realtime": config.VIDEO_REALTIME,
           "yolo_conf": config.YOLO_CONF,
           "vis_min": config.VIS_MIN,
           "upload_to_s3": config.UPLOAD_TO_S3_DEFAULT}

# set when the selected source changes, so the capture loop notices and
# returns; cleared by the lifecycle before it opens the next source
# Model retries are handled by the existing capture worker, never a second one.
model_lock = threading.Lock()
model_retry = threading.Event()
model_status = {"state": "loading", "detail": "Loading YOLO model"}

mode_change = threading.Event()
shutting_down = threading.Event()

# Frame ids must keep increasing for the life of the process, across every
# source change. They are the key results are joined on
# (recorder/chunks.py), so a counter that restarted with each new source
# would let two different frames from different sources share an id.
frame_seq = [0]

# mutable box so the capture loop can bump it without a `global` declaration
infer_errors = [0]

# The last recorded frame whose hand-off to the recorder is finished - image
# AND result. The image goes in before inference and the result after, so a
# stop has to wait for this to reach the session's last frame; closing the
# recorder in between would store that frame without its result. The capture
# loop sets it and notifies; POST /recording/stop waits on it.
recorded_through = [0]
recorded_cv = threading.Condition()

# resolved once (in __main__ before uvicorn starts, so a console prompt shows
# immediately); the capture thread falls back to resolving it itself.
resolved_mode = None
# Whether the line above has been decided yet. A plain None cannot say,
# because None is also a legitimate answer now - it means "idle". Without
# this, an entrypoint that does not run __main__ (uvicorn server:app) would
# skip resolution entirely and ignore SOURCE_MODE.
mode_resolved = False
