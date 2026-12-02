# Maintenance

Tuning the camera, and checking the server keeps up.

## Camera focus, brightness and saturation

In the desktop panel, **Settings → Camera → saturation** adjusts the camera
driver from 0 to 255. Use 0 to remove color. The panel shows the driver's
reported value beside the slider and only saves a saturation override after
you adjust it. Like brightness, it can be changed live between recordings.

Focus is set once and then replayed. `config/camera.json` holds it; the server
reads that file when it opens the camera, and **re-reads it while running**, so
a change reaches the lens in under a second with nothing restarting.

Two conditions, and they are the whole rule:

| | |
|---|---|
| the **camera** is the running source | a video file has no lens to apply it to |
| **no recording is open** | the manifest names the focus and brightness a run was made with, and has nowhere to say they changed. A lens moving under a recording would alter the data without altering anything that says the data was altered |

`GET /config` reports both as one flag, `camera.live`, and the panel enables
the sliders on exactly that - so a slider is never a control that looks like
it works while writing a file nothing reads.

**Use the control panel.** Open the **Settings** tab, and the focus and
brightness sliders under *Camera* are live whenever the server is on the
camera; watch the overlay while you tune - either the [experiment-server web view](live_view.md) or the
OpenCV window, which has its own Compose profile and so needs starting first:
`docker compose up -d gui`. See
[Control panel](recording_experiment.md#control-panel).

> **This used to be a capture mode.** `SOURCE_MODE=maintenance` was the camera
> with `camera.json` applied live and recording refused outright. It was those
> two conditions worn as a mode, so the mode is retired and the conditions are
> stated directly. The word is still accepted in `SOURCE_MODE` and means
> `camera`, with a line in the log saying so, because rigs have it in `.env`.

There is also a standalone window, `maintenance/maintenance.py`, for the one
case the panel cannot cover: **no server running at all** - it opens the
camera itself, so it is the answer to "the server will not start and I need to
see what the lens is pointed at". It used to be a Docker service; it is now a
native script only.

```bash
CAMERA_CONFIG=./config/camera.json python maintenance/maintenance.py
```

Do not run it while the panel is open — both write `config/camera.json` with
no coordination, and the last writer wins. In its window:

| Key | Action |
|---|---|
| `[` / `]` | nudge focus down / up |
| `A` | toggle autofocus |
| `S` | save focus + autofocus to `config/camera.json` |
| `Q` / `Esc` | quit |

The HUD shows FPS, detection count, and the current focus value. Adjust until the
rat is sharp and tracking is stable, press **S**, quit. From then on
`docker compose --profile recording up` starts the server with that fixed focus — look for
`[server] camera config: focus=NNN (autofocus off)` in the log.

`config/camera.json` is host-specific (like `.env`) and git-ignored;
`config/camera.example.json` shows the shape. `CAM_FOCUS_MAX` in `.env` sets the
slider range (driver-dependent — `v4l2-ctl -d /dev/video0 --list-ctrls | grep focus`
shows your camera's real range).

> The focus scale is driver-specific, so the UI/`camera.json` stores the raw
> integer you picked and production replays that same integer — no unit
> conversion. If your camera ignores `CAP_PROP_FOCUS` entirely, autofocus is the
> only option; leave `autofocus: true`.

---

## Measuring throughput

```bash
curl localhost:8000/metrics
```

`capture.fps` plus p50/p95/max and the mean for inference, recorder submit,
JPEG encode, whole-loop time, the camera read, packing and the WebSocket sends,
and — while recording — per-frame encode and per-part finalize times.
`POST /metrics/reset` restarts the meters, so the numbers cover only what
happens next (`frames_since_reset`, `fps_since_reset`). Compare with recording off vs on; that comparison is the go/no-go gate
for Stage 3.

Use the **camera**, not a video file: with `VIDEO_REALTIME=1` the loop sleeps to
match the file's native rate, so you would be measuring the pacing code. Watch
for the same trap on the camera: if `loop_ms` p95 is far below the frame period,
the capture thread is blocked in `cap.read()` and the source is your ceiling, so
an unchanged fps proves less than it looks like it does.

To get a baseline with the encoder out of the picture entirely, set
`RECORD_SINK=null` and restart the server — recording then counts frames and
discards them. Set it back to `disk` afterwards; a recording made with
`sink=null` stores nothing at all.

---

## Benchmarking the pipeline

`tests/bench_pipeline.py` measures where a frame's time goes on the real rig -
camera read, inference, packing, JPEG, WebSocket send - and how long a frame
takes from capture to a client, averaged over a fixed window. It writes one
image and the raw numbers:

| Part of the image | What it shows |
|---|---|
| **Each step** | mean (bar) and p95 (tick) per step, per frame; a log scale when one step dwarfs the rest |
| **Per frame** | the server's work per frame (the capture loop after the read), the frame interval (1 / fps), and the capture → client delay for `/control` and `/stream` |
| **Over time** | every frame of the window as the `/control` client saw it: delay, inference, and where frames were skipped |

The timings come from the server's own meters (`GET /metrics`), so it measures
the code an experiment runs, not a copy of it. The script opens its own
`/control` and `/stream` clients - standing in for the controller and the gui -
and times each message's arrival.

It needs a **real camera**, so it is not part of the test suite. Run it on the
Linux rig, on the host, next to the running containers.

**1. Rebuild and start the server.** The step meters and `POST /metrics/reset`
are new; an image built before them makes the script stop with
`this server predates the benchmark meters`.

```bash
docker compose --profile recording build server
docker compose --profile recording up -d server
```

Pick **Camera** in the panel, or let the script do it (`--set-camera`, below).
Wait for `[server] capture loop running` in `docker compose logs -f server`.

**2. Install the two packages it needs, once**, in a virtual environment so the
system Python stays untouched:

```bash
python3 -m venv ~/bench-venv
```

```bash
~/bench-venv/bin/pip install "websockets>=13" matplotlib
```

**3. Run it** from the repo root:

```bash
~/bench-venv/bin/python tests/bench_pipeline.py
```

It warms up (at least 5 s and 10 frames - the first inferences after a model
load are slow), resets the server's meters, measures for 10 s, and prints a
table:

```
[bench] ---- per-frame steps (server meters, window mean / p95) ----
  camera read (waiting for a frame)        30.12 ms   p95   33.40 ms   n=300
  inference (YOLO + boxes/keypoints)        9.05 ms   p95   12.61 ms   n=300
  ...
  fps 29.97  ->  one frame every 33.37 ms   (300 frames in 10.0 s)
  capture -> /control client: mean 16.02 ms  p95 21.40 ms ...
```

**4. Open the image.** It is written to `scratch/` (git-ignored) as
`bench_pipeline_<date>-<time>.png`, with the same numbers, the server's full
`/metrics` and `/config` in the `.json` beside it:

```bash
xdg-open "$(ls -t scratch/bench_pipeline_*.png | head -1)"
```

**On a Windows PC (native, no Docker, no panel).** The camera opens natively
(DirectShow; see [Run natively](../README.md#run-natively-no-docker)), and the
panel is not needed - `SOURCE_MODE` picks the source. Two PowerShell terminals
in the repo folder. The server loads the repo's `.env` by itself, so this sets
only what differs from it - and what is set here wins over the file:

```powershell
$env:SOURCE_MODE="camera"; $env:CAM_DEVICE="0"; $env:MODEL_S3_URI=""; $env:MODEL_PATH="$PWD\yolo11n-pose.pt"; $env:RECORD_DIR="$PWD\recordings"; $env:CAMERA_CONFIG="$PWD\config\camera.json"
```

For the real rat model, drop `MODEL_PATH` from that line: `MODEL_S3_URI` and
the `S3_*` credentials then come from `.env`. Then:

```powershell
python server/server.py
```

Wait for `[server] opening camera 0 via DirectShow` and `capture loop
running`. In the second terminal, once:

```powershell
python -m pip install "websockets>=13" matplotlib
```

then:

```powershell
python tests/bench_pipeline.py
```

and open the newest image:

```powershell
Invoke-Item (Get-ChildItem scratch\bench_pipeline_*.png | Sort-Object LastWriteTime | Select-Object -Last 1)
```

If **camera read** is large (tens of ms) the webcam is not delivering its
nominal rate: try `$env:CAM_BACKEND="msmf"` before starting the server and
compare. Without a GPU, inference runs on the CPU and dominates the image.
Without a camera at all, `SOURCE_MODE=file` with `VIDEO_PATH` measures
everything but the camera (then "camera read" is video decoding; set
`VIDEO_REALTIME=0` so the file is not paced to its own fps).

**Options:**

| Option | Default | Meaning |
|---|---|---|
| `--seconds N` | `10` | length of the measured window |
| `--warmup N` | `5` | discarded first (it also waits for 10 frames, up to 2 min) |
| `--set-camera` | off | switch an idle (or file) server to the camera first; refused while recording |
| `--server URL` | `http://localhost:8000` | a server on another PC (then the capture → client delay includes the network, and both clocks must be NTP-synced) |
| `--no-stream` | off | only the `/control` client - leaves the JPEG sending out |
| `--out DIR` | `scratch/` | where the PNG and JSON go |

**Reading it:**
- **camera read is mostly waiting.** At 30 fps it is about 33 ms minus the work
  of the loop: the thread is blocked until the camera delivers the next frame.
  If the loop's work (the **Per frame** blue bar) is well below the frame
  interval, the camera sets the pace, not the server.
- **The steps overlap**, so they do not add up to the frame interval: sending
  runs on the event loop while the capture thread already reads the next
  frame. "not metered (loop - steps)" should stay near 0; a large value means
  time goes somewhere the meters do not cover.
- **capture → client** is the delay the controller acts on: it includes
  inference, packing and the send - the publish wakes the socket at once, so
  on `/control` it should be the loop time plus a millisecond or two. `/stream`
  is higher by design: a frame that arrives sooner than `GUI_MAX_FPS` allows
  waits out the rest of the interval. Skipped frames on `/control` mean a frame was replaced before its
  socket sent it - the client missed one. `/stream` skips by design above
  `GUI_MAX_FPS`.
- **p95** is over the last 600 samples of each meter (20 s at 30 fps); the
  means cover the whole window.

**Comparisons worth making** - one change at a time, same camera and light:

| Compare | How |
|---|---|
| one client vs two | `--no-stream`, then without it. **The fps must not change much.** It used to: when the WebSocket handlers still polled for new frames every 5 ms, a `/control` and a `/stream` client together starved the capture thread of the Python interpreter (~20 fps down to 0.3 fps on a native Windows server). The handlers now sleep until a frame is published; a big drop here would mean something else holds the interpreter |
| recording off vs on | start a recording in the panel (or the gui, **R**), run it again |
| clients connected vs not | `docker compose stop controller gui` for the bare pipeline; the script's own two clients still run |
| GPU vs CPU | `INFER_DEVICE=cpu` in `.env`, `docker compose up -d server` |
| smaller live stream | `GUI_FRAME_WIDTH` / `GUI_JPEG_QUALITY` in `.env`, `docker compose up -d server` |

The image's header records the setup (resolution, fps, model, device, stream
settings, recording on/off), so two images can be compared side by side
later.


### Retry a failed model load

In the native panel (`python clients/panel.py`), open **Capture**. The Source
button row includes **Reload Model** beside **Apply now**, **Save to .env**,
and **Apply + Save**, with model status below. After fixing the S3 access or
model-file problem, press it to retry without restarting the tracking server.
It is enabled only after a failed load and while no recording is active.
A successful retry resumes the selected source. Retries use the running
server's configuration; changing `.env` still requires a server restart.
