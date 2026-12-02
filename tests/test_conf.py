"""YOLO_CONF as a live-tunable runtime value, and the panel's new gates."""
import os, sys
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "shared"), os.path.join(REPO, "server"),
                os.path.join(REPO, "clients"), REPO]
os.environ.setdefault("RECORD_SINK", "null")
os.environ.setdefault("SOURCE_MODE", "")

FAILED = []
def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label, "  " + detail if detail else ""))
    if not ok: FAILED.append(label)

import config, state, server as S
from fastapi.testclient import TestClient

state.runtime.update(mode=None, video_path="", video_loop=True,
                     video_realtime=True, yolo_conf=config.YOLO_CONF)
state.capture_state.update(state="idle", detail="", mode=None)
c = TestClient(S.app, raise_server_exceptions=False)

print("\n1. GET /config reports the live threshold and the boot one")
d = c.get("/config").json()
check("detection block present", "detection" in d, str(d.get("detection")))
check("live value seeded from .env default",
      d["detection"]["yolo_conf"] == config.YOLO_CONF)
check("boot value reported too",
      d["detection"]["boot_yolo_conf"] == config.YOLO_CONF)
check("YOLO_CONF also in boot_env", d["boot_env"]["YOLO_CONF"] == config.YOLO_CONF)

print("\n2. POST sets it, and the capture loop would see it")
r = c.post("/config", json={"yolo_conf": 0.55})
check("accepted", r.status_code == 200, r.text[:80])
check("runtime updated", abs(state.runtime["yolo_conf"] - 0.55) < 1e-9,
      str(state.runtime["yolo_conf"]))
check("reported back", abs(r.json()["detection"]["yolo_conf"] - 0.55) < 1e-9)
check("the boot value is untouched",
      r.json()["detection"]["boot_yolo_conf"] == config.YOLO_CONF)

print("\n3. out-of-range is refused, and changes nothing")
for bad in (-0.1, 1.5, 99):
    r = c.post("/config", json={"yolo_conf": bad})
    check("%r -> 400" % bad, r.status_code == 400, r.text[:70])
check("still 0.55 after the refusals",
      abs(state.runtime["yolo_conf"] - 0.55) < 1e-9)
for edge in (0.0, 1.0):
    r = c.post("/config", json={"yolo_conf": edge})
    check("%r accepted (inclusive bounds)" % edge, r.status_code == 200, r.text[:70])
c.post("/config", json={"yolo_conf": 0.4})

print("\n4. tuning the threshold must NOT restart capture")
state.runtime["mode"] = "camera"
state.capture_state.update(state="running", detail="", mode="camera")
state.mode_change.clear()
r = c.post("/config", json={"yolo_conf": 0.42})
check("accepted", r.status_code == 200, r.text[:80])
check("the mode survived a request that never mentioned it",
      state.runtime["mode"] == "camera", repr(state.runtime["mode"]))
check("no capture restart was signalled", not state.mode_change.is_set(),
      "a conf change must not reopen the camera")
check("capture_state untouched", state.capture_state["state"] == "running",
      state.capture_state["state"])

print("\n5. the same omission rule for the other fields")
state.mode_change.clear()
r = c.post("/config", json={"video_loop": False})
check("video_loop alone does not idle the source",
      state.runtime["mode"] == "camera" and not state.mode_change.is_set())
check("but it did take", state.runtime["video_loop"] is False)
state.runtime["video_loop"] = True

print("\n6. an explicit mode still restarts")
state.mode_change.clear()
r = c.post("/config", json={"mode": "idle"})
check("mode=idle clears it", state.runtime["mode"] is None and r.status_code == 200)
check("and signals the loop", state.mode_change.is_set())
state.mode_change.clear()

print("\n7. the capture loop reads the live value, not config")
import inspect, capture_loop
src = inspect.getsource(capture_loop)
check("predict uses state.runtime", 'state.runtime["yolo_conf"]' in src)
code = [ln.split("#")[0] for ln in src.splitlines()]
check("config.YOLO_CONF is not read in the loop (comments aside)",
      not any("config.YOLO_CONF" in ln for ln in code))

print("\n8. the manifest records the threshold in force, not the boot one")
import routes_http
src = inspect.getsource(routes_http.recording_start)
check("conf_threshold comes from runtime",
      'conf_threshold=state.runtime["yolo_conf"]' in src)

print("\n9. both are refused mid-recording")
state.capture_state.update(state="running", detail="", mode="camera")
state.runtime["mode"] = "camera"
class _Rec:
    def status(self): return {"recording": True}
real = state.sessions
state.sessions = _Rec()
try:
    r = c.post("/config", json={"yolo_conf": 0.9})
    check("threshold change -> 409", r.status_code == 409, r.text[:110])
    check("the message names the field", "yolo_conf" in r.text, r.text[:110])
    check("the value did not change", abs(state.runtime["yolo_conf"] - 0.42) < 1e-9,
          str(state.runtime["yolo_conf"]))
finally:
    state.sessions = real

print("\n10. vis_min is a second live value, with different rules")
state.runtime.update(mode="camera", yolo_conf=0.42, vis_min=config.VIS_MIN)
state.capture_state.update(state="running", detail="", mode="camera")
d = c.get("/config").json()
check("reported live and boot",
      d["detection"]["vis_min"] == config.VIS_MIN
      and d["detection"]["boot_vis_min"] == config.VIS_MIN,
      str(d["detection"]))
check("and in boot_env", d["boot_env"]["VIS_MIN"] == config.VIS_MIN)

state.mode_change.clear()
r = c.post("/config", json={"vis_min": 0.6})
check("accepted", r.status_code == 200, r.text[:70])
check("runtime updated", abs(state.runtime["vis_min"] - 0.6) < 1e-9)
check("no capture restart", not state.mode_change.is_set())
check("the mode survived", state.runtime["mode"] == "camera")

for bad in (-0.01, 1.01):
    r = c.post("/config", json={"vis_min": bad})
    check("%r -> 400" % bad, r.status_code == 400, r.text[:60])
check("unchanged after refusal", abs(state.runtime["vis_min"] - 0.6) < 1e-9)

print("\n11. a recording locks yolo_conf but NOT vis_min")
state.sessions = _Rec()
try:
    r = c.post("/config", json={"yolo_conf": 0.9})
    check("yolo_conf -> 409", r.status_code == 409, r.text[:80])
    r = c.post("/config", json={"vis_min": 0.15})
    check("vis_min -> 200", r.status_code == 200, r.text[:80])
    check("and it took", abs(state.runtime["vis_min"] - 0.15) < 1e-9,
          str(state.runtime["vis_min"]))
    r = c.post("/config", json={"mode": "idle"})
    check("a mode change is still refused", r.status_code == 409, r.text[:80])
    r = c.post("/config", json={"vis_min": 0.2, "yolo_conf": 0.5})
    check("naming both is refused", r.status_code == 409, r.text[:80])
    check("and neither was applied",
          abs(state.runtime["vis_min"] - 0.15) < 1e-9
          and abs(state.runtime["yolo_conf"] - 0.42) < 1e-9,
          "%s %s" % (state.runtime["vis_min"], state.runtime["yolo_conf"]))
finally:
    state.sessions = real

print("\n12. the server publishes vis_min but never applies it")
import capture_loop
import detection
code = [ln.split("#")[0] for ln in inspect.getsource(capture_loop).splitlines()]
check("both payloads carry it",
      sum(1 for ln in code if '"vis_min"' in ln) == 2, "control + stream")
check("nothing on the server compares against it",
      not any("vis_min" in ln and ("<" in ln or ">" in ln) for ln in code),
      "a display floor must not decide what is captured or archived")
check("extract_objects does not drop low-confidence keypoints",
      "vis_min" not in inspect.getsource(detection),
      "the wire stays lossless - the archive gets every point")

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
