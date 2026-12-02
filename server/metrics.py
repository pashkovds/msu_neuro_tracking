"""In-server throughput metering.

Exists so the Stage 3 go/no-go gate is answerable with a number rather than a
guess: tracking FPS and p95 submit time, recording off vs on, same host.

Cheap on purpose - the meter must not be what slows the loop down. Each tick is
one deque append; percentiles are computed only when someone asks.
"""

import collections
import threading
import time


class RateMeter:
    """FPS over a trailing wall-clock window."""

    def __init__(self, window_s=5.0):
        self.window_s = float(window_s)
        self._t = collections.deque()
        self._lock = threading.Lock()
        self.total = 0
        # frames since the last reset(), for a measurement over a chosen window
        self.since_reset = 0
        self.reset_mono = time.monotonic()

    def tick(self, now=None):
        now = now if now is not None else time.monotonic()
        with self._lock:
            self.total += 1
            self.since_reset += 1
            self._t.append(now)
            cutoff = now - self.window_s
            while self._t and self._t[0] < cutoff:
                self._t.popleft()

    def fps(self):
        with self._lock:
            if len(self._t) < 2:
                return 0.0
            span = self._t[-1] - self._t[0]
            return round((len(self._t) - 1) / span, 2) if span > 0 else 0.0

    def reset(self):
        """Start a new measurement window. `total` keeps counting."""
        with self._lock:
            self._t.clear()
            self.since_reset = 0
            self.reset_mono = time.monotonic()


class DurationMeter:
    """p50/p95/max over the last N samples, in milliseconds, plus the mean and
    count of every sample since the last reset() (not capped at N)."""

    def __init__(self, maxlen=600):
        self._v = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._sum = 0.0
        self._count = 0

    def add(self, ms):
        with self._lock:
            self._v.append(float(ms))
            self._sum += float(ms)
            self._count += 1

    def reset(self):
        with self._lock:
            self._v.clear()
            self._sum = 0.0
            self._count = 0

    def snapshot(self):
        with self._lock:
            v = sorted(self._v)
            total, count = self._sum, self._count
        if not v:
            return {"n": 0, "p50": None, "p95": None, "max": None,
                    "mean": None, "count": 0}

        def pct(p):
            # nearest-rank; fine at this sample count
            i = min(len(v) - 1, max(0, int(round(p / 100.0 * len(v) + 0.5)) - 1))
            return round(v[i], 3)

        return {"n": len(v), "p50": pct(50), "p95": pct(95), "max": round(v[-1], 3),
                "mean": round(total / count, 3), "count": count}


class CaptureMetrics:
    """Everything the capture loop measures about itself."""

    def __init__(self, window_s=5.0):
        self.fps = RateMeter(window_s)
        self.infer = DurationMeter()        # model.predict
        # Frame and result submits are metered separately: the frame submit is
        # dominated by the ~2.7 MB copy, the result submit is a few hundred
        # bytes. Pooling them hides which one any change actually moved.
        self.submit_frame = DurationMeter()
        self.submit_result = DurationMeter()
        self.encode = DurationMeter()       # JPEG for the live stream
        self.loop = DurationMeter()         # whole iteration, after the read
        # the per-step breakdown of one frame (tests/bench_pipeline.py):
        self.read = DurationMeter()         # cap.read() - mostly waiting for the camera
        self.resize = DurationMeter()       # down to GUI_FRAME_WIDTH, before the JPEG
        self.pack = DurationMeter()         # both payload dicts + the LatestStore publish
        # per message, in the WebSocket handlers - json.dumps + handing it to
        # the socket; one sample per client per frame sent
        self.send_control = DurationMeter()
        self.send_stream = DurationMeter()
        self.started_mono = time.monotonic()

    def _durations(self):
        return (self.infer, self.submit_frame, self.submit_result, self.encode,
                self.loop, self.read, self.resize, self.pack,
                self.send_control, self.send_stream)

    def reset(self):
        """Start a new measurement window: POST /metrics/reset."""
        for m in self._durations():
            m.reset()
        self.fps.reset()

    def snapshot(self):
        up = max(1e-9, time.monotonic() - self.started_mono)
        since = max(1e-9, time.monotonic() - self.fps.reset_mono)
        return {
            "fps": self.fps.fps(),
            "fps_window_s": self.fps.window_s,
            "frames_total": self.fps.total,
            "fps_since_start": round(self.fps.total / up, 2),
            "uptime_s": round(up, 1),
            "infer_ms": self.infer.snapshot(),
            "submit_frame_ms": self.submit_frame.snapshot(),
            "submit_result_ms": self.submit_result.snapshot(),
            "jpeg_ms": self.encode.snapshot(),
            "loop_ms": self.loop.snapshot(),
            "read_ms": self.read.snapshot(),
            "resize_ms": self.resize.snapshot(),
            "pack_ms": self.pack.snapshot(),
            "send_control_ms": self.send_control.snapshot(),
            "send_stream_ms": self.send_stream.snapshot(),
            # the window since POST /metrics/reset (or since start)
            "since_reset_s": round(since, 3),
            "frames_since_reset": self.fps.since_reset,
            "fps_since_reset": round(self.fps.since_reset / since, 2),
        }
