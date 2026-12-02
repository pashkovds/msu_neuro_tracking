"""Stage 6: stored video times are the file's presentation times.

The archive web UI draws a frame's keypoints by matching the browser's media
time to the stored video time. Stage 6's browser check found that with the
recorder's default x264 preset (veryfast, B-frames) every part's file presents
its frames 0.1-0.15 s later than the journal recorded, so the overlay ran a
frame or two behind the picture. This suite pins the fix:

    1. new recordings: chunks carry the file's presentation times, for every
       frame of every part, with and without B-frames
    2. pts_offset refuses to guess when the shift is not constant
    3. older recordings: the catalog learns the shift (`probe-offsets`, over a
       local path or an HTTP URL), the API applies it, re-ingest keeps it, and
       parts nobody measured are reported as unverified, and the API measures
       them itself when a recording is opened

Real encoder, real Parquet, no capture server (so no torch).

    python tests/test_stage6_timing.py
"""

import copy
import functools
import glob
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, REPO, os.path.join(REPO, "shared")]

ROOT = tempfile.mkdtemp(prefix="stage6-timing-")
os.environ.update(RECORD_DIR=ROOT, RECORD_PART_SECONDS="4", RECORD_KEYFRAME_SECONDS="1",
                  RECORD_RESULT_GRACE_S="0.2", RECORD_JOURNAL_BATCH_S="0.1",
                  RECORD_VALIDATE_DECODE="1", LOAD_RECORDS_TO_S3="0")

import numpy as np                                          # noqa: E402


# Every recording carries the four registry ids and the session they
# resolve to (recorder/identity.py); the server fills this in
# /recording/start. Stated here because Recorder is driven directly.
IDENTITY = {"arena_id": "test_arena", "protocol_id": "test_protocol",
            "rat_id": "test_rat", "operator_id": "test_operator",
            "experiment_id": "2026_09_15_session_1",
            "archive_prefix": "experiment_data/test_arena/test_protocol/"
                               "test_rat/2026_09_15_session_1"}

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


W, H, FPS = 320, 180, 15.0


def record(name, preset, seconds=10):
    """A short recording through the real Recorder, with capture jitter."""
    import random
    os.environ["RECORD_X264_PRESET"] = preset
    import importlib
    from recorder import recorder as recmod
    importlib.reload(recmod)                  # VIDEO_PRESET is read at import
    from recorder import FramePacket, ResultPacket, layout
    from recorder.packets import DETECTED
    # One session per preset, so each run gets its own tree and its own
    # recording_00001 rather than sharing a counter with the previous preset.
    ident = {**IDENTITY, "protocol_id": name.replace("-", "_")}
    eid = ident["experiment_id"]
    rid = layout.allocate_recording_id(layout.recordings_dir(ROOT, ident))
    mono0 = time.monotonic_ns()
    ses = {"experiment_id": eid, "recording_id": rid, "camera_id": "cam0", "name": name,
           "subject_id": "rat", "notes": None, "started_utc_ns": str(time.time_ns()),
           "started_utc": "2026-09-16T00:00:00Z", "started_mono_ns": str(mono0),
           "timestamp_source": "host_receive", "source_mode": "camera"}
    rec = recmod.Recorder(frame_max_bytes=64 << 20, result_max_bytes=8 << 20)
    rec.start(ses, source_width=W, source_height=H, nominal_fps=FPS, model_name="m.pt",
              model_hash="0" * 64, keypoint_names=["nose", "tail"], skeleton=[[0, 1]],
              conf_threshold=0.3, camera_settings={}, source_mode="camera", identity=ident)
    rnd = random.Random(3)
    for i in range(int(seconds * FPS)):
        rel = int(i * 1e9 / FPS) + (0 if i == 0 else rnd.randint(-20_000_000, 20_000_000))
        img = np.zeros((H, W, 3), np.uint8)
        img[:, (i * 3) % W] = 255
        rec.submit_frame(FramePacket(eid, rid, "cam0", i, mono0 + rel,
                                     1_700_000_000_000_000_000 + rel, "host_receive", img))
        rec.submit_result(ResultPacket(eid, rid, "cam0", i, mono0 + rel, DETECTED,
                                       [{"track_id": 0, "score": 0.9, "bbox_px": [0, 0, 1, 1],
                                         "keypoints_px": [[1, 2, 0.9], [3, 4, 0.9]]}]))
        while rec.frames.snapshot()["items"] > 30:
            time.sleep(0.005)
    return rec.stop()["dir"]


def decoded_pts_ns(path):
    import av
    with av.open(path) as c:
        s = c.streams.video[0]
        tb = s.time_base
        return sorted(int(f.pts * tb.numerator * 1_000_000_000 // tb.denominator)
                      for f in c.decode(s))


def stored_video_ns(rec_dir, part_index):
    import pyarrow.parquet as pq
    from recorder.layout import long_path
    path = [p for p in glob.glob(long_path(os.path.join(rec_dir, "cameras", "cam0", "**",
                                                       "*.parquet")), recursive=True)
            if f"keypoints_{part_index:05d}" in p][0]
    return sorted(v for v in pq.read_table(path).column("video_time_ns").to_pylist()
                  if v is not None)


# ─────────────────────────────────────────────────────────────── 1. new
print("\n1. new recordings: chunks carry the file's presentation times")
from recorder.layout import long_path                      # noqa: E402

recs = {}
for preset in ("veryfast", "ultrafast"):
    d = record(f"timing-{preset}", preset)
    recs[preset] = d
    man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    parts = man["parts"]
    worst, offsets, frames = 0, [], 0
    for p in parts:
        vid = long_path(os.path.join(d, "cameras", "cam0", "video", f"vid_{p['part_index']:05d}.mp4"))
        dec, sto = decoded_pts_ns(vid), stored_video_ns(d, p["part_index"])
        frames += len(dec)
        if len(dec) != len(sto):
            worst = float("inf")
            break
        # the container time base is 1 us, video_time_ns is ns
        worst = max(worst, max(abs(a - b) for a, b in zip(dec, sto)))
        offsets.append(int(p["presentation_offset_ns"]))
    check(f"{preset}: {len(parts)} parts, {frames} frames, every stored time within "
          f"1 us of the decoded PTS", len(parts) >= 3 and worst < 1000, f"worst {worst} ns")
    check(f"{preset}: the manifest records the shift it applied",
          all(p["presentation_offset_applied"] for p in parts), str(offsets))
    if preset == "veryfast":
        check("veryfast: B-frames really shift the file (the case being fixed)",
              all(o > 20_000_000 for o in offsets), str(offsets))
    else:
        check("ultrafast: no B-frames, no shift", offsets == [0] * len(offsets), str(offsets))

# ────────────────────────────────────────────────────────── 2. pts_offset
print("\n2. pts_offset measures a constant shift, and refuses to guess otherwise")
from recorder.chunks import pts_offset                     # noqa: E402

fr = [{"video_pts": v} for v in (0, 50_000, 100_000, 160_000)] + [{"video_pts": None}]
check("constant shift -> that shift", pts_offset(fr, [119_000, 169_000, 219_000, 279_000]) == (119_000, None))
check("no B-frames -> 0", pts_offset(fr, [0, 50_000, 100_000, 160_000]) == (0, None))
off, why = pts_offset(fr, [119_000, 169_000, 225_000, 279_000])
check("varying differences -> None, with the reason", off is None and "varying" in why, why)
off, why = pts_offset(fr, [1, 2, 3, 4, 5])
check("more frames in the file than encoded -> None", off is None and "presents 5" in why, why)
check("a salvaged part that lost its tail still measures",
      pts_offset(fr, [119_000, 169_000]) == (119_000, None))
check("nothing decoded -> None", pts_offset(fr, [])[0] is None)

# ─────────────────────────────────────────────────────────── 3. catalog
print("\n3. older recordings: probe-offsets, the API's media times, re-ingest")
from recorder import catalog as cat                        # noqa: E402
from recorder import encoding                              # noqa: E402
from recorder import retrieval as rt                       # noqa: E402

catalog = cat.Catalog(record_dir=os.path.join(ROOT, "catalog"))
new_doc = json.load(open(os.path.join(recs["veryfast"], "manifest.json"), encoding="utf-8"))
r_new = cat.ingest_manifest(catalog, new_doc, recorder_id="rig-new",
                            local_dir=recs["veryfast"], bucket=None)

# the same recording as a pre-Stage-6 recorder wrote it: chunks as encoded
# (shift NOT applied), manifest with no offset fields. Rebuild its chunks
# without the shift so the data really is the old shape.
old_dir = os.path.join(ROOT, "old-copy")
shutil.copytree(long_path(recs["veryfast"]), long_path(old_dir))
from recorder import journal as jmod                        # noqa: E402
from recorder import chunks as chunk_builder               # noqa: E402
j = jmod.Journal(os.path.join(old_dir, "journal.sqlite"))
for p in j.parts():
    j.update_part(p["part_index"], pts_offset=None)
ctx_meta = j.meta()
ctx = {"experiment_id": ctx_meta["experiment_id"], "recording_id": ctx_meta["recording_id"],
       "camera_id": "cam0", "analysis_run_id": ctx_meta.get("analysis_run_id") or "analysis_1",
       "source_width": W, "source_height": H, "model_hash": "0" * 64, "model_name": "m.pt"}
dirs = {k: os.path.join(old_dir, "cameras", "cam0", k) for k in ("video", "frames", "analysis")}
for p in j.parts():
    chunk_builder.build_part_chunks(j, p["part_index"], dirs, ctx, ["nose", "tail"])
j.close()
old_doc = copy.deepcopy(new_doc)
for p in old_doc["parts"]:
    p.pop("presentation_offset_ns")
    p.pop("presentation_offset_applied")
from recorder import manifest as manifest_mod              # noqa: E402
# chunk hashes changed with the rebuild: take them from the rebuilt journal
j = jmod.Journal(os.path.join(old_dir, "journal.sqlite"))
rebuilt = manifest_mod.build(j, old_dir, capture_status="STOPPED")
j.close()
for key in ("chunks", "objects"):
    old_doc[key] = rebuilt[key]
for p in old_doc["parts"]:
    p.pop("presentation_offset_ns", None)
    p.pop("presentation_offset_applied", None)
old_doc["experiment"] = dict(old_doc["experiment"], experiment_id="experiment_timing-old")
with open(long_path(os.path.join(old_dir, "manifest.json")), "w", encoding="utf-8") as f:
    json.dump(old_doc, f)                    # on disk too, as an old recorder left it
r_old = cat.ingest_manifest(catalog, old_doc, recorder_id="rig-old", local_dir=old_dir, bucket=None)
cat.set_recording_status(catalog, r_old["recording_pk"], archive_status="LOCAL_ONLY")
cat.set_recording_status(catalog, r_new["recording_pk"], archive_status="LOCAL_ONLY")
with catalog.session() as s:
    for r in s.query(cat.Recording).all():
        r.published = True

old_sel = {"experiment_id": "experiment_timing-old", "recorder_id": "rig-old"}
new_sel = {"experiment_id": new_doc["experiment"]["experiment_id"], "recorder_id": "rig-new"}
d_old = rt.recording_detail(catalog, **old_sel)
d_new = rt.recording_detail(catalog, **new_sel)
check("new parts: offset known and already applied",
      all(p["timing_verified"] and p["presentation_offset_applied"]
          for p in d_new["cameras"][0]["parts"]))
check("old parts: offset unknown, reported unverified",
      all(not p["timing_verified"] and p["presentation_offset_ns"] is None
          for p in d_old["cameras"][0]["parts"]))
kp_old = rt.keypoints_window(catalog, dict(old_sel, from_ns=0, to_ns=3 * rt.NS))
check("keypoints of an unmeasured part say so", kp_old["timing_unverified_parts"] == [0],
      str(kp_old["timing_unverified_parts"]))

res = rt.probe_offsets(catalog, log=lambda m: None)
check("probe-offsets measures only what is unknown",
      res["measured"] == len(old_doc["parts"]) and not res["failed"]
      and res["skipped"] == len(new_doc["parts"]), str(res))
d_old = rt.recording_detail(catalog, **old_sel)
measured = [int(p["presentation_offset_ns"]) for p in d_old["cameras"][0]["parts"]]
check("it finds the same shifts the recorder measured itself",
      measured == [int(p["presentation_offset_ns"]) for p in new_doc["parts"]],
      f"{measured} vs {[p['presentation_offset_ns'] for p in new_doc['parts']]}")

vid0 = long_path(os.path.join(old_dir, "cameras", "cam0", "video", "vid_00000.mp4"))
dec0 = decoded_pts_ns(vid0)
for label, sel in (("old (shift added by the API)", old_sel), ("new (shift in the data)", new_sel)):
    kp = rt.keypoints_window(catalog, dict(sel, from_ns=0, to_ns=3 * rt.NS))
    got = sorted(int(round(f["part_time_s"] * 1e9)) for f in kp["frames"] if f["part_index"] == 0)
    worst = max(abs(a - b) for a, b in zip(dec0[:len(got)], got))
    check(f"API media times match the file's PTS: {label}",
          worst < 2000 and kp["timing_unverified_parts"] == [], f"worst {worst} ns")

with catalog.session() as s:            # a catalog made before the columns
    for part in s.query(cat.VideoPart).filter_by(recording_pk=r_new["recording_pk"]).all():
        part.presentation_offset_ns = None
        part.presentation_offset_applied = None
res = rt.probe_offsets(catalog, log=lambda m: None)
d_new = rt.recording_detail(catalog, **new_sel)
check("a part the manifest says is reconciled is never shifted twice",
      res["from_manifest"] == len(new_doc["parts"]) and res["measured"] == 0
      and all(p["presentation_offset_applied"] for p in d_new["cameras"][0]["parts"]), str(res))

cat.ingest_manifest(catalog, old_doc, recorder_id="rig-old", local_dir=old_dir, bucket=None)
again = [p["presentation_offset_ns"] for p in
         rt.recording_detail(catalog, **old_sel)["cameras"][0]["parts"]]
check("re-ingesting the old manifest keeps the measured offsets",
      [int(x) for x in again] == measured, str(again))

# over HTTP, reading only the front of the file
root = os.path.dirname(vid0)
class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


handler = functools.partial(Quiet, directory=long_path(root))
srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_address[1]}/vid_00000.mp4"
check("first_presented_pts_ns reads an http URL like a path",
      encoding.first_presented_pts_ns(url) == encoding.first_presented_pts_ns(vid0) == measured[0],
      f"{encoding.first_presented_pts_ns(url)} / {measured[0]}")
srv.shutdown()

# the page opening an old recording nobody ran probe-offsets for: the API
# measures it before answering, so the first keypoint window already matches
from fastapi.testclient import TestClient                   # noqa: E402

from data_retrieval_api.app import Service, create_app      # noqa: E402

with catalog.session() as s:
    for part in s.query(cat.VideoPart).filter_by(recording_pk=r_old["recording_pk"]).all():
        part.presentation_offset_ns = None
        part.presentation_offset_applied = False
api_log = []
svc = Service(catalog=catalog, store=None, export_dir=os.path.join(ROOT, "api-exports"),
              log=api_log.append)
svc._store_built = True
client = TestClient(create_app(svc))
q = {"recorder_id": "rig-old"}
doc = client.get("/api/v1/experiments/experiment_timing-old/recording", params=q).json()
parts = doc["cameras"][0]["parts"]
check("opening an unmeasured recording measures it",
      all(p["timing_verified"] and not p["presentation_offset_applied"] for p in parts)
      and [int(p["presentation_offset_ns"]) for p in parts] == measured,
      f"{[p['presentation_offset_ns'] for p in parts]} vs {measured}; {api_log}")
kp = client.get("/api/v1/experiments/experiment_timing-old/keypoints",
                params=dict(q, start_s=0, end_s=3)).json()
got = sorted(int(round(f["part_time_s"] * 1e9)) for f in kp["frames"] if f["part_index"] == 0)
worst = max(abs(a - b) for a, b in zip(dec0[:len(got)], got))
check("...and its keypoints then match the file's PTS",
      worst < 2000 and kp["timing_unverified_parts"] == [], f"worst {worst} ns")

with catalog.session() as s:            # a part whose file cannot be read
    part = s.query(cat.VideoPart).filter_by(recording_pk=r_old["recording_pk"], part_index=1).one()
    part.presentation_offset_ns = None
del api_log[:]
calls = []
real_first = encoding.first_presented_pts_ns


def unreadable(src, *a, **k):
    calls.append(src)
    raise OSError("simulated: bucket unreachable")


encoding.first_presented_pts_ns = unreadable
try:
    d1 = client.get("/api/v1/experiments/experiment_timing-old/recording", params=q)
    d2 = client.get("/api/v1/experiments/experiment_timing-old/recording", params=q)
finally:
    encoding.first_presented_pts_ns = real_first
p1 = d1.json()["cameras"][0]["parts"][1] if d1.status_code == 200 else {}
check("a part that cannot be measured: the page still opens, unverified, logged, not retried at once",
      d1.status_code == d2.status_code == 200 and p1.get("timing_verified") is False
      and len(calls) == 1 and any("not measured" in m for m in api_log),
      f"{d1.status_code} {p1} calls={len(calls)} log={api_log}")
with catalog.session() as s:
    s.query(cat.VideoPart).filter_by(recording_pk=r_old["recording_pk"], part_index=1).one() \
        .presentation_offset_ns = measured[1]

from recorder.export import run_export                     # noqa: E402

for label, sel, applied in (("old", old_sel, False), ("new", new_sel, True)):
    res = run_export(catalog, dict(sel, kinds=["keypoints"], format="csv"),
                     out_root=os.path.join(ROOT, f"export-{label}"), log=lambda m: None)
    doc = json.load(open(long_path(os.path.join(res["path"], "export.json")), encoding="utf-8"))
    vt = doc["video_timing"]["parts"]
    check(f"export.json tells an analysis how to reach file time ({label} recording)",
          sorted(vt) == ["0", "1", "2"]
          and all(v["presentation_offset_applied"] is applied
                  and int(v["presentation_offset_ns"]) == int(new_doc["parts"][int(k)]["presentation_offset_ns"])
                  for k, v in vt.items()), str(vt)[:160])

catalog.dispose()
shutil.rmtree(ROOT, ignore_errors=True)
print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
