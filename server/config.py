"""Environment-derived configuration for the pose server.

Every setting here is a leaf value read once, at import time, from the
process environment (or a fixed default) - no capture, network or FastAPI
logic. server.py and its sibling modules (source.py, detection.py,
capture_loop.py, ...) read these as plain module attributes.
"""

import os


def _flag(name, default="1"):
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "off")


CAM_DEVICE = os.environ.get("CAM_DEVICE", "/dev/video0")
CAMERA_ID = os.environ.get("CAMERA_ID", "cam0")     # logical id, goes in every payload
CAM_WIDTH = int(os.environ.get("CAM_WIDTH", "1280"))
CAM_HEIGHT = int(os.environ.get("CAM_HEIGHT", "720"))
CAM_FPS = int(os.environ.get("CAM_FPS", "30"))
YOLO_CONF = float(os.environ.get("YOLO_CONF", "0.3"))
# Per-KEYPOINT confidence floor. Nothing on the server uses this - it is
# published in every payload for the clients, which is what makes it tunable
# from the panel without gui/controller needing an HTTP client of their own.
#
# Deliberately NOT applied here: dropping low-confidence keypoints before
# they are sent would also drop them from the recorder, and a display
# threshold must never decide what the archive keeps. The wire stays
# lossless and each client decides what to trust.
VIS_MIN = float(os.environ.get("VIS_MIN", "0.25"))

# Static keypoints - the feeders (static_keypoints.md). The file the operator's
# placements are kept in: config/arena/ next to this file in the image
# (/app/config/arena, a writable mount), the repo's config/arena natively.
_here = os.path.dirname(os.path.abspath(__file__))
_config_dir = os.path.join(_here, "config") \
    if os.path.isdir(os.path.join(_here, "config")) \
    else os.path.join(_here, os.pardir, "config")
ARENA_CONFIG = os.environ.get("ARENA_CONFIG", "").strip() or \
    os.path.abspath(os.path.join(_config_dir, "arena", "static_keypoints.json"))
# FEEDER_RADIUS_PX, DELTA_ANGLE and WALL_MARGIN_PX are NOT read here.
#
# They used to be this server's defaults for the three judging numbers. Those
# come from the authored protocol now and from nowhere else: no .env fallback,
# no per-arena override, and nothing published to a client when no protocol is
# in force. A default kept here would be a number nobody chose, applied to
# verdicts that would look exactly like verdicts pinned to a protocol.
#
# The variables still exist in .env for the CONTROLLER and the native gui,
# which read their own copies for drawing. Judging does not use them.

# Where an authored protocol is read from: `s3` (the default and the real one)
# or `local`, which reads demo_protocols/ on this machine for debugging and the
# test suites. Every container sets it explicitly, so reaching a demo protocol
# during real work takes going out of one's way - see demo_protocols/README.md
# for why that matters.
PROTOCOL_SOURCE = ("local" if os.environ.get("PROTOCOL_SOURCE", "").strip()
                   .lower() == "local" else "s3")

# The repository root, which is where demo_protocols/ sits. One level above
# this file, the same way ARENA_CONFIG is derived rather than configured.
REPO_ROOT = os.path.dirname(_here)

INFER_DEVICE = os.environ.get("INFER_DEVICE", "").strip()   # "" = auto, "cpu", "0", ...
GUI_MAX_FPS = float(os.environ.get("GUI_MAX_FPS", "15"))
GUI_FRAME_WIDTH = int(os.environ.get("GUI_FRAME_WIDTH", "960"))
GUI_JPEG_QUALITY = int(os.environ.get("GUI_JPEG_QUALITY", "70"))

# capture source
SOURCE_MODE = os.environ.get("SOURCE_MODE", "").strip().lower()   # "", "ask", "camera", "file"
VIDEO_PATH = os.environ.get("VIDEO_PATH", "").strip()
# Host ./media is mounted at /media in the container. The panel picks a host
# path and has to translate; telling it the container prefix here is simpler
# and more honest than having it guess whether the server is dockerised.
VIDEO_DIR_CONTAINER = os.environ.get(
    "VIDEO_DIR_CONTAINER", "/media" if os.path.isdir("/media") else "") or None

VIDEO_LOOP = _flag("VIDEO_LOOP")          # restart the file when it ends
VIDEO_REALTIME = _flag("VIDEO_REALTIME")  # pace playback to the file's native FPS

# recording a replayed file produces timestamps invented by the player; refused
# unless explicitly overridden for testing (storage_plan.md Stage 1)
ALLOW_RECORD_FROM_FILE = _flag("ALLOW_RECORD_FROM_FILE", "0")

# There is one animal in the arena, but a detector will happily report
# two: the rat plus a shadow, a reflection off the perspex, or a clump of
# bedding. Taking the argmax on confidence alone gets this wrong in the
# case that actually happens - a small spurious box scoring a hair above
# the real animal - so confidence only decides when the candidates are
# genuinely far apart. Within PRIMARY_CONF_MARGIN they count as tied and
# the larger box wins, because the rat is the biggest thing the model has
# any reason to find.
#   0.0 -> strictly highest confidence    1.0 -> strictly largest box
PRIMARY_CONF_MARGIN = float(os.environ.get("PRIMARY_CONF_MARGIN", "0.10"))
# The live view draws the selected animal only. The archive keeps every
# candidate behind it regardless of this (see detection.extract_objects).
GUI_PRIMARY_ONLY = _flag("GUI_PRIMARY_ONLY", "1")
# Goes into the manifest and into every keypoints chunk, so a reader two
# years from now can tell that track 0 was chosen by a rule, and which.
PRIMARY_SELECTION = ("highest_confidence_within_"
                     f"{PRIMARY_CONF_MARGIN:g}_then_largest_box")

# Stage 2 queue budgets. Frames are ~2.6 MB each at 720p, results ~100 bytes,
# hence the deliberately lopsided defaults (see recorder/recorder.py).
RECORD_QUEUE_BYTES = int(os.environ.get("RECORD_QUEUE_BYTES", 128 * 1024 * 1024))
RECORD_RESULT_QUEUE_BYTES = int(
    os.environ.get("RECORD_RESULT_QUEUE_BYTES", 16 * 1024 * 1024))
# POST /recording/stop waits up to this long for the result of the frame being
# inferred at that moment, so the last frame is not stored without keypoints.
# One inference is normally well under it; raise it for a very slow CPU.
RECORD_STOP_RESULT_WAIT_S = float(os.environ.get("RECORD_STOP_RESULT_WAIT_S", "3"))
# >0 makes the null sink artificially slow, to exercise the overflow path
RECORD_SINK_DELAY_S = float(os.environ.get("RECORD_SINK_DELAY_S", "0"))
METRICS_WINDOW_S = float(os.environ.get("METRICS_WINDOW_S", "5"))

# Stage 3 storage. RECORD_DIR must be a volume that survives the container, or
# the recording dies with it. RECORD_SINK=null restores the Stage 2 counting
# sink, which is the baseline the throughput A/B comparison needs.
RECORD_DIR = os.environ.get("RECORD_DIR", "/app/recordings")
RECORD_SINK = os.environ.get("RECORD_SINK", "disk").strip().lower()
RECOVER_ON_START = _flag("RECOVER_ON_START", "1")

# Stage 4 archive. OFF by default, and off is a complete configuration: the
# recorder writes, validates and catalogs everything locally, and what you give
# up is only distribution to the other machines. Turning it on adds upload,
# download-verification and a publication pointer - it changes nothing about
# how a recording is made.
LOAD_RECORDS_TO_S3 = _flag("LOAD_RECORDS_TO_S3", "0")
# What state.runtime["upload_to_s3"] starts as: OFF, whatever .env says.
#
# The env flag above no longer decides whether this server uploads - the
# operator does, per run, from the gui. What it still does is describe the
# machine for everything OUTSIDE the server: `python -m recorder sync` and the
# archive CLI read it directly, and it seeds this default so a rig configured
# for uploads comes up ready rather than needing the box ticked twice.
#
# Off by default even so: an accidental upload cannot be taken back out of a
# bucket three rigs share, whereas a recording left local publishes later with
# one command.
UPLOAD_TO_S3_DEFAULT = _flag("UPLOAD_TO_S3_DEFAULT", "0")
# Which machine this is. Three rigs share one bucket, so publication refuses to
# run without it; local-only recording does not need it.
RECORDER_ID = os.environ.get("RECORDER_ID", "").strip()
S3_BUCKET = os.environ.get("S3_BUCKET", "").strip()
S3_PREFIX = os.environ.get("S3_PREFIX", "").strip()
# Publish automatically when a recording stops. Off means the bytes wait on
# disk until someone runs `python -m recorder sync` - which is also the resume
# path after an outage, so nothing is lost either way.
ARCHIVE_ON_STOP = _flag("ARCHIVE_ON_STOP", "1")

# fixed 8-keypoint order the model was trained on, and the lines joining them;
# both live in shared/skeleton.py so the gui and the archive draw the same shape
import skeleton as _skeleton                                    # noqa: E402

KEYPOINT_NAMES = list(_skeleton.KEYPOINT_NAMES)
SKELETON = _skeleton.edges_for(len(KEYPOINT_NAMES))
