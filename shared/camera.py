"""Shared camera helpers for the two writers of CAMERA_CONFIG.

  the panel, or maintenance.py  - write the chosen lens focus to CAMERA_CONFIG
  the server (server.py)        - reads CAMERA_CONFIG on camera open, and
                                  again while running on the camera, and
                                  applies the focus / autofocus setting

They share nothing but this module and the small JSON file. Focus
control mirrors msu-neuro-videoserver/src/usb_camera_app.py: OpenCV maps
CAP_PROP_AUTOFOCUS / CAP_PROP_FOCUS onto the camera controls of the backend
(V4L2 on Linux, DirectShow on Windows - see camera_source()); the
focus scale is driver-specific, so the UI keeps an integer 0..CAM_FOCUS_MAX and
that exact integer is what gets saved and replayed.
"""

import json
import os
import re
import sys
import tempfile
import time

import cv2

import ownership

CAMERA_CONFIG = os.environ.get("CAMERA_CONFIG", "/app/config/camera.json")
CAM_FOCUS_MAX = int(os.environ.get("CAM_FOCUS_MAX", "255"))

# camera.json is written inside a container and read by a human on the host,
# so its permissions are part of the contract. tempfile.mkstemp creates the
# temp file 0600 and os.replace carries that mode onto the final path, which
# used to leave the host with a config file it could not open.
#
# The mode is forced rather than left to the process umask: a strict umask is
# exactly the situation that produces the unreadable file this prevents.
CONFIG_FILE_MODE = 0o644
try:
    CONFIG_FILE_MODE = int(os.environ["CAMERA_CONFIG_MODE"].strip(), 8)
except (KeyError, ValueError):
    pass


def _adopt(path):
    """Make a freshly written config file usable from the host.

    Best effort, and deliberately silent: losing a focus setting the operator
    just dialled in because a chown failed would be the worse outcome. The
    owner is RECORD_UID/RECORD_GID if set, otherwise whoever owns the
    directory - or, when that is root, its parent (shared/ownership.py), so a
    config directory Docker created as root does not leave the file root's.
    """
    ownership.adopt_file(path, CONFIG_FILE_MODE)


# --------------------------------------------------------------- opening one

# The OpenCV capture backend per platform. CAM_BACKEND overrides the default,
# e.g. msmf for a Windows camera that misbehaves under DirectShow.
BACKENDS = {"v4l2": ("CAP_V4L2", "V4L2"), "dshow": ("CAP_DSHOW", "DirectShow"),
            "msmf": ("CAP_MSMF", "Media Foundation"),
            "avfoundation": ("CAP_AVFOUNDATION", "AVFoundation"),
            "any": ("CAP_ANY", "OpenCV's choice")}
_DEV_VIDEO = re.compile(r"/dev/video(\d+)")


def default_backend(platform=None):
    p = platform or sys.platform
    if p.startswith("linux"):
        return "v4l2"
    if p.startswith("win"):
        return "dshow"
    if p == "darwin":
        return "avfoundation"
    return "any"


def camera_source(device, backend=None, platform=None, log=None):
    """(what cv2.VideoCapture gets, backend name) for a CAM_DEVICE value.

    - "0", "1", ... (or an int) -> that camera index, on every platform;
    - "/dev/videoN" -> the device path under V4L2 (Linux, as before), and
      index N anywhere else, so the .env default also opens the first camera
      on a native Windows run;
    - any other string is passed through (a /dev/v4l/by-id/... path, say).
    """
    name = (backend if backend is not None
            else os.environ.get("CAM_BACKEND", "")).strip().lower()
    if not name:
        name = default_backend(platform)
    elif name not in BACKENDS:
        fallback = default_backend(platform)
        if log:
            log(f"CAM_BACKEND={name!r} is not one of {sorted(BACKENDS)} - using {fallback}")
        name = fallback
    dev = device
    if isinstance(dev, str):
        s = dev.strip()
        m = _DEV_VIDEO.fullmatch(s)
        if s.isdigit():
            dev = int(s)
        elif m and name != "v4l2":
            dev = int(m.group(1))
        else:
            dev = s
    return dev, name


def describe_source(device, backend=None):
    """'camera 0 via DirectShow' - what the log should say is being opened."""
    dev, name = camera_source(device, backend)
    what = f"camera {dev}" if isinstance(dev, int) else str(dev)
    return f"{what} via {BACKENDS[name][1]}"


def open_camera(device, width, height, fps, backend=None, log=None):
    """UVC capture with the low-latency setup (MJPG, 1-frame driver buffer).

    `device` is CAM_DEVICE as configured; camera_source() turns it into an
    index or a path for this platform's backend.
    """
    dev, name = camera_source(device, backend, log=log)
    cap = cv2.VideoCapture(dev, getattr(cv2, BACKENDS[name][0]))
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_FPS, fps)
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 4)
    except Exception:
        pass
    return cap


def set_autofocus(cap, on):
    try:
        return bool(cap.set(cv2.CAP_PROP_AUTOFOCUS, 1 if on else 0))
    except Exception:
        return False


def set_focus(cap, value):
    try:
        return bool(cap.set(cv2.CAP_PROP_FOCUS, float(value)))
    except Exception:
        return False


# --------------------------------------------------------------- live controls

# The settings the control panel owns. Every one of them can be pushed onto an
# already-open capture, which is the whole reason the panel needs no restart:
# frame size and FPS cannot, so they deliberately stay in .env and out of here.
CONTROLS = {
    "focus": (cv2.CAP_PROP_FOCUS, "int"),
    "brightness": (cv2.CAP_PROP_BRIGHTNESS, "int"),
    "saturation": (cv2.CAP_PROP_SATURATION, "int"),
    "autofocus": (cv2.CAP_PROP_AUTOFOCUS, "bool"),
}


def get_controls(cap):
    """{name: current value}, or None for a control this driver does not have.

    A UVC driver that does not implement a control usually returns 0 rather
    than failing, so "0" and "unsupported" are not distinguishable here. -1 is
    the one value OpenCV reliably uses for "no such property", so treat it as
    absent; everything else is reported as read.
    """
    out = {}
    for name, (prop, kind) in CONTROLS.items():
        try:
            raw = cap.get(prop)
        except Exception:
            out[name] = None
            continue
        if raw is None or raw < 0:
            out[name] = None
        elif kind == "bool":
            out[name] = bool(round(raw))
        else:
            out[name] = int(round(raw))
    return out


def set_control(cap, name, value):
    """Push one control and report what the driver actually took.

    The read-back is the point. A V4L2 driver silently clamps an out-of-range
    value, and `set()` returns True either way, so without asking for the value
    again there is no way to tell a setting that applied from one that was
    quietly ignored. The panel shows requested and actual side by side, which
    turns a lying driver into something visible instead of mysterious.
    """
    if name not in CONTROLS:
        raise KeyError(f"unknown camera control {name!r}")
    prop, kind = CONTROLS[name]
    want = bool(value) if kind == "bool" else int(value)
    try:
        ok = bool(cap.set(prop, float(int(want))))
    except Exception:
        ok = False
    try:
        raw = cap.get(prop)
        actual = bool(round(raw)) if kind == "bool" else int(round(raw))
    except Exception:
        actual = None
    return {"ok": ok, "requested": want, "actual": actual}


def apply_camera_config(cap, cfg=None, log=print):
    """Push saved camera controls onto an open capture.

    Autofocus is applied first and then gates focus: setting a focus value while
    autofocus is on is a request the lens will immediately override, and the
    result looks like the setting was ignored rather than overruled.

    A key that is absent or null is left alone - that is how the panel clears a
    setting back to whatever the driver defaults to, rather than pinning it to
    zero. `brightness: 0` is a real value and is applied.
    """
    cfg = load_camera_config() if cfg is None else (cfg or {})
    applied = {}

    auto = cfg.get("autofocus")
    if auto is not None:
        applied["autofocus"] = set_control(cap, "autofocus", auto)

    if not auto:
        foc = cfg.get("focus")
        if foc is not None:
            applied["focus"] = set_control(cap, "focus", foc)

    for name in ("brightness", "saturation"):
        value = cfg.get(name)
        if value is not None:
            applied[name] = set_control(cap, name, value)

    for name, res in applied.items():
        if res["actual"] is not None and res["requested"] != res["actual"]:
            log(f"camera {name}: asked {res['requested']}, driver gave "
                f"{res['actual']}")
    return applied


def config_mtime(path=None):
    """Modification time of the config file, or None if it is not there.

    The server polls this rather than re-reading and comparing the JSON: the
    path is almost always in page cache, so the common case (nothing changed)
    costs one stat and no parse.
    """
    try:
        return os.stat(path or CAMERA_CONFIG).st_mtime_ns
    except OSError:
        return None


def load_camera_config(path=None):
    """Return the camera config dict, or {} if it is missing / unreadable."""
    path = path or CAMERA_CONFIG
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_camera_config(path=None, **fields):
    """Merge `fields` into the existing config and write it atomically."""
    path = path or CAMERA_CONFIG
    cfg = load_camera_config(path)
    cfg.update(fields)
    cfg["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, sort_keys=True)
            f.write("\n")
        # mode and owner are set on the temp file, so the final path is never
        # briefly visible with the wrong ones
        _adopt(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return cfg


def apply_saved_focus(cap, path=None, log=print):
    """Production: push the saved camera settings onto an open capture.

    Kept under its original name because maintenance.py calls it too. It also
    applies brightness, which is why the log line says 'settings' rather than
    'focus'.
    """
    cfg = load_camera_config(path)
    if not cfg:
        log(f"no {path or CAMERA_CONFIG} - leaving the camera's settings as-is")
        return {}
    applied = apply_camera_config(cap, cfg, log=log)
    if not applied:
        log("camera config has no saved controls - leaving as-is")
        return {}
    log("camera config: " + ", ".join(
        f"{k}={v['requested']}" for k, v in sorted(applied.items())))
    return applied
