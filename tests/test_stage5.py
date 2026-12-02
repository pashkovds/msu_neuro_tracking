"""Stage 5: retrieval queries, export, the CLI, and the API.

Runs against an in-memory bucket (stage4_fixture.FakeS3) and real Parquet
chunks, without importing the capture server (and so without torch).

    python tests/test_stage5.py
"""

import hashlib
import io
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, REPO, os.path.join(REPO, "shared")]

import stage5_world                                        # noqa: E402
from stage5_fixture import NS, client_error                # noqa: E402

W = stage5_world.build()

from recorder.layout import archive_key             # noqa: E402


def a1_key(*parts):
    """An object key of the world's openfield session_1, derived rather than
    written out: the point of these checks is which object was fetched, not
    what the key scheme spells it as this month."""
    return archive_key(stage5_world.IDENTITY_A,
                              "recording_00001_2026.09.15_10.00", *parts)

from fastapi.testclient import TestClient                  # noqa: E402

from data_retrieval_api.app import Service, create_app                    # noqa: E402
from recorder import catalog as cat                        # noqa: E402
from recorder import cli                                   # noqa: E402
from recorder import parquet_io as pqio                    # noqa: E402
from s3_routines import publish as pub                        # noqa: E402
from recorder import retrieval as rt                       # noqa: E402
from recorder.export import run_export                     # noqa: E402
from s3_routines.s3_store import ObjectStore                  # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def raises(fn, exc_type):
    try:
        fn()
    except exc_type as e:
        return e
    except Exception as e:                                  # noqa: BLE001
        return e
    return None


catalog, fake, store = W["catalog"], W["fake"], W["store"]
OPEN = {"experiment_id": "experiment_openfield", "recorder_id": "rig-a"}


def gets(prefix=""):
    return [k for op, k in fake.calls if op == "get" and k.startswith(prefix)]


def get_bytes_since(mark):
    return sum(len(fake.objects[k]["body"]) for op, k in fake.calls[mark:]
               if op == "get" and k in fake.objects)


# ─────────────────────────────────────────────────────────────── catalog
print("\n1. the catalog opened read-only")
e = raises(lambda: cat.Catalog(record_dir=os.path.join(W["tmp"], "nowhere"),
                               readonly=True), cat.CatalogMissing)
check("a missing catalog is an error naming the path",
      isinstance(e, cat.CatalogMissing) and "nowhere" in str(e), str(e))
check("...and does not create one",
      not os.path.exists(os.path.join(W["tmp"], "nowhere")))
ro = cat.Catalog(record_dir=W["root_b"], readonly=True)
check("reads the same recordings", len(rt.load_snapshot(ro)["recordings"]) == 6)
e = raises(lambda: cat.start_sync(ro), Exception)
check("cannot write", e is not None and "readonly" in str(e).lower().replace(" ", ""),
      str(e)[:80])

stop = threading.Event()
errors = []


def writer():
    w = cat.Catalog(record_dir=W["root_b"])
    n = 0
    while not stop.is_set():
        sid = cat.start_sync(w, trigger="test")
        cat.finish_sync(w, sid, "ok", {"pointers": n})
        n += 1
    w.dispose()


def reader():
    try:
        for _ in range(40):
            rt.load_snapshot(ro)
            cat.sync_status(ro)
    except Exception as e:                                  # noqa: BLE001
        errors.append(repr(e))


t = threading.Thread(target=writer)
t.start()
readers = [threading.Thread(target=reader) for _ in range(3)]
[r.start() for r in readers]
[r.join() for r in readers]
stop.set()
t.join()
check("reads succeed while another connection writes", not errors, str(errors[:1]))
with catalog.session() as s:                   # drop the writer's rows again
    s.query(cat.CatalogSync).delete()
ro.dispose()

# ─────────────────────────────────────────────────────────────── cascade
print("\n2. every field offers exactly what is present for the fields above it")
snap = rt.load_snapshot(catalog)
recs = snap["recordings"]

# an independent answer, straight from SQLite, to compare the cascade against.
# The levels are the archive tree of s3_layout.md, with the rig on top:
#   rig -> arena -> protocol -> rat -> date -> session -> recording
db = sqlite3.connect(W["catalog_path"])
raw = db.execute("""select r.recorder_id, substr(r.started_at,1,10),
                    coalesce(r.arena_id,''), coalesce(r.protocol_id,''),
                    coalesce(r.rat_id,''), coalesce(r.session_id,''),
                    e.experiment_id, r.recording_id from recordings r
                    join experiments e on e.id = r.experiment_pk""").fetchall()
db.close()
RIG, DATE, ARENA, PROTO, RAT, SESS, EXP, REV = range(8)


def skey(r):
    """`retrieval.session_key`, re-derived here rather than imported - the
    point is to check the cascade against an independent answer."""
    if r[ARENA] and r[PROTO] and r[RAT] and r[SESS]:
        return "/".join((r[ARENA], r[PROTO], r[RAT], r[SESS]))
    return f"experiment:{r[EXP]}"


rigs = sorted({r[RIG] for r in raw})
dates = sorted({r[DATE] for r in raw})
arenas = sorted({r[ARENA] for r in raw if r[ARENA]})
protocols = sorted({r[PROTO] for r in raw if r[PROTO]})
rats = sorted({r[RAT] for r in raw if r[RAT]})
check("rigs", rt.options(recs)["rigs"] == rigs, str(rigs))
# Every recording carries the ids now - a recording cannot start without them -
# so what the cascade is exercised on is variety ACROSS them rather than the
# presence or absence of them: more than one arena, protocol and rat, so
# narrowing on any level actually excludes something.
check("every recording has the archive ids",
      not [r for r in raw if not r[ARENA]],
      f"{sum(1 for r in raw if r[ARENA])} of {len(raw)} with ids")
check("...and there is more than one of each to narrow by",
      len(arenas) > 1 and len(protocols) > 1 and len(rats) > 1,
      f"{arenas} / {protocols} / {rats}")

mismatch = []
for rig in [None] + rigs:
    for arena in [None] + arenas:
        for proto in [None] + protocols:
            for rat in [None] + rats:
                for dfrom in [None] + dates:
                    for dto in [None] + dates:
                        rows = [r for r in raw
                                if (rig is None or r[RIG] == rig)
                                and (arena is None or r[ARENA] == arena)
                                and (proto is None or r[PROTO] == proto)
                                and (rat is None or r[RAT] == rat)
                                and (dfrom is None or r[DATE] >= dfrom)
                                and (dto is None or r[DATE] <= dto)]
                        o = rt.options(recs, rig, arena, proto, rat, dfrom, dto)
                        if {s["session_key"] for s in o["sessions"]} != \
                                {skey(r) for r in rows}:
                            mismatch.append(("sessions", rig, arena, proto, rat,
                                             dfrom, dto))
                        for key in {skey(r) for r in rows}:
                            oo = rt.options(recs, rig, arena, proto, rat, dfrom,
                                            dto, key)
                            want = sorted((r[RIG], r[REV]) for r in rows
                                          if skey(r) == key)
                            got = sorted((r["recorder_id"], r["recording_id"])
                                         for r in oo["recordings"])
                            if want != got:
                                mismatch.append(("recordings", key))
                        # each level offers what the levels ABOVE it allow,
                        # never what its own selection narrowed to
                        above = [r for r in raw if (rig is None or r[RIG] == rig)]
                        if o["arenas"] != sorted({r[ARENA] for r in above if r[ARENA]}):
                            mismatch.append(("arenas", rig))
                        by_arena = [r for r in above
                                    if arena is None or r[ARENA] == arena]
                        if o["protocols"] != sorted({r[PROTO] for r in by_arena
                                                     if r[PROTO]}):
                            mismatch.append(("protocols", rig, arena))
                        by_proto = [r for r in by_arena
                                    if proto is None or r[PROTO] == proto]
                        if o["rats"] != sorted({r[RAT] for r in by_proto if r[RAT]}):
                            mismatch.append(("rats", rig, arena, proto))
check("sessions / arenas / protocols / rats / recordings match SQLite for every "
      "combination", not mismatch, str(mismatch[:3]))

o = rt.options(recs, rig="rig-a")
check("rig-a narrows to its own sessions",
      [s["session_id"] for s in o["sessions"]] ==
      ["2026_09_17_session_2", "2026_09_15_session_1"],
      str([s["session_id"] for s in o["sessions"]]))
o = rt.options(recs, session="open_field/angle_navigation/KK3/2026_09_15_session_1")
check("one recording id, two rigs: both are listed under the session",
      sorted(r["recorder_id"] for r in o["recordings"]) == ["rig-a", "rig-b"],
      str(sorted((r["recorder_id"], r["recording_id"]) for r in o["recordings"])))

# A session is keyed by its archive path, not by its session id: that id
# restarts at _session_1 for every animal, so two rats recorded on the same day
# both own a 2026_09_16_session_1 and only the path separates them.
all_sessions = rt.options(recs)["sessions"]
check("every session is keyed by its archive path",
      not [s for s in all_sessions if s["session_key"].startswith("experiment:")],
      str([s["session_key"] for s in all_sessions]))
check("...and narrowing to one arena drops the other's sessions",
      {s["session_key"] for s in rt.options(recs, arena="open_field")["sessions"]}
      < {s["session_key"] for s in all_sessions},
      str(sorted(s["session_key"] for s in
                 rt.options(recs, arena="open_field")["sessions"])))
check("...and every session carries the ids it was filed under",
      all(s["arena_id"] and s["protocol_id"] and s["rat_id"]
          for s in all_sessions),
      str([(s["arena_id"], s["protocol_id"], s["rat_id"])
           for s in all_sessions]))

print("\n3. which recordings can be requested")
by = {(r["recorder_id"], r["recording_id"]): r for r in recs}
check("COMPLETE, learned from the bucket: yes",
      by[("rig-a", "recording_00001_2026.09.15_10.00")]["retrievable"])
check("LOCAL_ONLY with its folder: yes, marked local",
      by[("rig-b", "recording_00001_2026.09.15_10.00")]["marker"] == "local")
gone = by[("rig-b", "recording_00001_2026.09.16_08.00")]
check("LOCAL_ONLY whose folder is gone: no, and says so",
      not gone["retrievable"] and "folder is gone" in gone["reason"])
up = by[("rig-b", "recording_00002_2026.09.16_09.00")]
check("UPLOADING: listed, not requestable",
      not up["retrievable"] and up["marker"] == "in progress", up["reason"])
failed = by[("rig-b", "recording_00003_2026.09.16_10.00")]
check("FAILED: listed with its last error",
      not failed["retrievable"] and "InvalidAccessKeyId" in failed["reason"])

# ─────────────────────────────────────────────────────────────────── plan
print("\n4. plan: the window selects only overlapping objects; S8 errors")
p = rt.plan(catalog, dict(OPEN, kinds=["video", "frames", "keypoints"],
                          from_ns=30 * NS, to_ns=90 * NS))
check("a window from 00:00:30 to 00:01:30 picks parts 0 and 1 only",
      sorted({i["part_index"] for i in p["items"]}) == [0, 1]
      and len(p["items"]) == 6, str([(i["kind"], i["part_index"]) for i in p["items"]]))
check("synced recording: every object comes from the bucket",
      p["objects_bucket"] == 6 and p["objects_local"] == 0)
check("the estimate is the sum of the manifest sizes",
      p["bytes_total"] == sum(i["size_bytes"] for i in p["items"]))
pl = rt.plan(catalog, {"experiment_id": "experiment_openfield", "recorder_id": "rig-b"})
check("LOCAL_ONLY recording: from local disk", pl["objects_local"] == pl["objects_total"] > 0)

cases = [
    ("ambiguous recording id without a rig -> 422",
     {"experiment_id": "experiment_openfield",
      "recording_id": "recording_00001_2026.09.15_10.00"}, rt.InvalidRequest),
    ("window ends before it starts -> 422", dict(OPEN, from_ns=60 * NS, to_ns=30 * NS),
     rt.InvalidRequest),
    ("negative start -> 422", dict(OPEN, from_ns=-1, to_ns=30 * NS), rt.InvalidRequest),
    ("window outside the recording -> 422",
     dict(OPEN, from_ns=500 * NS, to_ns=600 * NS), rt.InvalidRequest),
    ("unknown kind -> 422", dict(OPEN, kinds=["audio"]), rt.InvalidRequest),
    ("unknown format -> 422", dict(OPEN, format="xlsx"), rt.InvalidRequest),
    ("unknown experiment -> 404", {"experiment_id": "experiment_nope"}, rt.NotFound),
    ("unknown camera -> 404", dict(OPEN, camera_id="cam9"), rt.NotFound),
    ("unknown recording -> 404", dict(OPEN, recording_id="recording_00009_x"), rt.NotFound),
    ("UPLOADING recording -> 409",
     {"experiment_id": "experiment_mazes", "recording_id": "recording_00002_2026.09.16_09.00"},
     rt.NotRetrievable),
    ("FAILED recording -> 409",
     {"experiment_id": "experiment_mazes", "recording_id": "recording_00003_2026.09.16_10.00"},
     rt.NotRetrievable),
    ("LOCAL_ONLY with the folder gone -> 409",
     {"experiment_id": "experiment_mazes", "recording_id": "recording_00001_2026.09.16_08.00"},
     rt.NotRetrievable),
    ("an experiment with nothing published -> 409",
     {"experiment_id": "experiment_mazes"}, rt.NotRetrievable),
]
for label, sel, exc in cases:
    e = raises(lambda: rt.plan(catalog, sel), rt.RetrievalError)
    check(label, type(e) is exc, f"{type(e).__name__}: {getattr(e, 'detail', e)}"[:110])

check("hh:mm:ss parsing", rt.parse_hms("1:02:03.5") == 3723 * NS + NS // 2
      and rt.parse_hms("02:03") == 123 * NS and rt.parse_hms("90") == 90 * NS)
check("hh:mm:ss formatting", rt.fmt_hms(3723 * NS + NS // 2) == "01:02:03.500")

# ───────────────────────────────────────────────────────────────── export
print("\n5. export from the bucket: only what the window needs, trimmed, described")
OUT = os.path.join(W["tmp"], "exports")
mark = len(fake.calls)
sel = dict(OPEN, kinds=["video", "frames", "keypoints"], from_ns=30 * NS,
           to_ns=90 * NS, format="parquet")
res = run_export(catalog, sel, out_root=OUT, store=store, log=lambda m: None)
fetched = [k for op, k in fake.calls[mark:] if op == "get"]
check("GETs only the six overlapping objects",
      len(fetched) == 6 and not any("00002" in k for k in fetched), str(len(fetched)))
check("the estimate equals the bytes actually transferred",
      get_bytes_since(mark) == p["bytes_total"],
      f"{get_bytes_since(mark)} vs {p['bytes_total']}")
check("folder names the rig, recording and window",
      res["path"].replace(os.sep, "/").endswith(
          "experiment_openfield/rig-a/recording_00001_2026.09.15_10.00/cam0_000030-000130"),
      res["path"])
kp = pqio.read_chunk(os.path.join(res["path"], "keypoints.parquet"))
fr = pqio.read_chunk(os.path.join(res["path"], "frames.parquet"))
times = kp.column("capture_rel_ns").to_pylist()
check("keypoints trimmed to [30 s, 90 s)", min(times) == 30 * NS
      and max(times) < 90 * NS and len(times) == 300, f"{len(times)} rows")
check("frames trimmed the same way", fr.num_rows == 300)
check("rows sorted by capture time", times == sorted(times))
nulls = [r for r in kp.to_pylist() if r["detection_status"] == "no_detection"]
check("no-detection rows kept, coordinates null (never 0)",
      nulls and all(all(v is None for v in r["x"]) for r in nulls))
check("parquet metadata names the keypoints",
      json.loads(kp.schema.metadata[b"keypoint_names"]) == ["nose", "tail"])
doc = json.load(open(os.path.join(res["path"], "export.json"), encoding="utf-8"))
ok = all(hashlib.sha256(open(os.path.join(res["path"], f["path"]), "rb").read())
         .hexdigest() == f["sha256"] for f in doc["files"])
check("export.json hashes match every file", ok and len(doc["files"]) == 4)
check("video parts are whole and byte-identical to the archive",
      all(hashlib.sha256(open(os.path.join(res["path"], f["path"]), "rb").read())
          .hexdigest() == f["sha256"] and f["kind"] == "video"
          for f in doc["files"] if f["path"].startswith("video/")))
check("no staging left behind", not os.path.exists(os.path.join(res["path"], ".sources")))

print("\n6. csv")
res_csv = run_export(catalog, dict(sel, kinds=["keypoints"], format="csv"),
                     out_root=OUT, store=store, log=lambda m: None)
lines = open(os.path.join(res_csv["path"], "keypoints.csv"), encoding="utf-8").read().splitlines()
head = lines[0].split(",")
check("one column per keypoint coordinate", "nose_x" in head and "tail_valid" in head)
nd = next(l for l in lines[1:] if ",no_detection," in l).split(",")
check("a missing coordinate is an empty cell, not 0",
      nd[head.index("nose_x")] == "" and nd[head.index("tail_y")] == "")
row = next(l for l in lines[1:] if ",detected," in l).split(",")
check("float32 printed at its own precision", row[head.index("nose_confidence")] == "0.9",
      row[head.index("nose_confidence")])

print("\n7. an outage mid-export: 503, then the rerun resumes")
OUT2 = os.path.join(W["tmp"], "exports2")
big = dict(OPEN, kinds=["video", "keypoints"])
v1 = a1_key("cameras", "cam0", "video", "vid_00001.mp4")
fake.fail_on[("get", v1)] = lambda: client_error("SlowDown", 503, "GetObject")
e = raises(lambda: run_export(catalog, big, out_root=OUT2, store=store,
                              log=lambda m: None), rt.RetrievalError)
check("the failure is ArchiveUnavailable (503), not an empty success",
      isinstance(e, rt.ArchiveUnavailable), repr(e)[:100])
del fake.fail_on[("get", v1)]
mark = len(fake.calls)
res2 = run_export(catalog, big, out_root=OUT2, store=store, log=lambda m: None)
again = [k for op, k in fake.calls[mark:] if op == "get"]
check("the rerun does not fetch the part that already finished",
      not any(k.endswith("vid_00000.mp4") for k in again) and res2["resumed"] >= 1,
      f"resumed={res2['resumed']}")
check("no .part file left", not any(n.endswith(".part") for _, _, fs in os.walk(OUT2)
                                    for n in fs))

print("\n8. archive inconsistency is not a quiet empty result")
k2 = v1.replace("vid_00001", "vid_00002")
saved = fake.objects.pop(k2)
e = raises(lambda: run_export(catalog, dict(OPEN, kinds=["video"], from_ns=150 * NS,
                                            to_ns=160 * NS),
                              out_root=os.path.join(W["tmp"], "x3"), store=store,
                              log=lambda m: None), rt.RetrievalError)
check("a missing object -> ArchiveInconsistent (500)",
      isinstance(e, rt.ArchiveInconsistent), repr(e)[:100])
fake.objects[k2] = dict(saved, body=saved["body"][:-1] + b"X")
e = raises(lambda: run_export(catalog, dict(OPEN, kinds=["video"], from_ns=150 * NS,
                                            to_ns=160 * NS),
                              out_root=os.path.join(W["tmp"], "x4"), store=store,
                              log=lambda m: None), rt.RetrievalError)
check("changed bytes -> ArchiveInconsistent, file not kept",
      isinstance(e, rt.ArchiveInconsistent)
      and not any(n.startswith("vid_00002") for _, _, fs in
                  os.walk(os.path.join(W["tmp"], "x4")) for n in fs), repr(e)[:100])
fake.objects[k2] = saved

# ───────────────────────────────────────────────────────────────────── api
print("\n9. API: health, listing, detail, parts, playback")


class Signer:
    def generate_presigned_url(self, op, Params, ExpiresIn):
        return (f"https://public.example/{Params['Bucket']}/{Params['Key']}"
                f"?X-Amz-Expires={ExpiresIn}&X-Amz-Signature=deadbeef")


svc = Service(catalog=catalog, store=store, export_dir=os.path.join(W["tmp"], "api-exports"),
              presign_client=Signer(), log=lambda m: None)
client = TestClient(create_app(svc))
check("/health/live", client.get("/health/live").json() == {"status": "ok"})
r = client.get("/health/ready").json()
check("/health/ready checks the catalog and the bucket",
      r["ready"] and r["catalog"]["ok"] and r["archive"]["ok"], str(r)[:100])
seen, cursor = [], None
for _ in range(10):
    page = client.get("/api/v1/experiments", params={"limit": 1, "cursor": cursor}).json()
    seen += [i["experiment_id"] for i in page["items"]]
    cursor = page["next_cursor"]
    if not cursor:
        break
check("cursor pagination walks every experiment exactly once",
      sorted(seen) == ["experiment_mazes", "experiment_openfield", "experiment_social"],
      str(seen))
check("filter by rig", [i["experiment_id"] for i in client.get(
    "/api/v1/experiments", params={"recorder_id": "rig-a"}).json()["items"]]
      == ["experiment_social", "experiment_openfield"])
mark = len(fake.calls)
client.get("/api/v1/experiments/experiment_openfield", params={"recorder_id": "rig-a"})
client.get("/api/v1/experiments/experiment_openfield/parts", params={"recorder_id": "rig-a"})
client.get("/api/v1/experiments")
check("opening an experiment and listing its parts touches the bucket not at all",
      fake.calls[mark:] == [], str(fake.calls[mark:][:3]))
check("unknown experiment -> 404",
      client.get("/api/v1/experiments/experiment_nope").status_code == 404)
d = client.get("/api/v1/experiments/experiment_mazes").json()
check("nothing published: 200 with the reason, recordings still listed",
      d["published_recording"] is None and len(d["recordings"]) == 3 and d["reason"])
check("asking for an unpublished recording by id -> 409", client.get(
    "/api/v1/experiments/experiment_mazes",
    params={"recording_id": "recording_00002_2026.09.16_09.00"}).status_code == 409)
parts = client.get("/api/v1/experiments/experiment_openfield/parts",
                   params={"recorder_id": "rig-a"}).json()
check("parts: ordered, int64 as strings",
      [x["part_index"] for x in parts["parts"]] == [0, 1, 2]
      and parts["parts"][1]["start_ns"] == str(60 * NS))
pid = parts["parts"][1]["part_id"]
pb = client.get(f"/api/v1/experiments/experiment_openfield/parts/{pid}/playback",
                params={"recorder_id": "rig-a"})
check("playback: a signed URL for exactly that part",
      pb.status_code == 200 and pb.json()["url"].split("?")[0].endswith("vid_00001.mp4")
      and pb.json()["start_ns"] == str(60 * NS), str(pb.json())[:80])
local_parts = client.get("/api/v1/experiments/experiment_openfield/parts",
                         params={"recorder_id": "rig-b"}).json()["parts"]
other = local_parts[0]["part_id"]
check("a part id from another recording -> 404 (ownership checked)", client.get(
    f"/api/v1/experiments/experiment_openfield/parts/{other}/playback",
    params={"recorder_id": "rig-a"}).status_code == 404)
lpb = client.get(f"/api/v1/experiments/experiment_openfield/parts/{other}/playback",
                 params={"recorder_id": "rig-b"})
check("a LOCAL_ONLY part plays from this machine's disk, not a signed URL (Stage 6)",
      lpb.status_code == 200 and lpb.json()["source"] == "local"
      and lpb.json()["url"].startswith("/api/v1/") and lpb.json()["expires_at"] is None,
      str(lpb.json())[:120])
check("the API takes no bucket/key parameters",
      not any(p.name in ("bucket", "key") for route in create_app(svc).routes
              for p in getattr(getattr(route, "dependant", None), "query_params", [])))

print("\n10. API keypoints: overlapping chunks only, caps, cache, coalescing, 503")
KP = "/api/v1/experiments/experiment_openfield/keypoints"
kpref = a1_key("cameras", "cam0", "analysis") + "/"
mark = len(fake.calls)
r = client.get(KP, params={"recorder_id": "rig-a", "start_s": 65, "end_s": 95})
got = [k for op, k in fake.calls[mark:] if op == "get"]
check("a 30 s request inside part 1 reads only part 1's chunk",
      r.status_code == 200 and got == [kpref + "keypoints_00001.parquet"], str(got))
body = r.json()
check("frames are the exact half-open interval",
      body["frames"] and float(body["frames"][0]["experiment_time_s"]) == 65.0
      and all(65 <= f["experiment_time_s"] < 95 for f in body["frames"]))
check("ids and nanoseconds are strings; nulls are null",
      isinstance(body["frames"][0]["frame_id"], str)
      and any(f["x"] is not None and None in f["x"] for f in body["frames"])
      or any(f["status"] == "no_detection" and f["x"] == [None, None]
             for f in body["frames"]))
check("rows without a video mapping are excluded from the overlay",
      body["gaps"]["rows_without_video_mapping"] == 0
      and all(f["frame_id"] != str(300 + 7) for f in body["frames"]))
check("the response names the keypoints and source size",
      body["keypoint_names"] == ["nose", "tail"] and body["source_width"] == 1280)
mark = len(fake.calls)
client.get(KP, params={"recorder_id": "rig-a", "start_s": 70, "end_s": 100})
check("repeat inside the same chunk: served from cache, no GET",
      not [k for op, k in fake.calls[mark:] if op == "get"], str(svc.cache.stats()))
mark = len(fake.calls)
client.get(KP, params={"recorder_id": "rig-a", "start_s": 50, "end_s": 80})
got = [k for op, k in fake.calls[mark:] if op == "get"]
check("a window spanning parts 0-1 fetches only the uncached one",
      got == [kpref + "keypoints_00000.parquet"], str(got))
check("longer than 120 s -> 422", client.get(
    KP, params={"recorder_id": "rig-a", "start_s": 0, "end_s": 121}).status_code == 422)
svc.max_rows = 10
check("more rows than the cap -> 422, never truncated", client.get(
    KP, params={"recorder_id": "rig-a", "start_s": 0, "end_s": 30}).status_code == 422)
svc.max_rows = 20000

svc.cache = rt.ChunkCache(64 * 1024 * 1024)
real_get = fake.get_object


def slow_get(Bucket, Key):
    time.sleep(0.3)
    return real_get(Bucket, Key)


fake.get_object = slow_get
mark = len(fake.calls)
threads = [threading.Thread(target=lambda: client.get(
    KP, params={"recorder_id": "rig-a", "start_s": 125, "end_s": 140}))
    for _ in range(4)]
[t.start() for t in threads]
[t.join() for t in threads]
fake.get_object = real_get
got = [k for op, k in fake.calls[mark:] if op == "get"]
check("four concurrent requests for one chunk -> one download",
      got == [kpref + "keypoints_00002.parquet"], str(got))

svc.cache = rt.ChunkCache(64 * 1024 * 1024)
fake.fail_on[("get", None)] = lambda: client_error("InternalError", 500, "GetObject")
r = client.get(KP, params={"recorder_id": "rig-a", "start_s": 0, "end_s": 30})
check("bucket outage -> 503 with Retry-After, not an empty 200",
      r.status_code == 503 and r.headers.get("retry-after") == "30", r.text[:100])
del fake.fail_on[("get", None)]
b1 = client.get(KP, params={"recorder_id": "rig-b", "start_s": 0, "end_s": 30})
check("a LOCAL_ONLY recording is read from disk", b1.status_code == 200
      and len(b1.json()["frames"]) > 0)

print("\n11. API exports: jobs, S8 codes, resume")


def wait_job(eid, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = client.get(f"/exports/{eid}").json()
        if j["state"] in ("done", "failed"):
            return j
        time.sleep(0.05)
    return j


r = client.post("/exports", json={"experiment_id": "experiment_mazes",
                                  "recording_id": "recording_00002_2026.09.16_09.00"})
check("POST an unpublished recording -> 409 immediately", r.status_code == 409, r.text[:80])
r = client.post("/exports", json=dict(OPEN, from_ns="90000000000", to_ns="30000000000"))
check("POST a backwards window -> 422 immediately", r.status_code == 422)
sel = dict(OPEN, kinds=["video", "keypoints"], video_mode="parts", from_ns=str(30 * NS), to_ns=str(90 * NS))
fake.fail_on[("get", v1)] = lambda: client_error("SlowDown", 503, "GetObject")
r = client.post("/exports", json=sel)
check("POST -> 202 with an id and the estimate", r.status_code == 202
      and r.json()["export_id"] and "object" in r.json()["estimate"], r.text[:100])
j = wait_job(r.json()["export_id"])
check("an outage mid-export: job failed with status 503",
      j["state"] == "failed" and j["status"] == 503, str(j)[:120])
del fake.fail_on[("get", v1)]
r = client.post("/exports", json=sel)
j = wait_job(r.json()["export_id"])
check("resubmitted: done, and resumed the part that had finished",
      j["state"] == "done" and j["resumed"] >= 1 and j["bytes_done"] == j["bytes_total"],
      str({k: j[k] for k in ("state", "resumed", "bytes_done", "bytes_total")}))
check("unknown export id -> 404", client.get("/exports/nope").status_code == 404)

print("\n12. parity: panel/API export and CLI export write the same bytes")
local_sel = {"experiment_id": "experiment_openfield", "recorder_id": "rig-b",
             "video_mode": "parts",
             "kinds": ["video", "frames", "keypoints"], "format": "csv",
             "from_ns": str(15 * NS), "to_ns": str(75 * NS)}
svc2 = Service(catalog=catalog, store=None, export_dir=os.path.join(W["tmp"], "par-api"),
               log=lambda m: None)
c2 = TestClient(create_app(svc2))
jid = c2.post("/exports", json=local_sel).json()["export_id"]
t0 = time.time()
while c2.get(f"/exports/{jid}").json()["state"] not in ("done", "failed") and \
        time.time() - t0 < 20:
    time.sleep(0.05)
japi = c2.get(f"/exports/{jid}").json()
os.environ.pop("S3_BUCKET", None)
buf = io.StringIO()
with redirect_stdout(buf), redirect_stderr(buf):
    rc = cli.main(["export", "experiment_openfield", "--rig", "rig-b", "--kinds",
                   "video,frames,keypoints", "--format", "csv", "--from", "00:00:15",
                   "--to", "00:01:15", "--out", os.path.join(W["tmp"], "par-cli"),
                   "--dir", W["root_b"]])
os.environ["S3_BUCKET"] = "test-bucket"
check("CLI export exits 0", rc == 0, buf.getvalue()[-200:])
a = json.load(open(os.path.join(japi["path"], "export.json"), encoding="utf-8"))
cli_dir = japi["path"].replace(os.path.join(W["tmp"], "par-api"),
                               os.path.join(W["tmp"], "par-cli"))
b = json.load(open(os.path.join(cli_dir, "export.json"), encoding="utf-8"))
check("identical export.json file hashes",
      [(f["path"], f["sha256"]) for f in a["files"]] ==
      [(f["path"], f["sha256"]) for f in b["files"]] and len(a["files"]) == 4)
check("export.json itself byte-identical",
      open(os.path.join(japi["path"], "export.json"), "rb").read() ==
      open(os.path.join(cli_dir, "export.json"), "rb").read())
buf = io.StringIO()
with redirect_stdout(buf), redirect_stderr(buf):
    rc = cli.main(["export", "experiment_mazes", "--dir", W["root_b"]])
check("CLI: unpublished -> exit 2 with the 409 text", rc == 2 and "409" in buf.getvalue(),
      buf.getvalue()[:100])
buf = io.StringIO()
with redirect_stdout(buf), redirect_stderr(buf):
    rc = cli.main(["export", "experiment_openfield", "--rig", "rig-b", "--dry-run",
                   "--kinds", "video", "--dir", W["root_b"]])
check("CLI --dry-run prints the estimate and writes nothing",
      rc == 0 and "object(s)" in buf.getvalue(), buf.getvalue()[:120])

print("\n13. catalog refresh: every outcome is recorded, 'checked' always advances")
root_c = os.path.join(W["tmp"], "C")
cat_c = cat.Catalog(record_dir=root_c)
svc3 = Service(catalog=cat_c, store=store, export_dir=os.path.join(W["tmp"], "c-ex"),
               log=lambda m: None)
c3 = TestClient(create_app(svc3))


def refresh():
    sid = c3.post("/catalog/sync", json={}).json()["sync_id"]
    t0 = time.time()
    while time.time() - t0 < 20:
        st = c3.get("/catalog/sync").json()
        if not st["running"] and st["latest"]["sync_id"] == sid:
            return st
        time.sleep(0.05)
    return st


st = refresh()
check("new data: ok, added 2, by rig",
      st["latest"]["state"] == "ok" and st["latest"]["added"] == 2
      and all(x[0] == "rig-a" for x in st["latest"]["added_recordings"]), str(st["latest"])[:120])
first = st["last_success"]["finished_at"]
time.sleep(0.01)
st = refresh()
check("nothing new: ok, added 0", st["latest"]["state"] == "ok"
      and st["latest"]["added"] == 0)
check("...and the checked time still advanced", st["last_success"]["finished_at"] > first)
fake.objects[pub.POINTER_PREFIX + "20260918T000000Z-rig-z-a-p-o-r-2026_09_18_session_1.json"] = {
    "body": json.dumps({"recorder_id": "rig-z", "experiment_id": "experiment_x",
                        "recording_id": "recording_00001_x",
                        "manifest": {"key": "experiments/experiment_x/nope.json"}}).encode(),
    "meta": {}, "content_type": "application/json"}
st = refresh()
check("an unreadable manifest: partial, naming it",
      st["latest"]["state"] == "partial" and "experiment_x" in st["latest"]["errors"][0],
      str(st["latest"]["errors"])[:100])
good = st["last_success"]["finished_at"]
fake.fail_on[("list", None)] = lambda: client_error("InternalError", 500, "ListObjectsV2")
st = refresh()
check("bucket unreachable: failed, with the reason",
      st["latest"]["state"] == "failed" and "InternalError" in (st["latest"]["error"] or ""),
      str(st["latest"])[:120])
check("...and the last successful check is unchanged",
      st["last_success"]["finished_at"] == good)
del fake.fail_on[("list", None)]
os.environ.pop("S3_BUCKET", None)
c4 = TestClient(create_app(Service(catalog=cat_c, store=None, log=lambda m: None)))
r = c4.post("/catalog/sync", json={})
check("no bucket configured -> 503 saying so", r.status_code == 503
      and "S3_BUCKET" in r.json()["detail"])
os.environ["S3_BUCKET"] = "test-bucket"
pub.recorded_sync_catalog(catalog=cat_c, store=store, trigger="cli")
check("a CLI-triggered sync records its row too",
      cat.sync_status(cat_c)["latest"]["trigger"] == "cli")

print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.stdout.flush()
os._exit(1 if FAILED else 0)
