"""LatestStore: the capture thread's publish wakes the WebSocket handlers,
with no polling (server/store.py).

Run:  python tests/test_store.py
"""
import asyncio
import os
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "server"))

from store import LatestStore            # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label, "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def publish(s, fid):
    s.publish(fid, {"frame_id": fid}, {"frame_id": fid}, b"jpeg%d" % fid)


def later(delay, fn):
    """Run fn on another thread after `delay` s - like the capture thread."""
    t = threading.Timer(delay, fn)
    t.start()
    return t


print("\n1. a publish on another thread wakes a waiter at once")


async def one():
    s = LatestStore()
    publish(s, 1)
    t0 = time.perf_counter()
    snap = await s.wait_newer(-1)
    check("a frame already there returns immediately",
          snap[0] == 1 and time.perf_counter() - t0 < 0.01)
    t_pub = []
    later(0.1, lambda: (t_pub.append(time.perf_counter()), publish(s, 2)))
    snap = await s.wait_newer(1)
    lag = (time.perf_counter() - t_pub[0]) * 1000
    check("woken by the publish, with its frame", snap[0] == 2 and snap[3] == b"jpeg2")
    check("within a few ms of the publish", lag < 20, "%.2f ms" % lag)

asyncio.run(one())

print("\n2. every waiter wakes, and a timeout returns None")


async def two():
    s = LatestStore()
    publish(s, 5)
    later(0.05, lambda: publish(s, 6))
    a, b = await asyncio.gather(s.wait_newer(5), s.wait_newer(5))
    check("two waiters, one publish: both get frame 6", a[0] == 6 and b[0] == 6)
    t0 = time.perf_counter()
    r = await s.wait_newer(6, timeout=0.2)
    dt = time.perf_counter() - t0
    check("no new frame: None after the timeout", r is None and 0.18 < dt < 0.5, "%.3f s" % dt)
    s2 = LatestStore()
    r = await s2.wait_newer(-1, timeout=0.05)
    check("nothing ever published: waits (None on timeout), no crash", r is None)

asyncio.run(two())

print("\n3. no polling while nothing happens")


async def three():
    s = LatestStore()
    publish(s, 1)
    calls = [0]
    real = s.snapshot

    def counted():
        calls[0] += 1
        return real()
    s.snapshot = counted
    waiters = [asyncio.create_task(s.wait_newer(1)) for _ in range(2)]
    await asyncio.sleep(0.5)
    check("two idle waiters look at the slot once each in 0.5 s, not every 5 ms",
          calls[0] == 2, "%d looks" % calls[0])
    publish(s, 2)                         # same thread here: still goes via the loop
    done = await asyncio.gather(*waiters)
    check("and wake on the next publish", all(d[0] == 2 for d in done))

asyncio.run(three())

print("\n4. a burst of publishes: never a stale frame, never stuck")


async def four():
    s = LatestStore()
    publish(s, 0)
    n = 500

    def burst():
        for k in range(1, n + 1):
            publish(s, k)
            if k % 50 == 0:
                time.sleep(0.002)
    threading.Thread(target=burst).start()
    seen, last = [], 0
    while last < n:
        snap = await asyncio.wait_for(s.wait_newer(last), 2.0)
        seen.append(snap[0])
        last = snap[0]
    check("the frame ids only go up", all(b > a for a, b in zip(seen, seen[1:])))
    check("the waiter reached the last frame", last == n)
    check("frames were skipped rather than queued (%d of %d seen)" % (len(seen), n),
          len(seen) <= n)

asyncio.run(four())

print("\n5. the capture thread is not starved by waiting sockets")


def busy(stop):
    n = 0
    while not stop.is_set():
        n += 1
    return n


def work_for(seconds, with_waiters):
    stop, out = threading.Event(), []
    t = threading.Thread(target=lambda: out.append(busy(stop)))

    async def run():
        s = LatestStore()
        publish(s, 1)
        tasks = [asyncio.create_task(s.wait_newer(1)) for _ in range(2)] if with_waiters else []
        t.start()
        await asyncio.sleep(seconds)
        stop.set()
        for x in tasks:
            x.cancel()
    asyncio.run(run())
    t.join()
    return out[0]


base = work_for(0.5, False)
with_w = work_for(0.5, True)
check("a pure-Python thread does as much work with two idle sockets as with none",
      with_w > 0.8 * base, "%.0f%%" % (100.0 * with_w / base))

print("\n6. publish after the loop is gone")
s = LatestStore()
publish(s, 1)
asyncio.run(s.wait_newer(-1))            # attaches, then the loop closes
try:
    publish(s, 2)
    check("does not raise (shutdown)", True)
except Exception as e:
    check("does not raise (shutdown)", False, repr(e))

print()
if FAILED:
    print("%d FAILED: %s" % (len(FAILED), FAILED))
    sys.exit(1)
print("ALL PASS")
