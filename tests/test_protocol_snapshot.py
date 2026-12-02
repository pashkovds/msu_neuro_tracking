"""Recording metadata uses the adopted protocol, frozen in its journal.

Run from the repository root: python tests/test_protocol_snapshot.py
"""

import copy
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "server"), str(REPO / "shared")]

from recorder import identity, layout, metadata
from recorder.recorder import Recorder
from recorder.recover import recover_recording


class ProtocolSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.ids = identity.resolve(self.root, ids={
            "arena_id": "arena", "protocol_id": "task",
            "rat_id": "rat", "operator_id": "operator"})
        self.camera = {"width": 1280, "height": 720, "fps": 30}
        self.tracking = {"model_name": "model", "yolo_conf": 0.3, "vis_min": 0.25}
        self.arena = {
            "circle_px": {"x": 640, "y": 360, "r": 330},
            "feeder_radius_px": 40, "pixels_per_cm": 9.6,
            "static_keypoints": [
                {"name": f"feeder_{i}", "x_px": 100 * i, "y_px": 200}
                for i in range(1, 5)]}
        self.protocol = metadata.protocol_document(self.ids, self.camera, self.arena)
        self.protocol_path = (Path(identity.local_dir(self.root, self.ids)).parent
                              / metadata.PROTOCOL_NAME)
        self.protocol_path.parent.mkdir(parents=True, exist_ok=True)
        self.stale = json.dumps({"environment_params": {"zones": []}}).encode()
        self.protocol_path.write_bytes(self.stale)
        self.expected = [
            {"id": "arena", "center": [640, 360], "radius": 330},
            *[{"id": f"feeder_{i}", "center": [100 * i, 200]}
              for i in range(1, 5)]]

    def write_metadata(self, **kwargs):
        result = metadata.write_all(
            self.root, self.ids, self.camera, self.tracking, "recording_test",
            self.arena, log=lambda *_: None, **kwargs)
        self.assertIn("experiment", result["paths"], result)
        return json.loads(Path(result["paths"]["experiment"]).read_text())

    def read_session(self):
        session = self.ids["experiment_id"]
        path = Path(identity.local_dir(self.root, self.ids, session)) / f"{session}_metadata.json"
        return json.loads(path.read_text())

    def start_recorder(self, smart=False):
        rid = layout.allocate_recording_id(layout.recordings_dir(self.root, self.ids))
        session = {
            "experiment_id": self.ids["experiment_id"], "recording_id": rid,
            "camera_id": "cam0", "name": "snapshot test", "subject_id": "rat",
            "notes": None, "started_utc_ns": str(time.time_ns()),
            "started_utc": "2026-10-09T09:00:00Z",
            "started_mono_ns": str(time.monotonic_ns()),
            "timestamp_source": "host_receive", "source_mode": "camera"}
        rec = Recorder(sink="disk", record_dir=self.root, log=lambda *_: None)
        self.addCleanup(rec.stop)
        rec.start(session, source_width=1280, source_height=720, nominal_fps=30,
                  model_name="model", conf_threshold=0.3, vis_min=0.25,
                  arena=self.arena, identity=self.ids,
                  protocol_snapshot=self.protocol, smart_target_selection=smart)
        return rec

    def test_snapshot_overrides_stale_local_protocol_without_reading_it(self):
        original_read = metadata._read

        def read(path):
            self.assertNotEqual(Path(path), self.protocol_path)
            return original_read(path)

        with patch.object(metadata, "_read", side_effect=read):
            doc = self.write_metadata(protocol_snapshot=self.protocol)
        self.assertEqual(doc["zone_positions"], self.expected)
        self.assertEqual(self.protocol_path.read_bytes(), self.stale)

    def test_snapshot_controls_declared_subset(self):
        self.protocol["environment_params"]["zones"] = [
            {"id": "feeder", "entity": "reward", "shape": "point", "quantity": 2},
            {"id": "sound", "entity": "stimulus", "shape": "external"}]
        doc = self.write_metadata(protocol_snapshot=self.protocol)
        self.assertEqual(doc["zone_positions"], self.expected[1:3])

    def test_explicit_empty_zones_remain_empty(self):
        doc = self.write_metadata(protocol_snapshot={"environment_params": {"zones": []}})
        self.assertEqual(doc["zone_positions"], [])

    def test_explicit_missing_protocol_does_not_use_local_file(self):
        doc = self.write_metadata(protocol_snapshot=None)
        self.assertEqual(doc["zone_positions"], self.expected)

    def test_historical_caller_retains_local_protocol_fallback(self):
        self.protocol["environment_params"]["zones"] = [
            {"id": "feeder", "entity": "reward", "shape": "point", "quantity": 2}]
        self.protocol_path.write_text(json.dumps(self.protocol))
        doc = self.write_metadata()
        self.assertEqual(doc["zone_positions"], self.expected[1:3])

    def test_normal_stop_uses_frozen_protocol(self):
        snapshot = copy.deepcopy(self.protocol)
        rec = self.start_recorder()
        self.protocol["environment_params"]["zones"].clear()
        self.assertEqual(rec.journal.meta("protocol_snapshot"), snapshot)
        out = rec.stop()
        self.assertEqual(self.read_session()["zone_positions"], self.expected)
        self.assertIs(self.read_session()["smart_target_selection"], False)
        self.assertEqual(self.read_session()["recordings"],
                         [Path(out["dir"]).name])
        self.assertEqual(self.protocol_path.read_bytes(), self.stale)

    def test_smart_mode_is_frozen_in_journal_and_session_metadata(self):
        rec = self.start_recorder(smart=True)
        self.assertIs(rec.journal.meta("smart_target_selection"), True)
        rec.stop()
        self.assertIs(self.read_session()["smart_target_selection"], True)

    def test_crash_recovery_uses_persisted_protocol(self):
        rec = self.start_recorder(smart=True)
        self.protocol["environment_params"]["zones"].clear()
        # Exit after the journal was committed, before writing a manifest.
        # No frames are needed to test recovery of the session description.
        rec._running = False
        rec.frames.close()
        rec.results.close()
        rec._finalize_q.put(None)
        for thread in rec._threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        rec._threads = []
        rec.journal.close()
        rec.journal = None
        rec_dir = rec.rec_dir
        self.assertFalse((Path(rec_dir) / "manifest.json").exists())

        report = recover_recording(rec_dir, log=lambda *_: None)
        self.assertFalse(report["skipped"])
        self.assertIs(self.read_session()["smart_target_selection"], True)
        self.assertEqual(self.read_session()["zone_positions"], self.expected)
        self.assertEqual(self.protocol_path.read_bytes(), self.stale)

    def test_recording_api_passes_adopted_protocol(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import routes_http

        app = FastAPI()
        app.include_router(routes_http.router)
        with (patch.dict(routes_http.state.capture_state,
                         {"state": "running", "mode": "camera", "detail": ""}),
              patch.dict(routes_http.static_points.current, {"pixels_per_cm": 9.6}),
              patch.object(routes_http.protocol_state, "adopted",
                           return_value={"found": True, "protocol": self.protocol}),
              patch.object(routes_http.config, "RECORD_SINK", "null"),
              patch.object(routes_http.state, "sessions") as sessions,
              patch.object(routes_http.state, "recorder") as rec):
            sessions.start.return_value = {
                "name": "test", "identity": self.ids,
                "experiment_id": self.ids["experiment_id"], "recording_id": "recording_test"}
            rec.status.return_value = {}
            response = TestClient(app).post("/recording/start", json={})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(rec.start.call_args.kwargs["protocol_snapshot"], self.protocol)


if __name__ == "__main__":
    unittest.main()
