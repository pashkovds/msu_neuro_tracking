"""Decode real API exports to verify merging, trimming and burned annotations."""

import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.dirname(HERE), os.path.join(os.path.dirname(HERE), "shared")]

import av
from PIL import Image
from fastapi.testclient import TestClient

from stage5_fixture import make_real_recording
from recorder import catalog as cat, manifest, retrieval as rt
from s3_routines import publish
from data_retrieval_api.app import Service, create_app
from recorder.video_export import write_video


class VideoExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.catalog = cat.Catalog(record_dir=os.path.join(cls.temp.name, "catalog"))
        local, doc = make_real_recording(cls.temp.name, n_parts=2)
        doc["camera"].update(width=320, height=240)
        doc["analysis"]["skeleton"] = [[0, 1]]
        doc["arena"] = {"source_size": [320, 240], "feeder_radius_px": 20,
                        "static_keypoints": [{"name": "feeder_1", "x_px": 220, "y_px": 200}]}
        for part, obj in zip(doc["parts"], [o for o in doc["objects"] if o["kind"] == "video"]):
            path = os.path.join(local, obj["local_path"])
            with av.open(path, "w") as output:
                stream = output.add_stream("libx264", rate=5)
                stream.width, stream.height, stream.pix_fmt = 320, 240, "yuv420p"
                for j in range(300):
                    # Distinguishable parts; first part includes an encoder PTS shift.
                    image = Image.new("RGB", (320, 240), "#aa0000" if part["part_index"] == 0 else "#0000aa")
                    frame = av.VideoFrame.from_image(image)
                    frame.pts, frame.time_base = j+1, Fraction(1, 5)
                    for packet in stream.encode(frame):
                        output.mux(packet)
                for packet in stream.encode():
                    output.mux(packet)
            with open(path, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            obj.update(sha256=digest, size_bytes=os.path.getsize(path))
            part.update(sha256=digest, presentation_offset_ns=200_000_000,
                        presentation_offset_applied=False)
        manifest.write(doc, local)
        publish.publish_recording(local, catalog=cls.catalog, store=None, recorder_id="rig-a", log=lambda m: None)
        os.makedirs(os.path.join(local, "behavior_analysis"))
        behavior = {"experiment_id": doc["experiment"]["experiment_id"],
                    "recording_id": doc["recording"]["recording_id"],
                    "identity": doc["identity"], "started_utc_ns": doc["recording"]["started_utc_ns"],
                    "samples": [{"rel_ns": str(300*rt.NS//5), "sample": {
                        "seq": 1, "first_frame_id": 299, "last_frame_id": 300,
                        "state": "ORIENTED_TO_TARGET", "target_reward_site": 'feeder_1',
                        "session_id": "trial1", "stimulus_recommendation": {"sound": "on"},
                        "reward_recommendation": {"feed_now": False}}}]}
        with open(os.path.join(local, "behavior_analysis", "controller.json"), "w") as f:
            json.dump(behavior, f)
        cls.service = Service(catalog=cls.catalog, store=None,
                              export_dir=os.path.join(cls.temp.name, "exports"), log=lambda m: None)
        cls.client = TestClient(create_app(cls.service))
        cls.selection = {"experiment_id": doc["experiment"]["experiment_id"], "kinds": ["video"],
                         "from_ns": str(59*rt.NS), "to_ns": str(61*rt.NS)}

    @classmethod
    def tearDownClass(cls):
        cls.service._exports.shutdown(wait=True)
        cls.catalog.dispose()
        cls.temp.cleanup()

    def export(self, **options):
        response = self.client.post("/exports", json=dict(self.selection, **options))
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()
        deadline = time.monotonic()+30
        while job["state"] not in ("done", "failed") and time.monotonic() < deadline:
            time.sleep(.05)
            job = self.client.get(f"/exports/{job['export_id']}").json()
        self.assertEqual(job["state"], "done", job)
        files = self.client.get(f"/exports/{job['export_id']}/files").json()["files"]
        self.assertEqual(sorted(f["name"] for f in files), ["export.json", "video/video.mp4"])
        with av.open(os.path.join(job["path"], "video", "video.mp4")) as video:
            frames = list(video.decode(video=0))
        return job, frames

    def test_default_is_single_trimmed_mp4(self):
        job, frames = self.export()
        self.assertEqual(len(frames), 10)
        self.assertAlmostEqual(float(frames[0].time), 0)
        self.assertAlmostEqual(float(frames[-1].time), 1.8)
        a, b = frames[0].to_image().getpixel((160, 200)), frames[-1].to_image().getpixel((160, 200))
        self.assertGreater(a[0], a[2]+100)
        self.assertGreater(b[2], b[0]+100)
        self.assertEqual(job["bytes_done"], job["bytes_total"])
        self.assertEqual(job["selection"]["kinds"], ["video"])

    def test_overlay_is_burned_in_and_matches_cross_part_frame_window(self):
        plain, raw = self.export()
        overlay, frames = self.export(controller_overlay=True)
        self.assertNotEqual(plain["path"], overlay["path"])
        # Target highlighting on both sides of the part boundary, only in the recorded window.
        for i in (4, 5):
            pixel = frames[i].to_image().getpixel((220, 200))
            self.assertGreater(pixel[0], 180)
            self.assertGreater(pixel[1], 90)
            self.assertLess(pixel[2], 100)
        pixel = frames[0].to_image().getpixel((220, 200))
        self.assertGreater(pixel[2], pixel[0])
        self.assertNotEqual(frames[0].to_image().tobytes(), raw[0].to_image().tobytes())
        self.assertEqual(frames[0].to_image().getpixel((1, 1)), (0, 0, 0))

    def test_invalid_overlay_requests_fail_before_job_is_created(self):
        for overlay in ("controller_overlay", "keypoints_overlay"):
            for options in ({"kinds": ["frames"]}, {"video_mode": "parts"}):
                response = self.client.post("/exports", json=dict(self.selection, **{overlay: True}, **options))
                self.assertEqual(response.status_code, 422)

    def test_keypoints_overlay_fetches_analysis_and_draws_only_matched_joints(self):
        options = dict(from_ns="0", to_ns=str(1_800_000_000), keypoints_overlay=True)
        estimate = self.client.post("/exports/estimate", json=dict(self.selection, **options))
        self.assertEqual(estimate.status_code, 200)
        self.assertEqual(estimate.json()["by_kind"]["keypoints"]["objects"], 1)
        plain, raw = self.export(from_ns="0", to_ns=str(1_800_000_000))
        job, frames = self.export(**options)
        self.assertNotEqual(job["path"], plain["path"])
        self.assertEqual(job["selection"]["analysis_run_id"], "analysis_1")
        self.assertEqual(len(frames), 9)
        for i in (0, 1, 2, 4, 5, 6, 8):
            color = frames[i].to_image().getpixel((100+i, 200))
            self.assertGreater(color[0], 180)
            self.assertGreater(color[1], 130)
            self.assertLess(color[2], 90)
        # No detection (frame 3), no video mapping (frame 7), and low confidence
        # (tail on frame 0) must not borrow a point from a neighboring frame.
        for i, point in ((3, (103, 200)), (7, (107, 200)), (0, (110, 210))):
            color = frames[i].to_image().getpixel(point)
            self.assertLess(color[1], 80)
        edge = frames[1].to_image().getpixel((106, 205))
        self.assertGreater(edge[1], 100)
        combined, frames = self.export(**options, controller_overlay=True)
        self.assertNotEqual(combined["path"], job["path"])
        self.assertEqual(frames[0].to_image().getpixel((1, 1)), (0, 0, 0))
        self.assertGreater(frames[0].to_image().getpixel((100, 200))[1], 130)

    def test_variable_capture_intervals_across_parts_keep_precise_timestamps(self):
        with tempfile.TemporaryDirectory() as root:
            time_base = Fraction(1, 1_000_000)
            timestamps = [[0, 10_000, 20_000, 200_000, 400_000, 600_000],
                          [0, 30_000, 190_000, 210_000, 500_000]]
            items, fetched = [], {}
            for part, times in enumerate(timestamps):
                path = os.path.join(root, f"part{part}.mp4")
                with av.open(path, "w") as output:
                    stream = output.add_stream("libx264", rate=5)
                    stream.width, stream.height, stream.pix_fmt = 64, 64, "yuv420p"
                    stream.time_base = stream.codec_context.time_base = time_base
                    for pts in times:
                        frame = av.VideoFrame.from_image(Image.new("RGB", (64, 64), "red"))
                        frame.pts, frame.time_base = pts, time_base
                        for packet in stream.encode(frame):
                            output.mux(packet)
                    for packet in stream.encode():
                        output.mux(packet)
                items.append({"kind": "video", "part_index": part, "start_ns": part*rt.NS})
                fetched[("video", part)] = path
            plan = {"selection": {"controller_overlay": False}, "items": items,
                    "camera": {"nominal_fps": 5}, "window": {"from_ns": 0, "to_ns": 3*rt.NS}}
            dest = os.path.join(root, "merged.mp4")
            info = write_video(None, plan, fetched, dest)
            with av.open(dest) as output:
                times = [round(frame.pts*frame.time_base*1_000_000) for frame in output.decode(video=0)]
            self.assertEqual(info["frames"], 11)
            self.assertEqual(times[:6], timestamps[0])
            self.assertEqual([t-times[6] for t in times[6:]], timestamps[1])
            self.assertTrue(all(a < b for a, b in zip(times, times[1:])))


if __name__ == "__main__":
    unittest.main()
