"""Stage 6: the API the archive web UI stands on.

The new and changed endpoints, against the Stage 5 two-rig world (real Parquet
chunks, an in-memory bucket). Runs without the capture server, so without torch.

    python tests/test_stage6_api.py
"""

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, REPO, os.path.join(REPO, "shared")]

import stage5_world                                        # noqa: E402
from stage5_fixture import NS                              # noqa: E402

W = stage5_world.build()

from fastapi.testclient import TestClient                  # noqa: E402

from data_retrieval_api.app import Service, create_app     # noqa: E402
from recorder import catalog as cat                        # noqa: E402
from recorder import retrieval as rt                       # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


class Signer:
    def generate_presigned_url(self, op, Params, ExpiresIn):
        return (f"https://public.example/{Params['Bucket']}/{Params['Key']}"
                f"?X-Amz-Expires={ExpiresIn}&X-Amz-Signature=deadbeef")


catalog, fake, store = W["catalog"], W["fake"], W["store"]
os.environ["VIS_MIN"] = "0.4"
svc = Service(catalog=catalog, store=store, presign_client=Signer(),
              export_dir=os.path.join(W["tmp"], "exports"), log=lambda m: None)
client = TestClient(create_app(svc))
J = {"Content-Type": "application/json"}
OPEN_A = {"experiment_id": "experiment_openfield", "recorder_id": "rig-a"}

# ─────────────────────────────────────────────────────────────── options
print("\n1. /api/v1/catalog/options is the archive-tree cascade, over HTTP")
o = client.get("/api/v1/catalog/options").json()
check("rigs, arenas, protocols, rats, dates", o["rigs"] == ["rig-a", "rig-b"]
      and o["arenas"] == ["open_field", "t_maze"]
      and o["protocols"] == ["angle_navigation", "maze_learning"]
      and o["rats"] == ["KK3", "KK9"]
      and o["dates"] == ["2026-09-15", "2026-09-16", "2026-09-17"],
      str({k: o[k] for k in ("rigs", "arenas", "protocols", "rats", "dates")}))
db = sqlite3.connect(W["catalog_path"])
raw = db.execute("""select r.recorder_id, coalesce(r.rat_id,''), e.experiment_id,
                    substr(r.started_at, 1, 10), coalesce(r.arena_id,''),
                    coalesce(r.protocol_id,''), coalesce(r.session_id,'')
                    from recordings r
                    join experiments e on e.id = r.experiment_pk""").fetchall()
db.close()


def want_key(r):
    return "/".join((r[4], r[5], r[1], r[6])) if r[4] and r[5] and r[1] and r[6] \
        else f"experiment:{r[2]}"


bad = []
for rig in (None, "rig-a", "rig-b"):
    for rat in (None, "KK3", "nobody"):
        for lo, hi in ((None, None), ("2026-09-16", None), (None, "2026-09-16"),
                       ("2026-09-16", "2026-09-16")):
            params = {k: v for k, v in (("recorder_id", rig), ("rat_id", rat),
                                        ("date_from", lo), ("date_to", hi)) if v}
            got = [s["session_key"] for s in
                   client.get("/api/v1/catalog/options", params=params).json()["sessions"]]
            want = {want_key(r) for r in raw if rig in (None, r[0])
                    and rat in (None, r[1])
                    and (lo is None or r[3] >= lo) and (hi is None or r[3] <= hi)}
            if set(got) != want or len(got) != len(set(got)):
                bad.append((params, sorted(got), sorted(want)))
check("sessions match SQLite for every rig x rat x date range (36 cases)",
      not bad, str(bad[:1]))
# rig-b's three maze recordings: one rat, one day, one session - which is what
# a session IS. The key is the archive path, because a session id alone is not
# unique (every rat has its own 2026_09_16_session_1).
MAZES = "t_maze/maze_learning/KK9/2026_09_16_session_1"
direct = rt.options(rt.load_snapshot(catalog)["recordings"], rig="rig-b",
                    session=MAZES)
m = client.get("/api/v1/catalog/options", params={
    "recorder_id": "rig-b", "session_key": MAZES}).json()
check("same recordings as retrieval.options()",
      [r["recording_id"] for r in m["recordings"]]
      == [r["recording_id"] for r in direct["recordings"]] and len(m["recordings"]) == 3)
by_rev = {r["recording_id"]: r for r in m["recordings"]}
check("unretrievable recordings are listed with reason and marker",
      not by_rev["recording_00002_2026.09.16_09.00"]["retrievable"]
      and "not published yet" in by_rev["recording_00002_2026.09.16_09.00"]["reason"]
      and by_rev["recording_00003_2026.09.16_10.00"]["marker"] == "failed"
      and by_rev["recording_00001_2026.09.16_08.00"]["marker"] == "local, missing")
check("local_dir and the internal pk never leave the API",
      not any("local_dir" in r or "recording_pk" in r for r in m["recordings"]))
check("int64 as strings", all(isinstance(r["duration_ns"], str) for r in m["recordings"]))
# the world's setup sync is the unrecorded kind; record what it added, as the
# API's Refresh does, so "new" has a last successful sync to come from
sid = cat.start_sync(catalog, trigger="api")
cat.finish_sync(catalog, sid, cat.SYNC_OK, {
    "pointers": 2, "ingested": 1, "known": 1, "added_recordings": [
        ["rig-a", "experiment_openfield", "recording_00001_2026.09.15_10.00"]]})
svc.invalidate_snapshot()             # what _run_sync does when a real one ends
of = client.get("/api/v1/catalog/options", params={
    "session_key": "open_field/angle_navigation/KK3/2026_09_15_session_1",
}).json()["recordings"]
check("recordings the last sync added are marked new, local ones are not",
      {(r["recorder_id"], r["new"]) for r in of} == {("rig-a", True), ("rig-b", False)},
      str([(r["recorder_id"], r["new"]) for r in of]))

print("\n2. the options snapshot is cached, and a finished sync drops it")
svc.snapshot_ttl_s = 60
before = client.get("/api/v1/catalog/options").json()["recording_count"]
with catalog.session() as s:
    exp = s.query(cat.Experiment).filter_by(experiment_id="experiment_social").one()
    rec = s.query(cat.Recording).filter_by(experiment_pk=exp.id).one()
    hidden_pk, saved_exp = rec.id, rec.experiment_pk
from sqlalchemy import text                                # noqa: E402
with catalog.engine.begin() as conn:
    conn.execute(text("PRAGMA foreign_keys=OFF"))
    conn.execute(text("UPDATE recordings SET recording_id='recording_00009_tmp' WHERE id=:i"),
                 {"i": hidden_pk})
SOCIAL = "open_field/angle_navigation/KK3/2026_09_17_session_2"
cached = [r["recording_id"] for r in client.get(
    "/api/v1/catalog/options", params={"session_key": SOCIAL}).json()["recordings"]]
svc.invalidate_snapshot()
fresh = [r["recording_id"] for r in client.get(
    "/api/v1/catalog/options", params={"session_key": SOCIAL}).json()["recordings"]]
with catalog.engine.begin() as conn:
    conn.execute(text("UPDATE recordings SET recording_id='recording_00001_2026.09.17_09.00' "
                      "WHERE id=:i"), {"i": hidden_pk})
svc.invalidate_snapshot()
check("within the TTL, a dropdown change does not re-read the catalog",
      cached == ["recording_00001_2026.09.17_09.00"], str(cached))
check("after invalidation it does", fresh == ["recording_00009_tmp"], str(fresh))
svc._run_sync(cat.start_sync(catalog, trigger="api"))
check("_run_sync invalidates the snapshot", svc._snapshot[1] is None)
svc.snapshot_ttl_s = 0

# ────────────────────────────────────────────────────────────── recording
print("\n3. /recording describes any recording, retrievable or not")
for rid, reason in (("recording_00002_2026.09.16_09.00", "not published yet"),
                    ("recording_00003_2026.09.16_10.00", "InvalidAccessKeyId"),
                    ("recording_00001_2026.09.16_08.00", "folder is gone")):
    r = client.get("/api/v1/experiments/experiment_mazes/recording",
                   params={"recording_id": rid})
    d = r.json()
    check(f"{rid[:10]}: 200, retrievable false, reason, still has cameras and parts",
          r.status_code == 200 and d["retrievable"] is False and reason in d["reason"]
          and d["cameras"] and d["cameras"][0]["parts"], str(d.get("reason"))[:80])
check("the S8 detail endpoint keeps its 409 for the same request", client.get(
    "/api/v1/experiments/experiment_mazes",
    params={"recording_id": "recording_00002_2026.09.16_09.00"}).status_code == 409)
check("an id on two rigs without a rig -> 422", client.get(
    "/api/v1/experiments/experiment_openfield/recording",
    params={"recording_id": "recording_00001_2026.09.15_10.00"}).status_code == 422)
check("unknown experiment -> 404",
      client.get("/api/v1/experiments/nope/recording").status_code == 404)
da = client.get("/api/v1/experiments/experiment_openfield/recording", params=OPEN_A).json()
pa = da["cameras"][0]["parts"]
check("rig-a (bucket only here): parts carry ids, strings, and bucket as source",
      [p["part_index"] for p in pa] == [0, 1, 2] and all(p["part_id"] for p in pa)
      and pa[1]["start_ns"] == str(60 * NS) and isinstance(pa[0]["size_bytes"], str)
      and all(p["playback_sources"] == ["bucket"] for p in pa), str(pa[0]))
db_ = client.get("/api/v1/experiments/experiment_openfield/recording",
                 params={"recorder_id": "rig-b"}).json()
check("rig-b LOCAL_ONLY: local is the only source",
      all(p["playback_sources"] == ["local"] for p in db_["cameras"][0]["parts"]))
run = da["analysis_runs"][0]
check("a 2-keypoint model gets no borrowed rat skeleton",
      run["skeleton"] == [] and run["skeleton_source"] == "none", str(run))
check("recording identity and status fields", da["retrievable"] and da["recorder_id"] == "rig-a"
      and da["archive_status"] == "COMPLETE" and "recording_pk" not in da)

print("\n4. skeletons: recorded wins, 8-keypoint fallback, bad indices dropped")
with catalog.session() as s:
    runs = s.query(cat.AnalysisRun).all()
    for a in runs:
        a.skeleton = [[0, 1], [1, 5]]
d4 = client.get("/api/v1/experiments/experiment_openfield/recording", params=OPEN_A).json()
check("a stored skeleton is served as recorded, out-of-range edges dropped",
      d4["analysis_runs"][0]["skeleton"] == [[0, 1]]
      and d4["analysis_runs"][0]["skeleton_source"] == "recorded")
edges, src = rt.skeleton_for(["k"] * 8, None)
check("8 keypoints and nothing stored: shared/skeleton.py, labelled",
      src == "current_model_definition" and [0, 1] in edges and len(edges) == 8)

# ──────────────────────────────────────────────────────── parts, playback
print("\n5. parts: playable from what exists, not from the export's preference")
cat_a = cat.Catalog(record_dir=W["root_a"])
svc_a = Service(catalog=cat_a, store=store, presign_client=Signer(),
                export_dir=os.path.join(W["tmp"], "exports-a"), log=lambda m: None)
ca = TestClient(create_app(svc_a))
pa_ = ca.get("/api/v1/experiments/experiment_openfield/parts", params=OPEN_A).json()["parts"]
check("in the bucket AND on disk: playable, both sources, bucket first "
      "(Stage 5 reported these unplayable)",
      all(p["playable"] and p["playback_sources"] == ["bucket", "local"] for p in pa_),
      str([p["playback_sources"] for p in pa_]))
pb = ca.get(f"/api/v1/experiments/experiment_openfield/parts/{pa_[1]['part_id']}/playback",
            params=OPEN_A).json()
check("playback prefers the bucket: a signed URL for exactly that part",
      pb["source"] == "bucket" and pb["url"].split("?")[0].endswith("vid_00001.mp4")
      and pb["expires_at"], str(pb)[:100])
svc_nob = Service(catalog=cat_a, store=None, export_dir=os.path.join(W["tmp"], "x"),
                  log=lambda m: None)
svc_nob._store_built = True          # really no bucket, not "build one from env"
pb2 = TestClient(create_app(svc_nob)).get(
    f"/api/v1/experiments/experiment_openfield/parts/{pa_[1]['part_id']}/playback",
    params=OPEN_A).json()
check("no bucket configured, but on disk: local", pb2.get("source") == "local", str(pb2)[:100])

print("\n6. local video: Range, 206, 416, ownership")
lparts = client.get("/api/v1/experiments/experiment_openfield/parts",
                    params={"recorder_id": "rig-b"}).json()["parts"]
lp = client.get(f"/api/v1/experiments/experiment_openfield/parts/{lparts[1]['part_id']}"
                f"/playback", params={"recorder_id": "rig-b"}).json()
check("LOCAL_ONLY playback: a same-origin URL, no expiry",
      lp["source"] == "local" and lp["url"].startswith("/api/v1/") and lp["expires_at"] is None)
body = open(os.path.join(W["b1"], "cameras", "cam0", "video", "vid_00001.mp4"), "rb").read()
full = client.get(lp["url"])
check("whole file: 200, video/mp4, same bytes, Accept-Ranges",
      full.status_code == 200 and full.content == body
      and full.headers["content-type"] == "video/mp4"
      and full.headers.get("accept-ranges") == "bytes", str(full.headers)[:120])
part = client.get(lp["url"], headers={"Range": "bytes=100-199"})
check("mid-file range: 206 with the right Content-Range and bytes",
      part.status_code == 206 and part.content == body[100:200]
      and part.headers["content-range"] == f"bytes 100-199/{len(body)}",
      f"{part.status_code} {part.headers.get('content-range')}")
past = client.get(lp["url"], headers={"Range": f"bytes={len(body) + 10}-"})
check("past the end: 416", past.status_code == 416, str(past.status_code))
other_rev = client.get(f"/api/v1/experiments/experiment_openfield/parts/"
                       f"{lparts[1]['part_id']}/video", params=OPEN_A)
check("a part of another recording -> 404", other_rev.status_code == 404)
gone = client.get("/api/v1/experiments/experiment_mazes/recording",
                  params={"recording_id": "recording_00001_2026.09.16_08.00"}).json()
gid = gone["cameras"][0]["parts"][0]["part_id"]
r6 = client.get(f"/api/v1/experiments/experiment_mazes/parts/{gid}/video",
                params={"recording_id": "recording_00001_2026.09.16_08.00"})
check("local only, folder gone -> 409", r6.status_code == 409, str(r6.status_code))
bucket_only = client.get(f"/api/v1/experiments/experiment_openfield/parts/"
                         f"{client.get('/api/v1/experiments/experiment_openfield/parts', params=OPEN_A).json()['parts'][0]['part_id']}"
                         f"/video", params=OPEN_A)
check("a bucket-only part has no local video to stream -> 409",
      bucket_only.status_code == 409, str(bucket_only.status_code))

# ──────────────────────────────────────────────────────────── keypoints
print("\n7. keypoints carry what the overlay needs")
kp = client.get("/api/v1/experiments/experiment_openfield/keypoints",
                params=dict(OPEN_A, start_s=60, end_s=90)).json()
check("skeleton, skeleton_source, default_vis_min from VIS_MIN",
      "skeleton" in kp and kp["skeleton_source"] == "recorded"
      and kp["default_vis_min"] == 0.4 and kp["frames"], str({k: kp.get(k) for k in (
          "skeleton", "skeleton_source", "default_vis_min")}))
f0 = kp["frames"][0]
check("frames carry part id and part PTS for lookup by media time",
      f0["part_id"] and isinstance(f0["part_time_s"], float) and f0["part_index"] == 1)

# ───────────────────────────────────────────────────────────── estimate
print("\n8. /exports/estimate is the plan, and the export transfers exactly that")
sel = dict(OPEN_A, kinds=["video", "frames", "keypoints"], format="csv",
           video_mode="parts",
           from_ns=str(30 * NS), to_ns=str(90 * NS))
est = client.post("/exports/estimate", json=sel)
e = est.json()
p = rt.plan(catalog, sel)
check("200, same bytes as plan(), strings for int64",
      est.status_code == 200 and e["bytes_total"] == str(p["bytes_total"])
      and e["objects_total"] == 6 and e["by_kind"]["video"]["objects"] == 2
      and e["estimate"] == rt.describe_estimate(p), str(e)[:120])
mark = len(fake.calls)
client.post("/exports/estimate", json=sel)
check("an estimate makes zero bucket calls", fake.calls[mark:] == [],
      str(fake.calls[mark:][:2]))
check("unpublished -> 409", client.post("/exports/estimate", json={
    "experiment_id": "experiment_mazes",
    "recording_id": "recording_00002_2026.09.16_09.00"}).status_code == 409)
check("window backwards -> 422", client.post("/exports/estimate", json=dict(
    sel, from_ns=str(90 * NS), to_ns=str(30 * NS))).status_code == 422)
mark = len(fake.calls)
job = client.post("/exports", json=sel).json()
t0 = time.time()
while client.get(f"/exports/{job['export_id']}").json()["state"] not in ("done", "failed") \
        and time.time() - t0 < 30:
    time.sleep(0.05)
job = client.get(f"/exports/{job['export_id']}").json()
fetched = sum(len(fake.objects[k]["body"]) for op, k in fake.calls[mark:] if op == "get")
check("bytes the bucket served == the estimate == the job's bytes_done",
      job["state"] == "done" and fetched == int(e["bytes_total"]) == job["bytes_done"],
      f"{fetched} / {e['bytes_total']} / {job.get('bytes_done')}")

# ─────────────────────────────────────────────────────────────── files
print("\n9. export downloads: only what export.json names")
files = client.get(f"/exports/{job['export_id']}/files").json()["files"]
names = [f["name"] for f in files]
check("lists video parts, tables and export.json",
      "export.json" in names and "keypoints.csv" in names and "frames.csv" in names
      and sum(n.startswith("video/") for n in names) == 2, str(names))
ok_hash = True
for f in files:
    r = client.get(f["url"])
    if r.status_code != 200:
        ok_hash = False
    elif f["sha256"] and hashlib.sha256(r.content).hexdigest() != f["sha256"]:
        ok_hash = False
check("every file downloads and matches its sha256", ok_hash)
r = client.get(f"/exports/{job['export_id']}/files/export.json")
check("as an attachment, with a sensible type",
      "attachment" in r.headers.get("content-disposition", "")
      and r.headers["content-type"].startswith("application/json"))
for evil in ("../export.json", "..%2F..%2Fcatalog.sqlite", "video/../../x",
             "keypoints.parquet", "C:/Windows/win.ini"):
    rr = client.get(f"/exports/{job['export_id']}/files/{evil}")
    if rr.status_code != 404:
        check(f"not served: {evil}", False, str(rr.status_code))
        break
else:
    check("names not in export.json (traversal, other formats, absolute) -> 404", True)
check("unknown export -> 404", client.get("/exports/nope/files").status_code == 404)
svc.jobs["running1"] = dict(job, export_id="running1", state="running")
check("an export still running -> 409",
      client.get("/exports/running1/files").status_code == 409)

# ───────────────────────────────────────────────────────── JSON-only POST
print("\n10. POSTs must be JSON: no cross-site form can start a job")
for label, kw in (("form-urlencoded", {"data": {"experiment_id": "experiment_openfield"}}),
                  ("text/plain", {"content": b"{}", "headers": {"Content-Type": "text/plain"}}),
                  ("multipart", {"files": {"f": ("a", b"x")}}),
                  ("no body", {})):
    for path in ("/exports", "/catalog/sync", "/exports/estimate"):
        rr = client.post(path, **kw)
        if rr.status_code != 415:
            check(f"{label} to {path} -> 415", False, str(rr.status_code))
            break
    else:
        continue
    break
else:
    check("form, text/plain, multipart and bodyless POSTs -> 415 on every POST route", True)
check("application/json; charset=utf-8 is accepted", client.post(
    "/exports/estimate", content=json.dumps(sel).encode(),
    headers={"Content-Type": "application/json; charset=utf-8"}).status_code == 200)
check("GETs are unaffected", client.get("/health/live").status_code == 200)

# ────────────────────────────────────────────────────────────── static
print("\n11. the page is served at /, never over the API, with its security headers")
static = tempfile.mkdtemp(prefix="static-")
open(os.path.join(static, "index.html"), "w").write("<!doctype html><title>archive</title>")
os.makedirs(os.path.join(static, "api", "v1"))
open(os.path.join(static, "api", "v1", "catalog"), "w").write("shadow")
os.environ["ARCHIVE_WEB_STATIC"] = static
cs = TestClient(create_app(svc))
del os.environ["ARCHIVE_WEB_STATIC"]
check("GET / is the page", cs.get("/").status_code == 200 and "archive" in cs.get("/").text)
check("API routes still win over files with the same path",
      cs.get("/api/v1/catalog/options").status_code == 200
      and "rigs" in cs.get("/api/v1/catalog/options").json())
home = client.get("/")
check("by default / is the bundled archive page",
      home.status_code == 200 and 'src="js/app.js"' in home.text
      and client.get("/js/player.js").status_code == 200, home.text[:120])
csp = home.headers.get("content-security-policy", "")
check("the page carries its CSP, nosniff, no-referrer and no-cache",
      "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
      and home.headers.get("x-content-type-options") == "nosniff"
      and home.headers.get("referrer-policy") == "no-referrer"
      and home.headers.get("cache-control") == "no-cache", str(dict(home.headers))[:300])
api = client.get("/api/v1/catalog/options")
check("API responses get the headers but keep their own caching",
      api.headers.get("x-content-type-options") == "nosniff"
      and "cache-control" not in api.headers, str(dict(api.headers))[:200])
check("a 415 carries the headers too",
      client.post("/catalog/sync", content=b"x").headers.get("x-content-type-options") == "nosniff")
from data_retrieval_api.app import media_sources                # noqa: E402
check("media-src: path-style and virtual-hosted bucket URLs, nothing else",
      media_sources("https://s3.regru.cloud") == "'self' https://s3.regru.cloud https://*.s3.regru.cloud"
      and media_sources("http://127.0.0.1:9000/") == "'self' http://127.0.0.1:9000 http://*.127.0.0.1:9000"
      and media_sources("") == "'self' https:", media_sources("https://s3.regru.cloud"))

# ────────────────────────────────────────────────────── schema migration
print("\n12. an existing catalog gains the skeleton column on open")
old_root = tempfile.mkdtemp(prefix="oldcat-")
c_old = cat.Catalog(record_dir=old_root)
c_old.dispose()
dbp = os.path.join(old_root, "catalog.sqlite")
con = sqlite3.connect(dbp)
con.execute("ALTER TABLE analysis_runs DROP COLUMN skeleton")
con.commit()
had = [r[1] for r in con.execute("PRAGMA table_info(analysis_runs)")]
con.close()
c_new = cat.Catalog(record_dir=old_root)
with c_new.session() as s:
    s.query(cat.AnalysisRun).all()
c_new.dispose()
con = sqlite3.connect(dbp)
now = [r[1] for r in con.execute("PRAGMA table_info(analysis_runs)")]
con.close()
check("column was missing, is added, and queries work",
      "skeleton" not in had and "skeleton" in now)
c_again = cat.Catalog(record_dir=old_root)
c_again.dispose()
check("opening again is a no-op", True)

print("\n13. recording lookup searches sessions with the same display ID")
session = "2026_11_09_session_1"
recording_ids = {"KK3": "recording_00001_2026.11.09_14.50",
                 "KK9": "recording_00001_2026.11.09_14.57"}
for rat, recording_id in recording_ids.items():
    cat.ingest_manifest(catalog, {
        "experiment": {"experiment_id": session, "subject_id": rat},
        "recording": {"recording_id": recording_id},
        "identity": {**stage5_world.IDENTITY_A, "rat_id": rat, "experiment_id": session},
    }, recorder_id="rig-a")

for rat, recording_id in recording_ids.items():
    result = client.get(f"/api/v1/experiments/{session}/recording",
                        params={"recording_id": recording_id, "recorder_id": "rig-a"})
    check(f"recording detail resolves {rat}'s session", result.status_code == 200
          and result.json()["subject_id"] == rat, result.text if result.status_code != 200 else "")
check("an unqualified lookup across rats is ambiguous",
      client.get(f"/api/v1/experiments/{session}/recording").status_code == 422)

cat_a.dispose()
print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
