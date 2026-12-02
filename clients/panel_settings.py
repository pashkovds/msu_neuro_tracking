"""Control panel configuration: every path, URL and constant, from the environment.

Imported first by every other panel module, so it also owns the two sys.path
shims the panel needs. Values are read once at import; tests that change the
environment reload this module, and the modules that use these settings read
them through `panel_settings.<NAME>` at call time for exactly that reason.
"""

import os
import sys

# Run from the repo, `shared/` is a sibling directory; run from the container,
# envfile.py sits flat beside this file and there is no repo tree at all. Guard
# the insert so the flat layout does not put a nonexistent "/shared" on the path
# (same convention as server/server.py).
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_shared = os.path.join(REPO, "shared")
if os.path.isdir(_shared) and _shared not in sys.path:
    sys.path.insert(0, _shared)

# The repo's .env, for a native run: the settings below are read at import.
# The panel *edits* this file too - loading it here only means the panel starts
# with the values it is about to show. Already-set variables win, and in the
# container there is no .env beside this file, so nothing happens there.
try:
    import envfile
    envfile.autoload(__file__, log=lambda m: print(f"[panel] {m}", flush=True))
except ImportError:                  # an image without envfile.py: env is set
    pass

SERVER_URL = os.environ.get("SERVER_URL", "ws://localhost:8000").rstrip("/")
HTTP_URL = SERVER_URL.replace("wss://", "https://").replace("ws://", "http://")

# Every path is overridable, because in the container they are bind mounts at
# fixed locations rather than anything derivable from where this file lives.
ENV_FILE = os.environ.get("PANEL_ENV_FILE", os.path.join(REPO, ".env"))
ENV_TEMPLATE = os.environ.get("PANEL_ENV_TEMPLATE",
                              os.path.join(REPO, ".env.example"))
CAMERA_CONFIG = os.environ.get("PANEL_CAMERA_CONFIG",
                               os.path.join(REPO, "config", "camera.json"))
VIDEO_DIR = os.environ.get("VIDEO_DIR", os.path.join(REPO, "media"))

POLL_MS = 2000
DEBOUNCE_MS = 150

# No "maintenance": it was the camera with config/camera.json applied live
# and recording refused, and both are now plain conditions on camera mode.
MODES = [("idle", "Idle"), ("camera", "Camera"), ("file", "Video file")]
SOURCE_MODES = {m for m, _ in MODES}

FOCUS_MAX = int(os.environ.get("CAM_FOCUS_MAX", "255"))
BRIGHT_MAX = int(os.environ.get("CAM_BRIGHTNESS_MAX", "255"))

# The live-tunable detector numbers. Both behave identically - drag to
# retune the running server, Save to write .env - so they are a table
# rather than two copies of the same forty lines.
#
#   key    .env         POST /config  label         default  locked while
#                       field                                 recording
TUNABLES = (
    ("conf", "YOLO_CONF", "yolo_conf", "bbox confidence", 0.30, True),
    ("vis", "VIS_MIN", "vis_min", "keypoint confidence", 0.25, False),
)
# yolo_conf is locked during a recording because the manifest records the
# threshold the run was made with. vis_min is not: the server never applies
# it, it only forwards it to the client windows, so it changes nothing that
# is captured or archived.


def env_int(name):
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


# See shared/camera.py: forced, not left to umask, because a strict umask is
# exactly what produces the unreadable config file this exists to prevent.
CONFIG_FILE_MODE = 0o644
try:
    CONFIG_FILE_MODE = int(os.environ["CAMERA_CONFIG_MODE"].strip(), 8)
except (KeyError, ValueError):
    pass
