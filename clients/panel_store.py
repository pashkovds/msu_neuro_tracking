"""Control panel persistence: the two files the panel owns on the host.

    .env                 read_env / update_env      (via shared/envfile.py)
    config/camera.json   load_camera / save_camera

plus `to_container_path`, which turns a host path from the file dialog into
the path the containerised server will see.

Paths come from panel_settings at call time, so a test that reloads the
settings (to change CAMERA_CONFIG or CAMERA_CONFIG_MODE) needs nothing else.
"""

import json
import os

import panel_settings as settings

import envfile  # noqa: E402  (panel_settings put shared/ on the path)


# ---------------------------------------------------------------------- .env

def read_env():
    """.env as a dict, falling back to .env.example when .env is missing."""
    return envfile.read(settings.ENV_FILE) or envfile.read(settings.ENV_TEMPLATE)


def update_env(changes):
    """Surgically rewrite the named keys. Returns the keys that changed."""
    return envfile.update(settings.ENV_FILE, changes, template=settings.ENV_TEMPLATE)


# --------------------------------------------------------------- camera.json

def _adopt(path):
    """Give a freshly written file a mode the host can read, and an owner the
    host can edit. Mirrors shared/camera.py:_adopt - duplicated for the same
    reason save_camera is, and silent for the same reason.

    tempfile.mkstemp makes its file 0600 and os.replace carries that onto the
    final path, so without this camera.json lands on the host readable only by
    whoever the container ran as.
    """
    try:
        os.chmod(path, settings.CONFIG_FILE_MODE)
    except OSError:
        pass
    if os.name == "nt" or not hasattr(os, "chown") or os.geteuid() != 0:
        return              # only root can give a file away
    uid, gid = settings.env_int("RECORD_UID"), settings.env_int("RECORD_GID")
    if uid is None:
        try:
            st = os.stat(os.path.dirname(os.path.abspath(path)) or ".")
        except OSError:
            return
        if st.st_uid == 0:
            return          # the directory is root-owned too: nothing to learn
        uid, gid = st.st_uid, (gid if gid is not None else st.st_gid)
    try:
        os.chown(path, uid, -1 if gid is None else gid)
    except OSError:
        pass


def load_camera():
    try:
        with open(settings.CAMERA_CONFIG, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_camera(**fields):
    """Merge and write atomically. Mirrors shared/camera.py:save_camera_config,
    duplicated rather than imported because the panel must run without cv2."""
    import tempfile
    import time
    target = settings.CAMERA_CONFIG
    cfg = load_camera()
    cfg.update(fields)
    cfg.setdefault("schema", 1)
    cfg["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cfg["note"] = "written by the control panel"
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, sort_keys=True)
            f.write("\n")
        _adopt(tmp)          # before the rename: the final path is never wrong
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return cfg


# ------------------------------------------------------------- video paths

def to_container_path(host_path, container_dir):
    """Translate a host path the file dialog returned into what the server sees.

    The server is usually in a container where host ./media is mounted at
    /media, so the path the operator picked is not a path the server can open.
    Sending it anyway produces "video file not found", which reads like a
    server bug rather than a mounting problem.

    Returns (path, error). When the server reports no container mount it is
    running natively and the host path is already correct.
    """
    video_dir = settings.VIDEO_DIR
    host_path = os.path.abspath(host_path)
    if not container_dir:
        return host_path, None
    try:
        rel = os.path.relpath(host_path, os.path.abspath(video_dir))
    except ValueError:                       # different drive on Windows
        rel = ".."
    if rel.startswith(".."):
        return None, (f"pick a file under {video_dir} - the server only sees "
                      f"that folder, mounted at {container_dir}. To use another "
                      f"folder set VIDEO_DIR in .env and restart.")
    return container_dir.rstrip("/") + "/" + rel.replace(os.sep, "/"), None
