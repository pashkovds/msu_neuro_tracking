"""videoserver_mwe - maintenance mode.

A local calibration viewer:
  * live USB-camera capture with the YOLO pose overlay (confirm tracking works)
  * a focus slider + keys to set the lens focus
  * save the chosen focus to CAMERA_CONFIG (a small JSON file)

Production (server.py) reads that file on camera open and applies the fixed
focus, so the modes share only camera.py and the JSON file.

FALLBACK, and native only - there is no longer a Docker service or image for
this. The control panel (clients/panel.py) is the tool for the job: it writes
the same camera.json, the server re-reads it while running on the camera, and
it does brightness as well as focus. What it cannot do is work with NO SERVER
AT ALL - its sliders are gated on the server reporting an open camera, because
otherwise they would write a file nothing reads. This window opens the camera
itself, so it is the answer to "the server will not start and I need to see
what the lens is pointed at". That gap is the whole reason this file is here.

(It used to be the answer to a second thing as well: the panel's sliders once
needed the server to be in a dedicated "maintenance" capture mode. That mode
is retired - camera.json now applies in camera mode whenever no recording is
open - so this file is down to the no-server case.)

Do NOT run this alongside the panel: both write camera.json, with no
coordination, and the last writer silently wins.

Run it on the machine with the camera, from the repo root:

    CAMERA_CONFIG=./config/camera.json python maintenance/maintenance.py

CAMERA_CONFIG has to be given: the default /app/config/... only existed inside
the container this used to ship in. Needs ultralytics + torch + a non-headless
opencv on the host - the same stack the README's "Run natively" section sets
up for the server.

Window:  [ / ]  nudge focus   A  toggle autofocus   S  save to config   Q  quit
"""

import os
import sys
import time

import cv2

# shared/ (camera.py, model_loader.py) - added when running natively from the
# repo; inside the container these are copied next to this file so it's a no-op.
_shared = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)

# The repo's .env: this script is native-only, and CAM_DEVICE / CAMERA_CONFIG
# below are read at import. Already-set variables win.
try:
    import envfile
    envfile.autoload(__file__,
                     log=lambda m: print(f"[maintenance] {m}", flush=True))
except ImportError:                  # no shared/ next to it: env is set already
    pass

from camera import (CAM_FOCUS_MAX, CAMERA_CONFIG, apply_saved_focus,
                    describe_source, load_camera_config, open_camera,
                    save_camera_config, set_autofocus, set_focus)
from model_loader import get_model_path

CAM_DEVICE = os.environ.get("CAM_DEVICE", "/dev/video0")
CAM_WIDTH = int(os.environ.get("CAM_WIDTH", "1280"))
CAM_HEIGHT = int(os.environ.get("CAM_HEIGHT", "720"))
CAM_FPS = int(os.environ.get("CAM_FPS", "30"))
YOLO_CONF = float(os.environ.get("YOLO_CONF", "0.3"))
INFER_DEVICE = os.environ.get("INFER_DEVICE", "").strip()
WIN = "videoserver maintenance - focus calibration"


def _log(msg):
    print(f"[maint] {msg}", flush=True)


def main():
    from ultralytics import YOLO

    _log("loading model ...")
    model = YOLO(get_model_path())
    predict_kw = {"conf": YOLO_CONF, "verbose": False}
    if INFER_DEVICE:
        predict_kw["device"] = INFER_DEVICE
    _log(f"inference device: {INFER_DEVICE or 'auto'}")

    _log(f"opening {describe_source(CAM_DEVICE)} ...")
    cap = open_camera(CAM_DEVICE, CAM_WIDTH, CAM_HEIGHT, CAM_FPS, log=_log)
    if not cap.isOpened():
        raise SystemExit(f"[maint] could not open {describe_source(CAM_DEVICE)} "
                         f"(CAM_DEVICE={CAM_DEVICE!r}) - is it connected and free?")

    # start from whatever production would currently apply
    cfg = load_camera_config()
    apply_saved_focus(cap, log=_log)
    st = {
        "autofocus": bool(cfg.get("autofocus", cfg.get("focus") is None)),
        "focus": max(0, min(int(cfg.get("focus") or 0), CAM_FOCUS_MAX)),
        "flash": 0.0,
    }

    def apply(value):
        st["focus"] = max(0, min(int(value), CAM_FOCUS_MAX))
        if st["autofocus"]:
            st["autofocus"] = False
            set_autofocus(cap, False)
        set_focus(cap, st["focus"])

    cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
    cv2.resizeWindow(WIN, 1180, 760)
    cv2.createTrackbar("focus", WIN, st["focus"], CAM_FOCUS_MAX, lambda p: apply(p))

    step = max(1, CAM_FOCUS_MAX // 50)
    n, t0, fps = 0, time.monotonic(), 0.0
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                _log("frame grab failed; retrying in 0.5s")
                time.sleep(0.5)
                continue

            res = model.predict(frame, **predict_kw)[0]
            view = res.plot()

            n += 1
            if n % 10 == 0:
                now = time.monotonic()
                fps = 10.0 / (now - t0)
                t0 = now
            ndet = 0 if res.boxes is None else len(res.boxes)
            foc_txt = ("AUTOFOCUS" if st["autofocus"]
                       else f"focus {st['focus']} / {CAM_FOCUS_MAX}")
            hud = [
                f"{fps:4.1f} FPS    {ndet} det    {foc_txt}",
                "[ / ] nudge focus    A autofocus    S save    Q quit",
                f"saves to: {CAMERA_CONFIG}",
            ]
            if time.monotonic() - st["flash"] < 1.5:
                hud.append("*** SAVED ***")
            for i, ln in enumerate(hud):
                y = 30 + i * 30
                cv2.putText(view, ln, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                            (0, 0, 0), 4, cv2.LINE_AA)
                cv2.putText(view, ln, (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                            (0, 255, 0), 1, cv2.LINE_AA)

            cv2.imshow(WIN, view)
            k = cv2.waitKey(1) & 0xFF
            if k in (ord("q"), 27):
                break
            elif k == ord("]"):
                apply(st["focus"] + step)
                cv2.setTrackbarPos("focus", WIN, st["focus"])
            elif k == ord("["):
                apply(st["focus"] - step)
                cv2.setTrackbarPos("focus", WIN, st["focus"])
            elif k == ord("a"):
                st["autofocus"] = not st["autofocus"]
                set_autofocus(cap, st["autofocus"])
                if not st["autofocus"]:
                    set_focus(cap, st["focus"])
                _log(f"autofocus {'on' if st['autofocus'] else 'off'}")
            elif k == ord("s"):
                saved = save_camera_config(
                    focus=None if st["autofocus"] else st["focus"],
                    autofocus=st["autofocus"],
                    device=CAM_DEVICE, width=CAM_WIDTH, height=CAM_HEIGHT,
                    focus_max=CAM_FOCUS_MAX,
                    note="written by videoserver_mwe maintenance mode",
                )
                st["flash"] = time.monotonic()
                _log(f"saved -> {CAMERA_CONFIG}: {saved}")

            if cv2.getWindowProperty(WIN, cv2.WND_PROP_VISIBLE) < 1:
                break
    except KeyboardInterrupt:
        pass
    finally:
        cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
