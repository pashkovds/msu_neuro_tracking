"""Shared fixture for the Stage 4 suites: an in-memory S3 and a recording tree.

Imported by test_stage4.py (the unit-level suite) and test_stage4_cli.py (the
CLI and HTTP surface), so both exercise exactly the same shapes.
"""

import hashlib
import io
import os
import sys
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path[:0] = [REPO, os.path.join(REPO, "shared")]

# What recorder/identity.py resolves at the start of every recording: the four
# registry ids and the session claimed for them. There is no longer such a
# thing as a recording without one, so the fixtures carry this unless a test
# wants particular ids.
DEFAULT_IDENTITY = {
    "arena_id": "test_arena", "protocol_id": "test_protocol",
    "rat_id": "test_rat", "operator_id": "test_operator",
    "experiment_id": "2026_09_15_session_1",
    "archive_prefix": "experiment_data/test_arena/test_protocol/test_rat/"
                      "2026_09_15_session_1",
}

# --------------------------------------------------------------- the S3 double

def client_error(code, status, op="HeadObject"):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": code},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, op)


class FakeS3:
    """Enough of the S3 API for the uploader, plus fault injection."""

    def __init__(self):
        self.objects = {}          # key -> {body, meta, content_type}
        self.calls = []            # ordered (op, key) - lets us assert ORDER
        self.fail_on = {}          # (op, key) or (op, None) -> exception factory
        self.multipart_keys = set()

    # ------------------------------------------------------------- faults
    def _maybe_fail(self, op, key):
        for probe in ((op, key), (op, None)):
            fn = self.fail_on.get(probe)
            if fn is None:
                continue
            if callable(fn):
                exc = fn()
                if exc is not None:
                    raise exc
            else:
                raise fn

    # --------------------------------------------------------------- api
    def head_object(self, Bucket, Key):
        self.calls.append(("head", Key))
        self._maybe_fail("head", Key)
        obj = self.objects.get(Key)
        if obj is None:
            raise client_error("404", 404, "HeadObject")
        return {"ContentLength": len(obj["body"]),
                "ETag": '"%s-2"' % hashlib.md5(obj["body"]).hexdigest(),
                "Metadata": dict(obj["meta"]),
                "ContentType": obj["content_type"]}

    def put_object(self, Bucket, Key, Body, ContentType=None, Metadata=None):
        self.calls.append(("put", Key))
        self._maybe_fail("put", Key)
        body = Body if isinstance(Body, bytes) else Body.read()
        self.objects[Key] = {"body": body, "meta": dict(Metadata or {}),
                             "content_type": ContentType}
        return {"ETag": '"x"'}

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None, Config=None):
        self.calls.append(("upload", Key))
        self._maybe_fail("upload", Key)
        with open(Filename, "rb") as f:
            body = f.read()
        extra = ExtraArgs or {}
        if Config is not None and len(body) >= Config.multipart_threshold:
            self.multipart_keys.add(Key)
        self.objects[Key] = {"body": body, "meta": dict(extra.get("Metadata") or {}),
                             "content_type": extra.get("ContentType")}

    def get_object(self, Bucket, Key):
        self.calls.append(("get", Key))
        self._maybe_fail("get", Key)
        obj = self.objects.get(Key)
        if obj is None:
            raise client_error("NoSuchKey", 404, "GetObject")
        return {"Body": io.BytesIO(obj["body"]),
                "ContentLength": len(obj["body"])}

    def list_objects_v2(self, Bucket, Prefix="", MaxKeys=1000,
                        ContinuationToken=None, Delimiter=None):
        self.calls.append(("list", Prefix if not Delimiter
                           else Prefix + " " + Delimiter))
        self._maybe_fail("list", Prefix)
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        if not Delimiter:
            return {"Contents": [{"Key": k,
                                  "Size": len(self.objects[k]["body"])}
                                 for k in keys], "IsTruncated": False}
        # Delimited, as S3 does it: everything with the delimiter in its tail
        # collapses into a CommonPrefix up to and including that delimiter,
        # and only the keys without one come back as Contents. This is what
        # makes "which arenas exist" one request instead of a walk over every
        # object in the archive.
        flat, folders = [], set()
        for k in keys:
            tail = k[len(Prefix):]
            cut = tail.find(Delimiter)
            if cut < 0:
                flat.append(k)
            else:
                folders.add(Prefix + tail[:cut + len(Delimiter)])
        return {"Contents": [{"Key": k, "Size": len(self.objects[k]["body"])}
                             for k in flat],
                "CommonPrefixes": [{"Prefix": p} for p in sorted(folders)],
                "IsTruncated": False}

    def delete_object(self, Bucket, Key):
        self.calls.append(("delete", Key))
        self.objects.pop(Key, None)

    # ------------------------------------------------------------ helpers
    def keys(self, prefix=""):
        return sorted(k for k in self.objects if k.startswith(prefix))

    def order_of(self, key):
        for i, (op, k) in enumerate(self.calls):
            if k == key and op in ("put", "upload"):
                return i
        return -1


# ------------------------------------------------------- a recording on disk

def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def make_recording(root, experiment=None,
                  recording="recording_00001_2026.09.15_10.00", n_parts=2,
                  camera="cam0", complete=True, capture_status="STOPPED",
                  recorder_id="rig-a", started=None, part_states=None,
                  keypoint_rows=None, frames_rows=None, gaps=None,
                  video_bytes=4096, identity=None):
    """A minimal but structurally honest recording tree + manifest.

    `identity`: the four registry ids plus the session. It decides the whole
    path now, local and remote alike, so it is defaulted rather than optional -
    a recording without one can no longer be made, since /recording/start
    resolves it before the session exists and refuses without it.

    `experiment` is accepted and ignored. It named the old local-only tree
    (experiment_<EXPERIMENT_NAME>/recordings/), which no longer exists; the
    session in `identity` is what that level became.
    """
    from recorder import manifest as manifest_mod
    from recorder.layout import archive_key, local_path, makedirs

    identity = identity or DEFAULT_IDENTITY

    def object_key(exp, rec, *parts):
        return archive_key(identity, rec, *parts)

    # The local tree IS the key tree - one layout.
    rec_dir = local_path(root, identity, recording)
    cam_dir = os.path.join(rec_dir, "cameras", camera)
    dirs = {k: os.path.join(cam_dir, k) for k in ("video", "frames")}
    dirs["analysis"] = os.path.join(cam_dir, "analysis")
    for d in dirs.values():
        makedirs(d)
    # A real recording always has one. Publication does not read it, but
    # `recorder list` and `recover` key off it, so the fixture carries it.
    open(os.path.join(rec_dir, "journal.sqlite"), "ab").close()

    started = started or datetime(2026, 9, 15, 10, 0, 0, tzinfo=timezone.utc)
    started_ns = int(started.timestamp() * 1e9)
    objects, parts, chunks = [], [], []

    def write(path, payload, kind, key_parts):
        with open(path, "wb") as f:
            f.write(payload)
        digest = sha256_bytes(payload)
        objects.append({
            "kind": kind, "sha256": digest, "size_bytes": len(payload),
            "local_path": os.path.relpath(path, rec_dir).replace(os.sep, "/"),
            "object_key": object_key(experiment, recording, *key_parts),
            "content_type": "video/mp4" if kind == "video"
                            else "application/vnd.apache.parquet",
        })
        return digest, objects[-1]["object_key"]

    for i in range(n_parts):
        state = (part_states or {}).get(i, "LOCAL_READY")
        body = (f"video-part-{i}-".encode() * (video_bytes // 8 + 2))[:video_bytes]
        digest = sha256_bytes(body)
        name = f"vid_{i:05d}.mp4"
        _, vkey = write(os.path.join(dirs["video"], name), body, "video",
                        ("cameras", camera, "video", name))
        frame_count = 600
        parts.append({
            "part_index": i, "video_part_id": f"part-{i}", "state": state,
            "start_rel_ns": i * 60_000_000_000,
            "end_rel_ns": (i + 1) * 60_000_000_000,
            "first_frame_id": i * 600, "last_frame_id": (i + 1) * 600 - 1,
            "frame_count": frame_count, "probe_frame_count": frame_count,
            "probe_duration_ns": 60_000_000_000,
            "time_base": {"num": 1, "den": 1_000_000},
            "object_key": vkey, "sha256": digest, "reason": None,
        })

        fname = f"frames_{i:05d}.parquet"
        fbody = (f"frames-{i}-".encode() * 32)
        _, fkey = write(os.path.join(dirs["frames"], fname), fbody, "frames",
                        ("cameras", camera, "frames", fname))
        kname = f"keypoints_{i:05d}.parquet"
        kbody = (f"keypoints-{i}-".encode() * 32)
        _, kkey = write(os.path.join(dirs["analysis"], kname), kbody, "keypoints",
                        ("cameras", camera, "analysis", kname))
        chunks.append({"id": f"f{i}", "kind": "frames", "part_index": i,
                       "analysis_run_id": None,
                       "start_rel_ns": i * 60_000_000_000,
                       "end_rel_ns": (i + 1) * 60_000_000_000,
                       "row_count": (frames_rows or {}).get(i, frame_count),
                       "state": "LOCAL_READY", "object_key": fkey,
                       "sha256": objects[-2]["sha256"], "reason": None})
        chunks.append({"id": f"k{i}", "kind": "keypoints", "part_index": i,
                       "analysis_run_id": "analysis_1",
                       "start_rel_ns": i * 60_000_000_000,
                       "end_rel_ns": (i + 1) * 60_000_000_000,
                       "row_count": (keypoint_rows or {}).get(i, frame_count),
                       "state": "LOCAL_READY", "object_key": kkey,
                       "sha256": objects[-1]["sha256"], "reason": None})

    doc = {
        "schema_version": 1,
        "generated_utc": started.isoformat(),
        # The session IS the experiment id now - the same value the identity
        # block carries, which is what the catalog keys the session row on.
        "experiment": {"experiment_id": identity["experiment_id"],
                       "name": "test run",
                       "subject_id": "rat-7", "notes": None},
        "identity": dict(identity) if identity else None,
        "recording": {
            "recording_id": recording, "capture_status": capture_status,
            "status_detail": None, "archive_status": "PENDING",
            "complete": complete,
            "started_utc": started.isoformat(), "started_utc_ns": str(started_ns),
            "ended_utc_ns": str(started_ns + n_parts * 60_000_000_000),
            "ended_utc": (started + timedelta(seconds=60 * n_parts)).isoformat(),
            "duration_ns": str(n_parts * 60_000_000_000),
            "first_frame_id": 0, "last_frame_id": n_parts * 600 - 1,
            "frames_journalled": n_parts * 600,
            "results_journalled": n_parts * 600,
        },
        "camera": {"camera_id": camera, "width": 1280, "height": 720,
                   "nominal_fps": 30.0, "timestamp_source": "host_receive",
                   "source_mode": "camera", "settings": {"focus": 40}},
        "analysis": {"analysis_run_id": "analysis_1", "model_name": "best.pt",
                     "model_hash": "abc123", "keypoint_names": ["nose", "tail"],
                     "conf_threshold": 0.3,
                     "primary_selection": "highest_confidence_within_0.1_then_largest_box",
                     "coordinate_convention": "original_image_pixels_top_left_xy",
                     "detection_status_counts": {"detected": n_parts * 600}},
        "encoding": {"codec": "libx264", "preset": "veryfast", "crf": 23,
                     "part_seconds": 60, "keyframe_seconds": 2,
                     "encode_size": None,
                     "time_base": {"num": 1, "den": 1_000_000},
                     "pts_origin": "part_start"},
        "parts": parts, "chunks": chunks, "objects": objects,
        "gaps": gaps if gaps is not None else {
            "frames_dropped": 0, "frames_encoder_error": 0,
            "frames_stored": n_parts * 600, "missing_result": 0,
            "late_results": 0, "parts_failed": [], "queue_rejections": {},
            "fatal": None},
        "events": [],
        "recorder": {"recorder_id": recorder_id, "validate_decode": True},
    }
    written = manifest_mod.write(doc, rec_dir)
    doc["manifest_sha256"] = written["sha256"]
    # write() hashes a copy, so mirror back the two fields it adds - a caller
    # comparing the returned doc against the file should not see a difference.
    doc["manifest_object_key"] = written["object_key"]
    return rec_dir, doc


