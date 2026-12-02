"""Byte-bounded queue.

A plain Queue(maxsize=N) bounds *items*, which is the wrong unit: 48 frames of
720p and 48 frames of 4K differ by nine times the memory. Bound bytes instead
and derive the frame capacity from the actual image size.

Full-queue policy (storage_protocol.md S3): reject explicitly and report it.
Never grow without limit (server dies), never drop silently (the recording then
LIES about being complete), and never stop the experiment - that decision
belongs to the person running it, not to the storage layer.
"""

import collections
import threading


class ByteBoundedQueue:
    def __init__(self, max_bytes, name="queue"):
        self.name = name
        self.max_bytes = int(max_bytes)
        self._q = collections.deque()
        self._bytes = 0
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        self._closed = False

        # counters, read by status()
        self.accepted = 0
        self.rejected = 0
        self.rejected_bytes = 0
        self.peak_bytes = 0
        self.peak_items = 0

    def put(self, item, nbytes):
        """Non-blocking. Returns (accepted, reason)."""
        with self._lock:
            if self._closed:
                return False, "recorder not running"
            if self._bytes + nbytes > self.max_bytes:
                self.rejected += 1
                self.rejected_bytes += nbytes
                return False, (f"{self.name} full: {self._bytes}/{self.max_bytes} "
                               f"bytes, {len(self._q)} items")
            self._q.append((item, nbytes))   # keep the size with the item:
            self._bytes += nbytes            # get() needs it to decrement
            self.accepted += 1
            if self._bytes > self.peak_bytes:
                self.peak_bytes = self._bytes
            if len(self._q) > self.peak_items:
                self.peak_items = len(self._q)
            self._not_empty.notify()
            return True, ""

    def get(self, timeout=0.5):
        """Pop one item, or None on timeout/close. Returns (item, nbytes)."""
        with self._not_empty:
            while not self._q:
                if self._closed:
                    return None, 0
                if not self._not_empty.wait(timeout):
                    return None, 0
            item, nbytes = self._q.popleft()
            self._bytes -= nbytes
            return item, nbytes

    def close(self):
        with self._not_empty:
            self._closed = True
            self._not_empty.notify_all()

    def open(self):
        with self._lock:
            self._closed = False

    def drain(self):
        with self._lock:
            self._q.clear()
            self._bytes = 0

    def snapshot(self):
        with self._lock:
            return {
                "bytes": self._bytes,
                "max_bytes": self.max_bytes,
                "items": len(self._q),
                "fill_pct": round(100.0 * self._bytes / self.max_bytes, 1)
                            if self.max_bytes else 0.0,
                "accepted": self.accepted,
                "rejected": self.rejected,
                "peak_bytes": self.peak_bytes,
                "peak_items": self.peak_items,
            }

    def reset_counters(self):
        with self._lock:
            self.accepted = self.rejected = self.rejected_bytes = 0
            self.peak_bytes = self.peak_items = 0
