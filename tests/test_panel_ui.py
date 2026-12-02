"""Drive the control panel headlessly: build it, poke widgets, check the files.

Run:  python tests/test_panel_ui.py
"""
import json
import os
import shutil
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="panelui-")
os.environ["PANEL_ENV_FILE"] = os.path.join(TMP, ".env")
os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(TMP, "camera.json")
os.environ["SERVER_URL"] = "ws://127.0.0.1:8899"        # nothing listening
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "shared"), REPO]
shutil.copyfile(os.path.join(REPO, ".env.example"), os.environ["PANEL_ENV_FILE"])

import tkinter as tk

import envfile
import panel as P

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def cam():
    with open(os.environ["PANEL_CAMERA_CONFIG"], encoding="utf-8") as f:
        return json.load(f)


def remote(mode="camera", recording=False, focus=137, brightness=None,
           container="/media"):
    return {"source": {"mode": mode, "video_path": "", "video_loop": True,
                       "video_realtime": True},
            # `live` is the server's own camera.live: capture running, on
            # the camera, with no recording open. It gates the focus and
            # brightness widgets, so the fixture has to carry it.
            "camera": {"actual": {"focus": focus, "brightness": brightness},
                       "live": mode == "camera" and not recording},
            "geometry": {"actual": {"width": 1280, "height": 720, "fps": 14.94},
                         "requested": {"width": 1280, "height": 720, "fps": 30}},
            "capture": {"state": "running", "detail": "", "mode": mode},
            "recording": recording, "video_dir_container": container}


print("\n1. the window builds and seeds itself from the files")
root = tk.Tk()
root.withdraw()
p = P.Panel(root)
root.update()
check("window builds", True)
check("mode seeded from .env", p.mode.get() == "idle", p.mode.get())
check("clean after load", p.capture.src_dirty is False)

print("\n2. the Camera frame writes camera.json with no server")
p.capture.autofocus.set(False)
p.capture.focus.set(137)
p.capture.brightness.set(88)
p.capture._write_camera()
c = cam()
check("focus written", c["focus"] == 137, str(c.get("focus")))
check("brightness written", c["brightness"] == 88)
check("untouched saturation leaves the driver setting alone", "saturation" not in c)
p.capture.saturation.set(0)
p.capture._touch_camera("saturation")
root.after_cancel(p.capture._debounce)
p.capture._write_camera()
check("saturation zero is saved", cam().get("saturation") == 0)
check("autofocus written", c["autofocus"] is False)
check("schema stamped", c.get("schema") == 1)

p.capture.autofocus.set(True)
p.capture._write_camera()
check("autofocus on nulls focus", cam()["focus"] is None, str(cam().get("focus")))

print("\n3. Save to .env keeps working while the server is unreachable")
p._apply_remote(None, RuntimeError("boom"))
root.update()
check("Save stays enabled", "disabled" not in p.capture.btn_save.state(),
      str(p.capture.btn_save.state()))
check("Apply is disabled", "disabled" in p.capture.btn_apply.state(),
      str(p.capture.btn_apply.state()))
check("the message names the server", "unreachable" in p.state_lbl.cget("text"))

p.mode.set("camera")
p.capture._touch_source()
p.capture._commit(False, True)
for _ in range(100):
    root.update()
    time.sleep(0.02)
    if not p.capture._busy:
        break
env = envfile.read(os.environ["PANEL_ENV_FILE"])
check("SOURCE_MODE saved", env["SOURCE_MODE"] == "camera", str(env.get("SOURCE_MODE")))
check("VIDEO_LOOP saved", env["VIDEO_LOOP"] == "1", str(env.get("VIDEO_LOOP")))
check("dirty flag cleared", p.capture.src_dirty is False)
# unrelated keys survive a targeted save - ARENA_ID and YOLO_CONF stand in
# for "everything the panel did not mean to touch"
check(".env survived intact", "ARENA_ID" in env and "YOLO_CONF" in env)

print("\n4. a poll does not clobber an edit in progress")
p.mode.set("camera")
p.capture._touch_source()
p._apply_remote(remote(mode="camera"), None)
root.update()
check("unapplied edit survives", p.mode.get() == "camera", p.mode.get())
check("actual focus is shown", "137" in p.capture.focus_actual.cget("text"),
      p.capture.focus_actual.cget("text"))
check("unsupported brightness is labelled",
      "not supported" in p.capture.bright_actual.cget("text"),
      p.capture.bright_actual.cget("text"))
check("geometry drift is visible",
      "14.94" in p.geom_lbl.cget("text") and "asked" in p.geom_lbl.cget("text"),
      p.geom_lbl.cget("text")[:76])
check("a running camera is tunable with no mode to select first",
      "disabled" not in p.capture._brightness_scale.state(),
      str(p.capture._brightness_scale.state()))

print("\n5. a clean panel does adopt the server's state")
p.capture.src_dirty = False
p._apply_remote(remote(mode="file"), None)
root.update()
check("poll adopted the server mode", p.mode.get() == "file", p.mode.get())

print("\n6. buttons lock while a recording is running")
p.capture.src_dirty = False
p._apply_remote(remote(mode="camera", recording=True), None)
root.update()
check("Apply disabled", "disabled" in p.capture.btn_apply.state())
check("Apply+Save disabled", "disabled" in p.capture.btn_both.state())
check("the reason is shown", "stop it" in p.msg_lbl.cget("text"),
      p.msg_lbl.cget("text")[:64])

print("\n7. file mode needs a file")
p.mode.set("file")
p.capture.video_path.set("")
p.capture._commit(True, True)
root.update()
check("refuses with an empty path", "pick a video file" in p.msg_lbl.cget("text"),
      p.msg_lbl.cget("text")[:60])
check("nothing was written", envfile.read(os.environ["PANEL_ENV_FILE"])
      ["SOURCE_MODE"] == "camera")

print("\n8. the camera controls unlock on a running camera, and lock to record")
p.capture.src_dirty = False
p.capture.autofocus.set(False)
p._apply_remote(remote(mode="camera"), None)
root.update()
check("hint cleared", p.capture.cam_hint.cget("text") == "", p.capture.cam_hint.cget("text"))
check("brightness enabled", "disabled" not in p.capture._brightness_scale.state(),
      str(p.capture._brightness_scale.state()))
check("focus enabled while autofocus is off",
      "disabled" not in p.capture._focus_scale.state(), str(p.capture._focus_scale.state()))
p._apply_remote(remote(mode="file"), None)
root.update()
check("and both lock again off the camera",
      "disabled" in p.capture._brightness_scale.state()
      and "disabled" in p.capture._focus_scale.state())
check("with a hint saying how to get there",
      "camera mode" in p.capture.cam_hint.cget("text"), p.capture.cam_hint.cget("text"))

# The one that replaced maintenance mode: a recording locks the lens.
p._apply_remote(remote(mode="camera", recording=True), None)
root.update()
check("a recording locks focus and brightness",
      "disabled" in p.capture._brightness_scale.state()
      and "disabled" in p.capture.af_box.state())
check("...and says that is why",
      "recording" in p.capture.cam_hint.cget("text"),
      p.capture.cam_hint.cget("text"))

print("\n9. what the panel is NOT")
# Two capabilities this window used to have and no longer does. Both were
# removed because the archive web UI does them properly, and both are the kind
# of thing that gets added back by someone who does not know that - so they
# are asserted rather than just deleted, the way the S3 mode has been since
# Stage 6 took it out.
check("no S3 records mode is left in the mode row",
      [m for m, _ in P.settings.MODES] == ["idle", "camera", "file"])
check("no archive link either",
      not hasattr(p, "_open_archive")
      and not hasattr(P.settings, "ARCHIVE_URL")
      and "webbrowser" not in dir(P))
# The State frame is state: a reading, never a control. Losing that is how it
# grew a button in the first place.
check("the State frame holds no buttons",
      [w.winfo_class() for w in p.state_frame.winfo_children()
       if "Button" in w.winfo_class()] == [],
      str([w.winfo_class() for w in p.state_frame.winfo_children()]))

root.destroy()
shutil.rmtree(TMP, ignore_errors=True)
print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
