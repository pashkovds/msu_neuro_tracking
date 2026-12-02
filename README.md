# MSU Neuro Tracking

## About

MSU Neuro Tracking is a video-based animal tracking and experiment recording
system. It captures frames from a USB camera or a prerecorded video, estimates
rat pose with a YOLO model, and streams frames and keypoints to experiment
clients. The controller evaluates the rat's heading relative to a target feeder.

The repository includes a control panel for capture and camera settings, a
recording pipeline with optional S3 publication, and a web interface for browsing,
playing back, and exporting archived recordings. Services can run with Docker
Compose on Linux or natively on Linux, Windows, and macOS.

This work was funded by the Institute for Artificial Intelligence at Lomonosov Moscow State University within the “Development of Invasive Brain–Computer Interfaces” research group.

## Overview

```
 /dev/video0 ──► server ──┬── WS /control (keypoints, feeders)   ──► controller  → window: arena map + verdict
   (USB cam)   YOLO pose  └── WS /stream  (JPEG + keypoints)       ──► gui         → window: frame + skeleton
               weights from S3
```

| Service | What it does |
|---|---|
| **server** | Opens the frame source — a **USB camera** directly (MJPG, 1-frame buffer; V4L2 on Linux, DirectShow on native Windows) **or a pre-recorded video file** — selected by the control panel at any time, or at startup by `SOURCE_MODE`; downloads the YOLO pose weights from S3 on start, runs `model.predict` per frame, serves two WebSocket endpoints. Keeps the **feeders** (static keypoints placed in the gui) and sends them with every frame. |
| **controller** | Mock `experiment_controller`. Subscribes to `/control` and judges whether the rat faces its **target feeder**: heading neck→nose, target direction nose→feeder (back→neck heading and neck→feeder target when the nose is not seen), **CORRECT** within `DELTA_ANGLE`, **INCORRECT** outside; **AT_REWARD_SITE** / **NO TARGET** / **NO HEADING** are not judged; with no feeder selected nothing is judged. Its window is a map of the arena: feeders, the rat fitted to its box, the target line, the sector and the heading arrow. Pushes the averaged verdict every 100 ms on **ws://localhost:8002** and takes the target feeder there as a command ([heading API](tech_summary.md#26-heading-verdicts-and-target-feeder--controller-websocket-port-8002)). See [Controller behaviour](docs/behaviour_controller.md). |
| **gui** | Mock `experiment_gui`. Subscribes to `/stream`, decodes the JPEG, draws the bounding box, the keypoints the model is confident about (see [`VIS_MIN`](docs/behaviour_controller.md#keypoint-confidence-vis_min)) and the feeders, shows it in a window. **V** prints the per-keypoint confidences; **K** places the feeders ([Feeders](docs/behaviour_controller.md#feeders-static-keypoints)). |
| **panel** | The **control panel**. Picks the capture source (camera / video file), tunes the detector threshold and the keypoint-confidence floor live, and tunes camera focus and brightness on a running camera. Recordings are not browsed here — that is the archive web UI. Comes up with `docker compose up`; writes `.env` and `config/camera.json` on the host. See [Control panel](docs/recording_experiment.md#control-panel). |
| **data_retrieval_api** | The **archive web UI and retrieval API** (Stages 5-6), **http://localhost:8001**, localhost only. Browse the catalog, play recordings back with their keypoints drawn on the video, export, refresh from the bucket; the same process serves the endpoints the page calls. Holds the S3 credentials so no page or client has to. See [Getting a recording back](docs/retrieve_experiment.md). |

## Layout

Each service owns a folder with its Dockerfile + entry point; `shared/` holds
what the server and the standalone focus script both import.

```
docker-compose.yaml
shared/       camera.py  model_loader.py       # focus config + S3 weights loader
              arena.py  ownership.py           # the feeder file; handing root-written files to the user
server/       Dockerfile  server.py            # composition root: app, routers, hooks
              config.py  state.py  store.py    # env settings; shared runtime state; live-frame slot
              source.py  detection.py          # capture source open/select; primary-animal pick
              capture_loop.py  lifecycle.py    # the capture thread; startup/shutdown hooks
              routes_http.py  routes_ws.py     # /config, /static_keypoints, /recording/*, /metrics; /control, /stream
              static_points.py                 # the feeders of the running source
              session.py  metrics.py           # recording lifecycle, throughput meter
recorder/     packets.py  queues.py  recorder.py  # bounded fan-out off the capture loop
              encoding.py  journal.py            # H.264 parts; SQLite write-ahead journal
              parquet_io.py  chunks.py           # frames + keypoints tables per part
              manifest.py  recover.py  cli.py    # immutable manifest; crash salvage; CLI
              catalog.py                         # Stage 4: the local index of recordings
              retrieval.py  export.py            # Stage 5: what a selection needs; bulk export
s3_routines/  s3_store.py  publish.py          # Stage 4: upload, verify, publish, sync from the bucket
data_retrieval_api/  Dockerfile  app.py        # Stages 5-6 retrieval API + archive web UI (python -m data_retrieval_api)
              static/index.html  style.css     # the archive page, served at / (no build step)
              static/js/                       # player, timeline, keypoints, overlay, catalog, exports, api
clients/      Dockerfile  controller.py  gui.py  # the two mock consumers
              judge.py  controller_api.py      # one frame's verdict; the heading API (ws :8002)
              Dockerfile.panel  panel.py       # control panel (tkinter): the window, the poll, State
              panel_settings.py  panel_http.py  panel_store.py   # config; server transport; .env + camera.json
              capture_controls.py              # Source (Capture tab) / Detection / Camera (Settings tab)
              settings_controls.py  panel_fields.py  panel_devices.py  # the .env fields, and the cameras to offer
              panel_layout.py                  # the scrolling column; text that re-wraps
shared/       envfile.py  skeleton.py          # surgical .env edits; the rat skeleton (gui, server, archive)
maintenance/  maintenance.py                   # focus calibration window (native only)
docs/         recording_experiment.md  retrieve_experiment.md  # operator guides (see Documentation)
              maintenance.md  behaviour_controller.md
tests/        test_*.py  stage*_fixture.py     # regression suites: python tests/<suite>.py (tests/README.md)
              web/archive.test.mjs  stage6_demo.py   # web UI logic (node --test); a playable demo archive
scratch/      (git-ignored)                    # exploratory probes against real hardware / the bucket
config/       camera.example.json              # camera.json written here (git-ignored)
              arena/                           # static_keypoints.json - the feeders (git-ignored)
media/        (put video files here for SOURCE_MODE=file)
recordings/   experiment_data/<arena>/<protocol>/<rat>/<session>/         # git-ignored
                video_tracking/recording_<n>_<stamp>/                     # = its S3 key
              catalog.sqlite                   # derived index; delete and rebuild freely
exports/      <session>/<rig>/<recording>/<camera>/     # export output, git-ignored
```

Every Dockerfile builds with `context: .` (repo root) and copies its files flat
into `/app`, so imports are the same in the container and when run natively from
the root.

---

## Requirements

- **Linux host** (the Compose setup needs USB passthrough + X11 windows).
- Docker + Compose v2.
- A USB / UVC webcam at `/dev/video0` (or set `CAM_DEVICE`) **or** a video file
  to feed instead of a camera (`SOURCE_MODE=file` — see [§1](#1-configure)).
- S3 credentials for the weights (or use the `yolo11n-pose.pt` fallback — see below).
- **NVIDIA GPU + `nvidia-container-toolkit`** — GPU is **on by default** in
  `docker-compose.yaml`. No GPU? Comment out the `deploy:` block on the `server`
  service; inference falls back to CPU (slower, still works).

On Windows / macOS, Docker can't pass a USB camera through and the X11
passthrough these services use is unavailable — run the four scripts natively
instead: `server/server.py`, `clients/panel.py`, `clients/controller.py`,
`clients/gui.py` (see [Run natively](#run-natively-no-docker)).

---

## 1. Configure

```bash
cd videoserver_mwe
cp .env.example .env
```

Edit `.env`:

- **With S3 weights:** fill `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` (and, if
  the store needs it, uncomment `S3_ADDRESSING_STYLE=path`). `MODEL_S3_URI` is
  already pointed at `rat_openfield1`.
- **Without S3:** set `MODEL_S3_URI=` (blank). The server then uses
  `yolo11n-pose.pt` (a generic person-pose model, auto-downloaded) — the pipeline
  runs, the keypoints just won't be rat anatomy. Fine for a first look at the
  plumbing.
- If your camera isn't `/dev/video0`, set `CAM_DEVICE=/dev/videoN`.
- **Uploading recordings to S3** is off by default (`LOAD_RECORDS_TO_S3=0`) —
  recordings stay in `./recordings`. To turn it on, follow
  [Setting up uploads, step by step](docs/recording_experiment.md#setting-up-uploads-step-by-step).
- **Tell the containers who you are**, so the files they write back —
  `.env` and `config/camera.json` from the panel, and everything under
  `recordings/` — belong to you rather than to root:

  ```bash
  echo "RECORD_UID=$(id -u)" >> .env && echo "RECORD_GID=$(id -g)" >> .env
  ```

  Skip it and everything still works, but you will need `sudo` to edit your
  own `.env` afterwards. See [Who owns the files](docs/recording_experiment.md#who-owns-the-files).

### Choosing a capture source

There are three ways in, and you do not have to decide now.

**The server boots idle.** With `SOURCE_MODE` blank it opens no camera and
serves no frames — it loads the model and waits. The client windows appear and
say *"connected — waiting for frames"*, which is the expected first screen, not
a hang. Pick a source and frames start flowing within a second.

| How | When to use it |
|---|---|
| **The control panel** | the normal way — it comes up with `docker compose up`; switch source any time without restarting |
| **`SOURCE_MODE` in `.env`** | unattended rigs that should come up capturing |
| **The console prompt** | `docker compose run --rm --service-ports server`, which has a TTY |

`SOURCE_MODE` takes `camera`, `file`, or blank for idle:

| `SOURCE_MODE` | Source |
|---|---|
| `camera` | USB / UVC camera at `CAM_DEVICE`. `config/camera.json` focus/brightness apply live here, except while a recording is open |
| `file` | the video at `VIDEO_PATH` |
| blank / `ask` | **idle** — prompts on the console if a TTY is attached, otherwise waits for the panel |

`maintenance` was a third mode — the camera, with `camera.json` applied live
and recording refused. Both halves are now plain conditions on `camera`, so
the mode is retired; the word is still accepted and means `camera`, with a
line in the log saying so.

Earlier versions guessed here (`file` if `VIDEO_PATH` was set, else `camera`).
They no longer do: opening a camera nobody asked for is how a rig ends up
recording the ceiling.

**To use a video file:** drop it in `./media/` on the host and set
`VIDEO_PATH=/media/<file>` in `.env`, or just pick it in the panel — its
Browse button translates the host path to the `/media/...` path the container
sees. (`./media` is mounted read-only at `/media`; override the host folder
with `VIDEO_DIR`.) `VIDEO_LOOP=1` restarts it at the end; `VIDEO_REALTIME=1`
plays it at its native FPS.

No camera on the host? Comment out the `devices:` line on `server` in
`docker-compose.yaml` (a missing `/dev/video0` fails `docker compose up`).

## 2. Allow the containers to open X11 windows

```bash
xhost +local:docker
```

Three services open windows: `gui`, `controller` and `panel`. Without this
they start and immediately die on a Tk/Qt display error.

## 3. Build & run

The services are split into two scenarios (Compose profiles); every command
names the one it is for:

| Scenario | Profile | Services | Start |
|---|---|---|---|
| **Run and record experiments** | `recording` | `server`, `controller`, `panel` | `docker compose --profile recording up` |
| **Browse, play back, export recordings** | `retrieval` | `data_retrieval_api` (http://localhost:8001) | `docker compose --profile retrieval up -d` |
| **The OpenCV live view, when wanted** | `gui` | `gui` | `docker compose up -d gui` |

`gui` is deliberately not part of `recording`: [gui_web](../msu-neuro-experiment-server/services/gui_web/README.md) is
the operator's live view in `msu-neuro-experiment-server/services/gui_web`;
this repository no longer contains a web GUI copy. The OpenCV client is the
host-side fallback, so it
opens a window only when asked for. Naming a service enables its profile, so
it needs no `--profile gui`.

Plain `docker compose up` with no profile starts nothing ("no service
selected"). A machine that does both passes both flags. To make a rig's usual
scenario the default for `up`, `build` and `down`, put it in `.env`:
`COMPOSE_PROFILES=recording` (or `retrieval`, or `recording,retrieval`).
Commands that name a service (`docker compose up -d controller`,
`docker compose exec server ...`) work without a profile.

Recording an experiment:

```bash
docker compose --profile recording build
docker compose --profile recording up
```

First run downloads the Ultralytics base image and the weights — give it a minute.

That one command brings up **two windows** — the controller's arena map and
the **control panel** — plus the server, which has none. No second command.
Add the OpenCV live view with `docker compose up -d gui` when you want it.

**At first the controller window says *"connected — waiting for frames"*, and
the server logs `[server] starting IDLE`.** Nothing is wrong: the server opens
no camera until you pick a source. That is what the panel is for.

In the panel, choose **Camera** (or **Video file**, then Browse) and press
**Apply now**. Frames start within a second and the server logs
`[server] capture loop running`. Press **Apply + Save** instead and it also
writes `.env`, so the next `up` comes straight up on that source
and the panel is there only if you want to change something.

**Then you should see:**

- **`mock gui - pose stream`** (only after `docker compose up -d gui`)
  — the live camera frame with a box and coloured
  keypoints drawn on any detected subject (nose in red), and the feeders.
  Keys: **R** record, **V** keypoint confidences, **M** server metrics,
  **K** place feeders (then **1**..**9** and a click), **Q** quit.
- **`mock controller - rat heading`** — a map of the arena: the feeders (the
  target one orange, with its at-feeder zone), the rat fitted to its detection
  box, the dashed line to the target with the accepted sector, the heading
  arrow — green inside the sector, red outside — and a big **CORRECT** /
  **INCORRECT** verdict (or **AT_REWARD_SITE**, **NO TARGET**, **NO HEADING**). Pick
  the target with `TARGET_FEEDER`, or a `set_target` command on port 8002 — see
  [Controller behaviour](docs/behaviour_controller.md).

Press **q** or **Esc** in either *client* window to close it; the panel closes
with its window button.

**Don't want the panel?** `docker compose up server controller gui` leaves it
out, and `SOURCE_MODE` in `.env` picks the source instead.

**Prefer a console prompt to the panel?** `up` has no per-service
TTY, so start the server on its own and bring the clients up after:

```bash
docker compose run --rm --service-ports server   # asks: [1] camera [2] file [blank] idle
```

```bash
docker compose up controller gui panel
```

**Controller (or gui) on a different PC from the server.** The clients need
nothing from the server PC except its port 8000. On the client PC, with the
repo and a `.env`:

1. Set `SERVER_URL=ws://<server-ip>:8000` in that PC's `.env`
   (`hostname -I` on the server PC gives its address).
2. Start only the clients, without `depends_on` pulling in a second server:

   ```bash
   docker compose up -d --no-deps controller gui
   ```

   Both are named explicitly, so Compose enables their profiles and no
   `--profile` is needed.

On the server PC, start the server as usual (`docker compose up -d server`,
plus the panel if you want it), and let the client PC through the firewall,
e.g. `sudo ufw allow from <client-ip> to any port 8000`. The server's API
has no authentication — anyone who reaches port 8000 can start and stop
recordings — so keep this on a trusted lab network or VPN.

The feeders, their radius and `VIS_MIN` arrive with every frame, so nothing
else has to be copied. The heading API (port 8002) now runs on the client PC.
Windows/macOS client PCs have no X11 for the windows: run the clients
natively there instead, `SERVER_URL=ws://<server-ip>:8000 python clients/controller.py`
([Run natively](#run-natively-no-docker)). Each verdict arrives one network
hop after the frame; compare `capture_utc_ns_last` in the heading messages
with the receive time to measure it (both PCs need NTP-synced clocks).

Getting recordings back is the other scenario; see
[Getting a recording back](docs/retrieve_experiment.md).

## 4. Stop

```bash
docker compose --profile recording down      # or --profile retrieval, or both
```

`down` without a profile leaves profiled containers running.

---

## Documentation

| Document | Covers |
|---|---|
| [Recording an experiment](docs/recording_experiment.md) | Stages 1-4: recording, what is on disk, names and ownership, publishing to S3; the control panel |
| [Getting a recording back](docs/retrieve_experiment.md) | Stages 5-6: the archive web UI (browse, play back with keypoints, export), `python -m recorder export`, video timing and `probe-offsets`, the retrieval API |
| [Maintenance](docs/maintenance.md) | Camera focus and brightness (when they apply, and when a recording locks them), measuring throughput |
| [Controller behaviour](docs/behaviour_controller.md) | Feeders (placing them, the at-feeder zone), the target and the verdict, the arena map, the heading API and `set_target`, keypoint confidence (`VIS_MIN`) |

---

## Run natively (no Docker)

On the machine with the camera:

```bash
cd videoserver_mwe
python -m pip install ultralytics opencv-python websockets boto3 python-dotenv fastapi "uvicorn[standard]" av pyarrow "sqlalchemy>=2.0"
# av + pyarrow: recording.  sqlalchemy: the catalog and S3 publication.
# the panel needs tkinter, which some Linux distros package separately:
#   Debian/Ubuntu: sudo apt install python3-tk      (Windows/macOS: already there)
cp .env.example .env    # each script below loads it from the repo root

# terminal 1 — server
python server/server.py

# terminal 2 — pick the capture source (or answer the prompt in terminal 1)
python clients/panel.py

# terminal 3 — SERVER_URL only if .env does not already point at this PC
SERVER_URL=ws://localhost:8000 python clients/controller.py

# terminal 4
SERVER_URL=ws://localhost:8000 python clients/gui.py

# terminal 5 (optional) — the retrieval API, serving the archive web UI too
EXPORT_DIR=./exports python -m data_retrieval_api
```

**`.env` is loaded by the scripts themselves** when they are run from the repo
(`server.py`, `controller.py`, `gui.py`, `panel.py`, `maintenance.py`,
`python -m data_retrieval_api`). A variable already set in the shell **wins** —
`SOURCE_MODE=file python server/server.py` overrules the file, on any platform,
and so does a PowerShell `$env:SOURCE_MODE="file"`. `ENV_FILE=/path/to/other.env`
points them somewhere else. Nothing changes under Compose: `docker compose`
reads `.env` on the host and passes the settings into the containers, which have
no `.env` of their own, so the loader finds nothing and does nothing there.
`SERVER_URL` is the one setting to keep an eye on — `ws://localhost:8000` in
`.env` is right for native clients and wrong for the `controller` / `gui`
containers, where `localhost` is the container itself.

The archive web UI is at `http://localhost:8001`, natively and in Compose
(`API_PORT` to change that). Open it in a browser; the control panel does not
link to it.

Run natively, terminal 1 **has** a TTY, so the server asks
`[1] USB camera [2] video file [blank] idle` before uvicorn
starts. Answer it, or press Enter for idle and use the panel instead.

Run the scripts from the repo root as shown — each adds `shared/` to
`sys.path` itself, so `camera` / `model_loader` resolve.

**On Windows** the camera opens natively: `CAM_DEVICE` is the camera's index
(`0`, `1`, ...; the `.env` default `/dev/video0` also means index 0) and the
backend is DirectShow - the log says `opening camera 0 via DirectShow`. Set
`CAM_BACKEND=msmf` for Media Foundation instead: on some webcams it gives the
full frame rate where DirectShow does not (one tested at 10 vs 30 fps at
1280x720), but it may ignore the focus and brightness controls. Docker Desktop
cannot pass a USB camera into a container, so on Windows the camera only works
in a native run.

Or skip the camera entirely: set `SOURCE_MODE=file` and `VIDEO_PATH` to a video
on your PC (any path OpenCV can open — `C:\clips\rat.mp4`, `/home/u/rat.mp4`)
and `python server/server.py` prints `capture source: file`. Running natively
there is no container mount, so the panel sends the host path unchanged and any
folder works — `VIDEO_DIR` only matters under Docker.

**The standalone focus window:** `CAMERA_CONFIG=./config/camera.json python maintenance/maintenance.py`
(`CAMERA_CONFIG` is required — the default `/app/config/...` only existed
inside the container this used to ship in). The control panel supersedes it
whenever a server is running; this is the fallback for when none is.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `could not open /dev/video0` | camera missing/busy; check `ls -l /dev/video*`, close other apps, set `CAM_DEVICE`; the device must be mapped (it is, in `docker-compose.yaml`) |
| No windows appear | run `xhost +local:docker` on the host; check `DISPLAY` is set (`echo $DISPLAY`); X11 only — no Wayland-only session without XWayland |
| `qt.qpa.xcb: could not connect to display` | same as above — `xhost` + `DISPLAY` + the `/tmp/.X11-unix` mount (already in compose) |
| server log: `botocore ... SignatureDoesNotMatch` / `AccessDenied` | wrong `S3_*` keys or endpoint; try `S3_ADDRESSING_STYLE=path` |
| server log: `capture_worker crashed` | read the traceback in `docker compose logs server` |
| Uploads never happen | the `upload to S3` checkbox is off (the default) — it is a per-run switch, not a `.env` setting. Recordings are complete and catalogued as `LOCAL_ONLY` and publish later with `python -m recorder sync`. If the box is greyed out, the machine has no `S3_BUCKET` or no `RECORDER_ID` |
| Startup says **UPLOADS DISABLED — RECORDER_ID is unset** | a bucket is configured but the machine is unnamed. Three rigs share one bucket. Set `RECORDER_ID=rig-a` in `.env`; the waiting recordings publish on the next `sync` |
| Publication stops with **KeyCollision** | two machines are writing the same object key. Object keys come from the four registry ids, so this means two rigs recorded the same `rat_id` and each allocated the same session — the session counter reads only its own disk, and assumes one rat is run on one machine at a time. Give each rig its own `S3_PREFIX`, or the rats different ids. Nothing was overwritten |
| `[archive] STOPPING PUBLISHER` after a credentials error | credential and permission failures are never retried — a retry storm would bury the message. Fix `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY`, restart the server or run `python -m recorder sync` |
| An experiment is missing from another rig's `catalog` | it has no publication pointer yet, so it is correctly invisible. Check `archive_status` on the recording rig; run `sync` there, then `sync-catalog` here |
| `/recording/start` returns **503 recording is unavailable** | no H.264 encoder in the image. `docker compose exec server python -m recorder preflight` names the problem; set `RECORD_VIDEO_CODEC` to one that exists |
| Recording stopped but the folder is empty | `RECORD_SINK=null` is set — that sink counts frames and discards them. Set it back to `disk` |
| Recordings vanish after `docker compose down` | the `/app/recordings` mount is missing or points somewhere temporary; check `RECORD_DIR_HOST` |
| Recordings are `root:root` on the host and need `sudo` | the recorder had no host user to hand them to. `mkdir -p recordings` before the first `up`, or set `RECORD_UID=$(id -u)` / `RECORD_GID=$(id -g)` in `.env`. Fix existing ones with `docker compose exec server python -m recorder fix-permissions` |
| server log: `could not hand ... to uid N` | the container is not root, or the filesystem does not support ownership (some NFS/CIFS mounts). The recording is unaffected; only the ownership is |
| `docker compose logs server` shows `part N not published` | the part failed decode-validation and was **not** published rather than being published unproven. The keypoints for those frames are still intact; the manifest names the gap |
| A recording says `complete=false` | look at `gaps` in the manifest, or `python -m recorder inspect <dir>`. `missing_result`, dropped frames and failed parts are each reported separately |
| `/recording/stop` takes several seconds | expected: it drains the queues, closes the part, waits the 5 s result grace and writes the manifest. Bounded by `RECORD_STOP_DEADLINE_S` |
| Native Windows run: `WinError 3` writing a chunk | paths exceed 260 characters. Handled internally, and readable ids made them ~70 characters shorter - but keep `RECORD_DIR` short if anything still trips |
| `/recording/start` returns **500** naming the record directory | one of the four registry ids cannot be a path segment, or the session/recording directory could not be created. The ids become directory names and object keys, so they are checked rather than quietly rewritten |
| Recording numbers skip ahead | expected - a number is claimed by creating its directory, so a start that then fails leaves the directory behind. Numbers are unique, not contiguous |
| server log: `video file not found at '/media/...'` | put the file under `./media/` on the host (or set `VIDEO_DIR`), and set `VIDEO_PATH` to its `/media/...` path inside the container |
| server log: `starting IDLE`, clients stuck on `waiting for frames` | working as intended - no source is selected. Pick one in the control panel window and press Apply, or set `SOURCE_MODE` in `.env` |
| `docker compose up` fails: `error gathering device information ... /dev/video0` | no camera device on the host — always the case on Windows/macOS (Docker Desktop cannot pass a USB camera through). Add the override: `docker compose -f docker-compose.yaml -f docker-compose.windows.yaml --profile recording up` (only `server` starts), then use `SOURCE_MODE=file` and run the panel on the host. For a real camera on Windows, run the server natively |
| focus slider does nothing (panel or `maintenance.py`) | the camera driver ignores `CAP_PROP_FOCUS` — check `v4l2-ctl -d /dev/video0 --list-ctrls \| grep focus`; if absent, stay on autofocus. The panel shows the driver's actual value beside the slider, so a number that never moves is this |
| server ignores the saved focus | `config/camera.json` missing or has `autofocus:true` / `focus:null`; clear **autofocus** in the panel and set a focus value. Confirm `./config` is mounted (it is, in `docker-compose.yaml`) |
| `camera.json` not written | `./config` must be writable by whoever writes it: the server mounts it `:ro` and only reads, the `panel` service mounts it read-write and runs as `RECORD_UID` |
| `camera.json` on the host is unreadable (`-rw-------`) | fixed — it is written `0644` and handed to the owner of `./config`. A file from before the fix: `sudo chown "$(id -u):$(id -g)" config/camera.json && chmod 644 config/camera.json` |
| controller shows `NO HEADING` while the gui looks fine | it needs neck and nose above `VIS_MIN`, or back and neck for the fallback when the nose is unavailable; the box does not depend on the keypoints. Check those joints' confidence and adjust the *visibility* slider in the panel. See [Keypoint confidence](docs/behaviour_controller.md#keypoint-confidence-vis_min) |
| controller shows `NO HEADING` constantly | as above, plus: expected with the `yolo11n-pose.pt` fallback (person model, no tail keypoint) — use the real S3 weights, lower `YOLO_CONF`, or point the camera at a rat |
| controller says `NO TARGET` | no target feeder is selected (set `TARGET_FEEDER`, or send `set_target`), or the selected one is not placed for this source. Place it in the gui (**K**, its number, click), or select another |
| controller says `AT_REWARD_SITE` too early / too late | check the protocol's `feeder_radius_approach_px` and the marked feeder center. The rat's nose, or neck if the nose is unavailable, must be strictly inside the circle |
| gui **K**: `refused: stop the recording before moving feeders` | the manifest keeps the feeders in force at the start, so they are locked while recording. Stop, place, start again |
| feeders vanished after a camera change; `GET /static_keypoints` says `re-place them` | the picture now has another aspect ratio, so the old positions would be wrong. Place them again (**K** in the gui) |
| `config/arena/static_keypoints.json` belongs to root | the server hands it to the owner of `./config` (or `RECORD_UID`/`RECORD_GID`); it warns in its log and the gui when it cannot. Fix once: `sudo chown -R "$(id -u):$(id -g)" config/arena` and set `RECORD_UID`/`RECORD_GID` in `.env` |
| `DELTA_ANGLE` / `TARGET_FEEDER` changes do nothing | they are read once at startup and only reach the `controller` container: `docker compose up -d controller` after editing `.env` (`set_target` changes the feeder without a restart) |
| `could not select device driver "" with capabilities: [[gpu]]` | `nvidia-container-toolkit` not wired into Docker — `sudo apt-get install -y nvidia-container-toolkit`, then `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`. Verify with `docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi`. Or comment out the `deploy:` block to run CPU-only |
| server log: `sm_120 is not compatible with the current PyTorch installation` (RTX 50-series / Blackwell) | the base image's torch predates Blackwell. `server/Dockerfile` reinstalls torch from the CUDA 12.8 wheel index to fix this — rebuild with `docker compose build --no-cache server` |
| host `dmesg`: `NVRM: RmInitAdapter failed` / server log: `CUDA error 101: invalid device ordinal` | host GPU driver is broken (often a half-applied driver upgrade). Same root cause for both. To run now: set `INFER_DEVICE=cpu` in `.env` **and** comment out the `deploy:` block. To fix the GPU: clean-reinstall one matching NVIDIA driver + firmware, then cold power-cycle |
| API / CLI: `sqlite3.OperationalError: disk I/O error` (Windows/macOS) | something outside the containers (a native `python -m recorder ...`) opens `catalog.sqlite` while the containers write it in WAL mode, which cannot work across Docker Desktop's file share. Stop the native process, or set `CATALOG_JOURNAL_MODE=DELETE` for `server` and `data_retrieval_api` |
| Archive page: `API unreachable ... is the data_retrieval_api service running?` | `docker compose --profile retrieval up -d`, then check `docker compose logs data_retrieval_api` |
| Archive page: `the catalog has no recordings yet` | nothing has been recorded or refreshed on this machine yet. Press **Refresh from bucket**, or check `RECORD_DIR_HOST` points at the recordings |
| Archive page: `refresh failed: 503: no bucket is configured` | the `data_retrieval_api` service has no `S3_BUCKET`. Set it in `.env`, then `docker compose up -d --force-recreate data_retrieval_api` |
| Archive page: `the video could not be loaded` | the part is missing from the bucket, the signing credentials are wrong (`docker compose logs data_retrieval_api`), or the browser cannot decode H.264 (Firefox on some Linux distributions: use Chrome) |
| Archive page: keypoints missing on most frames, `video timing could not be measured` | a recording made before Stage 6 whose timing the API failed to read on open; `docker compose logs data_retrieval_api` says why. Or measure all at once: `docker compose run --rm --no-deps --entrypoint python data_retrieval_api -m recorder probe-offsets` |
| Heading API (`ws://…:8002`) refuses connections from another computer | published on 127.0.0.1 by default: set `CONTROLLER_API_BIND=0.0.0.0` and `docker compose up -d controller`. It has no login, and anyone who reaches it can change the target feeder |
| Archive page does not open from another computer | it listens on 127.0.0.1 by default. Set `API_BIND=0.0.0.0` and open port 8001 - and read the no-login warning in [Getting a recording back](docs/retrieve_experiment.md) first |
| Export fails with `503 ... archive temporarily unreachable` | the bucket dropped out mid-transfer. Request it again: finished files are verified by hash and skipped |
| Export fails with `500 archive inconsistent` | the catalog names an object that is missing from the bucket, or whose bytes no longer match the manifest. Retrying will not help; `python -m recorder rebuild-catalog --manifest s3://...` re-reads what the bucket actually holds |
| Export fails with `422 ... exists on more than one rig` | two rigs recorded the same recording id. Pick the rig on the archive page, or pass `--rig` (CLI) / `recorder_id` (API) |
| GUI window very laggy | lower `GUI_MAX_FPS`, `GUI_FRAME_WIDTH`, `GUI_JPEG_QUALITY` in `.env` |
| inference slow (server log `infer: 300 ms`) | GPU not actually engaged — check `nvidia-smi` on the host and that the `deploy:` block is present; CPU fallback is expected to be this slow |
| `R` in the gui says `refused: capture is not running` | The capture loop has not started (still loading the model) or has died. Check the server console and `GET /healthz`. |
| `R` says `refused: refusing to record while replaying a video file` | Recording a replay invents timestamps. Use the camera, or set `ALLOW_RECORD_FROM_FILE=1` to override for testing. |
| `REC!` in amber / `complete=false` | A recorder queue overflowed — the sink could not keep up. The experiment kept running; the recording is flagged incomplete. Check `GET /metrics` for `recorder.fatal`. |
| `/metrics` shows `fps` far above the camera rate | You are on a video file with `VIDEO_REALTIME=0`, so the loop runs flat out. That is the right setting for a throughput test and the wrong one for a realistic one. |

---

## What this MWE leaves out (vs `plan.md`)

Deliberately, to keep the first look small:

- No dedicated grab thread / drop-to-latest finesse — one capture loop, one slot;
  each publish wakes the socket handlers, which send the newest frame.
- No per-client send-timeout isolation (`plan.md` §10), no backpressure metrics.
- No `/healthz` staleness → 503, no `/metrics`, no `ping`/`pong` clock sync.
- No `get_config` handshake — keypoint names are embedded in every `/control`
  message instead.
- `SOURCE_MODE` covers `camera` + `file`; no `go2rtc` branch, no RTSP/`http`
  source.
- No graceful shutdown / reconnect backoff ladder; `@app.on_event` not `lifespan`.
- No msgpack option; JSON only.
- No auth (matches the plan).
- Camera tuning is focus and brightness only — no exposure, white balance or
  gain — and the standalone calibrator (`maintenance/maintenance.py`) is a
  local OpenCV window, not a web UI.

GPU **is** on by default (the plan requires it for the 100 ms target).

Next steps map to `plan.md` phases 0–3.

## License

This project is licensed under the [MIT License](LICENSE).
