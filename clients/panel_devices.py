"""What cameras this machine has, for the Settings tab's CAM_DEVICE field.

Read from **sysfs**, not by opening devices: `/sys/class/video4linux/videoN/`
carries the node's human name, and opening a camera to find out it exists
would fight with the capture server for the one device it is using.

sysfs rather than `/dev/video*` for a second reason. The panel usually runs in
a container, and its service maps no devices at all - `/dev` there has no video
nodes, so a `/dev` scan finds nothing. Docker mounts the host's `/sys`
read-only into every container, so this list is the HOST's cameras, which is
exactly what CAM_DEVICE means: the host device Compose maps to /dev/video0
inside the capture server.

Linux only. Windows and macOS have no video4linux, so `scan()` returns an
empty list and the field stays a plain text box - which is right anyway, since
a native Windows run gives CAM_DEVICE a camera INDEX ("0"), not a path.
"""

import os

SYSFS = "/sys/class/video4linux"


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _node_number(node):
    """`video12` -> 12, for sorting. Non-numeric nodes sort last, by name."""
    digits = node[5:]
    return (0, int(digits)) if digits.isdigit() else (1, 0)


def scan(root=SYSFS):
    """[{path, node, name, capture}], in device order. Never raises.

    `capture` is the useful part. One UVC camera registers SEVERAL nodes - the
    image node plus metadata nodes - and they look alike from here. The kernel
    numbers them in `index`, where 0 is the capture node, so a webcam that
    shows up as video0 and video1 does not become two identical-looking
    entries where only one of them yields frames.
    """
    try:
        nodes = sorted((n for n in os.listdir(root) if n.startswith("video")),
                       key=_node_number)
    except OSError:
        return []                      # not Linux, or no cameras at all
    out = []
    for node in nodes:
        base = os.path.join(root, node)
        index = _read(os.path.join(base, "index"))
        out.append({
            "path": "/dev/" + node,
            "node": node,
            "name": _read(os.path.join(base, "name")) or node,
            # No `index` file at all (an older kernel) is treated as capture:
            # hiding a real camera is worse than listing a metadata node.
            "capture": index in ("", "0"),
        })
    return out


def choices(root=SYSFS, current=""):
    """The dropdown's values: capture nodes first, `current` always present.

    A device that is configured but not plugged in right now has to stay in
    the list, or opening the tab on a rig with the camera unplugged would
    silently offer to change CAM_DEVICE to something else.
    """
    found = [d for d in scan(root) if d["capture"]]
    values = [d["path"] for d in found]
    if current and current not in values:
        values.insert(0, current)
    return values


def label(path, root=SYSFS):
    """'/dev/video0 - HD Pro Webcam C920', or just the path when unknown."""
    for d in scan(root):
        if d["path"] == path:
            return f"{d['path']} - {d['name']}"
    return path
