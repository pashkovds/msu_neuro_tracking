"""envfile + camera controls + the /config lifecycle.

Run:  python tests/test_panel.py
"""
import io
import os
import shutil
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "shared"), os.path.join(REPO, "server"), REPO]

import envfile

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def write(path, text, newline="\n"):
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text.replace("\n", newline))


def read(path):
    with io.open(path, "r", encoding="utf-8", newline="") as f:
        return f.read()


TMP = tempfile.mkdtemp(prefix="panel-")

# ─────────────────────────────────────────────────────────── 1. envfile.update
print("\n1. a value change touches exactly one line")
p = os.path.join(TMP, "a.env")
write(p, "# lead comment\nSOURCE_MODE=camera      # how we capture\nYOLO_CONF=0.3\n")
before = read(p)
envfile.update(p, {"SOURCE_MODE": "file"})
after = read(p)
diff = [(a, b) for a, b in zip(before.split("\n"), after.split("\n")) if a != b]
check("exactly one line differs", len(diff) == 1, str(diff))
check("the trailing comment survives", "# how we capture" in after)
check("the new value is set", envfile.read(p)["SOURCE_MODE"] == "file")
check("unrelated keys untouched", "YOLO_CONF=0.3" in after)

print("\n2. a commented-out key appends, never uncomments")
p = os.path.join(TMP, "b.env")
write(p, "# VIDEO_PATH=/media/old.mp4\nYOLO_CONF=0.3\n")
envfile.update(p, {"VIDEO_PATH": "/media/new.mp4"})
txt = read(p)
check("the commented line is still commented", "# VIDEO_PATH=/media/old.mp4" in txt)
check("the panel header was added", envfile.PANEL_HEADER in txt)
check("the value is readable", envfile.read(p)["VIDEO_PATH"] == "/media/new.mp4")

print("\n3. the panel header is created once and reused")
envfile.update(p, {"VIDEO_LOOP": "0"})
check("one header only", read(p).count(envfile.PANEL_HEADER) == 1)
check("both appended keys present",
      envfile.read(p)["VIDEO_LOOP"] == "0"
      and envfile.read(p)["VIDEO_PATH"] == "/media/new.mp4")

print("\n4. line endings are preserved")
for nl, name in (("\r\n", "crlf"), ("\n", "lf")):
    p = os.path.join(TMP, name + ".env")
    write(p, "SOURCE_MODE=camera\nYOLO_CONF=0.3\n", newline=nl)
    envfile.update(p, {"SOURCE_MODE": "file"})
    raw = read(p)
    other = "\n" if nl == "\r\n" else "\r\n"
    ok = nl in raw and (other not in raw if nl == "\n" else True)
    if nl == "\n":
        ok = "\r" not in raw
    check(f"{name} file stays {name}", ok)

print("\n5. awkward values round-trip")
p = os.path.join(TMP, "c.env")
write(p, "A=1\n")
cases = {"A": "plain", "B": "has space", "C": "hash#inside", "D": 'q"uote',
         "E": "", "F": "/media/a b/c.mp4"}
envfile.update(p, cases, template=None)
got = envfile.read(p)
for k, v in cases.items():
    check(f"{k}={v!r}", got.get(k) == v, f"got {got.get(k)!r}")

print("\n6. a missing .env is seeded from the template, never created bare")
p = os.path.join(TMP, "missing.env")
tpl = os.path.join(TMP, "tpl.env")
write(tpl, "# template\nEXPERIMENT_NAME=openfield-7\nSOURCE_MODE=\n")
envfile.update(p, {"SOURCE_MODE": "camera"}, template=tpl)
check("template content carried over",
      envfile.read(p).get("EXPERIMENT_NAME") == "openfield-7")
check("the requested change applied", envfile.read(p)["SOURCE_MODE"] == "camera")
p2 = os.path.join(TMP, "nope.env")
try:
    envfile.update(p2, {"SOURCE_MODE": "camera"})
    check("refuses to create a bare .env", False, "no exception raised")
except FileNotFoundError:
    check("refuses to create a bare .env", not os.path.exists(p2))

print("\n7. the real .env.example survives a one-key write")
p = os.path.join(TMP, "real.env")
shutil.copyfile(os.path.join(REPO, ".env.example"), p)
before = read(p)
changed = envfile.update(p, {"SOURCE_MODE": "maintenance"})
after = read(p)
diff = [(a, b) for a, b in zip(before.split("\n"), after.split("\n")) if a != b]
check("exactly one line differs", len(diff) == 1, str(diff))
check("same line count", before.count("\n") == after.count("\n"))
check("reported the change", changed == ["SOURCE_MODE"], str(changed))
check("no-op write reports nothing",
      envfile.update(p, {"SOURCE_MODE": "maintenance"}) == [])

# ──────────────────────────────────────────────────── 8. camera live controls
print("\n8. camera controls read back what the driver took")
import camera


class FakeCap:
    """A driver that clamps focus to 200 and has no brightness control."""

    def __init__(self):
        self.vals = {camera.cv2.CAP_PROP_FOCUS: 0.0,
                     camera.cv2.CAP_PROP_AUTOFOCUS: 0.0,
                     camera.cv2.CAP_PROP_BRIGHTNESS: -1.0}

    def set(self, prop, v):
        if prop == camera.cv2.CAP_PROP_BRIGHTNESS:
            return False
        if prop == camera.cv2.CAP_PROP_FOCUS:
            v = min(v, 200.0)
        self.vals[prop] = float(v)
        return True

    def get(self, prop):
        return self.vals.get(prop, -1.0)


cap = FakeCap()
r = camera.set_control(cap, "focus", 128)
check("a value the driver accepts reads back", r["actual"] == 128, str(r))
r = camera.set_control(cap, "focus", 999)
check("a clamped value is reported as clamped",
      r["requested"] == 999 and r["actual"] == 200, str(r))
check("an unsupported control reads as None",
      camera.get_controls(cap)["brightness"] is None)

print("\n9. apply_camera_config gates focus behind autofocus")
cap = FakeCap()
out = camera.apply_camera_config(cap, {"autofocus": True, "focus": 55},
                                 log=lambda m: None)
check("autofocus on -> focus not pushed", "focus" not in out, str(sorted(out)))
cap = FakeCap()
out = camera.apply_camera_config(cap, {"autofocus": False, "focus": 55},
                                 log=lambda m: None)
check("autofocus off -> focus pushed", out.get("focus", {}).get("actual") == 55)
cap = FakeCap()
out = camera.apply_camera_config(cap, {"focus": None, "brightness": None},
                                 log=lambda m: None)
check("null means leave alone", out == {}, str(out))
cap = FakeCap()
cap.vals[camera.cv2.CAP_PROP_BRIGHTNESS] = 5.0
out = camera.apply_camera_config(cap, {"brightness": 0}, log=lambda m: None)
check("brightness 0 is a real value, not absent", "brightness" in out, str(out))
cap = FakeCap()
cap.vals[camera.cv2.CAP_PROP_SATURATION] = 32.0
out = camera.apply_camera_config(cap, {"saturation": 0}, log=lambda m: None)
check("saturation 0 is applied and read back",
      out.get("saturation", {}).get("actual") == 0 and
      camera.get_controls(cap)["saturation"] == 0)

print("\n10. config_mtime")
p = os.path.join(TMP, "cam.json")
check("missing file -> None", camera.config_mtime(p) is None)
write(p, '{"focus": 1}')
m1 = camera.config_mtime(p)
check("existing file -> an int", isinstance(m1, int))

# ──────────────────────────────────────────────────────── 11. the /config API
print("\n11. /config validation and the mode lifecycle")
os.environ.setdefault("RECORD_SINK", "null")
os.environ.setdefault("SOURCE_MODE", "")
import server as S
import state as S_state
from fastapi.testclient import TestClient

S_state.runtime.update(mode=None, video_path="", video_loop=True, video_realtime=True)
S_state.capture_state.update(state="idle", detail="", mode=None)
client = TestClient(S.app, raise_server_exceptions=False)

doc = client.get("/config").json()
check("GET /config reports idle", doc["source"]["mode"] is None, str(doc["source"]))
check("it lists the modes it has", doc["modes"] == ["camera", "file"])
check("geometry is reported", set(doc["geometry"]) == {"requested", "actual"})

r = client.post("/config", json={"mode": "banana"})
check("an unknown mode is a 400", r.status_code == 400, r.text[:90])
check("the running mode is unchanged", S_state.runtime["mode"] is None)

r = client.post("/config", json={"mode": "file", "video_path": "/nope/x.mp4"})
check("a missing video file is a 400", r.status_code == 400, r.text[:90])
check("a failed validation does not change the mode", S_state.runtime["mode"] is None,
      "a typo must leave the running capture alone")

vid = os.path.join(REPO, "media", "tst_rat.mp4")
if os.path.exists(vid):
    r = client.post("/config", json={"mode": "file", "video_path": vid})
    check("a real video file is accepted", r.status_code == 200, r.text[:90])
    check("the mode took", S_state.runtime["mode"] == "file")
    check("the capture worker was signalled", S_state.mode_change.is_set())

S_state.mode_change.clear()
r = client.post("/config", json={"mode": "idle"})
check("'idle' clears the mode", S_state.runtime["mode"] is None and r.status_code == 200)

print("\n12. recording is refused when there is nothing to record")
S_state.capture_state.update(state="idle", detail="", mode=None)
r = client.post("/recording/start", json={})
check("idle -> 409", r.status_code == 409, r.text[:110])
check("the message says what to do", "choose a source" in r.text, r.text[:110])

# Maintenance mode used to be refused here, with its own 409. The mode is
# gone, and so is the refusal: what it protected - a lens moving under a
# recording - is now stated once, as camera.live.
check("'maintenance' is not a mode any more",
      client.post("/config", json={"mode": "maintenance"}).status_code == 400)

print("\n13. camera.live: when a camera.json edit would reach the lens")
# The panel enables focus and brightness on exactly this flag, and the
# capture loop applies camera.json on exactly the same three conditions. One
# definition, in routes_http._camera_block.
S_state.capture_state.update(state="running", detail="", mode="camera")
S_state.runtime["mode"] = "camera"
check("a running camera can be tuned",
      client.get("/config").json()["camera"]["live"] is True)

S_state.runtime["mode"] = "file"
S_state.capture_state.update(state="running", detail="", mode="file")
check("a video file has no lens to tune",
      client.get("/config").json()["camera"]["live"] is False)

S_state.runtime["mode"] = "camera"
S_state.capture_state.update(state="idle", detail="", mode=None)
check("a camera that is not running cannot be tuned",
      client.get("/config").json()["camera"]["live"] is False)

# And the case the retired mode existed to make impossible.
S_state.capture_state.update(state="running", detail="", mode="camera")
_real_status = S_state.sessions.status
S_state.sessions.status = lambda: dict(_real_status(), recording=True)
try:
    check("a recording locks it",
          client.get("/config").json()["camera"]["live"] is False)
finally:
    S_state.sessions.status = _real_status
check("...and unlocks when the recording ends",
      client.get("/config").json()["camera"]["live"] is True)
S_state.runtime["mode"] = None
S_state.capture_state.update(state="idle", detail="", mode=None)

# ──────────────────────────────────────────── 14. the retired mode's name
print("\n14. SOURCE_MODE=maintenance still starts the camera")
# The mode is gone; the WORD is not. It is sitting in rigs' .env files, and a
# word the server does not recognise falls through to "will ask / default" -
# which on a headless rig means idling with the camera closed, i.e. a silent
# non-start of the experiment. So it resolves to camera, loudly.
import io as _io
import contextlib
import source as S_source

for word in ("maintenance", "maint", "calibrate", "3"):
    config_mod = sys.modules["config"]
    was = config_mod.SOURCE_MODE
    config_mod.SOURCE_MODE = word
    out = _io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            got = S_source.resolve_source_mode()
    finally:
        config_mod.SOURCE_MODE = was
    check("%-12s -> camera" % word, got == "camera", repr(got))
    check("  ...and the log says the mode is retired",
          "retired" in out.getvalue(), out.getvalue().strip()[:90])

check("it is not offered as a mode", "maintenance" not in S_source.MODES,
      str(S_source.MODES))

print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILED else 0)
