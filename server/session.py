"""Experiment recording lifecycle.

Stage 1 of storage_plan.md: identity, timing and start/stop. Nothing here
touches the disk or the network - a session only assigns IDs, stamps monotonic
time and counts frames. The Stage 2 recorder consumes what this produces.

Two clocks, deliberately (storage_protocol.md S4):

  capture_mono_ns  time.monotonic_ns() - only ever counts forward. Used for
                   ordering, experiment-relative time and (later) video PTS.
  capture_utc_ns   time.time_ns() - wall clock. Used for cataloging only
                   ("this ran on Sept 11"). Never for ordering: NTP can step
                   it backwards mid-experiment.

Experiment-relative time is `capture_mono_ns - started_mono_ns`.

Nanosecond values cross the API as decimal STRINGS. time.time_ns() is ~1.8e18
and monotonic_ns() passes 2^53 after ~104 days of uptime, so both exceed the
JavaScript safe-integer range and would silently lose precision as JSON numbers.

Thread safety: one lock guards all state. The capture thread calls observe()
once per frame; HTTP handlers call start/stop/status.
"""

import threading
import time
from datetime import datetime, timezone
from recorder.timezones import recording_datetime

# capture_status, kept distinct from the archive_status that arrives in Stage 4
RECORDING = "RECORDING"
STOPPED = "STOPPED"
INTERRUPTED = "INTERRUPTED"

# timestamp_source - label the clock honestly (storage_protocol.md S4)
HOST_RECEIVE = "host_receive"          # camera, timestamped when we got the frame
SYNTHETIC_REPLAY = "synthetic_replay"  # video file paced by the player, not real


class SessionError(RuntimeError):
    """A refused lifecycle transition (maps to HTTP 409)."""


def _utc_iso(ns):
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).isoformat()


class Session:
    """One recording. Immutable identity, mutable counters."""

    def __init__(self, name, subject_id, notes, camera_id, source_mode,
                 timestamp_source, identity, recording_id):
        # Assigned locally so capture can start without any catalog reachable
        # (storage_protocol.md S4). A restart makes a NEW recording; we never
        # append uncertain data to an old one.
        #
        # Readable names rather than UUIDs: <date>_session_<n> and
        # recording_<n>_<stamp>, claimed by the caller before we get here.
        # Readable names are far easier to work with at the shell and in the
        # archive, at the cost of the uniqueness a UUID gave for free. What
        # buys it back is the four registry ids above them: two machines can
        # both reach recording_00001, but not for the same rat in the same
        # session, because a session belongs to one rig at a time.
        #
        # `experiment_id` IS the session id - that is what s3_layout.md calls
        # the level between the rat and video_tracking, and keeping its name
        # here means the manifest, the catalog and the key agree.
        self.identity = dict(identity)
        self.experiment_id = self.identity["experiment_id"]
        self.recording_id = recording_id

        self.name = name
        self.subject_id = subject_id
        self.notes = notes
        self.camera_id = camera_id
        self.source_mode = source_mode
        self.timestamp_source = timestamp_source

        self.started_mono_ns = time.monotonic_ns()
        self.started_utc_ns = time.time_ns()
        self.stopped_mono_ns = None

        self.capture_status = RECORDING
        self.status_detail = None

        self.frames_seen = 0
        self.first_frame_id = None
        self.last_frame_id = None
        self.last_rel_ns = None

    def duration_ns(self):
        end = self.stopped_mono_ns
        if end is None:
            end = time.monotonic_ns()
        return end - self.started_mono_ns

    def describe(self):
        d = self.duration_ns()
        return {
            "experiment_id": self.experiment_id,
            "recording_id": self.recording_id,
            "identity": dict(self.identity),
            "name": self.name,
            "subject_id": self.subject_id,
            "notes": self.notes,
            "camera_id": self.camera_id,
            "source_mode": self.source_mode,
            "timestamp_source": self.timestamp_source,
            "capture_status": self.capture_status,
            "status_detail": self.status_detail,
            "started_utc_ns": str(self.started_utc_ns),
            "started_utc": _utc_iso(self.started_utc_ns),
            # the t-zero every experiment-relative ns is measured from.
            # The recorder needs it to turn capture_mono_ns into rel_ns
            # and therefore into video PTS.
            "started_mono_ns": str(self.started_mono_ns),
            "duration_ns": str(d),
            "duration_s": round(d / 1e9, 3),
            "frames_seen": self.frames_seen,
            "first_frame_id": self.first_frame_id,
            "last_frame_id": self.last_frame_id,
            "last_rel_ns": None if self.last_rel_ns is None else str(self.last_rel_ns),
        }


class SessionManager:
    """Holds at most one active session."""

    def __init__(self):
        self._lock = threading.Lock()
        self._current = None
        self._last = None

    # ---------------------------------------------------------- capture thread
    def observe(self, frame_id, capture_mono_ns):
        """Count a frame against the active session.

        Returns the per-frame recording stamp to attach to the outgoing
        payloads, or None when idle. Called once per frame, so it stays cheap:
        one lock acquire and a small dict.
        """
        with self._lock:
            s = self._current
            if s is None:
                return None
            s.frames_seen += 1
            if s.first_frame_id is None:
                s.first_frame_id = frame_id
            s.last_frame_id = frame_id
            rel = capture_mono_ns - s.started_mono_ns
            s.last_rel_ns = rel
            return {
                "active": True,
                "experiment_id": s.experiment_id,
                "recording_id": s.recording_id,
                "rel_ns": str(rel),
            }

    def interrupt(self, detail):
        """Capture died while recording: INTERRUPTED, never STOPPED.

        storage_protocol.md S5 - an interrupted recording is never promoted to a
        clean terminal state just because it ended.
        """
        with self._lock:
            s = self._current
            if s is None:
                return None
            s.stopped_mono_ns = time.monotonic_ns()
            s.capture_status = INTERRUPTED
            s.status_detail = detail
            self._current, self._last = None, s
            return s.describe()

    # ------------------------------------------------------------ HTTP handlers
    def start(self, claim, name=None, subject_id=None,
              notes=None, camera_id="cam0", source_mode="camera",
              allow_file=False):
        """`claim` is called INSIDE the lock, once every refusal is behind us,
        and returns `(identity, recording_id)`.

        It is a callback rather than two arguments because claiming an identity
        means creating directories: the session dir and the recording dir. If
        that happened before the checks below, a start refused for being the
        second one would still have advanced the session counter and left an
        empty directory - and the operator would find their third run of the
        day called session_7 with no way to tell which of the missing four had
        been real. Inside the lock, it also cannot race another start.
        """
        with self._lock:
            if self._current is not None:
                raise SessionError(
                    f"a recording is already active "
                    f"(experiment_id={self._current.experiment_id})")

            if source_mode == "file" and not allow_file:
                raise SessionError(
                    "refusing to record while replaying a video file: timestamps "
                    "would come from the replay pacing, not from a camera, and "
                    "the result would look real without being real. Set "
                    "ALLOW_RECORD_FROM_FILE=1 to override for testing.")

            ts_source = SYNTHETIC_REPLAY if source_mode == "file" else HOST_RECEIVE
            name = (name or "").strip() or recording_datetime().strftime(
                "experiment-%Y%m%d-%H%M%S")

            identity, recording_id = claim()

            s = Session(name, subject_id, notes, camera_id, source_mode, ts_source,
                        identity, recording_id)
            self._current = s
            return s.describe()

    def stop(self):
        with self._lock:
            s = self._current
            if s is None:
                raise SessionError("no recording is active")
            s.stopped_mono_ns = time.monotonic_ns()
            s.capture_status = STOPPED
            self._current, self._last = None, s
            return s.describe()

    def status(self):
        with self._lock:
            return {
                "recording": self._current is not None,
                "current": self._current.describe() if self._current else None,
                "last": self._last.describe() if self._last else None,
            }
