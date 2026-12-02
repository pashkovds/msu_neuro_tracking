"""End-to-end: the real capture lifecycle, idle -> file -> idle -> file.

Runs the actual server in-process with the real model and the test clip.
Run:  python tests/test_lifecycle.py
"""
import os
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIDEO = os.path.join(REPO, "media", "tst_rat.mp4")

os.environ.update(
    RECORD_SINK="null", SOURCE_MODE="", RECOVER_ON_START="0",
    VIDEO_REALTIME="0", VIDEO_LOOP="1", EXPERIMENT_NAME="lifecycle",
    CAMERA_CONFIG=os.path.join(REPO, "config", "camera.example.json"),
)
sys.path[:0] = [os.path.join(REPO, "server"), os.path.join(REPO, "shared"), REPO]

import capture_loop
import state as S

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def wait_for(pred, timeout=90, what=""):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.2)
    print(f"      timed out waiting for {what}: {S.capture_state}")
    return False


if not os.path.exists(VIDEO):
    print(f"no test clip at {VIDEO} - skipping")
    sys.exit(0)

print("\n1. the worker starts idle and opens nothing")
S.runtime.update(mode=None, video_path="", video_loop=True, video_realtime=False)
worker = threading.Thread(target=capture_loop.capture_worker, daemon=True)
worker.start()
check("worker is alive", worker.is_alive())
ok = wait_for(lambda: S.capture_state["state"] == "idle", 180, "idle")
check("state is idle once the model is loaded", ok, str(S.capture_state))
check("no frames captured while idle", S.frame_seq[0] == 0,
      f"frame_seq={S.frame_seq[0]}")
check("model loaded during idle", S.provenance.get("model_hash") is not None)

print("\n2. selecting a source starts capture")
S.runtime.update(mode="file", video_path=VIDEO, video_realtime=False)
S.mode_change.set()
ok = wait_for(lambda: S.capture_state["state"] == "running", 30, "running")
check("capture starts", ok, str(S.capture_state))
ok = wait_for(lambda: S.frame_seq[0] > 20, 30, "frames")
check("frames flow", ok, f"frame_seq={S.frame_seq[0]}")
first_run = S.frame_seq[0]
check("provenance reflects the file",
      S.provenance.get("width") and S.provenance.get("nominal_fps"),
      f"{S.provenance.get('width')}x{S.provenance.get('height')} @ "
      f"{S.provenance.get('nominal_fps')}")

print("\n3. going idle stops capture")
S.runtime["mode"] = None
S.mode_change.set()
ok = wait_for(lambda: S.capture_state["state"] == "idle", 30, "idle")
check("back to idle", ok, str(S.capture_state))
settled = S.frame_seq[0]
time.sleep(1.0)
check("no frames while idle", S.frame_seq[0] == settled,
      f"{settled} -> {S.frame_seq[0]}")

print("\n4. frame ids do NOT restart on the next source")
S.runtime.update(mode="file", video_path=VIDEO)
S.mode_change.set()
ok = wait_for(lambda: S.frame_seq[0] > settled + 20, 30, "more frames")
check("capture restarts", ok, str(S.capture_state))
check("ids continue from where they stopped", S.frame_seq[0] > settled,
      f"{settled} -> {S.frame_seq[0]}  (a reset would let two frames share an id)")

print("\n5. a bad source leaves state=error and goes idle, not a crash loop")
S.runtime["mode"] = None
S.mode_change.set()
wait_for(lambda: S.capture_state["state"] == "idle", 30, "idle")
S.runtime.update(mode="file", video_path="/definitely/not/here.mp4")
S.mode_change.set()
ok = wait_for(lambda: S.capture_state["state"] == "error", 30, "error")
check("state is error", ok, str(S.capture_state))
check("the detail says why", "not found" in (S.capture_state.get("detail") or ""),
      str(S.capture_state.get("detail"))[:80])
check("mode cleared so it cannot spin", S.runtime["mode"] is None)
check("worker still alive after the failure", worker.is_alive())

print("\n6. it recovers from the error without a restart")
S.runtime.update(mode="file", video_path=VIDEO)
S.mode_change.set()
ok = wait_for(lambda: S.capture_state["state"] == "running", 30, "running")
check("a good source works after a bad one", ok, str(S.capture_state))

S.shutting_down.set()
S.runtime["mode"] = None
S.mode_change.set()
time.sleep(1.0)

print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
