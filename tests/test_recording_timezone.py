"""Recording names use local calendar time without changing capture clocks."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recorder import identity, layout
from recorder.timezones import recording_datetime, recording_timezone
from server.session import SessionManager


class RecordingTimezoneTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"RECORDING_TIMEZONE": "+03:00"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.instant = datetime(2026, 10, 9, 9, 13, tzinfo=timezone.utc)

    def test_moscow_minute(self):
        self.assertEqual(layout.recording_stamp(self.instant), "2026.10.09_12.13")
        self.assertEqual(recording_datetime(self.instant).isoformat(),
                         "2026-10-09T12:13:00+03:00")

    def test_session_and_recording_dates_agree_after_utc_midnight_boundary(self):
        instant = datetime(2026, 10, 9, 22, 13, tzinfo=timezone.utc)
        self.assertEqual(identity.format_session_id(1, instant), "2026_10_10_session_1")
        self.assertEqual(layout.recording_stamp(instant), "2026.10.10_01.13")

    def test_allocated_paths_use_local_time(self):
        local = recording_datetime(self.instant)
        with tempfile.TemporaryDirectory() as root:
            ids = identity.resolve(root, ids={"arena_id": "arena", "protocol_id": "task",
                                             "rat_id": "rat", "operator_id": "operator"},
                                   when=self.instant)
            with patch("recorder.layout.recording_datetime", return_value=local):
                rid = layout.allocate_recording_id(layout.recordings_dir(root, ids))
                self.assertEqual(layout.format_recording_id(2),
                                 "recording_00002_2026.10.09_12.13")
            self.assertEqual(rid, "recording_00001_2026.10.09_12.13")
            self.assertTrue(Path(layout.recordings_dir(root, ids), rid).is_dir())
            self.assertTrue(layout.archive_key(ids, rid, "manifest.json")
                            .endswith(rid + "/manifest.json"))

    def test_recording_name_is_local_but_started_timestamp_remains_utc(self):
        local = recording_datetime(self.instant)
        utc_ns = int(self.instant.timestamp()) * 1_000_000_000
        with patch("server.session.recording_datetime", return_value=local), \
                patch("server.session.time.time_ns", return_value=utc_ns):
            doc = SessionManager().start(lambda: ({"experiment_id": "session"}, "recording"))
        self.assertEqual(doc["name"], "experiment-20261009-121300")
        self.assertEqual(doc["started_utc"], "2026-10-09T09:13:00+00:00")
        self.assertEqual(doc["started_utc_ns"], str(utc_ns))

    def test_configured_offsets_and_utc(self):
        for zone, stamp in (("UTC", "2026.10.09_09.13"),
                            ("-04:30", "2026.10.09_04.43")):
            with patch.dict(os.environ, {"RECORDING_TIMEZONE": zone}):
                self.assertEqual(layout.recording_stamp(self.instant), stamp)
        with patch.dict(os.environ, {"RECORDING_TIMEZONE": ""}):
            self.assertEqual(layout.recording_stamp(self.instant), "2026.10.09_12.13")

    def test_naive_dates_and_explicit_names_are_preserved(self):
        self.assertEqual(layout.recording_stamp(datetime(2026, 10, 9, 12, 13)),
                         "2026.10.09_12.13")
        self.assertEqual(layout.format_recording_id(1, "2026.10.08_09.13"),
                         "recording_00001_2026.10.08_09.13")

    def test_invalid_zone_does_not_silently_fall_back_to_utc(self):
        for zone in ("+24:00", "+03:60", "invalid/zone"):
            with patch.dict(os.environ, {"RECORDING_TIMEZONE": zone}):
                with self.assertRaises(ValueError):
                    recording_timezone()


if __name__ == "__main__":
    unittest.main()
