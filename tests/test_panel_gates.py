"""The panel's three enable-gates and the threshold slider, driven against a
real Tk widget tree.

Run:  python tests/test_panel_gates.py
"""
import os
import shutil
import sys
import tempfile
import time
import tkinter as tk

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="panelui-")
os.environ["PANEL_ENV_FILE"] = os.path.join(TMP, ".env")
os.environ["PANEL_ENV_TEMPLATE"] = os.path.join(REPO, ".env.example")
os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(TMP, "config", "camera.json")
os.environ["VIDEO_DIR"] = os.path.join(REPO, "media")
shutil.copyfile(os.path.join(REPO, ".env.example"), os.environ["PANEL_ENV_FILE"])
sys.path[:0] = [os.path.join(REPO, "shared"), os.path.join(REPO, "clients")]

import envfile
import panel
import panel_http
from capture_controls import CAMERA_WARNING as CAM_WARNING

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def enabled(w):
    return "disabled" not in w.state()


# What the fake server currently answers. The panel keeps its own 2 s poll
# running throughout, so this has to stay consistent with whatever the test
# last pushed in - otherwise the poll quietly resets `remote` to None
# underneath a later assertion.
SERVING = [None]


def fake_get(path, timeout=3):
    if SERVING[0] is None:
        raise OSError("no server")
    return SERVING[0]


root = tk.Tk()
root.withdraw()
panel_http.server_get = fake_get
p = panel.Panel(root)

POSTED = []


def fake_post(path, payload, timeout=10):
    POSTED.append(payload)
    return {}, None


panel_http.server_post = fake_post


def _push():
    """Stand in for the panel's 2 s poll.

    It reads SERVING on the main thread, at drain time, rather than capturing
    it when the worker starts. The real poll cannot do that - it has to make
    the HTTP call off the main thread - but here it removes the race where a
    poll launched before a serve() lands after it and reinstates the old
    document underneath the assertion that follows.
    """
    p._ui(lambda: p._apply_remote(
        SERVING[0], None if SERVING[0] is not None else OSError("down")))


def pump(seconds=0.15):
    """Run the Tk event loop for a moment, draining queued UI callbacks."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        root.update()
        time.sleep(0.01)


# The constructor already launched one poll, and it ran while SERVING was
# still None. Its "unreachable" result is sitting in the UI queue and would
# otherwise drain at the first root.update() - in the middle of whichever
# later section happens to pump the event loop - and reset `remote` behind
# the test's back. Let it land here, before anything is asserted.
pump()
p._poll_worker = _push


def serve(doc):
    """Make the fake server answer `doc`, and push it in at once."""
    SERVING[0] = doc
    pump(0.05)          # let any in-flight poll land first
    p._apply_remote(doc, None if doc is not None else OSError("down"))


def remote(mode, running=True, recording=False, conf=0.3, boot=0.3,
           vis=0.25, boot_vis=0.25):
    """A GET /config document, shaped like the server's."""
    return {"source": {"mode": mode, "video_path": "", "video_loop": True,
                       "video_realtime": True},
            # What the server computes in routes_http._camera_block: a
            # change to camera.json would reach the lens right now.
            "camera": {"config": {}, "actual": {},
                       "live": running and mode == "camera" and not recording,
                       "path": "x"},
            "detection": {"yolo_conf": conf, "boot_yolo_conf": boot,
                          "vis_min": vis, "boot_vis_min": boot_vis},
            "geometry": {"requested": {}, "actual": {}},
            "capture": {"state": "running" if running else "idle",
                        "detail": "", "mode": mode},
            "recording": recording, "modes": ["camera", "file"],
            "video_dir_container": "/media"}


print("\n1. the file box follows the SELECTED mode, not the server's")
for mode, want in (("idle", False), ("camera", False), ("file", True),
                   (None, False)):
    p.mode.set(mode)
    p.capture._refresh_buttons()
    check("mode=%-12s file box %s" % (mode, "on" if want else "off"),
          enabled(p.capture.file_entry) == want and enabled(p.capture.btn_browse) == want)

print("\n2. it lights up before Apply - the server still says idle")
serve(remote(None, running=False))
p.mode.set("file")
p.capture._refresh_buttons()
check("selecting Video file is enough",
      enabled(p.capture.file_entry) and enabled(p.capture.btn_browse),
      "choosing the file is what you do before Apply, not after")

print("\n3. focus/brightness follow the RUNNING mode")
# There is no "maintenance" row here any more: the camera IS the mode that can
# be tuned. A file source has no lens, and idle has nothing open.
for mode, want in (("camera", True), ("file", False), (None, False)):
    serve(remote(mode))
    p.capture.autofocus.set(False)
    p.capture._refresh_buttons()
    check("server=%-12s sliders %s" % (mode, "on" if want else "off"),
          enabled(p.capture._brightness_scale) == want
          and enabled(p.capture._focus_scale) == want
          and enabled(p.capture.af_box) == want)

print("\n4. selecting Camera without applying is NOT enough")
serve(remote("file"))
p.mode.set("camera")
p.capture._refresh_buttons()
check("still greyed out until the server is actually on the camera",
      not enabled(p.capture._brightness_scale))
check("the hint says what to do", "Apply" in p.capture.cam_hint.cget("text"),
      p.capture.cam_hint.cget("text"))

print("\n5. the camera, but capture not running -> still off")
serve(remote("camera", running=False))
p.capture._refresh_buttons()
check("a camera that failed to open cannot be tuned",
      not enabled(p.capture._brightness_scale))

print("\n5b. the camera, running, but recording -> locked")
# THE replacement for maintenance mode. The manifest names the focus and
# brightness the recording started with and has nowhere to say they changed,
# so the server stops applying camera.json for as long as a session is open
# (capture_loop) and reports camera.live false (routes_http). Before, the same
# protection came from recording being refused in maintenance mode at all.
serve(remote("camera", recording=True))
p.capture.autofocus.set(False)
p.capture._refresh_buttons()
check("focus and brightness are both off",
      not enabled(p.capture._brightness_scale)
      and not enabled(p.capture._focus_scale)
      and not enabled(p.capture.af_box))
check("and the hint says why, not just that",
      "recording" in p.capture.cam_hint.cget("text"),
      p.capture.cam_hint.cget("text"))
check("the warning in the frame says it before you get there",
      "manifest" in CAM_WARNING and "STARTED" in CAM_WARNING)

print("\n5c. ...and they come back when the recording stops")
serve(remote("camera", recording=False))
p.capture._refresh_buttons()
check("focus and brightness are tunable again",
      enabled(p.capture._brightness_scale) and enabled(p.capture._focus_scale))

print("\n6. autofocus still gates focus")
serve(remote("camera"))
p.capture.autofocus.set(True)
p.capture._refresh_buttons()
check("autofocus on -> focus off, brightness on",
      not enabled(p.capture._focus_scale) and enabled(p.capture._brightness_scale))
p.capture.autofocus.set(False)
p.capture._refresh_buttons()
check("autofocus off -> focus on", enabled(p.capture._focus_scale))

print("\n7. server unreachable -> camera off, and says why")
serve(None)
check("sliders off", not enabled(p.capture._brightness_scale))
check("hint explains", "unreachable" in p.capture.cam_hint.cget("text"),
      p.capture.cam_hint.cget("text"))

print("\n8. a recording locks confidence but NOT visibility")
serve(remote("camera", recording=False))
check("not recording -> both enabled",
      enabled(p.capture.tune["conf"]["scale"]) and enabled(p.capture.tune["vis"]["scale"]))
serve(remote("camera", recording=True))
check("recording -> confidence locked", not enabled(p.capture.tune["conf"]["scale"]))
check("recording -> visibility still live", enabled(p.capture.tune["vis"]["scale"]),
      "vis_min only changes what the client windows draw")
check("hint says which is which",
      "locked" in p.capture.conf_hint.cget("text")
      and "visibility" in p.capture.conf_hint.cget("text"), p.capture.conf_hint.cget("text"))
serve(None)
check("server down -> still usable, you can still save it",
      enabled(p.capture.tune["conf"]["scale"]))
check("but says it only lands next boot",
      "next boot" in p.capture.conf_hint.cget("text"), p.capture.conf_hint.cget("text"))

print("\n9. the poll adopts the live value without POSTing it back")
POSTED.clear()
p.capture.tune["conf"]["dirty"] = False
serve(remote("camera", conf=0.77, boot=0.3))
root.update()
check("slider moved to the live value", abs(p.capture.tune["conf"]["var"].get() - 0.77) < 1e-6,
      str(p.capture.tune["conf"]["var"].get()))
check("readout formatted to 2dp", p.capture.tune["conf"]["txt"].get() == "0.77", p.capture.tune["conf"]["txt"].get())
check("no POST was made", POSTED == [], str(POSTED))
check("not marked dirty", p.capture.tune["conf"]["dirty"] is False)
check("drift from .env is flagged",
      ".env has 0.30" in p.capture.tune["conf"]["readout"].cget("text"), p.capture.tune["conf"]["readout"].cget("text"))
serve(remote("camera", conf=0.3, boot=0.3))
check("no flag when live and saved agree", p.capture.tune["conf"]["readout"].cget("text") == "",
      p.capture.tune["conf"]["readout"].cget("text"))

def settle(timeout=3.0):
    """Pump Tk until the debounced POST has completed end to end.

    Both halves matter: the POST happens on a worker thread, and the callback
    that clears conf_dirty is queued back to the main thread from there.
    Returning after only the first would leave that callback in the queue to
    drain inside the next section, clearing a flag it was about to assert on.
    """
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        root.update()
        if POSTED and not p.capture.tune["conf"]["dirty"]:
            return
        time.sleep(0.02)
    raise AssertionError(
        "settle timed out: posted=%r debounce=%r remote_is_None=%s dirty=%s"
        % (POSTED, p.capture._conf_debounce, p.remote is None, p.capture.tune["conf"]["dirty"]))


print("\n10. dragging DOES post, once, after the debounce")
POSTED.clear()
# widget.set() is what a drag does: it moves the scale AND fires the command.
# Assigning the variable does neither, which is what section 9 relies on.
p.capture.tune["conf"]["scale"].set(0.62)
check("marked dirty immediately", p.capture.tune["conf"]["dirty"] is True)
check("readout tracks the drag", p.capture.tune["conf"]["txt"].get() == "0.62", p.capture.tune["conf"]["txt"].get())
check("nothing posted yet (debounced)", POSTED == [])
p.capture.tune["conf"]["scale"].set(0.64)
p.capture.tune["conf"]["scale"].set(0.66)
check("still nothing mid-drag", POSTED == [])
settle()
check("exactly one POST for the whole drag", len(POSTED) == 1, str(POSTED))
check("carrying the final value",
      bool(POSTED) and abs(POSTED[0]["yolo_conf"] - 0.66) < 1e-6, str(POSTED))
check("naming ONLY yolo_conf",
      bool(POSTED) and list(POSTED[0]) == ["yolo_conf"],
      "naming the mode would restart capture")
check("the drag is no longer dirty once applied", p.capture.tune["conf"]["dirty"] is False)

print("\n11. a poll mid-drag does not yank the slider")
p.capture.tune["conf"]["dirty"] = True
serve(remote("camera", conf=0.11))
check("the operator's value survives", abs(p.capture.tune["conf"]["var"].get() - 0.66) < 1e-6,
      str(p.capture.tune["conf"]["var"].get()))

print("\n12. Save to .env writes YOLO_CONF, and nothing else")
p.capture.tune["conf"]["dirty"] = False
p.capture._set_tune("conf", 0.45)
with open(os.environ["PANEL_ENV_FILE"], encoding="utf-8") as f:
    before = f.read()
p.capture._save_tunables()
with open(os.environ["PANEL_ENV_FILE"], encoding="utf-8") as f:
    after = f.read()
diff = [(a, b) for a, b in zip(before.split("\n"), after.split("\n")) if a != b]
check("exactly one line changed", len(diff) == 1, str(diff))
check("the value is right",
      envfile.read(os.environ["PANEL_ENV_FILE"])["YOLO_CONF"] == "0.45")
check("and it is the YOLO_CONF line",
      bool(diff) and "YOLO_CONF" in diff[0][1])

print("\n13. .env seeds the slider at startup")
envfile.update(os.environ["PANEL_ENV_FILE"], {"YOLO_CONF": "0.72"})
p.capture._load_local()
check("loaded from .env", abs(p.capture.tune["conf"]["var"].get() - 0.72) < 1e-6, str(p.capture.tune["conf"]["var"].get()))
check("readout matches", p.capture.tune["conf"]["txt"].get() == "0.72", p.capture.tune["conf"]["txt"].get())
envfile.update(os.environ["PANEL_ENV_FILE"], {"YOLO_CONF": "nonsense"})
p.capture._load_local()
check("a garbage value falls back to the default",
      abs(p.capture.tune["conf"]["var"].get() - p.capture.tune["conf"]["default"]) < 1e-6,
      str(p.capture.tune["conf"]["var"].get()))

print("\n14. the visibility slider is a second, independent tunable")
POSTED.clear()
serve(remote("camera", conf=0.3, boot=0.3, vis=0.4, boot_vis=0.25))
root.update()
check("the poll adopts vis_min too",
      abs(p.capture.tune["vis"]["var"].get() - 0.4) < 1e-6,
      str(p.capture.tune["vis"]["var"].get()))
check("and flags its drift from .env separately",
      ".env has 0.25" in p.capture.tune["vis"]["readout"].cget("text"),
      p.capture.tune["vis"]["readout"].cget("text"))
check("without touching the confidence readout",
      p.capture.tune["conf"]["readout"].cget("text") == "",
      p.capture.tune["conf"]["readout"].cget("text"))
check("and without POSTing anything", POSTED == [], str(POSTED))

print("\n15. dragging visibility posts vis_min ALONE")
POSTED.clear()
p.capture.tune["vis"]["scale"].set(0.55)
settle()
check("exactly one POST", len(POSTED) == 1, str(POSTED))
check("naming only vis_min",
      bool(POSTED) and list(POSTED[0]) == ["vis_min"],
      "naming yolo_conf too would be refused mid-recording")
check("carrying the value",
      bool(POSTED) and abs(POSTED[0]["vis_min"] - 0.55) < 1e-6, str(POSTED))
check("the confidence slider was not marked dirty",
      p.capture.tune["conf"]["dirty"] is False)

print("\n16. Save writes both keys, and only what changed")
p.capture.tune["conf"]["dirty"] = p.capture.tune["vis"]["dirty"] = False
p.capture._set_tune("conf", 0.42)
p.capture._set_tune("vis", 0.37)
p.capture._save_tunables()
env = envfile.read(os.environ["PANEL_ENV_FILE"])
check("YOLO_CONF written", env["YOLO_CONF"] == "0.42", env.get("YOLO_CONF"))
check("VIS_MIN written", env["VIS_MIN"] == "0.37", env.get("VIS_MIN"))
before = open(os.environ["PANEL_ENV_FILE"], encoding="utf-8").read()
p.capture._save_tunables()
after = open(os.environ["PANEL_ENV_FILE"], encoding="utf-8").read()
check("a second identical save rewrites nothing", before == after)
check("and says so", "already matched" in p.msg_lbl.cget("text"),
      p.msg_lbl.cget("text"))

print("\n17. .env seeds both at startup")
envfile.update(os.environ["PANEL_ENV_FILE"],
               {"YOLO_CONF": "0.66", "VIS_MIN": "0.11"})
p.capture._load_local()
check("confidence from .env", abs(p.capture.tune["conf"]["var"].get() - 0.66) < 1e-6,
      str(p.capture.tune["conf"]["var"].get()))
check("visibility from .env", abs(p.capture.tune["vis"]["var"].get() - 0.11) < 1e-6,
      str(p.capture.tune["vis"]["var"].get()))

print("\n18. model retry beside Apply now")
check("same button row", p.capture.btn_model_reload.master == p.capture.btn_apply.master)
for model_state, recording, expected in [
        ("error", False, True), ("error", True, False),
        ("loading", False, False), ("ready", False, False)]:
    p.remote = {"model": {"state": model_state, "detail": "S3 unavailable"},
                "recording": recording}
    p.capture._refresh_buttons()
    check(f"reload gate {model_state}, recording={recording}",
          enabled(p.capture.btn_model_reload) == expected)
p.remote = None
p.capture._refresh_buttons()
check("reload disabled offline", not enabled(p.capture.btn_model_reload))
p.remote = {"model": {"state": "error", "detail": "AccessDenied"}}
p.capture._refresh_buttons()
check("failure is visible", "AccessDenied" in p.capture.model_note.cget("text"))
old_bg, old_ui, old_poll = p._bg, p._ui, p._poll_worker
requests = []
def reload_post(path, payload, timeout=10):
    requests.append((path, payload))
    check("disabled during request", not enabled(p.capture.btn_model_reload))
    return {"state": "loading", "detail": "retrying"}, None
try:
    p._bg = lambda fn: fn()
    p._ui = lambda fn: fn()
    p._poll_worker = lambda: None
    panel_http.server_post = reload_post
    p.capture.btn_model_reload.invoke()
    check("retry calls server endpoint", requests == [("/model/reload", {})])
    check("accepted retry shows loading", "loading" in p.capture.model_note.cget("text"))
    check("cannot submit again while loading", not enabled(p.capture.btn_model_reload))
    p.remote = {"model": {"state": "error", "detail": "bad weights"}}
    p.capture._refresh_buttons()
    panel_http.server_post = lambda *a, **kw: (None, "retry refused")
    p.capture.btn_model_reload.invoke()
    check("refusal is visible", "retry refused" in p.msg_lbl.cget("text"))
    check("failure permits another attempt", enabled(p.capture.btn_model_reload))
finally:
    p._bg, p._ui, p._poll_worker = old_bg, old_ui, old_poll
    panel_http.server_post = fake_post

root.destroy()
shutil.rmtree(TMP, ignore_errors=True)

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
