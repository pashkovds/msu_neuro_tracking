"""WebSocket streaming API: keypoints-only /control and frame+keypoints
/stream, both sending from the shared LatestStore.

Neither handler polls: each awaits LatestStore.wait_newer(), which the capture
thread's publish wakes, so a frame goes out as soon as it is published and an
idle socket costs nothing. A slow client still just skips frames - by the time
its send returns, the slot holds the newest frame and that is the one it gets.
"""

import asyncio
import json
import struct
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import config
import state

router = APIRouter()


@router.websocket("/control")
async def control_ws(ws: WebSocket):
    await ws.accept()
    last = -1
    try:
        while True:
            fid, payload, _, _ = await state.store.wait_newer(last)
            last = fid
            t0 = time.perf_counter()
            await ws.send_text(json.dumps(payload))
            state.metrics.send_control.add((time.perf_counter() - t0) * 1000.0)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[server] /control dropped: {e!r}", flush=True)


@router.websocket("/stream")
async def stream_ws(ws: WebSocket):
    await ws.accept()
    last = -1
    min_dt = 1.0 / config.GUI_MAX_FPS if config.GUI_MAX_FPS > 0 else 0.0
    t_prev = -min_dt
    try:
        while True:
            await state.store.wait_newer(last)
            # at most GUI_MAX_FPS: a frame that comes too soon waits out the
            # rest of the interval, then the newest frame at that moment goes
            wait = min_dt - (time.monotonic() - t_prev)
            if wait > 0:
                await asyncio.sleep(wait)
            fid, _, header, jpeg = state.store.snapshot()
            last, t_prev = fid, time.monotonic()
            t0 = time.perf_counter()
            hb = json.dumps(header).encode("utf-8")
            await ws.send_bytes(struct.pack(">I", len(hb)) + hb + jpeg)
            state.metrics.send_stream.add((time.perf_counter() - t0) * 1000.0)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[server] /stream dropped: {e!r}", flush=True)
