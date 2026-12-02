"""Canonical configuration and real hub-facing controller socket contract."""
import asyncio
import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "shared"), str(ROOT / "clients")]
from experiment_config import build, digest, legacy_geometry, pixel_zones, validate
import controller_api
import judge
import websockets


def fixture():
    protocol = {
        "arena_id": "open_field", "protocol_id": "task",
        "thresholds": {"feeder_radius_approach_px": 40, "delta_correct_angle_deg": 20,
                       "wall_margin_px": 30, "pedal_margin_px": 12},
        "environment_params": {"zones": [
            {"id": "arena", "shape": "circle", "entity": "static", "quantity": 1,
             "margin_param": "wall_margin_px", "margin_type": "concentric_inner"},
            {"id": "feeder", "shape": "point", "entity": "reward", "quantity": 2,
             "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer"},
            {"id": "pedal", "shape": "point", "entity": "static", "quantity": 2,
             "margin_param": "pedal_margin_px", "margin_type": "concentric_outer"},
            {"id": "sound", "shape": "external", "entity": "stimulus", "quantity": 1}]}}
    ids = {"arena_id": "open_field", "protocol_id": "task", "rat_id": "rat", "operator_id": "op"}
    scene = {"source_key": "camera:cam0", "source_size": [1280, 720], "pixels_per_cm": 10,
             "circle": {"x": .5, "y": .5, "r": .4},
             "points": [{"name": name, "x": x, "y": .5} for name, x in
                        (("feeder_1", .2), ("feeder_2", .8), ("pedal_1", .3), ("pedal_2", .7))]}
    return protocol, ids, scene


class ContractTests(unittest.TestCase):
    def test_service_contract_copies_match(self):
        services = ROOT.parent / "msu-neuro-experiment-server" / "services"
        if not services.is_dir():
            self.skipTest("sibling service repository is not checked out")
        authored = (ROOT / "shared/experiment_config.py").read_text(encoding="utf-8")
        for service in ("control_hub", "state_server_behavior_analyzer"):
            self.assertEqual((services / service / "app/experiment_config.py").read_text(encoding="utf-8"), authored)

    def test_unknown_threshold_and_pedal_instances_survive(self):
        protocol, ids, scene = fixture()
        configuration = build(protocol, ids, scene)
        validate(configuration, require_geometry=True)
        self.assertEqual(configuration["thresholds"], protocol["thresholds"])
        self.assertEqual({z["id"] for z in configuration["zones"]},
                         {"arena", "feeder_1", "feeder_2", "pedal_1", "pedal_2", "sound"})
        pixels = pixel_zones(configuration["zones"], scene["source_size"])
        self.assertEqual(pixels[0]["radius"], 512)
        self.assertEqual(pixels[1]["center"], {"x": 256, "y": 360})
        self.assertEqual(configuration["zones"][0]["radius"], .4)
        protocol["thresholds"]["pedal_margin_px"] = 99
        self.assertEqual(configuration["thresholds"]["pedal_margin_px"], 12)

    def test_tampering_and_mixed_revisions_are_rejected(self):
        configuration = build(*fixture())
        bad = copy.deepcopy(configuration)
        bad["thresholds"]["wall_margin_px"] = 99
        with self.assertRaises(ValueError):
            validate(bad)
        bad.pop("config_revision")
        bad["config_revision"] = digest(bad)
        with self.assertRaisesRegex(ValueError, "authored"):
            validate(bad)

    def test_unplaced_selection_cannot_be_prepared(self):
        protocol, ids, scene = fixture()
        scene["points"] = scene["points"][:-1]
        configuration = build(protocol, ids, scene)
        with self.assertRaisesRegex(ValueError, "pedal_2"):
            validate(configuration, require_geometry=True)

    def test_generic_point_ids_are_valid(self):
        import arena
        points = arena.validate_points([{"name": "pedal_12", "x": .2, "y": .4}])
        self.assertEqual(points[0]["name"], "pedal_12")

    def test_reward_devices_and_nonspatial_stimulus_survive_configuration(self):
        protocol, ids, scene = fixture()
        env = protocol["environment_params"]
        env["zones"] = [z for z in env["zones"] if z["id"] != "sound"]
        env["reward_devices"] = [{"id": "feeder_1", "hardware_ip": "192.0.2.1", "reward_type": "water"},
                                 {"id": "feeder_2", "hardware_ip": "192.0.2.2", "reward_type": "water"}]
        env["stimulus_devices"] = [{"id": "sound", "type": "sound_device", "power_db": 60}]
        configuration = build(protocol, ids, scene)
        validate(configuration, require_geometry=True)
        self.assertEqual(configuration["protocol"]["environment_params"], env)
        self.assertNotIn("sound", {zone["id"] for zone in configuration["zones"]})
        from recorder.metadata import zone_faults
        self.assertEqual(zone_faults(protocol), [])

    def test_reward_device_references_and_addresses_are_validated(self):
        for entries in ([{"id": "feeder_5", "hardware_ip": "192.0.2.5"}],
                        [{"id": "feeder_1", "hardware_ip": "not-an-ip"}],
                        [{"id": "feeder_1"}, {"id": "feeder_1"}]):
            protocol, ids, scene = fixture()
            protocol["environment_params"]["reward_devices"] = entries
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                build(protocol, ids, scene)


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.configuration = build(*fixture())
        self.window = controller_api.HeadingWindow(judge.Target(), None)
        self.api = controller_api.HeadingAPI(self.window, 60, log=lambda *_: None)
        port = await self.api.start("127.0.0.1", 0)
        self.url = f"ws://127.0.0.1:{port}/"

    async def asyncTearDown(self):
        await self.api.close()

    async def command(self, configuration):
        async with websockets.connect(self.url) as ws:
            await ws.recv()  # recording state on connect
            await ws.send(json.dumps({"type": "configure_experiment", "configuration": configuration}))
            return json.loads(await ws.recv())

    async def test_hub_client_configures_real_controller(self):
        hub = ROOT.parent / "msu-neuro-experiment-server/services/control_hub/app"
        if not hub.is_dir():
            self.skipTest("sibling hub repository is not checked out")
        sys.path.insert(0, str(hub))
        try:
            from experiment_coordinator import ExperimentCoordinator
            from types import SimpleNamespace
            connection = SimpleNamespace(controller_request=None, controller=self.url)
            reply = await ExperimentCoordinator.configure_controller(connection, self.configuration)
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["config_revision"], self.configuration["config_revision"])
            self.assertEqual(self.api.configuration, self.configuration)
        finally:
            sys.path.remove(str(hub))

    async def test_direct_configuration_then_canonical_heading(self):
        reply = await self.command(self.configuration)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["config_revision"], self.configuration["config_revision"])
        frame = self.api.configured_frame({"source_size": [1280, 720], "frame_id": 1,
                                          "config_revision": self.configuration["config_revision"]})
        self.assertEqual(frame["delta_angle"], 20)
        self.window.add(frame, judge.judge(frame, self.window.target, 20, .25))
        message = self.window.take()
        self.assertEqual(message["v"], 12)
        self.assertEqual(message["thresholds"], self.configuration["thresholds"])
        self.assertIn("pedal_2", {z["id"] for z in message["zones"]})
        for obsolete in ("delta_angle", "wall_margin_px", "feeder_radius_px", "feeders", "arena_circle"):
            self.assertNotIn(obsolete, message)

    async def test_stale_frames_and_mid_recording_changes(self):
        await self.command(self.configuration)
        stale = self.api.configured_frame({"config_revision": "old"})
        self.assertEqual(stale["thresholds"], {})
        self.assertIsNone(stale["delta_angle"])
        self.api.configured_frame({"config_revision": self.configuration["config_revision"]})
        self.api.recording = {"active": True}
        protocol, ids, scene = fixture()
        protocol["thresholds"]["delta_correct_angle_deg"] = 5
        reply = await self.command(build(protocol, ids, scene))
        self.assertFalse(reply["ok"])
        self.assertEqual(self.api.configuration, self.configuration)
        # A restarted controller may recover exactly the revision in live frames.
        self.api.configuration = None
        self.assertTrue((await self.command(self.configuration))["ok"])


if __name__ == "__main__":
    unittest.main()
