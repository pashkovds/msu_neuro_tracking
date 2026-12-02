"""Wall correctness uses head orientation and angular feeder order, not motion."""
import math
from pathlib import Path
import sys
import unittest

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "clients"), str(Path(__file__).resolve().parent)]
import judge
from controller_api import HeadingWindow
from rat_fixture import W, H, rat, payload


def point(name, angle, radius=280):
    a = math.radians(angle)
    return {"name": name, "x": (640 + radius * math.cos(a)) / W,
            "y": (360 + radius * math.sin(a)) / H}


def frame(position=0, heading=0, target_angle=-90, blockers=(), distance=280, **rat_kw):
    p = point("back", position, distance)
    data = payload(rat(p["x"] * W, p["y"] * H, heading, L=20, pad=2, **rat_kw),
                   feeders=[point("feeder_1", target_angle), *blockers], radius=5,
                   arena_circle={"x": 640/W, "y": 360/H, "r": 300/W}, delta_angle=20)
    data["wall_margin_px"] = 30
    data["thresholds"] = {"delta_correct_angle_deg": 20, "wall_margin_px": 30}
    return data


def verdict(data, delta=20):
    return judge.judge(data, judge.Target(1), delta, .25)


class WallHeadingTests(unittest.TestCase):
    def test_both_directions_and_wraparound(self):
        for position, heading, end in [(0, 0, -90), (0, 180, 90),
                                       (170, 170, 80), (-170, 10, -80)]:
            with self.subTest(position=position, heading=heading):
                r = verdict(frame(position, heading, end))
                self.assertEqual((r["state"], r["correct_reason"]), (judge.CORRECT, "wall_heading"))
                self.assertGreater(abs(r["diff"]), 20)

    def test_intervening_feeder_blocks_even_far_from_wall(self):
        for radius in [280, 40]:
            r = verdict(frame(blockers=[point("feeder_2", -45, radius)]))
            self.assertEqual(r["state"], judge.INCORRECT)

    def test_other_direction_and_start_feeder_do_not_block(self):
        r = verdict(frame(blockers=[point("feeder_2", 45), point("feeder_3", 0)]))
        self.assertEqual(r["correct_reason"], "wall_heading")

    def test_long_route_allowed_when_target_is_first_in_heading_direction(self):
        self.assertEqual(verdict(frame(target_angle=90))["correct_reason"], "wall_heading")

    def test_pedal_does_not_block(self):
        self.assertEqual(verdict(frame(blockers=[point("pedal_1", -45)]))["correct_reason"], "wall_heading")

    def test_canonical_zone_declarations_control_blocking(self):
        data = frame(blockers=[point("feeder_2", -45)])
        data["zones"] = [{"id": "feeder_1", "declaration_id": "feeder"},
                         {"id": "feeder_2", "declaration_id": "pedal"}]
        self.assertEqual(verdict(data)["correct_reason"], "wall_heading")
        data["zones"][1]["declaration_id"] = "feeder"
        self.assertEqual(verdict(data)["state"], judge.INCORRECT)

    def test_near_wall_and_tangent_required(self):
        for data in [frame(distance=200), frame(heading=30), frame(back=0)]:
            self.assertEqual(verdict(data)["state"], judge.INCORRECT)

    def test_missing_configuration_and_heading(self):
        for field in ["arena_circle", "wall_margin_px"]:
            data = frame()
            data.pop(field)
            data["thresholds"].pop(field, None)
            self.assertEqual(verdict(data)["state"], judge.INCORRECT)
        self.assertEqual(verdict(frame(), delta=None)["state"], judge.NO_PROTOCOL)
        self.assertEqual(verdict(frame(nose=0, neck=0))["state"], judge.NO_HEADING)

    def test_direct_acceptance_has_priority(self):
        self.assertEqual(verdict(frame(heading=315))["correct_reason"], "direct_heading")

    def test_stationary_repeated_frames_need_no_velocity(self):
        data = frame()
        window = HeadingWindow(judge.Target(1), 20, wall_margin=30)
        for _ in range(3):
            window.add(data, verdict(data))
        msg = window.take()
        self.assertEqual((msg["decision"], msg["correct_reason"]), (judge.CORRECT, "wall_heading"))
        self.assertEqual(msg["wall_correct_frames"], 3)
        self.assertGreater(abs(msg["angle_diff"]), 20)
        self.assertEqual(window.take()["wall_correct_frames"], 0)

    def test_window_requires_strict_majority_and_suppresses_changed_target(self):
        for good, bad, changed, expected in [(1, 1, False, judge.INCORRECT),
                                             (2, 1, False, judge.CORRECT),
                                             (3, 0, True, None)]:
            window = HeadingWindow(judge.Target(1), 20, wall_margin=30)
            for data in [frame()] * good + [frame(blockers=[point("feeder_2", -45)])] * bad:
                window.add(data, verdict(data))
            if changed:
                window.mark_target_changed()
            self.assertEqual(window.take()["decision"], expected)


if __name__ == "__main__":
    unittest.main()
