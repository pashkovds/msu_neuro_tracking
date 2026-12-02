"""The panel's Settings tab: .env fields, the model name, the camera scan.

    python tests/test_panel_settings.py

The property everything here turns on: SHOWING a value and STORING it back
unedited must leave .env byte-identical. This tab is pointed at a file holding
S3 credentials and 170 lines of commented settings; a field that quietly
rewrites a value it did not understand would be a silent edit to that file.
"""

import os
import shutil
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="panelset-")
os.environ["PANEL_ENV_FILE"] = os.path.join(TMP, ".env")
os.environ["PANEL_ENV_TEMPLATE"] = os.path.join(REPO, ".env.example")
os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(TMP, "camera.json")
os.environ["SERVER_URL"] = "ws://127.0.0.1:8899"          # nothing listening
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "shared"), REPO]
shutil.copyfile(os.path.join(REPO, ".env.example"), os.environ["PANEL_ENV_FILE"])

import envfile                                             # noqa: E402
import panel_devices                                       # noqa: E402
import panel_fields                                        # noqa: E402

FAILURES = []


def check(label, got, want):
    ok = got == want
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        print(f"         got  {got!r}\n         want {want!r}")
        FAILURES.append(label)


def check_true(label, got):
    check(label, bool(got), True)


# --------------------------------------------------------- 1. the model name
print("1. MODEL_S3_URI is typed as a name, stored as a URI")

FULL = ("s3://rnd-behavioral-experiments/rat_detection/yolo_models/"
        "rat_openfield1/train/weights/best.pt")

check("1a a name becomes the full key", panel_fields.model_store("rat_openfield1"), FULL)
check("1b ...and the full key shows as the name",
      panel_fields.model_show(FULL), "rat_openfield1")
check("1c surrounding space and slashes are forgiven",
      panel_fields.model_store("  /rat_openfield1/  "), FULL)

# Blank is a SETTING, not an empty field: model_loader.py falls back to
# MODEL_PATH when MODEL_S3_URI is blank, and inventing a URI here would take
# that away from anyone running without S3.
check("1d blank stays blank", panel_fields.model_store(""), "")
check("1e ...and shows blank", panel_fields.model_show(""), "")

# A value this tab does not recognise must survive untouched, in both
# directions - the field is a convenience for one layout, not a cage.
for odd in ("s3://other-bucket/some/where/best.pt",
            "/app/weights/custom.pt",
            "yolo11n-pose.pt",
            "s3://rnd-behavioral-experiments/rat_detection/yolo_models/a/b/train/weights/best.pt"):
    check(f"1f a value from elsewhere is shown in full: {odd[:34]}",
          panel_fields.model_show(odd), odd)
    check(f"1g ...and stored unchanged: {odd[:34]}",
          panel_fields.model_store(panel_fields.model_show(odd)), odd)

# THE round trip, over every field and the real .env.example.
print("\n2. show -> store changes nothing that was not edited")
env = envfile.read(os.environ["PANEL_ENV_FILE"])
present = [f for f in panel_fields.FIELDS if env.get(f["key"]) is not None]
check_true("2a the template sets some of these at all", len(present) >= 4)
for field in present:
    raw = env.get(field["key"])
    back = panel_fields.store(field, panel_fields.show(field, raw))
    check(f"2b {field['key']} round-trips", back, raw)

# ...and the file itself: writing back what was read must report NO changes.
changes = {f["key"]: panel_fields.store(f, panel_fields.show(f, env.get(f["key"])))
           for f in present}
before = open(os.environ["PANEL_ENV_FILE"], encoding="utf-8", newline="").read()
changed = envfile.update(os.environ["PANEL_ENV_FILE"], changes)
check("2c writing back what was read changes nothing", changed, [])
check("2d ...and the file is byte-identical",
      open(os.environ["PANEL_ENV_FILE"], encoding="utf-8", newline="").read(), before)


# ------------------------------------------------- 2b. flags and the device
print("\n2b. the checkbox and the device list")

# server/config.py:_flag, mirrored. The empty case is the one that matters:
# `ALLOW_RECORD_FROM_FILE=` reads as ON, however odd that looks next to the
# comment above it in .env.example.
for raw, want in (("1", "true"), ("0", "false"), ("true", "true"),
                  ("FALSE", "false"), ("no", "false"), ("off", "false"),
                  ("", "true")):
    check(f"2e a flag of {raw!r} shows as {want}", panel_fields.flag_show(raw), want)
check("2f an ABSENT flag falls back to the field's default",
      panel_fields.flag_show(None, default="0"), "false")
check("2g the word is written as a word", panel_fields.flag_store("true"), "true")
check("2h ...and so is the other one", panel_fields.flag_store("false"), "false")
check("2i anything _flag calls true IS true", panel_fields.flag_store("1"), "true")
check("2j ...and the dropdown offers exactly two",
      panel_fields.flag_choices(), ["false", "true"])
_flag_field = [f for f in panel_fields.FIELDS
               if f["key"] == "ALLOW_RECORD_FROM_FILE"][0]
check_true("2k ...and is closed, so nothing else can be typed",
           _flag_field.get("strict"))

# INFER_DEVICE: blank means auto, and the WORD auto is not a device - it would
# reach torch and fail - so it never gets written.
check("2l blank shows as auto", panel_fields.device_show(""), "auto")
check("2m auto is stored as blank", panel_fields.device_store("auto"), "")
check("2n ...whatever the case", panel_fields.device_store("AUTO"), "")
check("2o a real device is kept", panel_fields.device_store("cuda:0"), "cuda:0")
check("2p ...and shown as itself", panel_fields.device_show("cpu"), "cpu")
check_true("2q the list offers auto and cpu",
           set(["auto", "cpu"]) <= set(panel_fields.device_choices()))
check_true("2r ...and keeps a device it does not know about",
           "cuda:3" in panel_fields.device_choices(current="cuda:3"))


# ------------------------------------------------------- 3. the camera scan
print("\n3. the cameras this machine has")

FAKE = os.path.join(TMP, "v4l")


def node(name, label, index):
    d = os.path.join(FAKE, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "name"), "w", encoding="utf-8") as f:
        f.write(label + "\n")
    if index is not None:
        with open(os.path.join(d, "index"), "w", encoding="utf-8") as f:
            f.write(str(index) + "\n")


# One UVC webcam is several nodes: the image node (index 0) and a metadata
# node that yields no frames. Offering both would be two identical-looking
# choices where one of them cannot work.
node("video0", "HD Pro Webcam C920", 0)
node("video1", "HD Pro Webcam C920", 1)
node("video10", "USB Camera", 0)
node("video2", "No index here", None)

found = panel_devices.scan(FAKE)
check("3a every node is seen", [d["node"] for d in found],
      ["video0", "video1", "video2", "video10"])
check("3b ...in device order, not asciibetical", found[3]["node"], "video10")
check("3c the human name comes from sysfs", found[0]["name"], "HD Pro Webcam C920")
check("3d a metadata node is marked as not capture", found[1]["capture"], False)
check("3e a node with no index file counts as capture", found[2]["capture"], True)

check("3f the dropdown offers only capture nodes",
      panel_devices.choices(FAKE), ["/dev/video0", "/dev/video2", "/dev/video10"])
# A camera that is unplugged right now must not vanish from the list, or
# opening the tab would offer to change CAM_DEVICE to something else.
check("3g ...plus whatever is configured, even if absent",
      panel_devices.choices(FAKE, current="/dev/video9")[0], "/dev/video9")
check("3h ...and no duplicate when it IS present",
      panel_devices.choices(FAKE, current="/dev/video0").count("/dev/video0"), 1)
check("3i the label names the camera",
      panel_devices.label("/dev/video0", FAKE), "/dev/video0 - HD Pro Webcam C920")

# Not Linux, or no cameras: an empty list, never an exception. The field is
# still editable, which is what a native Windows run (CAM_DEVICE=0) needs.
check("3j no sysfs at all is empty, not an error",
      panel_devices.scan(os.path.join(TMP, "nope")), [])
check("3k ...and the dropdown still carries the current value",
      panel_devices.choices(os.path.join(TMP, "nope"), current="0"), ["0"])


# ------------------------------------------------------------ 4. the tab
print("\n4. the tab, built for real")
import tkinter as tk                                       # noqa: E402

try:
    root = tk.Tk()
except tk.TclError as e:
    print(f"  (no display: {e}) - skipping the widget checks")
    root = None

if root is not None:
    root.withdraw()
    import panel as P                                      # noqa: E402

    app = P.Panel(root)
    root.update()

    check("4b1 initial load does not request a restart",
          app.restart_lbl.cget("text"), "")
    check("4b2 restart notice lives in State",
          app.restart_lbl.master, app.state_frame)
    check("4b3 restart notice is red",
          str(app.restart_lbl.cget("foreground")), "#b00")

    check_true("4a the window has tabs", hasattr(app, "tabs"))
    check("4b ...Capture and Settings",
          [app.tabs.tab(i, "text") for i in range(app.tabs.index("end"))],
          ["Capture", "Settings"])

    env = envfile.read(os.environ["PANEL_ENV_FILE"])
    check("4c the model field shows the short name",
          app.settings.value("MODEL_S3_URI"),
          panel_fields.model_show(env.get("MODEL_S3_URI", "")))
    check("4d the camera field shows the stored device",
          app.settings.value("CAM_DEVICE"), env.get("CAM_DEVICE", ""))

    # An edit, saved the way the button saves it.
    app.settings.set_value("MODEL_S3_URI", "rat_arena7")
    check("4b4 changing a startup value immediately requests a restart",
          app.restart_lbl.cget("text"), "To take effect - restart server!")
    app.settings._save()
    for _ in range(100):                       # let the worker land
        root.update()
        app._drain()
        if not app.settings._busy:
            break
    saved = envfile.read(os.environ["PANEL_ENV_FILE"])
    check("4e the typed name is stored as a full URI",
          saved.get("MODEL_S3_URI"),
          panel_fields.MODEL_PREFIX + "rat_arena7" + panel_fields.MODEL_SUFFIX)
    check("4f ...and the other keys are untouched",
          saved.get("CAM_DEVICE"), env.get("CAM_DEVICE"))

    # The credentials are the reason this file is edited surgically.
    text = open(os.environ["PANEL_ENV_FILE"], encoding="utf-8").read()
    check_true("4g the rest of .env survived a save",
               "# ─── Capture source" in text and "VIDEO_LOOP=1" in text)
    check("4h ...and the file did not lose its comments",
          text.count("#") > 50, True)

    # Reload puts the short name back in the box, not the URI it just wrote.
    app.settings.load()
    check("4i reload shows the name again",
          app.settings.value("MODEL_S3_URI"), "rat_arena7")
    app._say("unrelated message")
    app.msg_lbl.config(text="")             # ordinary message timeout
    app._apply_remote(None, RuntimeError("test disconnect"))
    check("4j Reload, messages and server disconnects preserve the notice",
          app.restart_lbl.cget("text"), "To take effect - restart server!")

    # ------------------------------------------------------ 5. the defaults
    print("\n5. fields that are never left empty")
    # .env.example ships RECORDER_ID blank and S3_BUCKET commented out. Both
    # have to come up filled in, and the fill has to SURVIVE a save.
    check("5a a blank key shows its default",
          app.settings.value("RECORDER_ID"), "PC_345")
    check("5b ...and an absent one too",
          app.settings.value("S3_BUCKET"), "rnd-behavioral-experiments")
    check("5c the chunk length as well",
          app.settings.value("RECORD_PART_SECONDS"), "60")

    app.settings._save()
    for _ in range(100):
        root.update()
        app._drain()
        if not app.settings._busy:
            break
    saved = envfile.read(os.environ["PANEL_ENV_FILE"])
    check("5d the default is written on Save", saved.get("RECORDER_ID"), "PC_345")
    check("5e ...for an absent key too",
          saved.get("S3_BUCKET"), "rnd-behavioral-experiments")

    # Saving twice must be a no-op: the second Save has nothing to write.
    before = open(os.environ["PANEL_ENV_FILE"], encoding="utf-8", newline="").read()
    app.settings._save()
    root.update()
    app._drain()
    check("5f a second Save writes nothing",
          open(os.environ["PANEL_ENV_FILE"], encoding="utf-8", newline="").read(),
          before)

    # ------------------------------------------- 6. the checkbox and device
    print("\n6. the flag and the inference device")
    check("6a the flag reads false when the key is absent",
          app.settings.value("ALLOW_RECORD_FROM_FILE"), "false")
    check("6b blank INFER_DEVICE shows as auto",
          app.settings.value("INFER_DEVICE"), "auto")

    app.settings.set_value("ALLOW_RECORD_FROM_FILE", "true")
    app.settings.set_value("INFER_DEVICE", "cpu")
    app.settings._save()
    for _ in range(100):
        root.update()
        app._drain()
        if not app.settings._busy:
            break
    saved = envfile.read(os.environ["PANEL_ENV_FILE"])
    check("6c the chosen word is written as a word",
          saved.get("ALLOW_RECORD_FROM_FILE"), "true")
    check_true("6c1 ...and the server reads it back as on",
               panel_fields.flag_show(saved.get("ALLOW_RECORD_FROM_FILE")) == "true")
    check("6d the chosen device is written", saved.get("INFER_DEVICE"), "cpu")

    # ...and back to auto, which must write BLANK and not the word.
    app.settings.set_value("INFER_DEVICE", "auto")
    app.settings._save()
    for _ in range(100):
        root.update()
        app._drain()
        if not app.settings._busy:
            break
    check("6e auto is stored as blank, never as a device name",
          envfile.read(os.environ["PANEL_ENV_FILE"]).get("INFER_DEVICE"), "")

    text = open(os.environ["PANEL_ENV_FILE"], encoding="utf-8").read()
    check_true("6f .env still holds everything it did", text.count("#") > 50)

    check("6g restart fields include all startup settings and camera mapping",
          panel_fields.RESTART_KEYS,
          {"MODEL_S3_URI", "INFER_DEVICE", "CAM_DEVICE", "RECORD_PART_SECONDS",
           "ALLOW_RECORD_FROM_FILE", "RECORDER_ID", "S3_BUCKET"})
    for key in sorted(panel_fields.RESTART_KEYS):
        app.restart_lbl.config(text="")
        app.settings._saved([key], None)
        check(f"6h saving {key} requests restart",
              app.restart_lbl.cget("text"), "To take effect - restart server!")
    app.restart_lbl.config(text="")
    app.settings._saved([], None)
    check("6i a save with no changes does not request a restart",
          app.restart_lbl.cget("text"), "")
    app.settings._saved(["ALLOW_RECORD_FROM_FILE"], OSError("test write failure"))
    check("6j a failed save does not claim a startup change was saved",
          app.restart_lbl.cget("text"), "")
    app.settings._saved(["VIS_MIN"], None)
    check("6k a live setting does not request a restart",
          app.restart_lbl.cget("text"), "")

    root.destroy()

shutil.rmtree(TMP, ignore_errors=True)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
