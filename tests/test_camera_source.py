"""Which camera CAM_DEVICE opens, and with which OpenCV backend, per platform
(shared/camera.py: camera_source, open_camera).

Run:  python tests/test_camera_source.py
"""
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "shared"))
os.environ.pop("CAM_BACKEND", None)

import cv2                                # noqa: E402
import camera                             # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label, "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


src = camera.camera_source

print("\n1. the default backend per platform")
check("Linux -> V4L2", camera.default_backend("linux") == "v4l2")
check("Windows -> DirectShow", camera.default_backend("win32") == "dshow")
check("macOS -> AVFoundation", camera.default_backend("darwin") == "avfoundation")
check("anything else -> OpenCV's choice", camera.default_backend("freebsd13") == "any")

print("\n2. Linux keeps its device paths")
check("/dev/video0 stays a path under V4L2", src("/dev/video0", platform="linux") == ("/dev/video0", "v4l2"))
check("a by-id path is passed through",
      src("/dev/v4l/by-id/usb-cam-video-index0", platform="linux")
      == ("/dev/v4l/by-id/usb-cam-video-index0", "v4l2"))
check("'2' is index 2 on Linux too", src("2", platform="linux") == (2, "v4l2"))

print("\n3. Windows gets an index")
check("'0' -> index 0 via DirectShow", src("0", platform="win32") == (0, "dshow"))
check("' 1 ' (spaces) -> index 1", src(" 1 ", platform="win32") == (1, "dshow"))
check("the .env default /dev/video0 -> index 0", src("/dev/video0", platform="win32") == (0, "dshow"))
check("/dev/video2 -> index 2", src("/dev/video2", platform="win32") == (2, "dshow"))
check("an int stays an int", src(3, platform="win32") == (3, "dshow"))

print("\n4. CAM_BACKEND overrides the default")
check("argument: msmf", src("0", backend="msmf", platform="win32") == (0, "msmf"))
check("case and spaces ignored", src("0", backend=" MSMF ", platform="win32")[1] == "msmf")
os.environ["CAM_BACKEND"] = "any"
check("from the environment", src("0", platform="win32") == (0, "any"))
os.environ["CAM_BACKEND"] = "v4l2"
check("forcing v4l2 keeps /dev/video0 a path, wherever it runs",
      src("/dev/video0", platform="win32") == ("/dev/video0", "v4l2"))
os.environ["CAM_BACKEND"] = "bogus"
logs = []
check("an unknown name falls back to the platform default, and says so",
      src("0", platform="win32", log=logs.append) == (0, "dshow")
      and logs and "bogus" in logs[0], str(logs))
os.environ.pop("CAM_BACKEND")
check("every backend name maps to a real OpenCV constant",
      all(hasattr(cv2, const) for const, _ in camera.BACKENDS.values()))

print("\n5. what the log says")
check("'camera 0 via DirectShow'",
      camera.describe_source("0", backend="dshow") == "camera 0 via DirectShow")
check("a path via V4L2",
      camera.describe_source("/dev/video0", backend="v4l2") == "/dev/video0 via V4L2")

print("\n6. open_camera hands cv2 the resolved device and backend")
calls = []


class FakeCap:
    def __init__(self, dev, api):
        calls.append((dev, api))

    def set(self, *a):
        return True

    def isOpened(self):
        return True


real = cv2.VideoCapture
cv2.VideoCapture = FakeCap
try:
    camera.open_camera("/dev/video0", 1280, 720, 30, backend="dshow")
    camera.open_camera("/dev/video0", 1280, 720, 30, backend="v4l2")
    camera.open_camera("1", 1280, 720, 30, backend="msmf")
finally:
    cv2.VideoCapture = real
check("DirectShow: index 0", calls[0] == (0, cv2.CAP_DSHOW), str(calls[0]))
check("V4L2: the path, as before", calls[1] == ("/dev/video0", cv2.CAP_V4L2), str(calls[1]))
check("Media Foundation: index 1", calls[2] == (1, cv2.CAP_MSMF), str(calls[2]))

print()
if FAILED:
    print("%d FAILED: %s" % (len(FAILED), FAILED))
    sys.exit(1)
print("ALL PASS")
