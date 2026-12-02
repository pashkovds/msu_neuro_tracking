"""Stage 6 demo world: real recordings the archive web UI can actually play.

The Stage 5 fixture's video parts are placeholder bytes. Playback needs real
MP4s whose keypoints line up with what is on screen, so this drives the real
Recorder (PyAV + libx264, journal, Parquet) with synthetic frames:

    * a white dot moves on a Lissajous path over a dark 640x360 frame;
    * the "nose" keypoint is the dot's centre and the "tail" trails behind it,
      so a correct overlay sits exactly on the dot - and a wrong time match,
      scale or letterbox offset is visible at a glance;
    * capture timing has +-20 ms jitter (variable frame rate, like a real
      host-stamped UVC camera), frames 400-439 have no detection, frames
      600-614 have no result at all, and the tail confidence dips below 0.25
      for frames 800-859.

Two recordings (the dot moves the same way in both):

    experiment_demo-bucket   130 s, 3 parts, published to a fake bucket that is
                             served over HTTP from ANOTHER origin, with signed
                             URLs that really expire - bucket playback, CORS-free
    experiment_demo-local     70 s, 2 parts, LOCAL_ONLY - the local video path

    python tests/stage6_demo.py serve [--dir D] [--port 8010] [--ttl 900]

then open http://localhost:8010/ . `--dir` reuses a world already built there.
"""

import argparse
import json
import math
import os
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


# Every recording carries the four registry ids and the session they
# resolve to (recorder/identity.py); the server fills this in
# /recording/start. Stated here because Recorder is driven directly.
IDENTITY = {"arena_id": "test_arena", "protocol_id": "test_protocol",
            "rat_id": "test_rat", "operator_id": "test_operator",
            "experiment_id": "2026_09_15_session_1",
            "archive_prefix": "experiment_data/test_arena/test_protocol/"
                               "test_rat/2026_09_15_session_1"}

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path[:0] = [HERE, REPO, os.path.join(REPO, "shared")]

W, H, FPS = 640, 360, 15.0
BUCKET = "demo-bucket"
NO_DETECT = range(400, 440)
NO_RESULT = range(600, 615)
LOW_TAIL = range(800, 860)


def dot_at(t):
    """Dot centre (px) at capture time t seconds - a slow Lissajous path."""
    return (W / 2 + (W / 2 - 60) * math.sin(t * 0.61),
            H / 2 + (H / 2 - 50) * math.sin(t * 0.37 + 0.8))


def image(np, cx, cy, frame_id):
    img = np.zeros((H, W, 3), np.uint8)
    img[:, :] = (40, 30, 25)
    img[::40, :] = (70, 60, 50)                 # a grid, so scale is visible
    img[:, ::40] = (70, 60, 50)
    yy, xx = np.ogrid[:H, :W]
    img[(xx - cx) ** 2 + (yy - cy) ** 2 <= 10 ** 2] = (255, 255, 255)
    # frame counter as a bar pattern: 11 bits along the top edge
    for b in range(11):
        if frame_id >> b & 1:
            img[4:14, 8 + b * 14:18 + b * 14] = (0, 200, 255)
    return img


def record(root, name, seconds, seed):
    import numpy as np
    from recorder import FramePacket, Recorder, ResultPacket, layout
    from recorder.packets import DETECTED, NO_DETECTION
    import skeleton

    ident = {**IDENTITY, "protocol_id": name.replace("-", "_")}
    eid = ident["experiment_id"]
    rid = layout.allocate_recording_id(layout.recordings_dir(root, ident))
    start_mono = time.monotonic_ns()
    ses = {"experiment_id": eid, "recording_id": rid, "camera_id": "cam0", "name": name,
           "subject_id": "rat-demo", "notes": "stage6 demo",
           "started_utc_ns": str(time.time_ns()),
           "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "started_mono_ns": str(start_mono), "timestamp_source": "host_receive",
           "source_mode": "camera"}
    rec = Recorder(frame_max_bytes=64 << 20, result_max_bytes=8 << 20)
    rec.start(ses, source_width=W, source_height=H, nominal_fps=FPS,
              model_name="demo.pt", model_hash="d" * 64,
              keypoint_names=skeleton.KEYPOINT_NAMES, skeleton=skeleton.SKELETON,
              conf_threshold=0.3, camera_settings={"focus": 0}, source_mode="camera", identity=IDENTITY)
    rnd = random.Random(seed)
    n = int(seconds * FPS)
    for i in range(n):
        jitter = 0 if i == 0 else rnd.randint(-20_000_000, 20_000_000)
        rel = int(i * 1e9 / FPS) + jitter
        t = rel / 1e9
        cx, cy = dot_at(t)
        mono = start_mono + rel
        rec.submit_frame(FramePacket(eid, rid, "cam0", i, mono,
                                     1_700_000_000_000_000_000 + rel, "host_receive",
                                     image(np, int(cx), int(cy), i)))
        if i in NO_RESULT:
            pass
        elif i in NO_DETECT:
            rec.submit_result(ResultPacket(eid, rid, "cam0", i, mono, NO_DETECTION, []))
        else:
            tx, ty = dot_at(t - 0.6)
            ang = math.atan2(cy - ty, cx - tx)
            kp = [[cx, cy, 0.95],                                   # nose = the dot
                  [cx + 8 * math.cos(ang + 2.2), cy + 8 * math.sin(ang + 2.2), 0.8],
                  [cx + 8 * math.cos(ang - 2.2), cy + 8 * math.sin(ang - 2.2), 0.8],
                  [cx - 25 * math.cos(ang), cy - 25 * math.sin(ang), 0.9],   # neck
                  [cx - 45 * math.cos(ang), cy - 45 * math.sin(ang), 0.9],   # back
                  [tx, ty, 0.1 if i in LOW_TAIL else 0.85],                 # tail
                  [cx - 25 * math.cos(ang) + 15 * math.cos(ang + 1.57),
                   cy - 25 * math.sin(ang) + 15 * math.sin(ang + 1.57), 0.7],
                  [cx - 25 * math.cos(ang) + 15 * math.cos(ang - 1.57),
                   cy - 25 * math.sin(ang) + 15 * math.sin(ang - 1.57), 0.7]]
            rec.submit_result(ResultPacket(
                eid, rid, "cam0", i, mono, DETECTED,
                [{"track_id": 0, "score": 0.9,
                  "bbox_px": [cx - 50, cy - 50, cx + 50, cy + 50], "keypoints_px": kp}],
                infer_ms=5.0))
        while rec.frames.snapshot()["items"] > 40:
            time.sleep(0.005)
    summary = rec.stop()
    return summary["dir"]


def build(root, preset="veryfast"):
    # veryfast is the recorder's default and uses B-frames, so the parts carry
    # composition offsets - the case where a PTS mix-up would show
    os.environ.update(RECORD_DIR=root, RECORD_X264_PRESET=preset,
                      RECORD_KEYFRAME_SECONDS="1", RECORD_RESULT_GRACE_S="0.3",
                      RECORD_JOURNAL_BATCH_S="0.2", LOAD_RECORDS_TO_S3="1",
                      RECORDER_ID="demo-rig", S3_BUCKET=BUCKET, S3_VERIFY_DOWNLOAD="1")
    os.environ.pop("S3_PREFIX", None)
    from recorder import catalog as cat
    from s3_routines import publish as pub
    from s3_routines.s3_store import ObjectStore
    from stage4_fixture import FakeS3

    fake = FakeS3()
    store = ObjectStore(BUCKET, client=fake, max_attempts=1, log=lambda m: None)
    catalog = cat.Catalog(record_dir=root)
    t0 = time.time()
    d1 = record(root, "demo-bucket", 130, seed=1)
    r1 = pub.publish_recording(d1, catalog=catalog, store=store, recorder_id="demo-rig",
                              log=lambda m: None)
    d2 = record(root, "demo-local", 70, seed=2)
    r2 = pub.publish_recording(d2, catalog=catalog, store=None, recorder_id="demo-rig",
                              log=lambda m: None)
    print(f"[demo] recorded and published in {time.time() - t0:.0f}s: "
          f"{r1['archive_status']}, {r2['archive_status']}", flush=True)
    from recorder.layout import long_path, makedirs
    bucket_dir = os.path.join(root, "_fake_bucket")
    for key, obj in fake.objects.items():
        path = os.path.join(bucket_dir, *key.split("/"))
        makedirs(os.path.dirname(path))
        with open(long_path(path), "wb") as f:
            f.write(obj["body"])
    with open(os.path.join(root, "_demo.json"), "w") as f:
        json.dump({"bucket_recording": d1, "local_recording": d2}, f)
    catalog.dispose()


class FileBucket:
    """The fake bucket's objects, read from disk - enough of boto3's client
    for retrieval (`get_object`, `head_object`) after the world is built."""

    def __init__(self, root):
        self.root = root

    def _path(self, key):
        from recorder.layout import long_path
        return long_path(os.path.join(self.root, *key.split("/")))

    def get_object(self, Bucket, Key):
        import io
        with open(self._path(Key), "rb") as f:
            body = f.read()
        return {"Body": io.BytesIO(body), "ContentLength": len(body)}

    def head_object(self, Bucket, Key):
        return {"ContentLength": os.path.getsize(self._path(Key))}

    def list_objects_v2(self, Bucket, Prefix="", MaxKeys=1000, **kw):
        from recorder.layout import long_path
        keys = []
        for dirpath, _, files in os.walk(long_path(self.root)):
            for n in files:
                rel = os.path.relpath(os.path.join(dirpath, n), long_path(self.root))
                key = rel.replace(os.sep, "/")
                if key.startswith(Prefix):
                    keys.append({"Key": key, "Size": os.path.getsize(os.path.join(dirpath, n))})
        keys.sort(key=lambda k: k["Key"])
        return {"Contents": keys[:MaxKeys], "IsTruncated": False, "KeyCount": len(keys[:MaxKeys])}


def serve_bucket(bucket_dir, port):
    """The bucket as a browser sees it: a different origin, Range/206/416,
    NO CORS headers at all, and signed URLs that expire (403 afterwards)."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                issued, ttl = int(q["issued"][0]), int(q["X-Amz-Expires"][0])
            except (KeyError, ValueError):
                return self.send_error(403, "unsigned")
            if time.time() > issued + ttl:
                return self.send_error(403, "Request has expired")
            parts = u.path.lstrip("/").split("/", 1)
            if len(parts) != 2 or parts[0] != BUCKET:
                return self.send_error(404)
            from recorder.layout import long_path
            path = long_path(os.path.join(bucket_dir, *parts[1].split("/")))
            if not os.path.isfile(path):
                return self.send_error(404, "NoSuchKey")
            size = os.path.getsize(path)
            rng = self.headers.get("Range")
            start, end, status = 0, size - 1, 200
            if rng and rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                start = int(a) if a else max(0, size - int(b))
                end = int(b) if a and b else size - 1
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end, status = min(end, size - 1), 206
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                try:
                    while left:
                        chunk = f.read(min(left, 1 << 16))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
                except (ConnectionError, OSError):
                    pass            # the browser moved on (a seek): stop sending

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class Signer:
    def __init__(self, port):
        self.port = port

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return (f"http://127.0.0.1:{self.port}/{Params['Bucket']}/{Params['Key']}"
                f"?issued={int(time.time())}&X-Amz-Expires={ExpiresIn}"
                f"&X-Amz-Signature=demo")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "serve"])
    ap.add_argument("--dir", default=None)
    ap.add_argument("--port", type=int, default=8010)
    ap.add_argument("--bucket-port", type=int, default=8011)
    ap.add_argument("--ttl", type=int, default=900)
    ap.add_argument("--preset", default="veryfast", help="x264 preset for a new world")
    args = ap.parse_args()
    import tempfile
    root = os.path.abspath(args.dir or tempfile.mkdtemp(prefix="stage6-demo-"))
    if not os.path.exists(os.path.join(root, "_demo.json")):
        build(root, args.preset)
    if args.cmd == "build":
        print(root)
        return
    os.environ.update(RECORD_DIR=root, S3_BUCKET=BUCKET, PRESIGN_TTL_S=str(args.ttl))
    from recorder import catalog as cat
    from s3_routines.s3_store import ObjectStore
    from data_retrieval_api.app import Service, create_app
    import uvicorn

    serve_bucket(os.path.join(root, "_fake_bucket"), args.bucket_port)
    store = ObjectStore(BUCKET, client=FileBucket(os.path.join(root, "_fake_bucket")),
                        max_attempts=1, log=lambda m: None)
    svc = Service(catalog=cat.Catalog(record_dir=root), store=store,
                  presign_client=Signer(args.bucket_port),
                  export_dir=os.path.join(root, "_exports"))
    print(f"[demo] world {root}\n[demo] open http://localhost:{args.port}/  "
          f"(bucket on http://127.0.0.1:{args.bucket_port}, URL TTL {args.ttl}s)",
          flush=True)
    uvicorn.run(create_app(svc), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
