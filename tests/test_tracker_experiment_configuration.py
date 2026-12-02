"""Tracker endpoints and readiness invalidation without capture/hardware."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "server"), str(ROOT / "shared"), str(ROOT / "tests")]
from test_experiment_configuration import fixture
from experiment_config import build
import config
import experiment_state
import protocol_state
import routes_http
import state
import static_points
from fastapi import FastAPI
import httpx
from session import SessionError


class TrackerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patch = patch.object(config, "ARENA_CONFIG", str(Path(self.temp.name) / "arena.json"))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.status_patch = patch.object(state.sessions, "status", return_value={"recording": False})
        self.status_patch.start()
        self.addCleanup(self.status_patch.stop)
        experiment_state.configuration = None
        experiment_state.ready = False
        protocol_state.refresh()
        protocol, ids, scene = fixture()
        self.configuration = build(protocol, ids, scene)
        static_points.current.update(scene, mismatch=None)
        static_points.republish()
        state.capture_state.update(state="running", mode="camera")
        app = FastAPI()
        app.include_router(routes_http.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tracker")
        self.addAsyncCleanup(self.client.aclose)

    async def configure(self):
        reply = await self.client.put("/experiment/configuration", json=self.configuration)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertFalse(reply.json()["ready"])

    async def activate(self):
        return await self.client.post("/experiment/activate", json={"config_revision": self.configuration["config_revision"]})

    async def test_configuration_activation_and_new_frame_fields(self):
        await self.configure()
        reply = await self.activate()
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertTrue(reply.json()["ready"])
        fields = static_points.payload_fields()
        self.assertEqual(fields["thresholds"], self.configuration["thresholds"])
        self.assertEqual(fields["zones"], self.configuration["zones"])
        self.assertEqual(fields["config_revision"], self.configuration["config_revision"])
        self.assertEqual(set(fields), {"thresholds", "zones", "config_revision"})
        self.assertEqual(static_points.manifest_section()["experiment_configuration"], self.configuration)

    async def test_switching_smart_mode_claims_a_new_session_and_is_locked_during_recording(self):
        await self.configure()
        protocol, ids, scene = fixture()
        self.configuration = build(protocol, ids, scene, {"smart_target_selection": True})
        with patch.object(routes_http.identity, "end_session") as end:
            await self.configure()
            end.assert_called_once()
        self.assertTrue((await self.client.get("/recording/status")).json()["smart_target_selection"])
        with patch.object(state.sessions, "status", return_value={"recording": True}):
            response = await self.client.put("/experiment/configuration", json=build(protocol, ids, scene))
            self.assertEqual(response.status_code, 409)

    async def test_geometry_edit_disarms_and_removes_frame_revision(self):
        await self.configure()
        await self.activate()
        points = copy.deepcopy(static_points.current["points"])
        points[0]["x"] = .33
        response = await self.client.put("/static_keypoints", json={"points": points})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(experiment_state.ready)
        self.assertIsNone(static_points.payload_fields()["config_revision"])
        self.assertEqual((await self.activate()).status_code, 409)

    async def test_direct_old_start_and_identity_change_are_refused(self):
        await self.configure()
        await self.activate()
        self.assertEqual((await self.client.post("/recording/start", json={})).status_code, 409)
        self.assertEqual((await self.client.put("/identity", json={"rat_id": "other"})).status_code, 409)
        # Supplying the acknowledged revision passes the new gate to the existing session guard.
        with patch.object(state.sessions, "start", side_effect=SessionError("reached_session_start")):
            response = await self.client.post("/recording/start", json={"config_revision": self.configuration["config_revision"]})
        self.assertIn("reached_session_start", response.text)

    async def test_configuration_change_during_recording_is_refused(self):
        await self.configure()
        with patch.object(state.sessions, "status", return_value={"recording": True}):
            response = await self.client.put("/experiment/configuration", json=self.configuration)
        self.assertEqual(response.status_code, 409)

    async def test_camera_requirements_are_validated(self):
        protocol, ids, scene = fixture()
        protocol["camera_params"] = {"width": 640, "height": 480}
        self.configuration = build(protocol, ids, scene)
        await self.configure()
        response = await self.activate()
        self.assertEqual(response.status_code, 409)
        self.assertIn("camera width", response.text)


if __name__ == "__main__":
    unittest.main()
