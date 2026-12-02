"""Pipeline timing on the real rig: camera read, inference, packing, JPEG,
WebSocket send, and capture-to-client delay - averaged over a fixed window and
drawn as one PNG.

Not part of the test suite: it needs a running server with a real camera
(docs/maintenance.md, "Benchmarking the pipeline"). It measures the server as
it runs in an experiment - the timings come from the server's own meters
(GET /metrics), the delivery delay from two WebSocket clients this script
opens, one on /control (like the controller) and one on /stream (like the gui).

    python tests/bench_pipeline.py                      # 5 s warm-up, 10 s window
    python tests/bench_pipeline.py --seconds 30 --set-camera
    python tests/bench_pipeline.py --server http://192.168.1.50:8000

Steps:
  1. check the source (camera expected; --set-camera switches an idle server)
  2. connect both clients and let the pipeline warm up (model, GPU, sockets)
  3. POST /metrics/reset - the server's meters restart for the window
  4. receive for --seconds, noting when each message arrives
  5. GET /metrics, then write <out>/bench_pipeline_<time>.png and .json

Needs: pip install websockets matplotlib   (websockets >= 13)
"""

import argparse
import asyncio
import datetime
import json
import os
import platform
import socket
import struct
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The per-frame steps, in pipeline order: (label, /metrics key, where it runs)
STEPS = [
    ("camera read (waiting for a frame)", "read_ms", "wait"),
    ("inference (YOLO + boxes/keypoints)", "infer_ms", "capture"),
    ("recorder hand-off: frame copy", "submit_frame_ms", "capture"),
    ("recorder hand-off: result", "submit_result_ms", "capture"),
    ("packing: JSON dicts + publish", "pack_ms", "capture"),
    ("resize to GUI_FRAME_WIDTH", "resize_ms", "capture"),
    ("JPEG encode", "jpeg_ms", "capture"),
    ("send /control (per message)", "send_control_ms", "send"),
    ("send /stream (per message)", "send_stream_ms", "send"),
]
CAPTURE_KEYS = [k for _, k, where in STEPS if where == "capture"]

WARMUP_FRAMES = 10          # the warm-up also waits for this many frames...
WARMUP_LIMIT_S = 120.0      # ...but gives up after this long

# reference palette (light mode), slots 1-3, plus neutral inks
COL = {"capture": "#2a78d6", "send": "#eb6834", "client": "#1baf7a",
       "wait": "#b9b8b1", "ink": "#0b0b0b", "ink2": "#52514e", "grid": "#e4e3de"}


# ------------------------------------------------------------------ HTTP

def http(server, path, method="GET", body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(server + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    if method == "POST" and data is None:
        req.data = b""
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "null")


def ws_url(server):
    return server.replace("https://", "wss://").replace("http://", "ws://")


def check_source(server, set_camera, wait_s=90):
    """The server's source, switching an idle one to the camera if asked.
    Returns the /config document."""
    cfg = http(server, "/config")
    mode = cfg["source"]["mode"]
    if mode != "camera":
        if not set_camera:
            if mode == "file":
                print("[bench] WARNING: the source is a video FILE, not the camera - "
                      "'camera read' is then decoding, and VIDEO_REALTIME pacing "
                      "adds idle time between frames", flush=True)
            else:
                sys.exit(f"[bench] the server's source is {mode or 'idle'!r}. Pick the "
                         f"camera in the panel, or rerun with --set-camera")
        else:
            if cfg.get("recording"):
                sys.exit("[bench] a recording is running - the source cannot change "
                         "now; stop it or pick the camera yourself")
            print("[bench] switching the source to the camera", flush=True)
            http(server, "/config", "POST", {"mode": "camera"})
    deadline = time.monotonic() + wait_s
    while True:
        cfg = http(server, "/config")
        st = cfg["capture"].get("state")
        if st == "running":
            return cfg
        if time.monotonic() > deadline:
            sys.exit(f"[bench] capture is {st!r} after {wait_s} s: "
                     f"{cfg['capture'].get('detail')!r}")
        time.sleep(0.5)


# ------------------------------------------------------------ WebSockets

class Collector:
    """Arrival records for one socket. Only frames received after `start_ns`
    count - the warm-up is discarded."""

    def __init__(self):
        self.start_ns = None
        self.seen = 0           # every message, warm-up included
        self.rows = []          # (arrive_ns, frame_id, capture_utc_ns, infer_ms, bytes)

    def add(self, arrive_ns, header, nbytes):
        self.seen += 1
        if self.start_ns is None or arrive_ns < self.start_ns:
            return
        cap = header.get("capture_utc_ns")
        self.rows.append((arrive_ns, header.get("frame_id"),
                          int(cap) if cap is not None else None,
                          header.get("infer_ms"), nbytes))


async def listen_control(url, col, stop):
    from websockets.asyncio.client import connect
    async with connect(url + "/control", max_size=None) as ws:
        while not stop.is_set():
            try:
                msg = await asyncio.wait_for(ws.recv(), 1.0)
            except asyncio.TimeoutError:
                continue
            now = time.time_ns()
            col.add(now, json.loads(msg), len(msg))


async def listen_stream(url, col, stop):
    from websockets.asyncio.client import connect
    async with connect(url + "/stream", max_size=None) as ws:
        while not stop.is_set():
            try:
                msg = await asyncio.wait_for(ws.recv(), 1.0)
            except asyncio.TimeoutError:
                continue
            now = time.time_ns()
            (hlen,) = struct.unpack(">I", msg[:4])
            col.add(now, json.loads(msg[4:4 + hlen]), len(msg))


async def measure(server, warmup_s, seconds, stream):
    url = ws_url(server)
    ctl, stm = Collector(), Collector()
    stop = asyncio.Event()
    tasks = [asyncio.create_task(listen_control(url, ctl, stop))]
    if stream:
        tasks.append(asyncio.create_task(listen_stream(url, stm, stop)))
    # Warm-up: at least warmup_s, and until frames actually flow - the first
    # inferences after a model load (and on a GPU, its start-up) are slow and
    # would dominate a short window.
    print(f"[bench] warming up: {warmup_s} s and at least {WARMUP_FRAMES} frames",
          flush=True)
    t0 = time.monotonic()
    while True:
        await asyncio.sleep(0.25)
        for t in tasks:
            if t.done():
                t.result()               # a failed connect raises here
        waited = time.monotonic() - t0
        if waited >= warmup_s and ctl.seen >= WARMUP_FRAMES:
            break
        if waited > WARMUP_LIMIT_S:
            stop.set()
            sys.exit(f"[bench] only {ctl.seen} frames arrived in {WARMUP_LIMIT_S:.0f} s "
                     f"- is capture running? (GET /healthz)")
    try:
        await asyncio.to_thread(http, server, "/metrics/reset", "POST")
    except urllib.error.HTTPError as e:
        stop.set()
        sys.exit(f"[bench] POST /metrics/reset -> HTTP {e.code}: this server predates "
                 f"the benchmark meters - rebuild it "
                 f"(docker compose --profile recording build server)")
    start = time.time_ns()
    ctl.start_ns = stm.start_ns = start
    print(f"[bench] measuring for {seconds} s", flush=True)
    await asyncio.sleep(seconds)
    end = time.time_ns()
    metrics = await asyncio.to_thread(http, server, "/metrics")
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    return start, end, ctl, stm, metrics


# ------------------------------------------------------------- statistics

def pct(values, p):
    if not values:
        return None
    v = sorted(values)
    i = min(len(v) - 1, max(0, int(round(p / 100.0 * len(v) + 0.5)) - 1))
    return v[i]


def summary(values):
    if not values:
        return {"n": 0, "mean": None, "p50": None, "p95": None, "max": None}
    return {"n": len(values), "mean": sum(values) / len(values),
            "p50": pct(values, 50), "p95": pct(values, 95), "max": max(values)}


def client_stats(col):
    lat = [(a - c) / 1e6 for a, _, c, _, _ in col.rows if c is not None]
    ids = [f for _, f, _, _, _ in col.rows if f is not None]
    gaps = sum(max(0, b - a - 1) for a, b in zip(ids, ids[1:]))
    nbytes = [b for *_, b in col.rows]
    return {"messages": len(col.rows), "latency_ms": summary(lat),
            "frames_skipped": gaps,
            "mean_bytes": (sum(nbytes) / len(nbytes)) if nbytes else None}


def analyse(start, end, ctl, stm, metrics):
    cap = metrics["capture"]
    steps = {k: cap.get(k) or {} for _, k, _ in STEPS}
    measured = sum((steps[k].get("mean") or 0.0) for k in CAPTURE_KEYS)
    loop = cap["loop_ms"].get("mean")
    fps = cap.get("fps_since_reset")
    return {
        "window_s": (end - start) / 1e9,
        "frames": cap.get("frames_since_reset"),
        "fps": fps,
        "frame_interval_ms": (1000.0 / fps) if fps else None,
        "loop_ms": cap["loop_ms"],
        "unaccounted_in_loop_ms": (loop - measured) if loop is not None else None,
        "steps": steps,
        "control": client_stats(ctl),
        "stream": client_stats(stm) if stm.rows else None,
    }


# ------------------------------------------------------------------ report

def fmt(x, unit=" ms", nd=2):
    return "-" if x is None else f"{x:.{nd}f}{unit}"


def print_report(res, setup):
    print("\n[bench] ---- per-frame steps (server meters, window mean / p95) ----")
    for label, key, where in STEPS:
        d = res["steps"][key]
        if not d.get("count"):
            continue
        print(f"  {label:<38} {fmt(d['mean']):>10}   p95 {fmt(d['p95']):>10}"
              f"   n={d['count']}")
    print(f"  {'loop total (after the read)':<38} {fmt(res['loop_ms'].get('mean')):>10}"
          f"   p95 {fmt(res['loop_ms'].get('p95')):>10}")
    print(f"  {'  of which not metered':<38} {fmt(res['unaccounted_in_loop_ms']):>10}")
    print(f"\n  fps {fmt(res['fps'], '', 2)}  ->  one frame every "
          f"{fmt(res['frame_interval_ms'])}   ({res['frames']} frames in "
          f"{res['window_s']:.1f} s)")
    for name in ("control", "stream"):
        c = res[name]
        if not c:
            continue
        l = c["latency_ms"]
        print(f"  capture -> /{name} client: mean {fmt(l['mean'])}  p95 {fmt(l['p95'])}"
              f"  max {fmt(l['max'])}   ({c['messages']} messages, "
              f"{c['frames_skipped']} frames skipped)")
    print(f"\n  setup: {setup}")


def draw(res, ctl, start, setup_lines, png):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    shown = [(lab, k, w) for lab, k, w in STEPS if res["steps"][k].get("count")]
    fig = plt.figure(figsize=(14, 10.5))
    gs = fig.add_gridspec(2, 2, width_ratios=[1.55, 1], height_ratios=[1.15, 1],
                          left=0.25, right=0.97, top=0.84, bottom=0.11,
                          hspace=0.42, wspace=0.55)
    fig.text(0.02, 0.965, "Pipeline timing per frame", fontsize=18, weight="bold",
             color=COL["ink"], va="top")
    fig.text(0.02, 0.925, "\n".join(setup_lines), fontsize=9.5, color=COL["ink2"],
             va="top", family="monospace")

    # -- A: every step, mean bar + p95 tick
    ax = fig.add_subplot(gs[0, 0])
    labels = [lab for lab, _, _ in shown] + ["not metered (loop − steps)"]
    means = [res["steps"][k]["mean"] for _, k, _ in shown] \
        + [max(0.0, res["unaccounted_in_loop_ms"] or 0.0)]
    p95s = [res["steps"][k]["p95"] for _, k, _ in shown] + [None]
    cols = [COL[w] for _, _, w in shown] + [COL["wait"]]
    y = list(range(len(labels)))[::-1]
    top = max([m for m in means] + [p for p in p95s if p is not None])
    small = min([m for m in means if m > 0] or [top])
    # one step far above the rest (CPU inference) would flatten the others
    # to nothing on a linear axis
    log = top / max(small, 1e-9) > 100
    left = small / 3.0 if log else 0.0
    ax.barh(y, [max(m, left) - left for m in means], left=left, color=cols, height=0.62)
    for yi, m, p in zip(y, means, p95s):
        if p is not None:
            ax.plot([p, p], [yi - 0.36, yi + 0.36], color=COL["ink"], lw=1.6)
        x = max(m, p or 0)
        ax.text(x * 1.15 if log else x + top * 0.02, yi,
                f"{m:.2f}" + (f"  (p95 {p:.2f})" if p else ""),
                va="center", fontsize=8.5, color=COL["ink"])
    ax.set_yticks(y, labels, fontsize=9.5)
    ax.set_xlabel("ms per frame, %s  (bar = mean over the window, tick = p95)"
                  % ("LOG scale" if log else "linear"), fontsize=9)
    ax.set_title("Each step", loc="left", fontsize=12, color=COL["ink"])
    ax.grid(axis="x", color=COL["grid"], lw=0.8)
    ax.set_axisbelow(True)
    if log:
        ax.set_xscale("log")
        ax.set_xlim(left, top * 12)
    else:
        ax.set_xlim(0, top * 1.45 + 0.5)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    from matplotlib.patches import Patch
    ax.legend(handles=[Patch(color=COL["wait"], label="waiting / not metered"),
                       Patch(color=COL["capture"], label="capture thread"),
                       Patch(color=COL["send"], label="WebSocket send")],
              loc="lower right", fontsize=8.5, frameon=False)

    # -- B: per frame totals
    bx = fig.add_subplot(gs[0, 1])
    rows = [("server work per frame\n(loop, after the read)", res["loop_ms"].get("mean"),
             res["loop_ms"].get("p95"), COL["capture"]),
            ("frame interval\n(1 / fps)", res["frame_interval_ms"], None, COL["wait"])]
    for name in ("control", "stream"):
        c = res[name]
        if c and c["latency_ms"]["n"]:
            rows.append((f"capture → /{name}\nclient", c["latency_ms"]["mean"],
                         c["latency_ms"]["p95"], COL["client"]))
    yb = list(range(len(rows)))[::-1]
    vals = [r[1] or 0.0 for r in rows]
    bx.barh(yb, vals, color=[r[3] for r in rows], height=0.6)
    for yi, (_, m, p, _) in zip(yb, rows):
        if p is not None:
            bx.plot([p, p], [yi - 0.34, yi + 0.34], color=COL["ink"], lw=1.6)
        bx.text(max(m or 0, p or 0) + 0.5, yi,
                f"{(m or 0):.1f}" + (f"  (p95 {p:.1f})" if p else ""),
                va="center", fontsize=8.5, color=COL["ink"])
    bx.set_yticks(yb, [r[0] for r in rows], fontsize=9.5)
    bx.set_xlabel("ms", fontsize=9)
    bx.set_title("Per frame", loc="left", fontsize=12, color=COL["ink"])
    bx.grid(axis="x", color=COL["grid"], lw=0.8)
    bx.set_axisbelow(True)
    bx.set_xlim(0, max(max(vals), max((r[2] or 0) for r in rows)) * 1.45 + 1)
    for s in ("top", "right"):
        bx.spines[s].set_visible(False)

    # -- C: timeline of the window, from the /control client
    cx = fig.add_subplot(gs[1, :])
    t = [(a - start) / 1e9 for a, _, c, _, _ in ctl.rows if c is not None]
    lat = [(a - c) / 1e6 for a, _, c, _, _ in ctl.rows if c is not None]
    inf = [(a - start) / 1e9 for a, _, _, i, _ in ctl.rows if i is not None]
    infv = [i for *_, i, _ in ctl.rows if i is not None]
    cx.plot(t, lat, ".", ms=3.5, color=COL["client"], label="capture → /control client")
    cx.plot(inf, infv, "-", lw=1.0, color=COL["capture"], label="inference (from the payload)")
    ids = [f for _, f, _, _, _ in ctl.rows]
    for (a, f1, *_), (_, f2, *_) in zip(ctl.rows, ctl.rows[1:]):
        if f1 is not None and f2 is not None and f2 - f1 > 1:
            cx.axvline((a - start) / 1e9, color=COL["send"], lw=0.8, alpha=0.7)
    cx.plot([], [], color=COL["send"], lw=0.8, label="frame(s) skipped for this client")
    cx.set_ylim(0, max(lat + infv + [1.0]) * 1.3)     # headroom for the legend
    cx.set_xlabel("seconds into the window", fontsize=9)
    cx.set_ylabel("ms", fontsize=9)
    cx.set_title("Over time (every frame the /control client received)", loc="left",
                 fontsize=12, color=COL["ink"])
    cx.grid(color=COL["grid"], lw=0.8)
    cx.set_axisbelow(True)
    cx.legend(loc="upper right", fontsize=8.5, frameon=False, ncol=3)
    for s in ("top", "right"):
        cx.spines[s].set_visible(False)
    if not ids:
        cx.text(0.5, 0.5, "no frames received", transform=cx.transAxes, ha="center")

    fig.text(0.02, 0.012,
             "Steps overlap in time: the send runs on the event loop while the capture "
             "thread is already reading the next frame, so the steps do not add up to "
             "the frame interval.\nServer p95 = over the last 600 samples of each meter; "
             "means cover the whole window. /stream is capped at GUI_MAX_FPS, so its frames "
             "may wait out the interval.",
             fontsize=8.5, color=COL["ink2"], va="bottom")
    fig.savefig(png, dpi=120, facecolor="white")
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--server", default=os.environ.get("BENCH_SERVER", "http://localhost:8000"))
    ap.add_argument("--seconds", type=float, default=10.0, help="measurement window")
    ap.add_argument("--warmup", type=float, default=5.0, help="discarded first")
    ap.add_argument("--set-camera", action="store_true",
                    help="switch the server's source to the camera first")
    ap.add_argument("--no-stream", action="store_true",
                    help="only the /control client (no JPEG stream)")
    ap.add_argument("--out", default=os.path.join(REPO, "scratch"),
                    help="folder for the PNG and JSON (default: scratch/)")
    a = ap.parse_args()
    server = a.server.rstrip("/")

    try:
        cfg = check_source(server, a.set_camera)
    except urllib.error.URLError as e:
        sys.exit(f"[bench] cannot reach {server}: {e}")

    start, end, ctl, stm, metrics = asyncio.run(
        measure(server, a.warmup, a.seconds, not a.no_stream))
    if not ctl.rows:
        sys.exit("[bench] no frames arrived on /control during the window")
    res = analyse(start, end, ctl, stm, metrics)

    p = metrics.get("pipeline") or {}
    geo = cfg["geometry"]["actual"]
    rec = bool(metrics.get("recording"))
    stamp = datetime.datetime.now()
    setup_lines = [
        f"{stamp:%Y-%m-%d %H:%M:%S}  host {socket.gethostname()} ({platform.system()})"
        f"  server {server}",
        f"source {cfg['source']['mode']}  {geo.get('width')}x{geo.get('height')}"
        f" @ {geo.get('fps')} fps nominal   model {p.get('model_name')}"
        f"  device {p.get('infer_device')}  conf {p.get('yolo_conf')}",
        f"stream: width {p.get('gui_frame_width')}  JPEG q{p.get('gui_jpeg_quality')}"
        f"  max {p.get('gui_max_fps')} fps   recording {'ON' if rec else 'off'}"
        f"   window {res['window_s']:.1f} s, {res['frames']} frames, "
        f"{fmt(res['fps'], ' fps', 2)}",
    ]
    print_report(res, " | ".join(setup_lines[1:]))

    os.makedirs(a.out, exist_ok=True)
    base = os.path.join(a.out, f"bench_pipeline_{stamp:%Y%m%d-%H%M%S}")
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump({"setup": setup_lines, "result": res, "metrics": metrics,
                   "config": cfg}, f, indent=2, default=str)
    try:
        draw(res, ctl, start, setup_lines, base + ".png")
        print(f"\n[bench] wrote {base}.png and .json", flush=True)
    except ImportError:
        print(f"\n[bench] matplotlib is not installed - wrote {base}.json only "
              f"(pip install matplotlib for the image)", flush=True)


if __name__ == "__main__":
    main()
