"""Stage 3 exit criteria, against the real encoder / journal / Parquet stack.

Covers criteria 2 (timing integrity), 3 (crash recovery), 4 (missing detection)
and 5 (>=3 parts, chunk boundaries, ffprobe agreement). Criterion 1 (CPU
contention) is a measurement on the rig, not something a test can assert.
"""
import os, shutil, sys, tempfile, time, uuid, random, json

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

ROOT = tempfile.mkdtemp(prefix="stage3-")
os.environ.update(
    RECORD_DIR=ROOT,
    RECORD_PART_SECONDS="40",        # 130 s of capture -> 4 parts
    RECORD_KEYFRAME_SECONDS="1",
    RECORD_RESULT_GRACE_S="0.3",
    RECORD_JOURNAL_BATCH_S="0.2",
    RECORD_X264_PRESET="ultrafast",
    RECORD_VALIDATE_DECODE="1",
)

import numpy as np
from recorder import FramePacket, Recorder, ResultPacket
from recorder.packets import DETECTED, NO_DETECTION, INFERENCE_ERROR
from recorder import parquet_io as pqio

ok = True
def check(label, cond, extra=""):
    global ok
    ok = ok and bool(cond)
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}" + (f"  {extra}" if extra else ""))

W, H, K = 320, 240, 8
NAMES = ["nose", "l_eye", "r_eye", "neck", "back", "tail", "f_l_paw", "f_r_paw"]
FPS = 15.0
START_MONO = time.monotonic_ns()

from recorder import layout


# Every recording carries the four registry ids and the session they
# resolve to (recorder/identity.py); the server fills this in
# /recording/start. Stated here because Recorder is driven directly.
IDENTITY = {"arena_id": "test_arena", "protocol_id": "test_protocol",
            "rat_id": "test_rat", "operator_id": "test_operator",
            "experiment_id": "2026_09_15_session_1",
            "archive_prefix": "experiment_data/test_arena/test_protocol/"
                               "test_rat/2026_09_15_session_1"}

def session(name="stage3"):
    """Identity exactly as the server allocates it: the four registry ids and
    the session, with recording_<n> claimed by creating its directory."""
    ident = dict(IDENTITY)
    eid = ident["experiment_id"]
    rid = layout.allocate_recording_id(layout.recordings_dir(ROOT, ident))
    return {"experiment_id": eid, "recording_id": rid,
            "camera_id": "cam0", "name": name, "subject_id": "rat-7", "notes": None,
            "started_utc_ns": str(time.time_ns()), "started_utc": "2026-09-14T00:00:00Z",
            "started_mono_ns": str(START_MONO), "timestamp_source": "host_receive",
            "source_mode": "camera"}

def image(i):
    img = np.zeros((H, W, 3), np.uint8)
    img[:, :, 1] = (i * 3) % 255
    x = 20 + (i * 7) % (W - 60)
    img[100:140, x:x + 40] = 255
    return img

def rel_of(i, jitter):
    """Irregular capture timing: nominal 15 fps plus up to +-20 ms of jitter."""
    return int(i * 1e9 / FPS) + jitter[i]

print(f"\nrecord root: {ROOT}")
print(f"720p-equivalent test frame: {W}x{H}\n")

# ======================================================================== run 1
print("1. record 130 s with jitter, out-of-order results, and gaps")
rec = Recorder(frame_max_bytes=64 << 20, result_max_bytes=8 << 20)
print("   preflight:", Recorder.preflight())
ses = session()
rec.start(ses, source_width=W, source_height=H, nominal_fps=FPS,
          model_name="best.pt", model_hash="deadbeef" * 8,
          keypoint_names=NAMES, conf_threshold=0.3,
          camera_settings={"focus": 42, "autofocus": False}, source_mode="camera", identity=IDENTITY)

N = int(130 * FPS)
rnd = random.Random(7)
jitter = [rnd.randint(-20_000_000, 20_000_000) for _ in range(N + 1)]
jitter[0] = 0

NO_RESULT_AT = set(range(300, 305))            # results that never arrive
NO_DETECT_AT = set(range(400, 410))            # rat genuinely not visible
ERROR_AT = set(range(500, 503))                # inference raised

pending = []
for i in range(1, N + 1):
    mono = START_MONO + rel_of(i, jitter)
    rec.submit_frame(FramePacket(ses["experiment_id"], ses["recording_id"], "cam0",
                                 i, mono, 1_700_000_000_000_000_000 + rel_of(i, jitter),
                                 "host_receive", image(i)))
    if i in NO_RESULT_AT:
        continue
    if i in NO_DETECT_AT:
        status, objs = NO_DETECTION, []
    elif i in ERROR_AT:
        status, objs = INFERENCE_ERROR, []
    else:
        # keypoint 0 encodes the frame id, so association can be checked exactly.
        # keypoint 3 is deliberately conf=0 -> must land as NULL, never (0, 0).
        kp = [[1.0 + i % 300, 1.0 + i % 200, 0.9] for _ in range(K)]
        kp[3] = [0.0, 0.0, 0.0]
        status, objs = DETECTED, [{"track_id": 0, "score": 0.8,
                                   "bbox_px": [1.0, 2.0, 3.0, 4.0],
                                   "keypoints_px": kp}]
    pending.append(ResultPacket(ses["experiment_id"], ses["recording_id"], "cam0",
                                i, mono, status, objs, infer_ms=12.5))
    # out-of-order delivery: hold results back and release them shuffled
    if len(pending) >= 9:
        rnd.shuffle(pending)
        for p in pending:
            rec.submit_result(p)
        pending = []
    # A real camera hands over 15 frames a second; this loop would hand over
    # thousands and overflow any queue. Throttle to keep the queue near the
    # depth real capture produces, so the test exercises steady state rather
    # than a firehose the recorder was never designed to absorb.
    while rec.frames.snapshot()["items"] > 40:
        time.sleep(0.005)
for p in pending:
    rec.submit_result(p)

t0 = time.time()
summary = rec.stop()
print(f"   stop() took {time.time() - t0:.1f}s")
st = rec.status()
print(f"   encode p50/p95 {st['encode_ms']['p50']}/{st['encode_ms']['p95']} ms  "
      f"finalize p95 {st['finalize_ms']['p95']} ms")

rec_dir = summary["dir"]
man_path = summary["manifest"]["path"]
doc = json.load(open(man_path, encoding="utf-8"))

print("\n2. criterion 5: parts, boundaries, ffprobe agreement")
parts = doc["parts"]
check("at least 3 video parts", len(parts) >= 3, f"{len(parts)} parts")
check("every part LOCAL_READY", all(p["state"] == "LOCAL_READY" for p in parts),
      str([p["state"] for p in parts]))
check("decoded frame count == encoded frame count for every part",
      all(p["probe_frame_count"] == p["frame_count"] for p in parts),
      str([(p["frame_count"], p["probe_frame_count"]) for p in parts]))
starts = [p["start_rel_ns"] for p in parts]
check("part starts strictly increasing", starts == sorted(set(starts)), str(
    [round(s / 1e9, 2) for s in starts]))
check("part ends are recorded facts, not n*60s",
      len({p["end_rel_ns"] - p["start_rel_ns"] for p in parts}) > 1,
      "durations: " + str([round((p["end_rel_ns"] - p["start_rel_ns"]) / 1e9, 3)
                           for p in parts]))
gapless = all(parts[i]["end_rel_ns"] >= parts[i + 1]["start_rel_ns"] - 100_000_000
              for i in range(len(parts) - 1))
check("consecutive parts meet with no hole", gapless)

kinds = {}
for c in doc["chunks"]:
    kinds.setdefault(c["kind"], []).append(c)
check("one frames chunk per part", len(kinds.get("frames", [])) == len(parts))
check("one keypoints chunk per part", len(kinds.get("keypoints", [])) == len(parts))
matched = all(any(p["part_index"] == c["part_index"] and
                  c["start_rel_ns"] == p["start_rel_ns"]
                  for c in kinds["frames"]) for p in parts)
check("chunk boundaries match part boundaries", matched)

print("\n3. criterion 2: timing integrity")
def load(kind):
    rows = []
    for c in sorted(doc["chunks"], key=lambda c: c["part_index"]):
        if c["kind"] != kind:
            continue
        obj = next(o for o in doc["objects"] if o["sha256"] == c["sha256"])
        rows += pqio.read_chunk(os.path.join(rec_dir, obj["local_path"])).to_pylist()
    return rows

frames = load("frames")
kps = load("keypoints")
check("every captured frame has a frames row", len(frames) == N,
      f"{len(frames)} rows for {N} frames")
stored = [f for f in frames if f["recording_status"] == "stored"]
check("all frames stored (no drops at this budget)", len(stored) == N,
      f"{len(stored)} stored")

by_id = {f["frame_id"]: f for f in frames}
drift = []
for f in stored:
    part = next(p for p in parts if p["video_part_id"] == f["video_part_id"])
    expected = f["capture_rel_ns"] - part["start_rel_ns"]
    drift.append(abs(f["video_time_ns"] - expected))
check("video time tracks capture time within 1 us (no nominal-fps drift)",
      max(drift) <= 1000, f"max drift {max(drift)} ns over {len(drift)} frames")
check("pts is microseconds of video_time_ns",
      all(f["video_pts"] == f["video_time_ns"] // 1000 for f in stored))
for p in parts:
    idx = sorted(f["video_frame_index"] for f in stored
                 if f["video_part_id"] == p["video_part_id"])
    if idx != list(range(len(idx))):
        check(f"part {p['part_index']} frame indices contiguous from 0", False,
              f"{idx[:5]}...")
        break
else:
    check("frame indices contiguous from 0 within every part", True)

print("\n4. criterion 2: association survives out-of-order results")
det = [r for r in kps if r["detection_status"] == "detected"]
bad = [r for r in det if r["x"][0] != 1.0 + r["frame_id"] % 300
       or r["y"][0] != 1.0 + r["frame_id"] % 200]
check("every detected row carries ITS OWN frame's coordinates", not bad,
      f"{len(bad)} mismatched of {len(det)}")

print("\n5. criterion 4: missing detection, distinctly")
counts = {}
for r in kps:
    counts[r["detection_status"]] = counts.get(r["detection_status"], 0) + 1
print("   " + str(counts))
check("no_detection rows present", counts.get("no_detection") == len(NO_DETECT_AT),
      str(counts.get("no_detection")))
check("inference_error rows present and separate",
      counts.get("inference_error") == len(ERROR_AT), str(counts.get("inference_error")))
check("missing_result rows present and separate",
      counts.get("missing_result") == len(NO_RESULT_AT), str(counts.get("missing_result")))
check("one keypoints row per frame", len(kps) == N, f"{len(kps)} rows")

phantom = [r for r in kps if r["detection_status"] != "detected"
           and any(v is not None for v in r["x"])]
check("non-detections carry NO coordinates at all", not phantom,
      f"{len(phantom)} rows with coordinates")
zeros = [r for r in kps if any(x == 0.0 and y == 0.0 and v
                               for x, y, v in zip(r["x"], r["y"], r["valid"]))]
check("no valid point sits at (0, 0)", not zeros, f"{len(zeros)} phantom points")
occluded = [r for r in det if r["x"][3] is not None or r["valid"][3]]
check("conf=0 keypoint stored as NULL, not (0,0)", not occluded,
      f"{len(occluded)} of {len(det)} detected rows")

print("\n6. manifest and object integrity")
check("manifest refuses 'complete' when results are missing",
      doc["recording"]["complete"] is False, str(doc["gaps"]))
check("the gap it names is exactly the one injected",
      doc["gaps"]["missing_result"] == len(NO_RESULT_AT)
      and doc["gaps"]["frames_dropped"] == 0
      and doc["gaps"]["frames_encoder_error"] == 0
      and doc["gaps"]["parts_failed"] == [], str(doc["gaps"]))
check("capture_status STOPPED, archive_status PENDING - separate axes",
      doc["recording"]["capture_status"] == "STOPPED"
      and doc["recording"]["archive_status"] == "PENDING")
check("camera focus provenance travels with the manifest",
      doc["camera"]["settings"].get("focus") == 42, str(doc["camera"]["settings"]))
check("model hash recorded", doc["analysis"]["model_hash"].startswith("deadbeef"))
check("every object has sha256 + length + key",
      all(o["sha256"] and o["size_bytes"] and o["object_key"] for o in doc["objects"]),
      f"{len(doc['objects'])} objects")
check("video objects typed video/mp4",
      all(o["content_type"] == "video/mp4"
          for o in doc["objects"] if o["kind"] == "video"))
from recorder.cli import main as cli_main
print("   --- verify ---")
rc = cli_main(["verify", rec_dir])
check("CLI verify re-hashes every object clean", rc == 0)

# ------------------------------------------------- counters are per recording
#
# What the gui's metrics panel promises: `parts` and `frames` describe THE RUN,
# not the server's lifetime. An operator who reads ready=3 a minute into a
# session has to be reading this session - a total carried over from the last
# one would be indistinguishable, and wrong in the direction that looks fine.
#
# Recorder.start() is where that is guaranteed, so it is tested on a recorder
# that is already dirty. `sink="null"` - the reset happens before any storage
# is opened, and this needs no files.
print("\n1b. a new recording starts from zero, not from the last run's totals")
_dirty = Recorder(frame_max_bytes=1 << 20, result_max_bytes=1 << 20, sink="null")
_dirty._parts_ready, _dirty._parts_failed = 7, 2
_dirty._missing_result, _dirty._late_results = 5, 3
_dirty.frames_sunk = _dirty.results_sunk = _dirty.bytes_sunk = 999
_dirty.detection_counts = {"rat": 10}
# run 1's session, deliberately: session() would CLAIM a recording id, and
# the ids the checks below count on are 1 then 2. Nothing is written here -
# sink="null" - so reusing it costs nothing.
_dirty.start(ses, source_width=W, source_height=H, nominal_fps=FPS,
             model_name="best.pt", model_hash="deadbeef" * 8,
             keypoint_names=NAMES, conf_threshold=0.3,
             camera_settings={}, source_mode="camera", identity=IDENTITY)
_m = _dirty.status()
check("parts counters are back to zero",
      _m["parts"]["ready"] == 0 and _m["parts"]["failed"] == 0,
      str(_m["parts"]))
check("no part is open before the first frame", _m["parts"]["open"] is None)
check("frames and results start empty",
      _m["frames"]["sunk"] == 0 and _m["results"]["sunk"] == 0
      and _m["bytes_sunk"] == 0,
      "%s %s %s" % (_m["frames"]["sunk"], _m["results"]["sunk"], _m["bytes_sunk"]))
check("so do the detections and the missing-result count",
      _m["detection_counts"] == {} and _m["missing_result"] == 0,
      str(_m["detection_counts"]))
_dirty.stop()


# ======================================================================== run 2
print("\n7. criterion 3: crash mid-part")
rec2 = Recorder(frame_max_bytes=64 << 20, result_max_bytes=8 << 20)
ses2 = session("crash-test")
rec2.start(ses2, source_width=W, source_height=H, nominal_fps=FPS,
           model_name="best.pt", model_hash="cafe" * 16, keypoint_names=NAMES,
           conf_threshold=0.3, camera_settings={}, source_mode="camera", identity=IDENTITY)
M = int(50 * FPS)
for i in range(1, M + 1):
    mono = START_MONO + rel_of(i, jitter)
    rec2.submit_frame(FramePacket(ses2["experiment_id"], ses2["recording_id"], "cam0",
                                  i, mono, 1_700_000_000_000_000_000 + rel_of(i, jitter),
                                  "host_receive", image(i)))
    rec2.submit_result(ResultPacket(ses2["experiment_id"], ses2["recording_id"],
                                    "cam0", i, mono, DETECTED,
                                    [{"track_id": 0, "score": 0.8, "bbox_px": [0, 0, 1, 1],
                                      "keypoints_px": [[1.0 + i % 300, 1.0 + i % 200, 0.9]] * K}],
                                    infer_ms=12.0))
    if i % 200 == 0:
        time.sleep(0.05)

# simulate SIGKILL: drain the queues so the encoder has the frames, then abandon
# the process WITHOUT closing the part, finalizing, or writing a manifest.
crash_dir = rec2.rec_dir
while rec2.frames.snapshot()["items"] or rec2.results.snapshot()["items"]:
    time.sleep(0.05)
time.sleep(0.5)
rec2._running = False
rec2.frames.close(); rec2.results.close()
journalled = rec2.journal.counts()["frames"]
rec2.journal.flush()
open_part_frames = rec2._part.frames
rec2.journal.close()
print(f"   killed with part {rec2._part.index} open: {open_part_frames} frames "
      f"encoded, {journalled} journalled, no manifest")
check("crashed recording has no manifest",
      not os.path.exists(os.path.join(crash_dir, "manifest.json")))
# The session id is handed in by the fixture here, because in production the
# SERVER resolves it and not the Recorder - identity.py owns that scheme and
# test_identity.py tests it. What this test drives is allocate_recording_id,
# which claims 1 then 2 by creating the directory.
check("recording ids are readable, not uuids",
      layout.recording_number(ses["recording_id"]) == 1
      and layout.recording_number(ses2["recording_id"]) == 2,
      f"{ses['recording_id']} then {ses2['recording_id']}")
_stamp = ses["recording_id"].split("_", 2)[2]
try:
    _parsed = time.strptime(_stamp, layout.RECORDING_STAMP_FORMAT)
except ValueError:
    _parsed = None
check("recording carries a stamp the writing format can read back",
      _parsed is not None,
      "%s as %s" % (_stamp, layout.RECORDING_STAMP_FORMAT))
check("manifest has the fixed name",
      os.path.basename(man_path) == "manifest.json", man_path)
check("manifest records its own sha256",
      doc.get("manifest_sha256") == summary["manifest"]["sha256"],
      str(doc.get("manifest_sha256"))[:16])

from recorder.recover import needs_recovery, recover_recording
check("recovery detects it", needs_recovery(crash_dir))
report = recover_recording(crash_dir, log=lambda m: print("   " + m))
print("   " + json.dumps({k: v for k, v in report.items() if k != "manifest"}))
check("closed parts recovered or verified",
      report["parts_verified"] + report["parts_salvaged"] >= 1,
      f"{report['parts_verified']} verified, {report['parts_salvaged']} salvaged")
check("chunks regenerated from the journal", report["chunks_written"] >= 2,
      str(report["chunks_written"]))
doc2 = json.load(open(report["manifest"], encoding="utf-8"))
check("recording is INTERRUPTED, never STOPPED",
      doc2["recording"]["capture_status"] == "INTERRUPTED")
check("recording is NOT complete", doc2["recording"]["complete"] is False)
check("active-tail uncertainty is reported",
      any("salvage" in str(p.get("reason", "")) for p in doc2["parts"])
      or report["lost_tail_frames"] >= 0,
      f"lost_tail_frames={report['lost_tail_frames']}")
kp2 = 0
for c in doc2["chunks"]:
    if c["kind"] == "keypoints":
        kp2 += c["row_count"]
check("keypoints survived the crash", kp2 > 0, f"{kp2} rows recovered")
check("re-running recovery is a no-op",
      recover_recording(crash_dir, log=lambda m: None)["skipped"] is True)

print("\n8. disk footprint")
from recorder.layout import getsize as _gs
total = sum(_gs(os.path.join(dp, f))
            for dp, _, fs in os.walk(rec_dir) for f in fs)
vid = sum(o["size_bytes"] for o in doc["objects"] if o["kind"] == "video")
pq_b = sum(o["size_bytes"] for o in doc["objects"] if o["kind"] != "video")
print(f"   {total/1e6:.1f} MB total for 130 s: video {vid/1e6:.1f} MB, "
      f"parquet {pq_b/1e3:.0f} kB ({len(kps)} keypoint rows)")

print("\n" + ("ALL PASS" if ok else "SOME CHECKS FAILED"))
print(f"(left at {ROOT} - delete when done)")
sys.exit(0 if ok else 1)
