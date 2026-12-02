"""Static keypoints (the feeders), server side: validation, the file, the
routes, the frame payload and the manifest section.

No camera, no model: the HTTP routes are mounted on a bare FastAPI app and the
capture state is set by hand.

Run:  python tests/test_static_keypoints.py
"""
import json
import os
import shutil
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="arena-")
ARENA_FILE = os.path.join(TMP, "config", "arena", "static_keypoints.json")
os.environ["ARENA_CONFIG"] = ARENA_FILE
os.environ["FEEDER_RADIUS_PX"] = "75"
os.environ.setdefault("RECORD_DIR", os.path.join(TMP, "recordings"))
os.environ.setdefault("RECORD_SINK", "null")
sys.path[:0] = [os.path.join(REPO, "server"), os.path.join(REPO, "shared"), REPO]

import arena                                    # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def raises(fn, *a):
    try:
        fn(*a)
    except ValueError as e:
        return str(e)
    return None


print("\n1. validate_points")
ok = arena.validate_points([{"name": "feeder_2", "x": 0.5, "y": 0.25},
                            {"name": "feeder_1", "x": 0, "y": 1}])
check("sorted by name", [p["name"] for p in ok] == ["feeder_1", "feeder_2"])
check("ints become floats", ok[0]["x"] == 0.0 and isinstance(ok[0]["x"], float))
check("extra fields dropped", set(ok[0]) == {"name", "x", "y"})
for label, pts in (
        ("not a list", {"name": "feeder_1"}),
        ("bad name", [{"name": "bowl", "x": 0.1, "y": 0.1}]),
        ("feeder_0", [{"name": "feeder_0", "x": 0.1, "y": 0.1}]),
        ("feeder_10", [{"name": "feeder_10", "x": 0.1, "y": 0.1}]),
        ("duplicate", [{"name": "feeder_1", "x": 0.1, "y": 0.1}] * 2),
        ("x > 1", [{"name": "feeder_1", "x": 1.2, "y": 0.1}]),
        ("y < 0", [{"name": "feeder_1", "x": 0.2, "y": -0.1}]),
        ("x a string", [{"name": "feeder_1", "x": "0.2", "y": 0.1}]),
        ("x a bool", [{"name": "feeder_1", "x": True, "y": 0.1}]),
        ("x NaN", [{"name": "feeder_1", "x": float("nan"), "y": 0.1}]),
        ("y missing", [{"name": "feeder_1", "x": 0.2}]),
        ("ten points", [{"name": "feeder_%d" % (i % 9 + 1), "x": 0, "y": 0}
                        for i in range(10)])):
    msg = raises(arena.validate_points, pts)
    check("rejects " + label, msg is not None, msg or "accepted")

check("a circle is x, y and a radius, rounded",
      arena.validate_circle({"x": 0.5, "y": 0.5111111, "r": 0.44})
      == {"x": 0.5, "y": 0.511111, "r": 0.44})
check("no circle is not an error", arena.validate_circle(None) is None)
check("r must be positive", "r must be" in raises(arena.validate_circle,
                                                  {"x": 0.5, "y": 0.5, "r": 0}))
check("r must be sane", "r must be" in raises(arena.validate_circle,
                                              {"x": 0.5, "y": 0.5, "r": 9}))
check("a centre off the picture is fine (an arena can run off frame)",
      arena.validate_circle({"x": 1.2, "y": -0.1, "r": 0.9})["x"] == 1.2)
check("but not nowhere near it", "nowhere near" in raises(
    arena.validate_circle, {"x": 7, "y": 0.5, "r": 0.4}))
check("not an object", "must be an object" in raises(arena.validate_circle, [1, 2]))
check("booleans are not numbers", "must be a number" in raises(
    arena.validate_circle, {"x": True, "y": 0.5, "r": 0.4}))
check("circle in pixels: r by the WIDTH, so it stays a circle",
      arena.circle_px({"x": 0.5, "y": 0.5, "r": 0.4}, [1280, 720])
      == {"x": 640.0, "y": 360.0, "r": 512.0})

print("\n2. source keys and aspect")
check("camera", arena.source_key("camera", None, "cam0") == "camera:cam0")
# The retired mode's name, which a rig's existing static_keypoints.json may
# be keyed on: it has to keep resolving to the camera's set, or the feeders
# and the scale would look unmeasured after the mode went away.
check("the retired 'maintenance' is still the same camera",
      arena.source_key("maintenance", "/x.mp4", "cam0") == "camera:cam0")
check("file", arena.source_key("file", "/media/a.mp4") == "file:/media/a.mp4")
check("same aspect", arena.same_aspect([1280, 720], [1920, 1080]))
check("different aspect", not arena.same_aspect([1280, 720], [640, 480]))
check("unknown counts as same", arena.same_aspect(None, [640, 480]))

print("\n3. load / save round trip")
doc = arena.load(ARENA_FILE)
check("a missing file loads empty", doc == arena.empty_doc())
arena.put_set(doc, "camera:cam0", [{"name": "feeder_1", "x": 0.1, "y": 0.2}], [1280, 720])
warning = arena.save(ARENA_FILE, doc)
check("saved (not root, so no warning)", warning is None, str(warning))
back = arena.load(ARENA_FILE)
check("round trip", back["sets"]["camera:cam0"]["points"] ==
      [{"name": "feeder_1", "x": 0.1, "y": 0.2}])
check("source_size kept", back["sets"]["camera:cam0"]["source_size"] == [1280, 720])
check("no temp file left", [f for f in os.listdir(os.path.dirname(ARENA_FILE))
                            if f.endswith(".tmp")] == [])
with open(ARENA_FILE, "w") as f:
    json.dump({"schema": 1, "sets": {
        "camera:cam0": {"points": [{"name": "feeder_1", "x": 0.1, "y": 0.2}]},
        "file:/bad": {"points": [{"name": "nope", "x": 3, "y": 0}]}}}, f)
back = arena.load(ARENA_FILE)
check("an invalid set is dropped, the valid one kept",
      list(back["sets"]) == ["camera:cam0"])
with open(ARENA_FILE, "w") as f:
    f.write("{ not json")
check("a corrupt file loads empty", arena.load(ARENA_FILE) == arena.empty_doc())
os.remove(ARENA_FILE)

print("\n4. manifest section")
sec = arena.manifest_section([{"name": "feeder_1", "x": 0.25, "y": 0.5}], [1280, 720], 75)
check("pixels added", sec["static_keypoints"][0]["x_px"] == 320.0
      and sec["static_keypoints"][0]["y_px"] == 360.0)
check("radius and size", sec["feeder_radius_px"] == 75 and sec["source_size"] == [1280, 720])
check("no circle -> nulls", sec["circle"] is None and sec["circle_px"] is None)
sec2 = arena.manifest_section([], [1280, 720], 75, {"x": 0.5, "y": 0.5, "r": 0.4})
check("a recording stores the arena it ran in",
      sec2["circle"] == {"x": 0.5, "y": 0.5, "r": 0.4}
      and sec2["circle_px"] == {"x": 640.0, "y": 360.0, "r": 512.0})

print("\n5. routes")
from fastapi import FastAPI                     # noqa: E402
from fastapi.testclient import TestClient      # noqa: E402

import config                                   # noqa: E402
import routes_http                              # noqa: E402
import state                                    # noqa: E402
import static_points                            # noqa: E402

check("ARENA_CONFIG from the environment", config.ARENA_CONFIG == ARENA_FILE)
# The capture server reads none of the three judging numbers from .env any
# more. They come from the authored protocol and from nowhere else, so a
# default here would be a number nobody chose, applied to verdicts that would
# look exactly like verdicts pinned to a protocol.
check("the server reads no judging numbers from .env",
      not any(hasattr(config, n) for n in
              ("FEEDER_RADIUS_PX", "DELTA_ANGLE", "WALL_MARGIN_PX")),
      str([n for n in ("FEEDER_RADIUS_PX", "DELTA_ANGLE", "WALL_MARGIN_PX")
           if hasattr(config, n)]))

# What this file's protocol fixes them at, for the checks below. Plain
# constants: there is no environment variable behind them any more.
P_RADIUS, P_DELTA, P_WALL = 75, 20, 40
app = FastAPI()
app.include_router(routes_http.router)
client = TestClient(app)

r = client.get("/static_keypoints")
check("GET while idle", r.status_code == 200 and r.json()["source_key"] is None
      and r.json()["points"] == [])
state.capture_state.update(state="idle", mode=None)
r = client.put("/static_keypoints", json={"points": []})
check("PUT with no source -> 409", r.status_code == 409, r.text)

state.capture_state.update(state="running", mode="camera")
static_points.activate("camera", None, (1280, 720))
published = static_points.payload_fields()
check("no feeders published without feeders",
      "static_keypoints" not in published and "feeder_radius_px" not in published,
      str(published))
# NOTHING is published until a protocol is adopted - not even a default. These
# three say what the experiment counts as correct, so a rig that could not read
# its protocol has no quieter, more local answer; a client that receives none
# reports NO PROTOCOL rather than judging against a number nobody chose.
check("and no judging numbers either, because no protocol is in force",
      published == {}, str(published))

import protocol_state                             # noqa: E402
protocol_state.adopt_thresholds(feeder_radius_approach_px=75,
                                delta_correct_angle_deg=P_DELTA,
                                wall_margin_px=P_WALL)
static_points.republish()
published = static_points.payload_fields()
check("...and once one is, they are",
      (published.get("delta_angle"), published.get("wall_margin_px"))
      == (P_DELTA, P_WALL), str(published))
FEEDERS = [{"name": "feeder_1", "x": 0.2, "y": 0.8},
           {"name": "feeder_2", "x": 0.5, "y": 0.1}]
r = client.put("/static_keypoints", json={"points": FEEDERS})
check("PUT -> 200", r.status_code == 200, r.text)
d = r.json()
check("returns the set", d["points"] == FEEDERS and d["source_key"] == "camera:cam0")
check("and the radius", d["feeder_radius_px"] == 75)
check("published", d["published"] is True)
pf = static_points.payload_fields()
check("payload carries static_keypoints", pf.get("static_keypoints") == FEEDERS)
check("payload carries feeder_radius_px", pf.get("feeder_radius_px") == 75)
check("the file has it", arena.load(ARENA_FILE)["sets"]["camera:cam0"]["points"] == FEEDERS)
if os.name != "nt":
    check("file mode 0644", os.stat(ARENA_FILE).st_mode & 0o777 == 0o644)

r = client.put("/static_keypoints", json={"points": [{"name": "feeder_1", "x": 2, "y": 0}]})
check("bad point -> 422 with the reason", r.status_code == 422
      and "0..1" in r.json()["detail"], r.text)
check("a refused PUT changes nothing", static_points.payload_fields()["static_keypoints"] == FEEDERS)
r = client.put("/static_keypoints", json={"feeders": []})
check("wrong body shape -> 422", r.status_code == 422)

CIRCLE = {"x": 0.5, "y": 0.52, "r": 0.44}
r = client.put("/static_keypoints", json={"circle": CIRCLE})
check("PUT a circle -> 200", r.status_code == 200, r.text)
check("it comes back", r.json()["circle"] == CIRCLE)
check("the feeders were NOT touched by a circle-only PUT",
      r.json()["points"] == FEEDERS)
pf = static_points.payload_fields()
check("every frame carries arena_circle", pf.get("arena_circle") == CIRCLE)
check("and still the feeders", pf.get("static_keypoints") == FEEDERS)
check("the file has the circle",
      arena.load(ARENA_FILE)["sets"]["camera:cam0"]["circle"] == CIRCLE)
r = client.put("/static_keypoints", json={"points": FEEDERS})
check("a feeder-only PUT does not wipe the circle",
      r.json()["circle"] == CIRCLE
      and static_points.payload_fields().get("arena_circle") == CIRCLE)
r = client.put("/static_keypoints", json={"circle": {"x": 0.5, "y": 0.5, "r": 0}})
check("a zero radius -> 422", r.status_code == 422 and "r must be" in r.json()["detail"],
      r.text)
check("the old circle survives a refused PUT",
      static_points.payload_fields().get("arena_circle") == CIRCLE)
r = client.put("/static_keypoints", json={})
check("an empty body -> 422 rather than a silent no-op", r.status_code == 422, r.text)
r = client.put("/static_keypoints", json={"circle": None})
check("null removes it", r.status_code == 200 and r.json()["circle"] is None
      and "arena_circle" not in static_points.payload_fields(), r.text)
check("the feeders are still published", 
      static_points.payload_fields().get("static_keypoints") == FEEDERS)
r = client.put("/static_keypoints", json={"circle": CIRCLE})
check("and it can be drawn again", r.json()["circle"] == CIRCLE)

real_status = state.sessions.status
state.sessions.status = lambda: {"recording": True}
r = client.put("/static_keypoints", json={"points": []})
check("PUT while recording -> 409", r.status_code == 409 and "recording" in r.json()["detail"])
state.sessions.status = real_status

print("\n6. per source, and the aspect check")
static_points.deactivate()
check("closing the source unpublishes", static_points.payload_fields() == {})
static_points.activate("file", "/media/a.mp4", (720, 720))
check("a file source does not see the camera's feeders",
      "static_keypoints" not in static_points.payload_fields()
      and client.get("/static_keypoints").json()["points"] == [])
client.put("/static_keypoints", json={"points": [{"name": "feeder_3", "x": 0.5, "y": 0.5}]})
static_points.activate("camera", None, (1920, 1080))
check("the camera's set comes back at another size of the same shape",
      static_points.payload_fields().get("static_keypoints") == FEEDERS)
static_points.activate("camera", None, (640, 480))
d = client.get("/static_keypoints").json()
check("another shape: not published", static_points.payload_fields() == {})
check("and GET says why", "re-place" in d.get("mismatch", ""), str(d.get("mismatch")))
r = client.put("/static_keypoints", json={"points": FEEDERS[:1]})
check("re-placing publishes again at the new size",
      r.json()["published"] and r.json().get("mismatch") is None
      and arena.load(ARENA_FILE)["sets"]["camera:cam0"]["source_size"] == [640, 480])
static_points.activate("file", "/media/a.mp4", (720, 720))
check("the file's own set is still there",
      [p["name"] for p in static_points.payload_fields()["static_keypoints"]] == ["feeder_3"])

print("\n7. the manifest")
sec = static_points.manifest_section()
check("manifest_section of the running source", sec["static_keypoints"][0]["name"] == "feeder_3"
      and sec["static_keypoints"][0]["x_px"] == 360.0 and sec["feeder_radius_px"] == 75)
static_points.deactivate()
check("None when nothing is published", static_points.manifest_section() is None)

from recorder import manifest                   # noqa: E402
from recorder.journal import Journal            # noqa: E402

jdir = os.path.join(TMP, "rec")
os.makedirs(jdir)
j = Journal(os.path.join(jdir, "journal.sqlite"))
j.set_meta(experiment_id="experiment_x", recording_id="recording_00001_2026.09.18_10.00",
           camera_id="cam0", started_utc_ns=0, arena=sec)
man = manifest.build(j, jdir, "STOPPED")
check("manifest carries arena", man.get("arena") == sec)
j2 = Journal(os.path.join(jdir, "journal2.sqlite"))
j2.set_meta(experiment_id="experiment_x", recording_id="r", camera_id="cam0", started_utc_ns=0)
check("and null for a recording without feeders", manifest.build(j2, jdir, "STOPPED")["arena"] is None)
for jj in (j, j2):
    try:
        jj.close()
    except Exception:
        pass

print("\n8. ownership rules (stat/chown stubbed - runs on any OS, as any user)")
import ownership                                # noqa: E402

cfg = os.path.abspath(os.path.join(TMP, "own", "config"))
arena_dir = os.path.join(cfg, "arena")
owners = {}                                     # abs path -> uid (0 = root)
chowned = []


class _St:
    def __init__(self, uid):
        self.st_uid, self.st_gid = uid, uid + 1000


real = (ownership.os.stat, getattr(ownership.os, "chown", None), ownership.os.chmod,
        ownership.can_chown)


def fake_stat(p):
    p = os.path.abspath(p)
    if p in owners:
        return _St(owners[p])
    return real[0](p)


ownership.os.stat = fake_stat
ownership.os.chown = lambda p, u, g: chowned.append((os.path.abspath(p), u, g))
ownership.os.chmod = lambda p, m: None
ownership.can_chown = lambda: True
saved_env = {k: os.environ.pop(k, None) for k in ("RECORD_UID", "RECORD_GID")}
try:
    f = os.path.join(arena_dir, "static_keypoints.json")
    owners.update({arena_dir: 1000, cfg: 1000})
    check("user-owned directory: its owner", ownership.resolve_owner(arena_dir) == (1000, 2000))
    owners.update({arena_dir: 0, cfg: 1000})
    check("root-owned arena/: the parent config/'s owner",
          ownership.resolve_owner(arena_dir) == (1000, 2000))
    owners.update({arena_dir: 0, cfg: 0})
    check("everything root: nobody", ownership.resolve_owner(arena_dir) is None)
    os.environ["RECORD_UID"], os.environ["RECORD_GID"] = "4321", "8765"
    check("RECORD_UID/GID win", ownership.resolve_owner(arena_dir) == (4321, 8765))
    del os.environ["RECORD_UID"], os.environ["RECORD_GID"]

    chowned.clear()
    owners.update({arena_dir: 0, cfg: 1000})
    check("adopt_file under a root arena/: given to config/'s owner",
          ownership.adopt_file(f) is True and chowned == [(f, 1000, 2000)], str(chowned))
    chowned.clear()
    check("adopt_dir chowns a root-owned arena/",
          ownership.adopt_dir(arena_dir) is True and chowned == [(arena_dir, 1000, 2000)],
          str(chowned))
    chowned.clear()
    owners.update({arena_dir: 1000})
    check("adopt_dir leaves a user-owned directory alone",
          ownership.adopt_dir(arena_dir) is True and chowned == [])
    owners.update({arena_dir: 0, cfg: 0})
    check("all root: adopt_file says so", ownership.adopt_file(f) is False)
    check("all root: adopt_dir says so", ownership.adopt_dir(arena_dir) is False)
finally:
    ownership.os.stat, ownership.os.chmod, ownership.can_chown = real[0], real[2], real[3]
    if real[1] is None:
        del ownership.os.chown          # Windows has none
    else:
        ownership.os.chown = real[1]
    for k, v in saved_env.items():
        if v is not None:
            os.environ[k] = v

# the save sequence: owner fixed on the TEMP file, before the rename
seen = []
real_adopt = ownership.adopt_file
ownership.adopt_file = lambda p, mode=0o644, levels=2: (
    seen.append((os.path.basename(p), os.path.exists(os.path.join(os.path.dirname(p),
                                                                  "static_keypoints.json")))),
    False)[1]
try:
    target = os.path.join(TMP, "seq", "static_keypoints.json")
    warn = arena.save(target, arena.empty_doc())
finally:
    ownership.adopt_file = real_adopt
check("adopt_file ran on the temp file", seen and seen[0][0].endswith(".tmp"), str(seen))
check("before the final file existed", seen and seen[0][1] is False)
check("a root-owned result is reported, not silent", warn and "RECORD_UID" in warn, str(warn))


class Boom(Exception):
    pass


real_replace = arena.os.replace
arena.os.replace = lambda a, b: (_ for _ in ()).throw(Boom())
try:
    arena.save(os.path.join(TMP, "seq", "x.json"), arena.empty_doc())
except Boom:
    pass
finally:
    arena.os.replace = real_replace
check("a failed save leaves no temp file",
      [n for n in os.listdir(os.path.join(TMP, "seq")) if n.endswith(".tmp")] == [])

def captured_circle(saved):
    """Run the queued worker with _put stubbed; return the circle it sent."""
    box = {}
    real_put = gui._put
    gui._put = lambda path, payload, timeout=5: (box.update(payload),
                                                 {"points": [], "circle": payload.get("circle")})[1]
    try:
        saved[-1]()
    finally:
        gui._put = real_put
    return box.get("circle")


cv2_LBUTTONDOWN = 1          # cv2.EVENT_LBUTTONDOWN, without importing cv2 here

# the controller's default for the same setting: the gui must agree with it,
# or the zone drawn is not the zone the verdicts talk about
sys.path.insert(0, os.path.join(REPO, "clients"))
import controller_api as _api                 # noqa: E402
A_WALL_DEFAULT = _api.wall_margin_px(log=lambda _m: None)

print("\n9. gui edit mode: clicks and keys (no window)")
sys.path.insert(0, os.path.join(REPO, "clients"))
import gui                                      # noqa: E402

check("a click is divided by the displayed image", gui.click_to_norm(480, 135, (960, 540))
      == (0.5, 0.25))
check("clamped to the picture", gui.click_to_norm(-5, 600, (960, 540)) == (0.0, 1.0))
pts = gui.with_point([], 2, 0.5, 0.25)
pts = gui.with_point(pts, 1, 0.1, 0.1)
check("placing adds, sorted", [p["name"] for p in pts] == ["feeder_1", "feeder_2"])
moved = gui.with_point(pts, 2, 0.6, 0.6)
check("placing again moves", len(moved) == 2 and moved[1]["x"] == 0.6)
check("remove", [p["name"] for p in gui.without_point(moved, 1)] == ["feeder_2"])
check("what gui sends, the server accepts", arena.validate_points(moved) == moved)
gui.ui.update(edit=True, armed=None, points=None)
check("digit arms", gui.edit_key(ord("3")) and gui.ui["armed"] == 3)
check("Esc disarms", gui.edit_key(27) and gui.ui["armed"] is None and gui.ui["edit"])
check("second Esc leaves edit mode", gui.edit_key(27) and not gui.ui["edit"])
gui.ui.update(edit=True, armed=2)
check("Delete is consumed while armed", all(gui.edit_key(k) for k in (65535, 3014656, 127, 8)))
gui.ui.update(armed=None)
check("Delete does nothing unarmed", not gui.edit_key(65535))
check("R still reaches the normal keys in edit mode", not gui.edit_key(ord("r")))
check("K leaves edit mode", gui.edit_key(ord("k")) and not gui.ui["edit"])

print("\n10. gui: drawing the arena circle")
gui.ui.update(edit=True, armed=None, circle=None, circle_centre=None,
              points=[], img_size=(960, 540))
check("C arms the circle", gui.edit_key(ord("C")) and gui.ui["armed"] == "circle")
saved = []
gui._bg = lambda fn: saved.append(fn)
gui.on_mouse(cv2_LBUTTONDOWN, 480, 270, 0, None)
check("the first click is the centre, nothing saved yet",
      gui.ui["circle_centre"] == (0.5, 0.5) and saved == [])
gui.on_mouse(cv2_LBUTTONDOWN, 720, 270, 0, None)
check("the second click saves and disarms",
      len(saved) == 1 and gui.ui["armed"] is None and gui.ui["circle_centre"] is None)
sent = captured_circle(saved)
check("the radius is normalized by the WIDTH", sent == {"x": 0.5, "y": 0.5, "r": 0.25},
      str(sent))
check("what the gui sends, the server accepts", arena.validate_circle(sent) == sent)
saved.clear()
gui.edit_key(ord("c"))
gui.on_mouse(cv2_LBUTTONDOWN, 480, 270, 0, None)
gui.on_mouse(cv2_LBUTTONDOWN, 480, 270, 0, None)
check("clicking the same spot twice is refused, not saved as r=0", saved == [])
saved.clear()
gui.edit_key(ord("c"))
gui.on_mouse(cv2_LBUTTONDOWN, 100, 100, 0, None)
check("Esc cancels a half-drawn circle",
      gui.edit_key(27) and gui.ui["circle_centre"] is None and saved == [])
gui.ui.update(edit=True, armed="circle", circle=dict(CIRCLE))
saved.clear()
gui.edit_key(65535)
check("Delete on an armed circle removes it", len(saved) == 1)
check("...by sending null", captured_circle(saved) is None)

print("\n11. gui: the near-wall zone inside the arena")
check("radius = arena radius - WALL_MARGIN_PX, in DISPLAYED pixels",
      gui.arena_radii({"x": 0.5, "y": 0.5, "r": 0.4}, 1280, 1280, 40)
      == (512.0, 472.0))
check("a half-size window scales the margin too, or the zone would be wrong",
      gui.arena_radii({"x": 0.5, "y": 0.5, "r": 0.4}, 640, 1280, 40) == (256.0, 236.0))
check("a margin that swallows the arena draws no inner circle",
      gui.arena_radii({"x": 0.5, "y": 0.5, "r": 0.02}, 1280, 1280, 40)[1] is None)
check("no circle, nothing to draw",
      gui.arena_radii(None, 1280, 1280, 40) == (None, None))
check("margin 0: the zone sits on the wall itself",
      gui.arena_radii({"x": 0.5, "y": 0.5, "r": 0.4}, 1280, 1280, 0) == (512.0, 512.0))
check("the gui's default margin matches the controller's",
      gui.WALL_MARGIN_PX == A_WALL_DEFAULT, str(gui.WALL_MARGIN_PX))


# ---------------------------------------------------------------------------
print("\n12. pixels_per_cm: the scale measured in the gui")

# The number every px threshold in a protocol depends on. It is stored with
# the feeders because it was measured on the same picture: a source re-framed
# by 10 cm invalidates both at once.

check("a plain number survives", arena.validate_scale(9.6) == 9.6)
check("an int is fine too", arena.validate_scale(10) == 10.0)
check("rounded to 4 places", arena.validate_scale(9.60001234) == 9.6)
check("null is 'nobody measured'", arena.validate_scale(None) is None)

# Each of these produces a NUMBER rather than an error if nothing checks it,
# which is how a wrong scale reaches the metadata and is never noticed.
for bad, why in ((0, "zero"), (-4, "negative"), (float("inf"), "infinite"),
                 (float("nan"), "nan"), ("9.6", "a string"), (True, "a bool"),
                 (1e9, "absurdly large"), (0.0001, "a length typed in metres")):
    check("refuses %s" % why, raises(arena.validate_scale, bad) is not None,
          repr(bad))
check("the refusal says which unit", "CENTIMETRES" in (raises(arena.validate_scale, 1e9) or ""))

# The file: it round-trips, and a corrupt one costs only itself.
doc = arena.empty_doc()
arena.put_set(doc, "camera:cam0", [], [1280, 720], None, 12.5)
arena.save(ARENA_FILE, doc)
check("stored in the file", arena.load(ARENA_FILE)["sets"]["camera:cam0"]["pixels_per_cm"] == 12.5)
raw = json.load(open(ARENA_FILE, encoding="utf-8"))
raw["sets"]["camera:cam0"]["pixels_per_cm"] = "half an inch"
raw["sets"]["camera:cam0"]["points"] = [{"name": "feeder_1", "x": 0.2, "y": 0.8}]
with open(ARENA_FILE, "w", encoding="utf-8") as f:
    json.dump(raw, f)
loaded = arena.load(ARENA_FILE)["sets"]["camera:cam0"]
check("a corrupt scale is dropped, not fatal", loaded["pixels_per_cm"] is None)
check("...and costs only itself - the feeders survive",
      [p["name"] for p in loaded["points"]] == ["feeder_1"])

# The routes. Same guards as the feeders: it goes through the same PUT.
static_points.activate("camera", None, (1280, 720))
r = client.put("/static_keypoints", json={"pixels_per_cm": 9.6})
check("PUT the scale -> 200", r.status_code == 200, r.text)
check("GET reports it", client.get("/static_keypoints").json()["pixels_per_cm"] == 9.6)

r = client.put("/static_keypoints", json={"points": FEEDERS})
check("a feeder edit leaves the scale alone",
      r.status_code == 200 and r.json()["pixels_per_cm"] == 9.6, r.text)
r = client.put("/static_keypoints", json={"pixels_per_cm": 11.0})
check("a scale edit leaves the feeders alone",
      r.json()["points"] == FEEDERS and r.json()["pixels_per_cm"] == 11.0)

r = client.put("/static_keypoints", json={"pixels_per_cm": 0})
check("a zero scale -> 422, not a stored zero", r.status_code == 422, r.text)
check("...and the stored one is untouched",
      client.get("/static_keypoints").json()["pixels_per_cm"] == 11.0)

r = client.put("/static_keypoints", json={"pixels_per_cm": None})
check("explicit null forgets it", r.status_code == 200
      and r.json()["pixels_per_cm"] is None, r.text)
r = client.put("/static_keypoints", json={})
check("an empty body is still nothing to change -> 422", r.status_code == 422)

# Into the manifest, and from there into protocol_metadata.json.
client.put("/static_keypoints", json={"pixels_per_cm": 9.6})
sec = static_points.manifest_section()
check("the manifest section carries it", sec["pixels_per_cm"] == 9.6, str(sec))
check("...in source pixels, beside the size it is relative to",
      sec["source_size"] == [1280, 720])

# A scale with no feeders and no circle still belongs in the manifest: it
# describes the source, not the feeder set.
client.put("/static_keypoints", json={"points": []})
client.put("/static_keypoints", json={"circle": None})
check("no feeders are published without feeders",
      "static_keypoints" not in static_points.payload_fields(),
      str(static_points.payload_fields()))
sec = static_points.manifest_section()
check("...but a measured scale is still reported",
      sec is not None and sec["pixels_per_cm"] == 9.6, str(sec))

# The session document: measured beats the environment, which stays the answer
# for a rig that never measured.
#
# It is the SESSION's document and not the protocol's, because the scale is
# measured on the picture as it stands that day. The consequence is deliberate:
# the protocol's thresholds are fixed in pixels, so the same 40 px approach
# zone is a different number of centimetres after the camera moves, and nothing
# in protocol_metadata.json will say so.
sys.path.insert(0, REPO)
from recorder import metadata as md                          # noqa: E402

ident = {"protocol_id": "p", "arena_id": "a", "rat_id": "r",
         "experiment_id": "2026_10_07_session_1", "operator_id": "o"}
cam = {"width": 1280, "height": 720, "fps": 30}
trk = {"model_name": "best.pt", "yolo_conf": 0.3, "vis_min": 0.25}


def _scale(arena):
    return md.experiment_document(ident, trk, [], arena)["tracking_params"]        ["pixels_per_cm"]


from unittest.mock import patch

with patch.dict(os.environ, {"PIXELS_PER_CM": "4.2"}):
    check("a measured scale is recorded", _scale({"pixels_per_cm": 9.6}) == 9.6)
    check("a legacy environment value cannot replace a missing measurement",
          _scale({"pixels_per_cm": None}) is None)
    check("no arena -> null even with a legacy environment value",
          _scale(None) is None)
check("no measurement -> null", _scale(None) is None)
check("and the protocol does not carry it at all",
      "pixels_per_cm" not in md.protocol_document(
          ident, cam, {"pixels_per_cm": 9.6})["camera_params"])

# ---------------------------------------------------------------------------
print("\n13. no recording without a measured scale")

# The omission this prevents is unrecoverable: nothing in a recording says how
# big a pixel was, and by the time anyone notices, the camera has moved and
# remeasuring measures a different rig.

import state as _state                                       # noqa: E402

_state.capture_state.update(state="running", mode="camera")
_state.runtime["mode"] = "camera"
static_points.activate("camera", None, (1280, 720))
client.put("/static_keypoints", json={"pixels_per_cm": None})
r = client.post("/recording/start", json={})
check("unmeasured -> 409", r.status_code == 409, r.text[:120])
detail = r.json().get("detail", "")
check("...and says which button to press", "set meterage" in detail, detail)
check("...and why it cannot wait", "after the camera has moved" in detail)

# Measured: this guard stops refusing. (The start may still fail further in -
# there is no encoder here - but NOT on the scale, which is what is under
# test.)
client.put("/static_keypoints", json={"pixels_per_cm": 9.6})
r = client.post("/recording/start", json={})
check("measured -> the scale no longer refuses",
      "set meterage" not in r.text, r.text[:120])

# A scale is per source: moving to another one leaves the new source
# unmeasured, and recording is refused again rather than borrowing a number
# measured on a different picture.
static_points.activate("file", "/media/clip.mp4", (1920, 1080))
r = client.post("/recording/start", json={})
check("another source starts unmeasured again", r.status_code == 409
      and "set meterage" in r.json().get("detail", ""), r.text[:120])


print("\n14. the arena's own judging numbers")
# Section 13 left a recording open, and a PUT is refused while one is
# (the manifest takes the set in force at its start). Stub it closed, as
# the circle section does, rather than leaning on an encoder that is not
# here to stop it cleanly.
_real_status = state.sessions.status
state.sessions.status = lambda: {"recording": False}
# delta_angle, feeder_radius_px and wall_margin_px were .env variables read
# delta_angle, feeder_radius_px and wall_margin_px were once stored here, per
# source, beside the feeders. They are not any more.
#
# They belong to the authored protocol, and a per-source copy was a second
# place for the same fact to live: a rat judged with a 40 px approach zone was
# not doing the same task as one judged with 90, and nothing about that is a
# property of which camera is open. This section is what remains - that the
# storage is gone, that the route says so, and that an old file carrying the
# keys loses them quietly rather than taking the feeders down with it.

static_points.deactivate()
static_points.activate("camera", None, (1280, 720))
doc = client.get("/static_keypoints").json()
check("14a the document has no per-source settings block at all",
      "settings" not in doc, str(sorted(doc)))
# One number per threshold, because there is only one: what the adopted
# protocol fixes it at. A reader no longer has to know a precedence rule.
check("14b ...only what is in force, which is the protocol's",
      doc["settings_in_force"] == {"delta_angle": P_DELTA,
                                   "feeder_radius_px": P_RADIUS,
                                   "wall_margin_px": P_WALL},
      str(doc.get("settings_in_force")))

# THE HTTP ROUTE REFUSES THEM, with a sentence rather than pydantic's "extra
# fields not permitted" - somebody whose script breaks needs to know what to
# do instead. A page is one client: curl, an old build left open in a tab, and
# the next client somebody writes all reach the same route.
r = client.put("/static_keypoints", json={"settings": {"delta_angle": 35}})
check("14c the route refuses a threshold", r.status_code == 409, r.text[:80])
check("14c2 ...and names the one that was sent, not all three",
      "delta_angle" in r.text and "wall_margin_px" not in r.text, r.text[:160])
check("14c3 ...and says where they live now",
      "protocol" in r.text and "protocol_metadata.json" in r.text, r.text[:220])
check("14c4 ...and stored nothing", "settings" not in
      client.get("/static_keypoints").json())

# An empty dict is not an ATTEMPT to set anything, so it does not trip the
# threshold refusal - otherwise a client that always sends the key could never
# move a feeder. It lands on the older "nothing to change" guard instead.
r = client.put("/static_keypoints", json={"settings": {}})
check("14c5 an empty settings dict is not a threshold attempt",
      r.status_code == 422 and "nothing to change" in r.text, r.text[:140])

# Nothing writes them, so nothing validates them: shared/arena.py has no
# TUNABLE, no validate_tunable and no validate_tunables left to call.
_left = [n for n in ("TUNABLE", "validate_tunable", "validate_tunables")
         if hasattr(arena, n)]
check("14d the arena module has no threshold machinery left",
      _left == [], str(_left))
check("14e ...and put_set takes no tunables",
      "tunables" not in arena.put_set.__code__.co_varnames,
      str(arena.put_set.__code__.co_varnames))

# An arena file written by an older server still has the three keys in it.
# They are DROPPED on load rather than rejected: the file is a record of
# feeders and a scale, and a stale key in it is not a reason to lose those.
_old = {"schema": arena.SCHEMA, "sets": {"camera:cam0": {
    "source_size": [1280, 720], "updated_utc": "2026-01-01T00:00:00Z",
    "points": [{"name": "feeder_1", "x": 0.25, "y": 0.75}],
    "circle": {"x": 0.5, "y": 0.5, "r": 0.4}, "pixels_per_cm": 9.6,
    "delta_angle": 35.0, "feeder_radius_px": 120.0, "wall_margin_px": 55.0}}}
_oldpath = os.path.join(TMP, "legacy_arena.json")
with open(_oldpath, "w", encoding="utf-8") as _f:
    json.dump(_old, _f)
_loaded = arena.load(_oldpath)["sets"]["camera:cam0"]
check("14f an old file's feeders, circle and scale all survive",
      (len(_loaded["points"]), _loaded["pixels_per_cm"],
       _loaded["circle"]["r"]) == (1, 9.6, 0.4), str(_loaded))
_stale = [n for n in ("delta_angle", "feeder_radius_px", "wall_margin_px")
          if n in _loaded]
check("14g ...and its thresholds are dropped, not carried forward",
      _stale == [], str(_stale))
check("14h the keys that remain are exactly the five a source owns",
      sorted(_loaded) == ["circle", "pixels_per_cm", "points", "source_size",
                          "updated_utc"], str(sorted(_loaded)))

# Per source, like everything else in this file - and the feeders still are.
# One on the camera, so there is something to travel; the approach zone is
# published WITH the feeders, because a zone around a feeder means nothing
# without one.
client.put("/static_keypoints", json={"points": [
    {"name": "feeder_1", "x": 0.2, "y": 0.8}]})
check("14i the radius rides with them, at the protocol's value",
      static_points.payload_fields().get("feeder_radius_px") == P_RADIUS,
      str(static_points.payload_fields()))
static_points.activate("file", "/media/other.mp4", (1920, 1080))
check("14t another source has its own feeders",
      client.get("/static_keypoints").json()["points"] == [],
      str(client.get("/static_keypoints").json()["points"]))
static_points.activate("camera", None, (1280, 720))
_names = [p["name"] for p in client.get("/static_keypoints").json()["points"]]
check("14u ...and the camera's survived the trip",
      _names == ["feeder_1"], str(_names))


sec = static_points.manifest_section()
check("14v the manifest carries what was IN FORCE, not the file's values",
      sec["settings"]["delta_angle"] == P_DELTA,
      str(sec.get("settings")))
check("14w ...and the radius in force",
      sec["feeder_radius_px"] == P_RADIUS,
      repr(sec["feeder_radius_px"]))

from recorder import metadata                                 # noqa: E402
protocol = metadata.protocol_document(
    {"protocol_id": "p", "arena_id": "a"},
    {"width": 1280, "height": 720, "fps": 30}, sec)
check("14x the protocol document reports what was applied",
      protocol["thresholds"]["delta_correct_angle_deg"] == P_DELTA,
      repr(protocol["thresholds"]["delta_correct_angle_deg"]))
check("14y ...and falls back to .env for one it has not set",
      protocol["thresholds"]["wall_margin_px"] is not None)
state.sessions.status = _real_status


# ============================== 15. the protocol is what the rig judges with
#
# The three numbers belong to the authored protocol, and "belong" has to mean
# something at runtime or it is only a label on a readout. The precedence is
#
#     the protocol  ->  this arena's own  ->  this server's .env
#
# resolved in exactly one place, static_points.in_force, so the frame header
# the controller judges from, the manifest, and the gui's panel cannot end up
# describing three different approach zones.
print("\n15. the authored protocol outranks the arena and .env")
def protocols_threshold(doc):
    """The approach zone a loader answer carries, for the checks below."""
    return ((doc or {}).get("protocol") or {}).get("thresholds", {}).get(
        "feeder_radius_approach_px")


import protocol_state                                         # noqa: E402

_real_adopted = protocol_state.adopted


def _pretend(thresholds, found=True):
    """Make the rig believe it has adopted a protocol fixing these."""
    protocol_state.adopted = lambda: {
        "found": found, "where": "test", "reason": "" if found else "none here",
        "faults": [], "protocol": {"thresholds": dict(thresholds)}}
    static_points.republish()


# This arena HAS set its own numbers (section 14 left delta at 35), and .env
# has its own again. Both must lose.
_pretend({"delta_correct_angle_deg": 25, "feeder_radius_approach_px": 44,
          "wall_margin_px": 55})
check("15a the protocol beats the arena's own setting",
      static_points.in_force("delta_angle") == 25,
      repr(static_points.in_force("delta_angle")))
check("15b ...and beats .env",
      static_points.in_force("wall_margin_px") == 55,
      repr(static_points.in_force("wall_margin_px")))
check("15c ...for the feeder zone too",
      static_points.in_force("feeder_radius_px") == 44,
      repr(static_points.in_force("feeder_radius_px")))

# The point of all of it: the controller never reads a protocol. It reads the
# frame header, so this is where a protocol becomes a verdict.
pub = static_points.payload_fields()
check("15d the frame header carries the protocol's numbers",
      (pub.get("delta_angle"), pub.get("wall_margin_px")) == (25, 55),
      str(pub))
check("15e ...including the feeder zone, which rides with the feeders",
      pub.get("feeder_radius_px") == 44, str(pub.get("feeder_radius_px")))

# And the manifest records what was APPLIED, which is now the protocol's.
sec = static_points.manifest_section()
check("15f the manifest records the number actually applied",
      sec["feeder_radius_px"] == 44, repr(sec["feeder_radius_px"]))

# Per key, and with NOTHING underneath. A protocol that fixes only the angle
# leaves the other two unset - not on the arena file (which still holds 120
# and 55 from section 14) and not on .env. There is no lower layer: these
# three say what the experiment counts as correct, and a rig that was told
# only one of them knows only one of them.
_pretend({"delta_correct_angle_deg": 25})
check("15g what the protocol did not state is not in force at all",
      (static_points.in_force("delta_angle"),
       static_points.in_force("wall_margin_px"),
       static_points.in_force("feeder_radius_px"))
      == (25, None, None),
      repr((static_points.in_force("delta_angle"),
            static_points.in_force("wall_margin_px"),
            static_points.in_force("feeder_radius_px"))))

# Zero is a RULE a protocol is entitled to state - "nothing is ever at a
# feeder" - and must not be read as silence and replaced by .env.
_pretend({"feeder_radius_approach_px": 0})
check("15h a protocol may fix a threshold at zero",
      static_points.in_force("feeder_radius_px") == 0,
      repr(static_points.in_force("feeder_radius_px")))

# Nonsense in an authored file does not become a judging number.
for junk in (None, "forty", True, [], {}):
    _pretend({"delta_correct_angle_deg": junk})
    check("15i ignored, not applied: %-8r" % (junk,),
          static_points.in_force("delta_angle") is None,
          repr(static_points.in_force("delta_angle")))

# No protocol read -> the older behaviour exactly. This is a real state, not a
# failure: a rig being brought up, a bucket that will not answer.
_pretend({}, found=False)
check("15j with no protocol, NOTHING is in force - not the arena file",
      (static_points.in_force("delta_angle"),
       static_points.in_force("wall_margin_px")) == (None, None),
      repr((static_points.in_force("delta_angle"),
            static_points.in_force("wall_margin_px"))))
check("15k ...and not .env either",
      static_points.in_force("feeder_radius_px") is None,
      repr(static_points.in_force("feeder_radius_px")))
# ...which is why the rig refuses to record in this state. The judging
# thresholds are the experiment's definition, and a session recorded without
# them would sit in the archive indistinguishable from a pinned one.
_real_rec = state.sessions.status
state.sessions.status = lambda: {"recording": False}
try:
    r = client.post("/recording/start", json={"name": "unpinned"})
    check("15k2 and recording is refused outright", r.status_code == 409,
          r.text[:120])
    check("15k3 ...saying so in those terms",
          "no protocol is in force" in r.text, r.text[:160])
finally:
    state.sessions.status = _real_rec

protocol_state.adopted = _real_adopted
static_points.republish()


# -------------------------------- 15b. adopted on "set experiment", and only
#
# The one moment the authored file is read. Not on a timer - see 15c for why
# that is a correctness property and not a saving.
print("\n15b. setting the identity re-reads the protocol")
_seen = []
_real_refresh = protocol_state.refresh


def _spy(log=None):
    _seen.append(True)
    return {"found": False, "reason": "spy", "faults": [], "protocol": None,
            "where": ""}


protocol_state.refresh = _spy
_real_status2 = state.sessions.status
state.sessions.status = lambda: {"recording": False}
try:
    r = client.put("/identity", json={"protocol_id": "some_other_protocol"})
    check("15l the identity was accepted", r.status_code == 200, r.text[:140])
    check("15m ...and the protocol was re-read on the spot",
          _seen == [True], str(_seen))
    # Every set, not only the ones that moved an id. This call IS the
    # operator saying "the experiment is now this", and it is the one moment
    # at which re-reading the authored file is both wanted and safe.
    _seen.clear()
    client.put("/identity", json={"operator_id": "someone_else"})
    check("15n ...on every set experiment, not only on an id change",
          _seen == [True], str(_seen))
finally:
    protocol_state.refresh = _real_refresh
    state.sessions.status = _real_status2

# ...and never while recording, because the call that adopts is itself
# refused then. That is what pins the thresholds for the length of a run,
# with no separate pinning step to remember.
state.sessions.status = lambda: {"recording": True}
try:
    r = client.put("/identity", json={"protocol_id": "mid_run_change"})
    check("15n2 the identity cannot be set mid-recording", r.status_code == 409,
          r.text[:100])
finally:
    state.sessions.status = _real_status2


# ------------------------- 15c. adoption is sticky: no timer, no quiet drift
#
# The frame header is a PRECOMPUTED dict, rebuilt only when something asks.
# If the protocol were re-read on a timer, manifest_section and the gui panel
# - which resolve in_force live - would move while the header the controller
# is judging from stayed put. The manifest is written from manifest_section
# at recording start, so it would record a threshold the recording was never
# judged with: a manifest that disagrees with its own run.
print("\n15c. an edited protocol does not reach the rig until it is adopted")
_reads = []
_answer = {"doc": {"found": True, "where": "test", "reason": "", "faults": [],
                   "protocol": {"thresholds":
                                {"feeder_radius_approach_px": 44}}}}
_real_load = protocol_state._load
protocol_state._load = lambda a, p: (_reads.append((a, p)) or _answer["doc"])
_real_ident = None
try:
    protocol_state._adopted.update(key=None, doc=None)
    protocol_state._lookup.update(key=None, at=0.0, doc=None)
    protocol_state.refresh()
    check("15r adopting reads once", len(_reads) == 1, str(_reads))
    check("15s and the rig judges with it",
          static_points.in_force("feeder_radius_px") == 44,
          repr(static_points.in_force("feeder_radius_px")))

    # Somebody edits the file in the bucket. Nothing should move.
    _answer["doc"] = {"found": True, "where": "test", "reason": "",
                      "faults": [], "protocol": {"thresholds":
                                                 {"feeder_radius_approach_px":
                                                  999}}}
    for _ in range(5):
        static_points.in_force("feeder_radius_px")
    check("15t an edited file is not re-read behind the rig's back",
          len(_reads) == 1, str(_reads))
    check("15u ...so the number in force has not moved",
          static_points.in_force("feeder_radius_px") == 44,
          repr(static_points.in_force("feeder_radius_px")))

    # The three places that report a threshold must agree, always. This is
    # the property the timer would have broken.
    static_points.republish()
    check("15v header, manifest and panel agree",
          (static_points.payload_fields().get("feeder_radius_px"),
           static_points.manifest_section()["feeder_radius_px"],
           static_points.document()["settings_in_force"]["feeder_radius_px"])
          == (44, 44, 44),
          str((static_points.payload_fields().get("feeder_radius_px"),
               static_points.manifest_section()["feeder_radius_px"],
               static_points.document()["settings_in_force"]
               ["feeder_radius_px"])))

    # The panel asking about the pair in force gets the ADOPTED document, not
    # a fresh look at the bucket: it must show what the verdicts are being
    # made with, which is a different claim from what the file says now.
    key = protocol_state.adopted_key()
    before = len(_reads)
    shown = protocol_state.result(*key)
    check("15w the panel is shown what is in force, not what the file says",
          protocols_threshold(shown) == 44, repr(protocols_threshold(shown)))
    check("15x ...and that costs no read at all", len(_reads) == before,
          str(_reads))

    # Set experiment again -> the edit is adopted, deliberately.
    protocol_state.refresh()
    check("15y setting the experiment again adopts the edit",
          static_points.in_force("feeder_radius_px") == 999,
          repr(static_points.in_force("feeder_radius_px")))
finally:
    protocol_state._load = _real_load
    protocol_state._adopted.update(key=None, doc=None)
    protocol_state._lookup.update(key=None, at=0.0, doc=None)
    static_points.republish()

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILED else 0)
