"""Frame-window behavior joins, historical zones, and read-only archive reads."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE), os.path.join(os.path.dirname(HERE), "shared")]

from stage5_fixture import FakeS3, make_real_recording
from recorder import catalog as cat
from recorder import manifest as manifests
from recorder import retrieval as rt
from recorder.annotations import AnnotationReader, BehaviorIndex, arena_geometry, annotations_window
from s3_routines.s3_store import ObjectStore
from s3_routines import publish
from data_retrieval_api.app import Service, create_app
from fastapi.testclient import TestClient


class AnnotationsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="annotations-")
        cls.catalog = cat.Catalog(record_dir=os.path.join(cls.tmp, "catalog"))
        cls.fake = FakeS3()
        cls.store = ObjectStore("test", client=cls.fake, max_attempts=1, log=lambda m: None)
        identity = {"arena_id": "openfield", "protocol_id": "angle_navigation", "rat_id": "demo_rat",
                    "operator_id": "Bobe", "experiment_id": "2026_10_09_session_4"}
        cls.local, cls.manifest = make_real_recording(cls.tmp, n_parts=2, identity=identity)
        cls.manifest["arena"] = {"source_size": [1280, 720], "feeder_radius_px": 100,
                                  "settings": {"feeder_radius_px": 100, "wall_margin_px": 40},
                                  "static_keypoints": [{"name": "feeder_1", "x": 0.5, "y": 0.25},
                                                       {"name": "feeder_2", "x_px": 900, "y_px": 600}]}
        manifests.write(cls.manifest, cls.local)
        publish.publish_recording(cls.local, catalog=cls.catalog, store=None, recorder_id="rig-a", log=lambda m: None)
        cls.recording = cls.manifest["recording"]["recording_id"]
        cls.experiment = cls.manifest["experiment"]["experiment_id"]
        cls.selection = {"experiment_id": cls.experiment, "recording_id": cls.recording,
                         "recorder_id": "rig-a", "camera_id": "cam0", "from_ns": 0, "to_ns": rt.NS}
        cls.prefix = f"experiment_data/openfield/angle_navigation/demo_rat/{identity['experiment_id']}"
        cls.export = {"recording_id": cls.recording, "experiment_id": cls.experiment,
                      "started_utc_ns": cls.manifest["recording"]["started_utc_ns"], "identity": identity,
                      "samples": [cls.sample(10, -2, 0), cls.sample(11, 1, 2),
                                  cls.sample(12, 3, 298), cls.sample(13, 299, 301)]}
        cls.behavior_dir = os.path.join(cls.local, "behavior_analysis")
        os.makedirs(cls.behavior_dir)
        cls.path = os.path.join(cls.behavior_dir, "Bobe_localtime.json")
        with open(cls.path, "w", encoding="utf8") as f:
            json.dump(cls.export, f)
        cls.svc = Service(catalog=cls.catalog, store=None, export_dir=os.path.join(cls.tmp, "exports"))
        cls.client = TestClient(create_app(cls.svc))

    @classmethod
    def sample(cls, seq, first, last):
        return {"rel_ns": str(last * rt.NS // 5), "sample": {
            "seq": seq, "first_frame_id": first, "last_frame_id": last, "session_id": "s-0001",
            "state": "ORIENTED_TO_TARGET", "target_reward_site": 'feeder_2',
            "stimulus_recommendation": {"sound": {"state": "on"}},
            "reward_recommendation": {"feed_now": False, "feeder": 2}}}

    @classmethod
    def heartbeat(cls, seq, rel_ns=None):
        row = cls.sample(seq, 0, 0)
        row["rel_ns"] = rel_ns
        row["sample"].update(first_frame_id=None, last_frame_id=None,
                             state="NO_HEADING", published_utc_ns="1791555370050288199",
                             window_ms=100)
        return row

    @classmethod
    def tearDownClass(cls):
        cls.svc._exports.shutdown(wait=True)
        cls.catalog.dispose()
        shutil.rmtree(cls.tmp)

    def test_exact_frame_windows_and_no_interpolation(self):
        index = BehaviorIndex(self.export)
        self.assertEqual(index.at(0)["seq"], "10")
        self.assertEqual(index.at(1)["seq"], "11")
        self.assertEqual(index.at(2)["seq"], "11")
        self.assertIsNone(index.at(302))
        self.assertIsNone(index.at(-3))

    def test_empty_windows_are_diagnostics_not_frame_labels(self):
        first = self.sample(1, 0, 3)
        empty = self.heartbeat(2, first["rel_ns"])
        index = BehaviorIndex({"samples": [first, empty, self.sample(3, 4, 5)]})
        self.assertEqual(index.at(3)["seq"], "1")
        self.assertEqual(index.at(3)["state"], "ORIENTED_TO_TARGET")
        self.assertEqual(index.at(4)["seq"], "3")
        self.assertEqual([s["seq"] for s in index.samples], ["1", "3"])
        self.assertEqual(index.empty_windows[0]["seq"], "2")
        self.assertEqual(index.empty_windows[0]["state"], "NO_HEADING")
        self.assertEqual(index.empty_windows[0]["rel_ns"], first["rel_ns"])
        self.assertEqual(index.empty_windows[0]["published_utc_ns"],
                         "1791555370050288199")
        self.assertIsNone(index.empty_windows[0]["first_frame_id"])

    def test_only_empty_windows_have_no_frame_annotations(self):
        index = BehaviorIndex({"samples": [self.heartbeat(1)]})
        self.assertEqual(index.samples, [])
        self.assertEqual(len(index.empty_windows), 1)
        self.assertIsNone(index.at(0))
        self.assertIsNone(index.empty_windows[0]["rel_ns"])

    def test_malformed_windows_are_still_rejected(self):
        for field, value in [("first_frame_id", None), ("last_frame_id", None),
                             ("first_frame_id", "invalid"), ("seq", None)]:
            with self.subTest(field=field, value=value):
                row = self.sample(1, 0, 3)
                row["sample"][field] = value
                with self.assertRaises(rt.ArchiveInconsistent):
                    BehaviorIndex({"samples": [row]})
        for field in ("first_frame_id", "last_frame_id"):
            with self.subTest(missing=field):
                row = self.heartbeat(1)
                del row["sample"][field]
                with self.assertRaises(rt.ArchiveInconsistent):
                    BehaviorIndex({"samples": [row]})
        with self.assertRaises(rt.ArchiveInconsistent):
            BehaviorIndex({"samples": [self.sample(1, 4, 3)]})

    def test_empty_windows_keep_identity_and_sequence_validation(self):
        row = self.heartbeat(1)
        row["sample"]["recording_id"] = "another_recording"
        with self.assertRaisesRegex(rt.ArchiveInconsistent, "another recording"):
            BehaviorIndex({"recording_id": "this_recording", "samples": [row]})
        for rows in ([self.sample(1, 0, 3), self.heartbeat(1)],
                     [self.heartbeat(1), self.heartbeat(1)]):
            with self.subTest(rows=rows):
                with self.assertRaisesRegex(rt.ArchiveInconsistent, "duplicated"):
                    BehaviorIndex({"samples": rows})

    def test_api_keeps_labels_with_empty_windows_and_returns_diagnostics(self):
        export = dict(self.export, samples=[
            self.export["samples"][0], self.heartbeat(20, self.export["samples"][0]["rel_ns"]),
            self.export["samples"][1], self.heartbeat(21, self.export["samples"][1]["rel_ns"]),
            *self.export["samples"][2:]])
        try:
            with open(self.path, "w", encoding="utf8") as f:
                json.dump(export, f)
            with patch.object(self.svc, "annotations", AnnotationReader()):
                response = self.client.get(f"/api/v1/experiments/{self.experiment}/annotations", params={
                    "recording_id": self.recording, "recorder_id": "rig-a", "start_s": 0, "end_s": 1})
            self.assertEqual(response.status_code, 200, response.text)
            doc = response.json()
            self.assertEqual(doc["annotations"]["behavior_status"], "available")
            self.assertEqual([f["behavior_seq"] for f in doc["frames"]], ["10", "11", "11", "12", "12"])
            diagnostics = doc["annotations"]["behavior_diagnostics"]
            self.assertEqual(diagnostics["empty_window_count"], 2)
            self.assertEqual([s["seq"] for s in diagnostics["empty_windows"]], ["20", "21"])
            self.assertTrue(all(s["state"] == "ORIENTED_TO_TARGET" for s in doc["samples"]))
        finally:
            with open(self.path, "w", encoding="utf8") as f:
                json.dump(self.export, f)

    def test_api_returns_recommendations_and_named_zones(self):
        response = self.client.get(f"/api/v1/experiments/{self.experiment}/annotations", params={
            "recording_id": self.recording, "recorder_id": "rig-a", "start_s": 0, "end_s": 1})
        self.assertEqual(response.status_code, 200, response.text)
        doc = response.json()
        self.assertEqual([f["behavior_seq"] for f in doc["frames"]], ["10", "11", "11", "12", "12"])
        self.assertEqual(doc["samples"][1]["stimulus_recommendation"], {"sound": {"state": "on"}})
        self.assertEqual(doc["samples"][1]["reward_recommendation"]["feed_now"], False)
        zone = doc["annotations"]["arena"]["zones"][0]
        self.assertEqual((zone["name"], zone["x"], zone["y"], zone["radius_px"]), ("feeder_1", 640, 180, 100))
        self.assertTrue(all(isinstance(f["frame_id"], str) for f in doc["frames"]))

    def test_window_crossing_video_part(self):
        doc = annotations_window(self.catalog, dict(self.selection, from_ns=int(59.6 * rt.NS),
                                  to_ns=int(60.6 * rt.NS)), reader=AnnotationReader())
        rows = {f["frame_id"]: f for f in doc["frames"]}
        self.assertEqual(rows["299"]["behavior_seq"], rows["300"]["behavior_seq"])
        self.assertNotEqual(rows["299"]["part_id"], rows["300"]["part_id"])
        self.assertLess(rows["300"]["part_time_s"], rows["299"]["part_time_s"])
        self.assertIsNone(rows["302"]["behavior_seq"])

    def test_historical_radius_outranks_current_protocol(self):
        protocol = {"thresholds": {"feeder_radius_approach_px": 999}}
        geometry = arena_geometry(self.manifest, protocol)
        self.assertEqual(geometry["zones"][0]["radius_px"], 100)
        self.assertEqual(geometry["zones"][0]["radius_source"], "recording manifest")

    def test_read_only_protocol_fallback_and_zero(self):
        geometry = arena_geometry({"camera": {"width": 1280, "height": 720},
            "arena": {"static_keypoints": [{"name": "feeder_1", "x": 0.5, "y": 0.5}]}},
            {"thresholds": {"feeder_radius_approach_px": 0}})
        self.assertEqual(geometry["zones"][0]["radius_px"], 0)
        self.assertEqual(geometry["zones"][0]["radius_source"], "current protocol")

    def test_overlap_is_rejected(self):
        with self.assertRaises(rt.ArchiveInconsistent):
            BehaviorIndex({"samples": [self.sample(1, 0, 3), self.sample(2, 3, 5)]})

    def test_local_behavior_does_not_need_a_bucket(self):
        class OfflineStore:
            def list_keys(self, *a, **kw):
                raise AssertionError("local annotations should not list the bucket")
        doc = annotations_window(self.catalog, self.selection, store=OfflineStore(), reader=AnnotationReader())
        self.assertEqual(doc["annotations"]["behavior_status"], "available")

    def test_corrupt_behavior_preserves_zones(self):
        bad = os.path.join(self.behavior_dir, "bad.json")
        try:
            with open(bad, "w", encoding="utf8") as f:
                f.write("broken JSON")
            doc = annotations_window(self.catalog, self.selection, reader=AnnotationReader())
            self.assertEqual(doc["annotations"]["behavior_status"], "error")
            self.assertEqual(doc["annotations"]["arena"]["zones"][0]["radius_px"], 100)
        finally:
            os.unlink(bad)

    def test_large_api_window_rejected(self):
        response = self.client.get(f"/api/v1/experiments/{self.experiment}/annotations", params={
            "recording_id": self.recording, "recorder_id": "rig-a", "end_s": 121})
        self.assertEqual(response.status_code, 422)

    def test_bucket_only_and_other_recording_excluded(self):
        remote = cat.Catalog(record_dir=os.path.join(self.tmp, "remote"))
        try:
            with open(os.path.join(self.local, "manifest.json"), encoding="utf8") as f:
                manifest = json.load(f)
            mkey = manifest["manifest_object_key"]
            res = cat.ingest_manifest(remote, manifest, recorder_id="rig-a", origin=cat.SYNCED,
                                      bucket="test", archive_status=cat.COMPLETE)
            for obj in cat.objects_of(remote, res["recording_pk"]):
                source = os.path.join(self.local, obj.local_path)
                with open(source, "rb") as f:
                    self.fake.put_object(Bucket="test", Key=obj.object_key, Body=f.read())
                cat.set_object_state(remote, obj.id, cat.CATALOGED, bucket="test")
            self.fake.put_object(Bucket="test", Key=mkey, Body=json.dumps(manifest).encode())
            bkey = self.prefix + "/behavior_analysis/local_name.json"
            with_empty = dict(self.export, samples=[*self.export["samples"], self.heartbeat(20)])
            self.fake.put_object(Bucket="test", Key=bkey, Body=json.dumps(with_empty).encode())
            self.fake.put_object(Bucket="test", Key=self.prefix + "/behavior_analysis/other.json",
                                 Body=json.dumps(dict(self.export, recording_id="other")).encode())
            cat.set_recording_status(remote, res["recording_pk"], archive_status=cat.COMPLETE, published=True)
            before = len(self.fake.calls)
            doc = annotations_window(remote, self.selection, store=self.store, reader=AnnotationReader())
            self.assertEqual(doc["annotations"]["behavior_status"], "available")
            self.assertEqual(doc["frames"][0]["behavior_seq"], "10")
            self.assertEqual(doc["annotations"]["behavior_diagnostics"]["empty_window_count"], 1)
            self.assertFalse(any(op in ("put", "upload", "delete") for op, _ in self.fake.calls[before:]))
            # Wrong capture-start provenance must never match reused frame IDs.
            wrong = dict(self.export, started_utc_ns="1")
            self.fake.put_object(Bucket="test", Key=bkey, Body=json.dumps(wrong).encode())
            doc = annotations_window(remote, self.selection, store=self.store, reader=AnnotationReader())
            self.assertEqual(doc["annotations"]["behavior_status"], "missing")
            self.assertTrue(all(f["behavior_seq"] is None for f in doc["frames"]))
        finally:
            remote.dispose()


if __name__ == "__main__":
    unittest.main()
