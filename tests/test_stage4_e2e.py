"""End to end: record for real, then publish what the recorder actually wrote.

test_stage4.py builds its manifests by hand, which proves the publication
logic but not that it matches what Stage 3 produces. This records ~12 s
through the real encoder and the real journal, then publishes the resulting
tree - so a drift between what the manifest says and what publication expects
shows up here rather than on the rig.

    python tests/test_stage4_e2e.py
"""

import json
import os
import random
import shutil
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [REPO, os.path.join(REPO, "shared"),
                os.path.dirname(os.path.abspath(__file__))]

import numpy as np                                              # noqa: E402

ROOT = tempfile.mkdtemp(prefix="stage4e2e-")
os.environ.update(RECORD_DIR=ROOT, RECORD_SINK="disk",
                  RECORD_PART_SECONDS="5", RECORD_RESULT_GRACE_S="1",
                  RECORDER_ID="rig-a", LOAD_RECORDS_TO_S3="1",
                  S3_BUCKET="test-bucket")

from recorder import layout                                     # noqa: E402
from recorder import catalog as cat                             # noqa: E402
from s3_routines import publish as pub                             # noqa: E402
from recorder.packets import (DETECTED, NO_DETECTION, FramePacket,  # noqa: E402
                              ResultPacket)
from recorder.recorder import Recorder                          # noqa: E402
from s3_routines.s3_store import ObjectStore                       # noqa: E402
from stage4_fixture import FakeS3                               # noqa: E402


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
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


W, H, K, FPS = 320, 240, 8, 15.0
NAMES = ["nose", "l_eye", "r_eye", "neck", "back", "tail", "f_l_paw", "f_r_paw"]
START = time.monotonic_ns()

print("\n1. record ~12 s for real (3 parts at RECORD_PART_SECONDS=5)")
eid = IDENTITY["experiment_id"]
rid = layout.allocate_recording_id(layout.recordings_dir(ROOT, IDENTITY))
ses = {"experiment_id": eid, "recording_id": rid, "camera_id": "cam0",
       "name": "end to end", "subject_id": "rat-7", "notes": None,
       "started_utc_ns": str(time.time_ns()), "started_utc": "2026-09-15T00:00:00Z",
       "started_mono_ns": str(START), "timestamp_source": "host_receive",
       "source_mode": "camera"}

rec = Recorder(frame_max_bytes=64 << 20, result_max_bytes=8 << 20)
rec.start(ses, source_width=W, source_height=H, nominal_fps=FPS,
          model_name="best.pt", model_hash="ab" * 32, keypoint_names=NAMES,
          conf_threshold=0.3, camera_settings={"focus": 42}, source_mode="camera", identity=IDENTITY)

rnd = random.Random(11)
N = int(12 * FPS)
for i in range(1, N + 1):
    img = np.zeros((H, W, 3), np.uint8)
    img[:, :, 1] = (i * 3) % 255
    img[100:140, 20 + (i * 7) % (W - 60):60 + (i * 7) % (W - 60)] = 255
    mono = START + int(i * 1e9 / FPS) + rnd.randint(-5_000_000, 5_000_000)
    rec.submit_frame(FramePacket(eid, rid, "cam0", i, mono,
                                 1_700_000_000_000_000_000 + i, "host_receive", img))
    if i % 40 == 0:
        status, objs = NO_DETECTION, []
    else:
        status, objs = DETECTED, [{"track_id": 0, "score": 0.8,
                                   "bbox_px": [1.0, 2.0, 3.0, 4.0],
                                   "keypoints_px": [[1.0 + i, 2.0 + i, 0.9]] * K}]
    rec.submit_result(ResultPacket(eid, rid, "cam0", i, mono, status, objs,
                                   infer_ms=10.0))
    while rec.frames.snapshot()["items"] > 40:
        time.sleep(0.005)

summary = rec.stop()
rec_dir = summary["dir"]
check("a manifest was written", summary["manifest"] is not None)
check("the recording is complete",
      summary["manifest"] and summary["manifest"]["complete"],
      str(summary["manifest"] and summary["manifest"]["gaps"]))
with open(os.path.join(rec_dir, "manifest.json"), encoding="utf-8") as f:
    doc = json.load(f)
n_parts = len(doc["parts"])
check("several parts were produced", n_parts >= 2, str(n_parts))
paths = sorted(o["local_path"] for o in doc["objects"])
check("video parts are vid_<part>.mp4",
      [p for p in paths if p.endswith(".mp4")] ==
      [f"cameras/cam0/video/vid_{i:05d}.mp4" for i in range(n_parts)],
      str([p for p in paths if p.endswith(".mp4")]))
check("keypoints sit directly in analysis/",
      [p for p in paths if "keypoints" in p] ==
      [f"cameras/cam0/analysis/keypoints_{i:05d}.parquet" for i in range(n_parts)],
      str([p for p in paths if "keypoints" in p]))
check("no analysis_<n> directory is created",
      not any(n.startswith("analysis_") for n in
              os.listdir(os.path.join(rec_dir, "cameras", "cam0", "analysis"))))
check("the run id is still recorded in the manifest",
      doc["analysis"]["analysis_run_id"] == "analysis_1")
check("no leftover fragments or temp files",
      sorted(os.listdir(os.path.join(rec_dir, "cameras", "cam0", "video"))) ==
      [f"vid_{i:05d}.mp4" for i in range(n_parts)])
check("the manifest records this rig",
      (doc.get("recorder") or {}).get("recorder_id") == "rig-a",
      str((doc.get("recorder") or {}).get("recorder_id")))

print("\n2. publish the real tree")
fake = FakeS3()
store = ObjectStore("test-bucket", client=fake, log=lambda m: None)
catalog = cat.Catalog(url="sqlite:///" + os.path.join(ROOT, "cat.sqlite"))
report = pub.publish_recording(rec_dir, catalog=catalog, store=store,
                              log=lambda m: None)
check("published", report["published"], str(report["errors"]))
check("as COMPLETE", report["archive_status"] == cat.COMPLETE,
      report["archive_status"])
check("every object in the manifest reached the bucket",
      all(o["object_key"] in fake.objects for o in doc["objects"]),
      f"{len(doc['objects'])} objects")
check("plus the manifest itself", pub.manifest_key(doc) in fake.objects)
check("uploaded count matches", report["uploaded"] == len(doc["objects"]) + 1,
      f"{report['uploaded']} vs {len(doc['objects']) + 1}")

print("\n3. the bytes in the bucket are the bytes on disk")
bad = []
for o in doc["objects"]:
    path = os.path.join(rec_dir, o["local_path"].replace("/", os.sep))
    with open(path, "rb") as f:
        if f.read() != fake.objects[o["object_key"]]["body"]:
            bad.append(o["local_path"])
check("byte-for-byte identical", not bad, str(bad))
check("the recorded sha256 matches the metadata",
      all(fake.objects[o["object_key"]]["meta"]["sha256"] == o["sha256"]
          for o in doc["objects"]))
check("video parts are video/mp4",
      all(fake.objects[o["object_key"]]["content_type"] == "video/mp4"
          for o in doc["objects"] if o["kind"] == "video"))
check("parquet chunks carry the parquet type",
      all(fake.objects[o["object_key"]]["content_type"]
          == "application/vnd.apache.parquet"
          for o in doc["objects"] if o["kind"] in ("frames", "keypoints")))

print("\n4. the catalog describes what was recorded")
rec_pk = cat.find_recording(catalog, eid, rid)
detail = cat.recording_detail(catalog, rec_pk)
check("the recording is there", detail is not None)
check("parts match the manifest", len(detail["parts"]) == n_parts,
      f"{len(detail['parts'])} vs {n_parts}")
check("objects match, plus the manifest",
      len(detail["objects"]) == len(doc["objects"]) + 1,
      f"{len(detail['objects'])} vs {len(doc['objects']) + 1}")
check("capture STOPPED", detail["capture_status"] == "STOPPED")
check("every object CATALOGED",
      all(o["state"] == cat.CATALOGED for o in detail["objects"]))
rows = cat.list_recordings(catalog, limit=5)
check("it lists with a duration", rows and rows[0]["duration_s"] > 5,
      str(rows[0]["duration_s"] if rows else None))

print("\n5. a second machine can read it back out of the bucket alone")
cat_b = cat.Catalog(url="sqlite:///" + os.path.join(ROOT, "cat_b.sqlite"))
os.environ["RECORDER_ID"] = "rig-b"
summary_b = pub.sync_catalog(catalog=cat_b, store=store, root=ROOT,
                             log=lambda m: None)
check("B learned the recording", summary_b["ingested"] == 1, str(summary_b))
rows_b = cat.list_recordings(cat_b, limit=5)
check("with the same part count",
      len(cat.recording_detail(cat_b, rows_b[0]["recording_pk"])["parts"]) == n_parts)
check("marked synced", rows_b[0]["origin"] == "synced")
check("recorded by rig-a", rows_b[0]["recorder_id"] == "rig-a",
      "read from the pointer, and confirmed by the manifest")
os.environ["RECORDER_ID"] = "rig-a"

print("\n6. `verify` still passes on the published tree")
from recorder import cli                                        # noqa: E402
import io                                                       # noqa: E402
from contextlib import redirect_stdout                          # noqa: E402
buf = io.StringIO()
with redirect_stdout(buf):
    rc = cli.main(["verify", rec_dir])
check("every object re-hashes clean", rc == 0, buf.getvalue()[-160:])
check("nothing publication did touched the local files",
      "0 problem" in buf.getvalue(), buf.getvalue()[-90:])

catalog.dispose()
cat_b.dispose()
print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
shutil.rmtree(ROOT, ignore_errors=True)
sys.exit(1 if FAILED else 0)
