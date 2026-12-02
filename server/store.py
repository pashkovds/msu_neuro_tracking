"""The live-preview buffer: the single "latest frame" slot every WS
connection sends from, and the wake-up that tells them a new frame is in."""

import asyncio
import threading


class LatestStore:
    """Single slot holding the most recent result. Thread writes, loop reads.

    The capture thread publishes; the WebSocket handlers on the event loop
    await wait_newer() instead of polling. A poll every few ms was not free:
    each loop iteration took the interpreter lock, and two sockets polling
    every 5 ms starved the capture thread - capture fell from ~20 fps to
    0.3 fps on a native Windows server with the controller and gui connected.

    The wake crosses threads with loop.call_soon_threadsafe, which is the one
    thread-safe way into an event loop. On the loop, _wake() swaps in a fresh
    asyncio.Event and sets the old one, so every handler waiting on it runs
    once. A handler grabs the current event BEFORE it checks the slot, and
    both happen on the loop thread with no await in between - so a publish
    after its check always sets the event it is about to wait on, and no
    frame's wake can be missed.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.frame_id = 0
        self.control_payload = None   # dict, no image
        self.stream_header = None     # dict, includes objects
        self.jpeg = b""               # encoded frame for /stream
        self._loop = None             # the event loop the handlers wait on
        self._event = None            # set (and replaced) on every publish

    def publish(self, frame_id, control_payload, stream_header, jpeg):
        with self._lock:
            self.frame_id = frame_id
            self.control_payload = control_payload
            self.stream_header = stream_header
            self.jpeg = jpeg
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._wake)
            except RuntimeError:
                pass                  # the loop is closed: shutting down

    def snapshot(self):
        with self._lock:
            return self.frame_id, self.control_payload, self.stream_header, self.jpeg

    def _wake(self):
        # on the event loop thread
        ev, self._event = self._event, asyncio.Event()
        if ev is not None:
            ev.set()

    async def wait_newer(self, last_id, timeout=None):
        """The snapshot as soon as its frame_id differs from last_id, or None
        after `timeout` seconds without one. Call from the event loop only."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if self._event is None:
            self._event = asyncio.Event()
        while True:
            ev = self._event          # grab it first - see the class docstring
            snap = self.snapshot()
            if snap[0] != last_id and snap[1] is not None:
                return snap
            try:
                await asyncio.wait_for(ev.wait(), timeout)
            except asyncio.TimeoutError:
                return None
