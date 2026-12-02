"""A recording stopped by POST /recording/stop is COMPLETE.

The capture loop hands a frame's image to the recorder before inference and
its result after. A stop that landed in between used to close the recorder
first, so the last frame was stored without a result and every such recording
came out INCOMPLETE (missing_result=1) with nothing actually lost. Stop now
waits for that frame's result.

Real server in-process, real model (yolo11n-pose.pt), the test clip replayed
at its own pace, real encoder and Parquet. Several short recordings, each
stopped at a random moment, so the stop lands mid-inference most of the time.

    python tests/test_stop_complete.py
"""
import json
import os
import random
import shutil
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIDEO = os.path.join(REPO, "media", "tst_rat.mp4")
MODEL = os.path.join(REPO, "yolo11n-pose.pt")
TMP = tempfile.mkdtemp(prefix="stop-complete-")
RUNS = 8

os.environ.update(
    RECORD_DIR=TMP, RECORD_SINK="disk", SOURCE_MODE="", RECOVER_ON_START="0",
    VIDEO_PATH=VIDEO, VIDEO_REALTIME="1", VIDEO_LOOP="1",
    EXPERIMENT_NAME="stoptest", ALLOW_RECORD_FROM_FILE="1",
    LOAD_RECORDS_TO_S3="0", ARCHIVE_ON_STOP="0", MODEL_S3_URI="", MODEL_PATH=MODEL,
    RECORD_RESULT_GRACE_S="0.5",
    CAMERA_CONFIG=os.path.join(REPO, "config", "camera.example.json"),
)
sys.path[:0] = [os.path.join(REPO, "server"), os.path.join(REPO, "shared"), REPO]

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def wait_for(pred, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


if not (os.path.exists(VIDEO) and os.path.exists(MODEL)):
    print(f"needs {VIDEO} and {MODEL} - skipping")
    sys.exit(0)

from fastapi.testclient import TestClient      # noqa: E402

import server                                  # noqa: E402
import state as S                              # noqa: E402

rnd = random.Random(7)
with TestClient(server.app) as client:
    print("\n1. capture from the test clip")
    r = client.post("/config", json={"mode": "file", "video_path": VIDEO})
    check("source accepted", r.status_code == 200, r.text[:120])
    check("frames flow", wait_for(lambda: S.capture_state["state"] == "running"
                                  and S.frame_seq[0] > 10), str(S.capture_state))
    # A rig with no measured scale cannot record (routes_http:/recording/start),
    # because every px threshold in the protocol metadata would be
    # unconvertible. The gui does this with "set meterage"; here it is one PUT.
    r = client.put("/static_keypoints", json={"pixels_per_cm": 9.6})
    check("the source is measured", r.status_code == 200, r.text[:200])
    # Nor can it record without a protocol in force: the judging thresholds
    # come from the authored file, and a session recorded without one would
    # sit in the archive indistinguishable from a pinned one. Adopted here
    # directly - these tests have no bucket to read from.
    import protocol_state                         # noqa: E402
    protocol_state.adopt_thresholds()

    print(f"\n2. {RUNS} recordings, each stopped at a random moment")
    incomplete, waits = [], []
    for i in range(RUNS):
        r = client.post("/recording/start", json={"name": f"stop-{i}"})
        if r.status_code != 200:
            check(f"run {i} started", False, r.text[:200])
            break
        time.sleep(rnd.uniform(0.6, 1.6))
        t0 = time.perf_counter()
        r = client.post("/recording/stop")
        waits.append(time.perf_counter() - t0)
        d = r.json()
        gaps = ((d.get("archive") or {}).get("manifest") or {}).get("gaps") or {}
        if not d.get("complete"):
            incomplete.append((i, d.get("frames_seen"), gaps))
        with open(os.path.join(d["archive"]["dir"], "manifest.json"), encoding="utf-8") as f:
            man = json.load(f)
        if man["gaps"]["missing_result"] or not man["recording"]["complete"]:
            incomplete.append((i, "manifest", man["gaps"]))
    check(f"every stopped recording is COMPLETE ({RUNS} runs)", not incomplete,
          str(incomplete)[:400])
    check("stop still returns promptly", max(waits) < 10, f"max {max(waits):.2f} s")

    print("\n3. a real gap is still reported")
    # a recording whose last frame never gets a result must stay INCOMPLETE:
    # the wait is bounded, it does not paper over a result that never comes
    import routes_http                          # noqa: E402
    real = S.recorder.submit_result
    S.recorder.submit_result = lambda packet: (False, "test: result withheld")
    try:
        client.post("/recording/start", json={"name": "withheld"})
        time.sleep(0.8)
        t0 = time.perf_counter()
        d = client.post("/recording/stop").json()
        took = time.perf_counter() - t0
    finally:
        S.recorder.submit_result = real
    check("results that never arrive -> INCOMPLETE",
          d.get("complete") is False, str(d.get("complete")))
    check("and the stop is bounded, not stuck",
          took < routes_http.STOP_RESULT_WAIT_S + 10, f"{took:.2f} s")

    S.shutting_down.set()
    client.post("/config", json={"mode": "idle"})

shutil.rmtree(TMP, ignore_errors=True)
print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
