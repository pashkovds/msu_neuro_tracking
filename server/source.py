"""Capture source selection and opening: camera, video file, or which mode
to fall into when nothing has been chosen yet."""

import os
import sys

import cv2

import config
from camera import (apply_saved_focus, camera_source, describe_source,
                    open_camera as _open_camera_device)

CAMERA_ALIASES = {"camera", "cam", "usb", "1"}
FILE_ALIASES = {"file", "video", "2"}
# RETIRED. "maintenance" was a third mode: the camera, with camera.json
# applied to the open lens and recording refused. Nothing in it was about the
# source - it was a permission to retune the lens, worn as a mode - so the
# permission is now stated where it belongs (capture_loop: camera mode, no
# recording open) and the mode is gone.
#
# The words are still accepted, because they are sitting in rigs' .env files
# and in people's habits, and they now mean `camera`. Dropping them outright
# would turn a working SOURCE_MODE into "unknown ... will ask / default",
# which on a headless rig means idling with the camera closed.
MAINT_ALIASES = {"maintenance", "maint", "calibrate", "3"}
MODES = ("camera", "file")


def _retired(word):
    print(f"[server] SOURCE_MODE={word!r}: maintenance mode is retired - "
          f"using camera. Focus and brightness from config/camera.json now "
          f"apply in camera mode, except while a recording is open",
          flush=True)
    return "camera"


def resolve_source_mode():
    """'camera' | 'file' | None. SOURCE_MODE wins, else ask."""
    mode = config.SOURCE_MODE
    if mode in CAMERA_ALIASES:
        return "camera"
    if mode in FILE_ALIASES:
        return "file"
    if mode in MAINT_ALIASES:
        return _retired(mode)
    if mode and mode != "ask":
        print(f"[server] unknown SOURCE_MODE={mode!r}; will ask / default",
              flush=True)

    if sys.stdin and sys.stdin.isatty():
        while True:
            try:
                choice = input(
                    "[server] capture source - [1] USB camera  [2] video file  "
                    "[blank] idle : "
                ).strip().lower()
            except EOFError:
                break
            if choice in CAMERA_ALIASES:
                return "camera"
            if choice in FILE_ALIASES:
                return "file"
            if choice in MAINT_ALIASES:
                return _retired(choice)
            if choice in ("", "0", "idle"):
                return None
            print("  please enter 1, 2 or blank", flush=True)

    # No TTY and nothing configured: idle, rather than guessing. Opening a
    # camera nobody asked for is how a rig ends up recording the ceiling;
    # the control panel (clients/panel.py) picks the source instead.
    print("[server] no source selected - idling until one is chosen "
          "(SOURCE_MODE in .env, or run clients/panel.py)", flush=True)
    return None


def camera_backend():
    """The OpenCV backend CAM_DEVICE is opened with: v4l2, dshow, msmf..."""
    return camera_source(config.CAM_DEVICE)[1]


def describe_camera():
    """What CAM_DEVICE opens on this platform: 'camera 0 via DirectShow'."""
    return describe_source(config.CAM_DEVICE)


def open_camera():
    # apply the fixed focus/brightness the control panel saved, or the
    # standalone calibration window (config/camera.json)
    cap = _open_camera_device(config.CAM_DEVICE, config.CAM_WIDTH,
                              config.CAM_HEIGHT, config.CAM_FPS,
                              log=lambda m: print(f"[server] {m}", flush=True))
    apply_saved_focus(cap, log=lambda m: print(f"[server] {m}", flush=True))
    return cap


def open_video(path=None):
    path = config.VIDEO_PATH if path is None else path
    if not path:
        raise RuntimeError("file mode selected but no video path is set "
                           "(VIDEO_PATH in .env, or pick one in the panel)")
    if not os.path.exists(path):
        raise RuntimeError(
            f"video file not found at {path!r} - check VIDEO_PATH and, under "
            f"Docker, the volume mount in docker-compose.yaml (host VIDEO_DIR -> /media)")
    return cv2.VideoCapture(path)
