"""Recording/publishing must never create or overwrite authored protocols.

Run from the repository root: python tests/test_protocol_readonly.py
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recorder import identity, metadata
from s3_routines import publish


class Store:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.writes = []

    def get_bytes(self, key, missing_ok=False):
        return self.objects.get(key)

    def put_bytes(self, key, body, content_type):
        self.writes.append(key)
        self.objects[key] = body

    def key_for(self, key):
        return key


with tempfile.TemporaryDirectory() as root:
    ids = identity.resolve(root, ids={"arena_id": "arena", "protocol_id": "task",
                                     "rat_id": "rat", "operator_id": "operator"})
    protocol_path = Path(identity.local_dir(root, ids)).parent / metadata.PROTOCOL_NAME
    camera = {"width": 1280, "height": 720, "fps": 30}
    tracking = {"model_name": "model", "yolo_conf": 0.3, "vis_min": 0.25}
    rid = "recording_00001_2026.10.08_12.00"
    metadata.write_all(root, ids, camera, tracking, rid, log=lambda *_: None)
    assert not protocol_path.exists(), "recording created a protocol"
    authored = b'{"description": "manually authored", "environment_params": {"zones": []}}\n'
    protocol_path.write_bytes(authored)
    metadata.write_all(root, ids, camera, tracking, rid, log=lambda *_: None)
    assert protocol_path.read_bytes() == authored, "recording changed an authored protocol"

    rec_dir = Path(identity.local_dir(root, ids, ids["experiment_id"])) / "video_tracking" / rid
    rec_dir.mkdir(parents=True)
    protocol_key = metadata.object_keys(ids)["protocol"]
    for remote in (None, b'{"description": "newer S3 protocol"}'):
        store = Store({protocol_key: remote} if remote is not None else {})
        report = {"errors": []}
        publish._upload_session_metadata(store, str(rec_dir), {"identity": ids},
                                         report, lambda *_: None)
        assert store.objects.get(protocol_key) == remote, "publisher changed S3 protocol"
        assert protocol_key not in store.writes, "publisher uploaded protocol"
        assert set(store.writes) == {metadata.object_keys(ids)["rat"],
                                     metadata.object_keys(ids)["experiment"]}, store.writes
        assert not report["errors"], report
    protocol_path.write_bytes(b"invalid manual JSON\n")
    metadata.write_all(root, ids, camera, tracking, rid, log=lambda *_: None)
    assert protocol_path.read_bytes() == b"invalid manual JSON\n", "invalid protocol overwritten"

print("ALL PASS: protocol files remain manual inputs locally and in S3")
