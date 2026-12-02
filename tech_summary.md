# videoserver_mwe — API reference

How an external program talks to the services in this repository: what it can
call, what comes back, and the rules that apply. Operator guides live in
`README.md` and `docs/`; design rationale in `storage_plan.md`.

## 1. Services at a glance

| Service | Compose profile | Address (default) | Interface | Purpose |
|---|---|---|---|---|
| **server** | `recording` | `http://<rig>:8000`, `ws://<rig>:8000` | HTTP + WebSocket | live capture: camera or file → YOLO pose → pushed to subscribers; source selection; feeder positions; recording start/stop; publication status |
| **data_retrieval_api** | `retrieval` | `http://localhost:8001` | HTTP (+ the archive web page at `/`) | recorded archive: catalog, playback URLs, keypoint windows, exports, refresh from the bucket |
| **controller** | `recording` | `ws://localhost:8002` | WebSocket (push + commands) | whether the rat faces the target feeder, averaged every 100 ms; accepts hub configuration and BAS trial targets |
| `gui`, `panel` | `recording` | — | none | clients of `server` (and a link to the archive page); they expose no API |

The canonical operator GUI, `control_hub` (HTTP port 8980), and behavior
analyzer (HTTP port 8994) live in `msu-neuro-experiment-server`. The GUI selects
an experiment through the hub. The hub reads and pins `protocol_metadata.json`,
then configures tracker, controller and analyzer directly. Trial targets still
travel from analyzer to controller; pose data travels tracker → controller →
analyzer. Deploy these services together for the v12 message contract (§2.8).

Start a scenario with `docker compose --profile recording up` or
`docker compose --profile retrieval up -d` (both flags on a machine that does
both; `COMPOSE_PROFILES` in `.env` sets the default).

Rules common to all services:

- **No authentication.** The server listens on all interfaces (port 8000);
  the retrieval API and the controller's heading socket are published on
  `127.0.0.1` only unless `API_BIND=0.0.0.0` / `CONTROLLER_API_BIND=0.0.0.0`.
  Both the server's `PUT /static_keypoints` and the controller's `set_target`
  change the running experiment.
  Anyone who can reach a port can use all of it.
- **JSON everywhere.** Errors are `{"detail": "<sentence>"}` with an HTTP status.
- **64-bit nanosecond values travel as decimal strings** (`"capture_utc_ns":
  "1789900000123456789"`); the API accepts strings or integers on input.
- **One identity, one layout.** The four registry ids plus the session —
  `arena_id`/`protocol_id`/`rat_id`/`operator_id` + `experiment_id` =
  `<yyyy_mm_dd>_session_<n>` (§2.4) — and inside the session,
  `recording_<nnnnn>_<YYYY.MM.DD_HH.MM>` (UTC start minute). The path on disk
  and the object key are the same string (`layout.local_path` is
  `layout.archive_key` with the separators changed). `recorder_id` = the rig
  (`RECORDER_ID`); `camera_id` defaults to `cam0`. A recording id is unique
  per rig within a session, not globally: when two rigs share one, the API
  needs `recorder_id` (otherwise 422). A recording cannot start without the
  four ids. The session is claimed by the first recording made under a given
  set of ids and reused until one of them changes.
- **Time axis**: `capture_rel_ns` = nanoseconds since the recording started
  (its t-zero). Archive windows (`from_ns`/`to_ns`, `start_s`/`end_s`) are on
  this axis and half-open `[from, to)`.

---

## 2. Capture server (`server/`, port 8000)

### 2.1 Live data — WebSocket

Both sockets push only; nothing is read from the client. The capture thread
writes a single "latest frame" slot and wakes every connection, which sends the
new frame at once (no polling): **no queue, no replay** — a slow client skips
frames, never lags behind. `/stream` sends at most `GUI_MAX_FPS`, always the
newest frame. Reconnect on close.

**`WS /control`** — one text message (JSON) per processed frame, no image:

```json
{
  "type": "pose",
  "v": 1,
  "frame_id": 1234,
  "camera_id": "cam0",
  "t_capture": 1789900000.123,
  "capture_utc_ns": "1789900000123456789",
  "capture_mono_ns": "5123456789012",
  "timestamp_source": "host_receive",
  "infer_ms": 11.2,
  "source": "camera",
  "source_size": [1280, 720],
  "coords": "normalized",
  "keypoint_names": ["nose", "l_eye", "r_eye", "neck", "back", "tail", "f_l_paw", "f_r_paw"],
  "vis_min": 0.25,
  "recording": null,
  "thresholds": {
    "feeder_radius_approach_px": 90,
    "delta_correct_angle_deg": 20,
    "wall_margin_px": 40,
    "pedal_margin_px": 12
  },
  "zones": [
    {"id": "arena", "entity": "static", "shape": "circle", "margin_param": "wall_margin_px", "margin_type": "concentric_inner", "declaration_id": "arena", "coordinate_space": "normalized_image", "center": {"x": 0.5, "y": 0.52}, "radius": 0.44, "radius_unit": "frame_width"},
    {"id": "feeder_1", "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer", "declaration_id": "feeder", "coordinate_space": "normalized_image", "center": {"x": 0.15, "y": 0.2}},
    {"id": "feeder_2", "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer", "declaration_id": "feeder", "coordinate_space": "normalized_image", "center": {"x": 0.85, "y": 0.25}},
    {"id": "pedal_1", "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer", "declaration_id": "pedal", "coordinate_space": "normalized_image", "center": {"x": 0.3, "y": 0.7}},
    {"id": "pedal_2", "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer", "declaration_id": "pedal", "coordinate_space": "normalized_image", "center": {"x": 0.7, "y": 0.7}}
  ],
  "config_revision": "c9870d7ed9ccd7756d813c003b1adaa5ebb5113a1f844501b7c318b1d318a83b",
  "objects": []
}
```

- `objects` is empty when nothing was detected (or inference failed). With
  `GUI_PRIMARY_ONLY=1` (default) it holds at most the primary animal.
- Pixel coordinates = `x * source_size[0]`, `y * source_size[1]`.
- Both sockets carry `thresholds` with the authored parameter names and `zones`
  as a list of protocol instances plus measured geometry. The example has no
  detected animal (`objects: []`); geometry is independent of detections.
- Zone centers use `normalized_image`: pixel center = `(x*w, y*h)`. Circle
  `radius` uses `radius_unit: "frame_width"`, so pixel radius = `radius*w`.
  The arena circle supplies the controller's wall-distance calculation.
- `config_revision` identifies the hub's effective configuration. A geometry or
  source change removes the revision until a matching configuration is adopted;
  recording additionally requires successful activation (§2.8).
- Frames no longer send top-level `static_keypoints`, `feeders`, `arena_circle`,
  `feeder_radius_px`, `delta_angle`, or `wall_margin_px` aliases.
- Skeleton edges (index pairs into `keypoint_names`), from `shared/skeleton.py`:
  `[[0,1],[0,2],[1,3],[2,3],[3,4],[4,5],[3,6],[3,7]]`.

**`WS /stream`** — one binary message per frame, rate-limited to
`GUI_MAX_FPS` (default 15):

```
[uint32 big-endian header_len][header_len bytes of UTF-8 JSON header][JPEG bytes]
```

The header carries the same fields as `/control` except `infer_ms`, with
`"type": "frame"`, `"encoding": "jpeg"` and `"image_size": [w, h]`, which is the
JPEG's size (downscaled to `GUI_FRAME_WIDTH` when set). Normalized coordinates
apply to the JPEG as well.

```python
import asyncio, json, struct, websockets
async def main():
    async with websockets.connect("ws://rig:8000/stream", max_size=None) as ws:
        while True:
            msg = await ws.recv()
            n = struct.unpack(">I", msg[:4])[0]
            header, jpeg = json.loads(msg[4:4 + n]), msg[4 + n:]
asyncio.run(main())
```

### 2.2 Source and detector control — HTTP

| Method, path | Body | Returns |
|---|---|---|
| `GET /config` | — | the full control state (below) |
| `POST /config` | JSON, every field optional: `mode` (`camera`\|`file`\|`idle`), `video_path` (path **inside the server**, e.g. `/media/x.mp4`), `video_loop`, `video_realtime` (bool), `yolo_conf`, `vis_min` (0.0–1.0) | the new `GET /config` |

`GET /config` fields: `source` {mode, video_path, video_loop, video_realtime};
`camera` {config {focus, brightness, autofocus}, actual, live, path};
`detection` {yolo_conf, boot_yolo_conf, vis_min, boot_vis_min}; `geometry`
{requested, actual: {width, height, fps}}; `boot_env` (the `.env` values the
server started with); `capture` {state, mode, detail}; `recording` (bool);
`modes`; `video_dir_container`.

`POST /config` semantics:

- Only fields present are applied. Naming `mode` restarts capture (even with
  the same mode); omitting it leaves capture running.
- Takes effect immediately and is **not persisted**: a restart returns to `.env`.
- `400` unknown mode, value out of range, or a `file` path that cannot be opened
  (the running capture is left untouched). `409` changing `mode`, `video_*` or
  `yolo_conf` while recording (`vis_min` is always allowed).
- `capture.state`: `idle` (no source) → `starting` → `running`; `stopped` (end
  of file), `error` (`detail` says why). The server boots `idle` unless
  `SOURCE_MODE` is set.
- Focus/brightness are not set over HTTP: they are read from
  `config/camera.json` (polled; applied live while running on the camera
  with no recording open - `GET /config`'s `camera.live` says when).
- **Judging numbers come from the hub-pinned protocol.** The hub loads the
  authored file when the operator sets the experiment; the tracker starts
  unconfigured and receives the snapshot over `PUT /experiment/configuration`.
  Frames publish `thresholds.feeder_radius_approach_px`,
  `thresholds.delta_correct_angle_deg`, `thresholds.wall_margin_px`, and any
  additional authored thresholds. No per-source or `.env` threshold overrides
  are applied. `PUT /static_keypoints {"settings": ...}` is refused with 409.
  `GET /static_keypoints` reports `thresholds` and realized `zones`.
- Without a matching hub configuration the controller does not judge, and the
  tracker refuses recording. Protocol edits in storage take effect when the
  operator sets the experiment again; preparation reuses the pinned snapshot.

### 2.3 Recording — HTTP

| Method, path | Body | Returns / errors |
|---|---|---|
| `POST /recording/start` | JSON `{config_revision, name?, subject_id?, notes?}` from the hub | the session (below), plus `identity` — the archive ids this recording was filed under (§2.4) and the `experiment_id` session it claimed. `409` experiment not activated with this revision, capture not `running`, a recording already active, the source has no measured `pixels_per_cm` (set it with the gui's **set meterage**), or file mode without `ALLOW_RECORD_FROM_FILE=1`. `503` encoder unavailable. `500` storage failure, or the recording identity could not be claimed |
| `POST /recording/stop` | — | the final session, plus `recorder`, `archive` (the stop summary: `dir`, `manifest`), `complete` (bool), `archive_queued` (bool, if upload started). Blocks until the files are on disk (normally a few seconds). `409` nothing is recording |
| `GET /recording/status` | — | `{recording, current, last, capture, recorder, fps}` |

Operators and scripts start through hub `POST /v1/experiment/recording/start`
(port 8980), which prepares all consumers and supplies the revision to the
tracker. An empty body sent directly to tracker `/recording/start` is refused.

Session object: `experiment_id`, `recording_id`, `name`, `subject_id`, `notes`,
`camera_id`, `source_mode`, `timestamp_source`, `capture_status`
(`RECORDING`\|`STOPPED`\|`INTERRUPTED`), `status_detail`, `started_utc_ns`,
`started_utc` (ISO), `started_mono_ns`, `duration_ns`, `duration_s`,
`frames_seen`, `first_frame_id`, `last_frame_id`, `last_rel_ns`.

While a recording is active, every live message's `recording.rel_ns` is that
frame's `capture_rel_ns` in the archive, so live and archived data join on
(`recording_id`, `frame_id`) or on `rel_ns`.

**How a recording is made** (`recorder/`, `s3_routines/`). The recorder runs
alongside the live path and never slows it down. Neither side waits on the
other:

```
capture thread ─ submit_frame(copy) ─▶ [frame queue, 128 MiB] ─▶ rec-frame-sink ─▶ H.264 → part_N fragment
               └ submit_result ─────▶ [result queue, 16 MiB] ─▶ rec-result-sink ─▶ SQLite journal
                                                   part closed (~60 s) ─▶ rec-finalize ─▶ MP4 + Parquet
                                   /recording/stop ─▶ manifest ─▶ archive-publish ─▶ catalog (+ S3)
```

1. **Hand-off (capture thread).** Each frame is copied and handed to the
   recorder *before* inference, so a model crash cannot lose the picture. The
   result (boxes, keypoints, `detection_status`, `infer_ms`) follows after
   inference. Both `submit_*` calls only put a packet on a queue: they don't
   touch disk, block or raise (about 0.5 ms p95 for a 720p frame).
2. **Queues.** Two `ByteBoundedQueue`s, capped in bytes rather than items:
   `RECORD_QUEUE_BYTES` (about 1.6 s of 720p30) and
   `RECORD_RESULT_QUEUE_BYTES`, which holds hours of results. When a queue is
   full, the packet is rejected and the frame id is logged as dropped. The
   recording is marked incomplete (`recorder.fatal`), but the experiment keeps
   running. Nothing is dropped silently, and the queues never grow without
   limit.
3. **Encoding (`rec-frame-sink` thread).** PyAV encodes frames with libx264
   (`RECORD_X264_PRESET`, `RECORD_X264_CRF`), with a keyframe every
   `RECORD_KEYFRAME_SECONDS`. PyAV releases the GIL, so encoding runs in
   parallel with inference. Timestamps (PTS) come from the capture clock, not
   from a frame counter. The active file is a fragmented MP4, so a power cut
   loses at most the last fragment. A new part starts every
   `RECORD_PART_SECONDS` (60 s) or when the frame size changes. Every frame's
   mapping to its part is written to the journal.
4. **Journal (`rec-result-sink` thread).** A per-recording SQLite database
   (WAL, `synchronous=FULL`, commits batched about every second). It stores
   frames, results, parts and events. It is the source of truth until the
   manifest is written, and what `recorder.recover` uses after a crash.
5. **Finalizing parts (`rec-finalize` thread, one part at a time, in order).**
   It first waits `RECORD_RESULT_GRACE_S` for late results. It then remuxes
   the fragment to a faststart MP4 at a new path, decodes it back to check the
   frame count (`RECORD_VALIDATE_DECODE`), computes the sha256, fsyncs, and
   renames atomically into place. The part is then `LOCAL_READY`. If
   validation fails, the part is `FAILED` and the fragment is kept. Finally it
   joins results to frames by `frame_id` and writes that part's frames and
   keypoints Parquet chunks. This all happens off the encoder thread, so
   closing a part doesn't stall encoding.
6. **Stop.** The queues close, the sinks drain what is left, and the open
   part is closed and finalized (`RECORD_STOP_DEADLINE_S` caps the wait). The
   manifest is then written: every object with its hash, plus gaps, drops and
   `complete`. `POST /recording/stop` returns at this point, with the files
   on local disk under `RECORD_DIR` (layout in §4.3).
7. **Publish (`archive-publish` thread, after stop).** This step runs when
   `ARCHIVE_ON_STOP=1`, which is the default. The recording goes into the local catalog. With
   `LOAD_RECORDS_TO_S3=1`, every object is uploaded
   (`S3_UPLOAD_CONCURRENCY`) and verified by streaming it back and hashing
   it. The manifest is uploaded last, then the publication pointer that makes
   the recording visible to other rigs. With `LOAD_RECORDS_TO_S3=0` it stays
   `LOCAL_ONLY` and can be published later with `python -m recorder sync`.
   Recordings still owed at server start are queued again. An unreachable
   bucket never fails a recording.

`RECORD_SINK=null` keeps the queues and threads but discards the frames. It is
the throughput baseline, and nothing is stored. Live counters are in
`GET /recording/status` → `recorder`: queue fill, rejections, parts
ready/failed/pending, and `encode_ms`/`finalize_ms`.

### 2.4 Experiment identity (archive ids) — HTTP

Four lab-wide ids decide where a recording is filed in the archive
(`s3_layout.md`):

```
experiment_data/<arena_id>/<protocol_id>/<rat_id>/<experiment_id>/
    video_tracking/recording_<n>_<yyyy.mm.dd_hh.mm>/
```

Lab-wide identity values are selected through the hub. The tracker seeds its
initial identity from `.env` (`ARENA_ID`, `PROTOCOL_ID`, `RAT_ID`, `OPERATOR_ID`)
and adopts the selected identity with the hub configuration snapshot.

`experiment_id` is derived per session as `<yyyy_mm_dd>_session_<n>`, where `n`
is one more than the highest session already stored for that rat.

| Service, method, path | Body | Returns / errors |
|---|---|---|
| Tracker `GET /identity` | — | `{ids, source, prefix, next_experiment_id}` |
| Tracker `PUT /identity` | — | retired; 409 directs callers to the hub |
| Hub `PUT /v1/experiment/identity` | `{arena_id?, protocol_id?, rat_id?, operator_id?}` | selected identity plus `experiment: {ready, config_revision, detail}`; 409 while recording or when the protocol cannot be loaded; 422 invalid identity/protocol |

Omitted identity fields retain their current values. IDs become path components:
letters, digits, dot, dash or underscore, starting with a letter or digit, at
most 64 characters, with no `..`. Changing the identity is refused while recording.
A successful selection can return `experiment.ready: false` when geometry is
incomplete or a consumer is unavailable; preparation must succeed before start.

```bash
curl -X PUT http://rig:8980/v1/experiment/identity \
  -H 'Content-Type: application/json' \
  -d '{"arena_id":"open_field","protocol_id":"angle_navigation","rat_id":"KK3","operator_id":"grishenko"}'
```

The hub persists its selected protocol and effective configuration at
`HUB_EXPERIMENT_SNAPSHOT`. After a tracker restart, prepare again before recording.

### 2.5 Health, metrics, publication — HTTP

| Method, path | Returns |
|---|---|
| `GET /healthz` | `{frame_id, has_data, capture, recording, fps}` |
| `GET /metrics` | `capture` (fps; p50/p95/max and mean ms for inference, JPEG encode, recorder submit, loop, camera read, resize, packing, WebSocket sends; `frames_since_reset`, `fps_since_reset`), `pipeline` (model, resolution, stream settings, and `gpu` — see below), `recorder` (queues, bytes, parts, `fatal`, `complete`), `storage` (dir, sink, experiment_id, encoder, model_hash, nominal_fps), `archive` (uploads_enabled, recorder_id, publisher status) |
| `POST /metrics/reset` | restarts the capture meters, so `/metrics` then covers only what follows (`tests/bench_pipeline.py`); touches nothing else |

**`pipeline.gpu` — requested vs in use.** Two values, because they disagree in
the case worth catching:

```json
"gpu": {"requested": true, "active": false, "device": "cpu",
        "requested_device": "cuda:0"}
```

`requested` reads the configuration: `INFER_DEVICE` unset (auto) or naming a
CUDA/MPS device is `true`; only an explicit `cpu` is `false`. `active` is read
off the model **after the first frame has been inferred** — Ultralytics moves
the weights lazily, so anything said before that is a guess, and `active` is
`null` until then. `device` is the resolved string (`cuda:0`, `cpu`).

The gui panel renders this as `GPU for tracking: requested - True, active -
True`, green for true and red for false, and flags the row red only for
`requested && !active` — a rig configured for CUDA that fell back to the CPU
and is running pose inference 10–30× slower while looking fine everywhere else.
Choosing the CPU deliberately is not flagged.

The observed device is also written into every manifest
(`analysis.infer_device`), because "which device inferred these keypoints" is
provenance: a rerun on a different device is a different run.
| `GET /archive/status` | upload configuration (`uploads_enabled`, `bucket`, `prefix`, `archive_on_stop`), `publisher` {enabled, queued, running, fatal, last}, `backlog`, `recent` (10 newest recordings) |
| `GET /archive/latest` | `{recording_id, archive_status, last_error \| detail}` for this rig's newest recording |
| `GET /archive/known?arena_id=&protocol_id=` | `{checked, exists, prefix, reason}` - has anything ever been archived under this arena and protocol. One LIST, stopped at the first key. `checked: false` means the question could not be put (no store, unusable id, S3 error) and is **not** "does not exist" |
| `POST /archive/sync` | queues every unpublished local recording for upload: `{queued_before, queued, uploads_enabled}`. `503` no publisher, `409` publisher stopped fatally |

`archive_status` values: `PENDING`, `UPLOADING`, `COMPLETE`, `INCOMPLETE`
(published, but the recording was interrupted or lost data), `FAILED`,
`LOCAL_ONLY` (uploads disabled).

### 2.6 Zone placement (static keypoints) — HTTP

Fixed points in the arena, placed by the operator (gui `K` edit mode) or by a
program. Named by protocol instance ID, such as `feeder_1` or `pedal_2`, normalized
0..1 of the picture, and
kept **per source** (`camera:<camera_id>`, or `file:<video_path>`) in
`config/arena/static_keypoints.json`.

The same per-source entry also holds the **arena circle** — the boundary drawn
in the gui with `C`, `{x, y, r}` with the radius normalized by the frame width.
It is published with every frame (§2.1) and relayed by the controller (§2.7);
the controller uses it for wall distance and `near_wall`.

| Method, path | Body | Returns / errors |
|---|---|---|
| `GET /static_keypoints` | — | `{source_key, source_size, points, circle, pixels_per_cm, updated_utc, thresholds, zones, published}`, plus `mismatch` (a sentence) when the stored set was placed on a picture of another aspect ratio and is therefore not sent, and `owner_warning` when the file could not be given to a non-root user. `source_key` is `null` while idle |
| `PUT /static_keypoints` | `{"points": [...]}`, `{"circle": {"x": 0.5, "y": 0.52, "r": 0.44}}` and/or `{"pixels_per_cm": 9.6}` | the new `GET` document. `409` while recording, or with no source running. `422` an invalid instance ID, a duplicate, `x`/`y` not a number in 0..1, more than 10000 points, `r` not in (0, 2], `pixels_per_cm` outside [0.01, 10000], an unknown field, or a body that changes nothing |

- A `PUT` updates the next frame’s `zones` (§2.1) and invalidates readiness.
  Call hub `POST /v1/experiment/prepare` after scripted edits; the canonical GUI
  does this automatically. Undeclared point IDs are stored but are not protocol zones.
- **A field left out is left alone.** `"points": []` clears the feeders and
  `"circle": null` removes the circle, but a `PUT` that names only one of them
  keeps the other — the gui edits them separately, and a client that knows
  nothing about the circle must not delete it by omission.
- Thresholds come from the hub configuration, not from this editing API.
- At recording start, the manifest stores the full pinned configuration under
  `arena.experiment_configuration`. Historical `circle`, `circle_px`,
  `static_keypoints` and threshold projections remain in the archive for readers
  of older recordings; they are not the live service message format.

**Examples.** Coordinates are 0..1 of the picture; the circle's `r` is
normalized by the frame **width** (2.1), so `r: 0.44` on a 1280-wide frame is
563 px. Read what is stored now:

```bash
curl -s http://rig:8000/static_keypoints
```

The feeders, the whole set at once - any feeder not listed is removed:

```bash
curl -X PUT http://rig:8000/static_keypoints -H 'Content-Type: application/json' \
     -d '{"points": [{"name": "feeder_1", "x": 0.15, "y": 0.2},
                     {"name": "feeder_2", "x": 0.85, "y": 0.25},
                     {"name": "feeder_3", "x": 0.50, "y": 0.88}]}'
```

The arena circle alone - the feeders are left untouched:

```bash
curl -X PUT http://rig:8000/static_keypoints -H 'Content-Type: application/json' \
     -d '{"circle": {"x": 0.5, "y": 0.52, "r": 0.44}}'
```

Both in one request:

```bash
curl -X PUT http://rig:8000/static_keypoints -H 'Content-Type: application/json' \
     -d '{"points": [{"name": "feeder_1", "x": 0.15, "y": 0.2}],
          "circle": {"x": 0.5, "y": 0.52, "r": 0.44}}'
```

Remove the circle, keeping the feeders:

```bash
curl -X PUT http://rig:8000/static_keypoints -H 'Content-Type: application/json' \
     -d '{"circle": null}'
```

Clear the feeders, keeping the circle:

```bash
curl -X PUT http://rig:8000/static_keypoints -H 'Content-Type: application/json' \
     -d '{"points": []}'
```

In PowerShell `curl` is an alias for `Invoke-WebRequest`, so use
`Invoke-RestMethod` and let it build the JSON:

```powershell
Invoke-RestMethod -Method Put -Uri http://localhost:8000/static_keypoints -ContentType application/json -Body (@{ circle = @{ x = 0.5; y = 0.52; r = 0.44 } } | ConvertTo-Json)
```

```powershell
Invoke-RestMethod -Method Put -Uri http://localhost:8000/static_keypoints -ContentType application/json -Body (@{ points = @(@{ name = "feeder_1"; x = 0.15; y = 0.2 }, @{ name = "feeder_2"; x = 0.85; y = 0.25 }) } | ConvertTo-Json -Depth 4)
```

`-Depth 4` is not needed for this shape - `ConvertTo-Json` defaults to 2, which
covers a list of flat objects - but it costs nothing and keeps the command
correct if anything is nested more deeply later.

A `409` means no source is running (placements are per source) or a recording
is in progress; a `422` quotes the value it refused.

### 2.7 Controller WebSocket (port 8002) — verdicts, recording lifecycle, target feeder

The `controller` service judges every `/control` frame and pushes a summary to
every client of **`WS ws://<rig>:8002/`** (any path) every
`services_params.controller_window_ms` (10–10000), or deployment
`CONTROLLER_PUBLISH_MS` when omitted (default 100). Slow clients are skipped, not
queued for.

Two broadcast message types go out on that socket, told apart by `type`:
**`heading`** every interval, and **`recording`** on each recording start and
stop (plus once when a client connects). Clients send commands back on the
same socket. Anything a subscriber records alongside an experiment keys on
the `recording` messages and stamps its data with `recording.rel_ns`.

**Per frame** (`objects[0]`, keypoints at or above `vis_min`, all in pixels;
bearings compass-style, 0 = up on the image, clockwise):

- **heading** = bearing of **neck → nose**; **back → neck** when the nose is
  missing or below `vis_min` (unless `HEADING_NECK_FALLBACK=0`). The neck is
  required in both cases, and the tail does not affect orientation. A visible
  nose with a missing neck or a vector shorter than one pixel gives no heading
  rather than triggering the fallback.
- **target** = the bearing from the nose to the target feeder, recomputed
  every frame. Without a nose it starts at the neck. The target vector starts
  at the tip of the heading vector in either case.
- **diff** = heading − target in (−180, 180], + = clockwise of the target;
  CORRECT when |diff| ≤ `thresholds.delta_correct_angle_deg`.
- Not judged (never INCORRECT), first match wins: no detection → `NO HEADING`;
  target feeder position unknown → `NO TARGET`; the nose (or neck if the nose
  is unavailable) closer than `thresholds.feeder_radius_approach_px` to the
  **target** feeder → `AT_REWARD_SITE`; neck
  missing, or nose missing with back missing/fallback disabled, or the selected
  vector shorter than one source pixel → `NO HEADING`. With no target
  feeder selected every frame is `NO TARGET`.

**Message, every interval:**

```json
{
  "type": "heading",
  "v": 12,
  "seq": 57,
  "sent_utc_ns": "1789900000223456789",
  "window_ms": 100.2,
  "frames": 3,
  "detected_frames": 3,
  "judged_frames": 2,
  "at_target_reward_frames": 1,
  "neck_heading_frames": 0,
  "detected_ratio": 1.0,
  "judged_ratio": 0.6667,
  "at_target_reward_site_ratio": 0.3333,
  "nose_fallback_ratio": 0.0,
  "target_from_neck_ratio": 0.0,
  "first_frame_id": 1234,
  "last_frame_id": 1236,
  "capture_utc_ns_first": "1789900000123456789",
  "capture_utc_ns_last": "1789900000190123456",
  "recording": null,
  "averaged_keypoints": {
    "nose": {
      "x": 701.2,
      "y": 288.0,
      "frames": 3
    },
    "back": {
      "x": 642.8,
      "y": 318.5,
      "frames": 3
    }
  },
  "at_reward_site": 2,
  "target_distance_px": 401.6,
  "dist_to_wall_px": 507.2,
  "near_wall": false,
  "source_size": [1280, 720],
  "thresholds": {
    "feeder_radius_approach_px": 90,
    "delta_correct_angle_deg": 20,
    "wall_margin_px": 40,
    "pedal_margin_px": 12
  },
  "zones": [
    {"id": "arena", "entity": "static", "shape": "circle", "margin_param": "wall_margin_px", "margin_type": "concentric_inner", "declaration_id": "arena", "coordinate_space": "source_pixels", "center": {"x": 640.0, "y": 374.40000000000003}, "radius": 563.2, "radius_unit": "px"},
    {"id": "feeder_1", "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer", "declaration_id": "feeder", "coordinate_space": "source_pixels", "center": {"x": 192.0, "y": 144.0}},
    {"id": "feeder_2", "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer", "declaration_id": "feeder", "coordinate_space": "source_pixels", "center": {"x": 1088.0, "y": 180.0}},
    {"id": "pedal_1", "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer", "declaration_id": "pedal", "coordinate_space": "source_pixels", "center": {"x": 384.0, "y": 503.99999999999994}},
    {"id": "pedal_2", "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer", "declaration_id": "pedal", "coordinate_space": "source_pixels", "center": {"x": 896.0, "y": 503.99999999999994}}
  ],
  "config_revision": "c9870d7ed9ccd7756d813c003b1adaa5ebb5113a1f844501b7c318b1d318a83b",
  "angle": 141.2,
  "angle_consistency": 0.998,
  "target_reward_site": 2,
  "target_changed": false,
  "target_angle": 150.7,
  "angle_diff": -9.4,
  "diff_consistency": 0.995,
  "decision": "CORRECT",
  "correct_reason": "direct_heading",
  "wall_correct_frames": 0
}
```

- **`decision`**, first match wins:

  | window | `decision` |
  |---|---|
  | `target_changed` | `null`, always |
  | some frames judged | `"CORRECT"` if \|`angle_diff`\| ≤ `thresholds.delta_correct_angle_deg`, or a strict majority of judged frames pass the wall-heading rule; otherwise `"INCORRECT"` (`null` if the diffs cancel without a wall majority) |
  | none judged, at least one `AT_REWARD_SITE` (`at_target_reward_frames` > 0) | `"AT_REWARD_SITE"` |
  | none judged, none at the feeder: no frames, no rat, no heading, no target feeder or not placed | `null` |

- **Wall-heading rule:** the visible back must be near the circular wall using
  `thresholds.wall_margin_px`. Head orientation must be within
  ±`thresholds.delta_correct_angle_deg` of the clockwise or counterclockwise
  local tangent. In that head-selected direction, no other feeder center may
  lie strictly between the rat's angular position and the target's angular
  position around the arena center. All feeder centers count, including those
  away from the wall; other zone types (such as pedals) do not. A feeder at
  the starting angle does not block, and a target at that same angle cannot
  establish a wall route. The longer arc is allowed when its target is first.
  No velocity or displacement is required. Existing nose/neck heading fallback
  and `AT_REWARD_SITE` precedence remain in force.
- **`correct_reason`** is `"direct_heading"` for the original mean-angle rule,
  `"wall_heading"` for wall-majority acceptance, and `null` for other decisions.
  Direct acceptance takes precedence. **`wall_correct_frames`** counts frames
  accepted by the wall rule after failing the direct rule; it resets per window.
  A wall result still sends `"decision": "CORRECT"` to BAS, while the GUI heading
  arrow is yellow (`#ffdc00`). Direct correctness stays green and incorrectness
  stays red. `angle_diff` remains the measured direct-target difference and can
  exceed Delta Angle on a yellow result. These are additive v12 fields; no new
  protocol thresholds are required.
- **`target_distance_px`** is the distance from the window's mean head position
  to the target feeder center in source pixels. Each frame contributes the nose,
  or the neck when the nose is unavailable. Frames with neither keypoint are
  skipped. The field is `null` without a usable head position or a known target
  position.
- **`near_wall`** is `dist_to_wall_px <= thresholds.wall_margin_px`, where
  `dist_to_wall_px` is the arena circle's radius minus the distance from its
  centre to the mean back. Both are **`null`, never `false`**, without a
  position or without an arena circle drawn: "we do not know" is not "out in
  the open". A negative distance means the rat was detected outside the
  circle, which still counts as near the wall. The margin is the authored
  `thresholds.wall_margin_px`; it is not read from controller `.env`.
- **`zones`** carry the same instances and declaration metadata as tracker frames,
  converted to `coordinate_space: "source_pixels"` and circle `radius_unit: "px"`.
  Threshold values retain their original names and units. Resolve a feeder by
  its zone `id`, for example `feeder_2`, rather than a top-level `feeders` map.
- **`config_revision`** must match the hub snapshot. Controller frames and BAS
  heading inputs with a different revision are not analyzed. v12 removes the old
  top-level `feeders`, `arena_circle`, `delta_angle`, `feeder_radius_px`, and
  `wall_margin_px` fields.
- **`recording`** is the run these frames belong to, or `null` when none is
  running. It is **not** derived from the window's frames: it reports the
  recording the capture server actually has open, so a window in which no
  frame arrived still names it. Just the ids and `rel_ns` — the folder, the
  four registry ids and t-zero cannot change while a recording runs
  (identity changes are refused, §2.4), so they are sent once per edge on the
  `recording` message below rather than ten times a second here.
- **`recording.rel_ns` is the only timestamp here tied to the recording.**
  It is nanoseconds from the moment the recording started (`started_utc_ns`)
  to the window's last frame, on the **capture host's** monotonic clock —
  the same clock the video and keypoints are stamped with. `sent_utc_ns` is
  the *controller's* wall clock, on a different machine, and drifts against
  the rig: use it to diagnose delivery, never to place data in a recording.
  `rel_ns` is `null` in a window with no frames — there was nothing to
  measure — which is not the same as the recording having stopped.
- **`at_reward_site` is not `decision: "AT_REWARD_SITE"`.** `at_reward_site` names whichever
  feeder the rat is standing at, target or not (nearest wins when zones
  overlap; the feeder most frames of the window put it at wins, a tie goes to
  the one seen last). The `AT_REWARD_SITE` decision is only ever about the **target**
  feeder. A rat at feeder 1 while feeder 3 is the target sends `"at_reward_site": 1`
  and is still judged `CORRECT`/`INCORRECT` on whether it faces feeder 3.
- **`averaged_keypoints`** holds every keypoint the window saw above `vis_min`,
  in pixels, each with the number of frames its mean rests on — not the same
  count for every keypoint in a window where the rat turned away. A keypoint no
  frame showed is absent rather than null, and nothing was detected at all gives
  `{}`. v7 replaced v5's `back` / `back_frames`; `averaged_keypoints["back"]`
  is the old field.
- **The ratios** divide by `frames` (`detected_`, `judged_`, `at_reward_site_`) or by
  `judged_frames` (`nose_fallback_`, `target_from_neck_`) — a fallback ratio is
  a share of the measurements, and over `frames` it would shrink whenever the
  rat was simply not visible. An empty window gives `0.0`.
  **`target_from_neck_ratio` equals `nose_fallback_ratio` today**: since v4 the
  target vector starts at the nose and falls back to the neck exactly when the
  heading does. They are counted separately so a future change would show up.
- **Judged frames outvote `AT_REWARD_SITE`.** A window mixing them (the rat just
  arriving or leaving) is decided by the judged frames alone;
  `at_target_reward_frames` shows it happened. Frames with no rat or no heading next
  to `AT_REWARD_SITE` ones (the head hidden in the feeder) do not stop an
  `"AT_REWARD_SITE"` decision.
- To tell the `null`s apart: `target_changed`, `frames` 0, `target_reward_site`
  null, `detected_frames` 0.
- It is decided from the mean of the **per-frame** diffs, not from `angle`
  minus `target_angle`: with a moving target those differ. Frames off by +60°
  and −60° average to ~0° and decide CORRECT, with `diff_consistency` ≈ 0.5 —
  filter on it if a window must agree with itself.
- All means are **circular** (350° and 10° average to 0°).
- A message is sent every interval even with `frames: 0` (server down, no
  source), so silence means the controller itself is gone. Reconnect on close.
- `v` 9 changed where `recording` comes from and what its `null` means
  and fixed what `null` means there. Until v8 the field was copied from
  the window's last frame, so a window in which no frame arrived reported
  `null` — indistinguishable from "the recording stopped", and one
  stalled camera interval was enough to cause it. The fields are the same
  four, so a v8 reader keeps working; what changed is that they are now true.
  The folder and the registry ids are on the `recording` message instead.
- `v` 4 removed `nose_origin_frames`: the target now starts at the nose and
  falls back to the neck exactly when the heading does, so
  `neck_heading_frames` counts both.
- `v` 3 added `"AT_REWARD_SITE"` to `decision` (v2 sent `null` there): a
  consumer that treats anything but `"CORRECT"` as wrong must handle it.
  `v` 2 changed `target_angle` (a per-window measurement, not a setting) and
  `angle_diff` (mean of per-frame diffs). A v1 reader of `decision` keeps working.

**Message — a recording started or stopped** (`type: "recording"`), sent on
each edge and once to every client the moment it connects:

```json
{"type": "recording", "v": 1,
 "sent_utc_ns": "1789900000223456789",
 "active": true,
 "experiment_id": "2026_10_01_session_2",
 "recording_id": "recording_00007_2026.10.01_14.22",
 "archive_prefix": "experiment_data/arena_1/openfield/KK3/2026_10_01_session_2",
 "identity": {"arena_id": "arena_1", "protocol_id": "openfield",
              "rat_id": "KK3", "operator_id": "ab"},
 "started_utc_ns": "1789900000000000000",
 "rel_ns": "41200300000"}
```

A superset of the heading messages' `recording` block: the ids they carry
every interval, plus the folder, the four registry ids and t-zero, which are
fixed for the life of the recording and so are sent only here and in the
greeting. A stop repeats the ids and the prefix of the start it ends, with
`"active": false` and `"rel_ns": null`, so a consumer can close out work it
keyed on `archive_prefix` without having kept its own copy of the start.

- **Key on `recording_id`, not on `active`.** Several recordings share one
  `experiment_id` and one `archive_prefix`: a session is claimed by the first
  recording under a set of identifiers and reused until one of them changes
  (§2.4). Two runs back to back are two recordings under the same prefix, and
  a consumer watching `active` alone sees one unbroken run.
- **The message sent on connect may say `active: true`** — a client that
  attaches mid-recording learns about it immediately rather than at the stop.
- **`archive_prefix` can be `""` while `active` is `true`.** The controller
  reads the four ids and t-zero from `GET /recording/status` once per
  recording; if the capture server does not answer, it announces the start
  anyway with an empty prefix. Announcing late is recoverable, staying silent
  is not — silence is indistinguishable from "no recording began".
- The controller is the only writer of these. The capture server is not aware
  of the 8002 socket; it publishes `recording` in every `/control` frame
  (§2.1) and the controller turns that into edges.

**Two HTTP endpoints, on the same port** (it is the only one compose
publishes, and a health endpoint of its own would need another `ports:` line
and another hole in whatever sits in front of the rig):

| Endpoint | Returns |
|---|---|
| `GET http://<rig>:8002/healthz` | liveness as the controller sees it |
| `GET http://<rig>:8002/schema` | JSON Schema of everything above, `sends` and `accepts` |

```json
{"service": "controller", "status": "ok",        // "ok" | "degraded"
 "detail": "",                                   // why, when degraded
 "uptime_s": 1874.3,
 "versions": {"heading": 12, "recording": 1},
 "config_revision": "<effective-configuration-sha256>",
 "upstream": {"url": "ws://server:8000/control", "connected": true,
              "frames": 56012, "last_frame_age_s": 0.031, "last_error": ""},
 "api": {"port": 8002, "clients": 2, "publish_ms": 100.0,
         "published": 18741, "last_publish_age_s": 0.047},
 "target_reward_site": 2,
 "recording": {"active": true, "recording_id": "recording_00007_...", "...": "..."}}
```

- **`status` is about producing verdicts, not about recording.** A controller
  judging an unrecorded session is `ok`. It is `degraded` when it is not
  connected to the capture server, when it is connected but no frame has
  arrived yet, or when frames have stopped for more than 2 s — and `detail`
  says which, in words.
- **Always HTTP 200, even when `degraded`.** A 503 would make a caller's fetch
  fail, which merges "the controller says it is unwell" back together with
  "the controller did not answer" — the one distinction this endpoint exists
  to draw. Read `status` from the body.
- **No answer at all** is the third outcome, and a real one: the endpoint is
  served on the controller's own event loop, which also renders the map with
  OpenCV. A wedged loop, or a dead process, times out. Give the request a
  generous timeout and treat a timeout as its own state rather than as
  `degraded`.
- The counters are fed by the frame loop, never measured on demand: answering
  "is it working" must not itself need a frame or a round trip to the capture
  server.
- Any other path falls through to the WebSocket handshake, so a client that
  connects to `ws://<rig>:8002/anything` is unaffected. A plain `GET /` is
  `426 Upgrade Required`, which is the honest answer for a WebSocket port.
- `/schema` is hand-written rather than generated: the awkward parts here are
  exactly the ones a generator gets wrong — `near_wall` where `null` is not
  `false`, `decision` as an enum with `null` in it, and `averaged_keypoints`
  whose keys are absent rather than null.

**Command — choose the trial target feeder** (BAS → controller; the reply
goes to the sender only). Hub configuration is a separate command (§2.8):

```json
{"type": "set_target", "reward_site": "feeder_2"}      // 1..9: judge against feeder_2
{"type": "set_target", "reward_site": null}   // no target: every frame NO TARGET
```

```json
{"type": "set_target_result", "ok": true, "target_reward_site": 2, "known": true}
{"type": "set_target_result", "ok": false, "detail": "feeder must be an integer 1..9 or null, got 10"}
```

- `known: false`: accepted, but that feeder is not in the latest frame's
  `zones` (frames are `NO TARGET` until it appears) - or `feeder`
  was `null`, which leaves no target at all.
- The selection stays until the next command. `TARGET_FEEDER` in `.env` sets it
  at startup. Selecting the feeder already in force is not a change.
- Unknown `type`, unknown fields, or a feeder that is not an integer 1..9 or
  null get `ok: false`; the connection stays open.
- The target history is **not** in the recording: log these messages
  (`target_reward_site`, frame ids, capture times) if the analysis needs it.

```python
import asyncio, json, websockets
async def main():
    async with websockets.connect("ws://rig:8002/") as ws:
        await ws.send(json.dumps({"type": "set_target", "reward_site": "feeder_2"}))
        async for msg in ws:
            m = json.loads(msg)
            if m["type"] == "recording":        # start/stop, and once on connect
                ...                             # m["archive_prefix"], m["active"]
            elif m.get("type") == "heading" and m.get("decision") == "CORRECT":
                ...                             # reward
asyncio.run(main())
```

### 2.8 Hub-owned protocol configuration — JSON examples

The protocol is authored before the experiment at
`experiment_data/open_field/angle_navigation/protocol_metadata.json`.
This example adds two pedal instances to demonstrate generic transport; pedal
behavior still needs experiment-specific analyzer logic.

```json
{
  "arena_id": "open_field",
  "protocol_id": "angle_navigation",
  "thresholds": {
    "feeder_radius_approach_px": 90,
    "delta_correct_angle_deg": 20,
    "wall_margin_px": 40,
    "pedal_margin_px": 12
  },
  "environment_params": {
    "zones": [
      {"id": "arena", "quantity": 1, "entity": "static", "shape": "circle", "margin_param": "wall_margin_px", "margin_type": "concentric_inner"},
      {"id": "feeder", "quantity": 2, "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer"},
      {"id": "pedal", "quantity": 2, "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer"}
    ]
  },
  "services_params": {
    "controller_window_ms": 100
  }
}
```

`quantity: 1` produces the bare declaration ID (`arena`); larger quantities
produce numbered IDs (`feeder_1`, `feeder_2`, `pedal_1`, `pedal_2`). `margin_param`
references an authored threshold. The hub preserves additional threshold names
and declaration fields. Supported shapes are `point`, `circle`, and `external`;
external zones need no measured center. The current placement API provides point
geometry and the arena circle. Unplaced spatial zones block preparation.

The following complete controller command contains the authored protocol plus
realized geometry. The hub sends its inner `configuration` object unchanged to
tracker and analyzer `PUT /experiment/configuration`. Hashes in these examples
are computed from the example data, not placeholder values:

```json
{
  "type": "configure_experiment",
  "configuration": {
    "v": 1,
    "identity": {
      "arena_id": "open_field",
      "protocol_id": "angle_navigation",
      "rat_id": "KK3",
      "operator_id": "grishenko"
    },
    "protocol": {
      "arena_id": "open_field",
      "protocol_id": "angle_navigation",
      "thresholds": {
        "feeder_radius_approach_px": 90,
        "delta_correct_angle_deg": 20,
        "wall_margin_px": 40,
        "pedal_margin_px": 12
      },
      "environment_params": {
        "zones": [
          {"id": "arena", "quantity": 1, "entity": "static", "shape": "circle", "margin_param": "wall_margin_px", "margin_type": "concentric_inner"},
          {"id": "feeder", "quantity": 2, "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer"},
          {"id": "pedal", "quantity": 2, "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer"}
        ]
      },
      "services_params": {
        "controller_window_ms": 100
      }
    },
    "protocol_hash": "d68964ee88a1aabe7e3b25c45a57ba60e5b1f3b190394d5623e475789d1c87b9",
    "thresholds": {
      "feeder_radius_approach_px": 90,
      "delta_correct_angle_deg": 20,
      "wall_margin_px": 40,
      "pedal_margin_px": 12
    },
    "zones": [
      {"id": "arena", "entity": "static", "shape": "circle", "margin_param": "wall_margin_px", "margin_type": "concentric_inner", "declaration_id": "arena", "coordinate_space": "normalized_image", "center": {"x": 0.5, "y": 0.52}, "radius": 0.44, "radius_unit": "frame_width"},
      {"id": "feeder_1", "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer", "declaration_id": "feeder", "coordinate_space": "normalized_image", "center": {"x": 0.15, "y": 0.2}},
      {"id": "feeder_2", "entity": "reward", "shape": "point", "margin_param": "feeder_radius_approach_px", "margin_type": "concentric_outer", "declaration_id": "feeder", "coordinate_space": "normalized_image", "center": {"x": 0.85, "y": 0.25}},
      {"id": "pedal_1", "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer", "declaration_id": "pedal", "coordinate_space": "normalized_image", "center": {"x": 0.3, "y": 0.7}},
      {"id": "pedal_2", "entity": "static", "shape": "point", "margin_param": "pedal_margin_px", "margin_type": "concentric_outer", "declaration_id": "pedal", "coordinate_space": "normalized_image", "center": {"x": 0.7, "y": 0.7}}
    ],
    "source_context": {
      "source_key": "camera:cam0",
      "source_size": [1280, 720],
      "pixels_per_cm": 9.6
    },
    "config_revision": "c9870d7ed9ccd7756d813c003b1adaa5ebb5113a1f844501b7c318b1d318a83b"
  }
}
```

`protocol_hash` is SHA-256 of the authored protocol. `config_revision` is SHA-256
of the complete configuration excluding `config_revision` itself. Canonical JSON
uses sorted keys, compact separators, UTF-8, and no NaN values. Display formatting
and the controller's pixel conversion do not change the revision.

Controller acknowledgement:

```json
{
  "type": "configure_experiment_result",
  "ok": true,
  "config_revision": "c9870d7ed9ccd7756d813c003b1adaa5ebb5113a1f844501b7c318b1d318a83b"
}
```

The hub disarms the tracker first, gets matching controller/analyzer revisions,
and activates the tracker last. Geometry, source context and camera dimensions
must match. Selection may succeed as a draft; recording requires every consumer
to acknowledge the prepared revision. Configuration changes are refused during
recording. Preparation and recovery reuse the pinned protocol without polling S3.

| Service, method, path | Purpose |
|---|---|
| Hub `GET /v1/protocol?arena_id=&protocol_id=` | inspect an authored protocol; returns the pinned version for the current selection |
| Hub `GET /v1/protocol/catalog?arena_id=` | list authored arenas/protocols |
| Hub `PUT /v1/experiment/identity` | select IDs and load/pin the protocol |
| Hub `GET /v1/experiment` | `{ready, config_revision, detail}` |
| Hub `POST /v1/experiment/prepare` | rebuild measured geometry and prepare consumers |
| Hub `POST /v1/experiment/recording/start` | prepare, verify revisions, then start tracker recording |
| Tracker/analyzer `GET /experiment/configuration` | adopted revision (tracker also reports `ready`) |
| Tracker/analyzer `PUT /experiment/configuration` | adopt the complete hub configuration |
| Tracker `POST /experiment/activate` | activate the matching prepared revision; called by the hub |
| Tracker `GET /protocol` | current adopted protocol only; no file lookup |
| Tracker `GET /protocol/catalog` | retired; 410 directs callers to the hub |

Start through the hub; stop still goes to the tracker:

```bash
curl -X POST http://rig:8980/v1/experiment/prepare
curl -X POST http://rig:8980/v1/experiment/recording/start \
  -H 'Content-Type: application/json' -d '{"name":"navigation","subject_id":"KK3"}'
curl -X POST http://rig:8000/recording/stop
```

See [experiment configuration](docs/experiment_configuration.md) for hub
addresses, persistence settings and the coordinated deployment requirements.

---

## 3. Retrieval API (`data_retrieval_api/`, port 8001)

Reads the rig's local catalog (`recordings/catalog.sqlite`) and the S3 bucket;
holds the S3 credentials so callers never need them. The archive web UI is
served at `/` by the same process and uses only the endpoints below.

### 3.1 Conventions

- **Every POST must be `Content-Type: application/json`**, even when the body
  is empty (`-d '{}'`); anything else is `415`.
- **Errors**: `404` not in the catalog · `409` exists but is not retrievable
  (unpublished, failed, local folder gone, export not finished) · `422` bad
  request (unknown kind/format, bad window, window too long, too many rows,
  recording id ambiguous across rigs) · `503` bucket unreachable or not
  configured, with `Retry-After: 30` · `500` archive inconsistent. An S3 error
  is never returned as an empty success.
- **Selecting a recording** (query parameters or JSON fields):
  `experiment_id` (required, in the path for GETs), `recording_id` (default: the
  newest *retrievable* recording), `recorder_id` (needed only when a recording id
  exists on two rigs), `camera_id` (default: the only/first camera),
  `analysis_run_id` (default: the recording's analysis run).
- **Retrievable** = `archive_status` `COMPLETE` or `INCOMPLETE` (published), or
  `LOCAL_ONLY` with the files still on this disk.
- Every response carries `Content-Security-Policy`, `X-Content-Type-Options:
  nosniff`, `Referrer-Policy: no-referrer`.

### 3.2 Health

| Path | Returns |
|---|---|
| `GET /health/live` | `{"status": "ok"}` |
| `GET /health/ready` | `200`/`503` `{ready, catalog: {ok, error?}, archive: {ok, bucket \| error \| note}}` (bucket check cached 30 s) |

### 3.3 Catalog browsing

| Method, path | Parameters | Returns |
|---|---|---|
| `GET /api/v1/experiments` | `limit` (1–500, 50), `cursor`, `subject_id`, `recorder_id`, `arena_id`, `protocol_id`, `rat_id`, `date_from`, `date_to` (`YYYY-MM-DD`), `retrievable_only` | `{items: [{experiment_id, name, subject_id, latest_started_at, recordings, retrievable_recordings, rigs, arena_id, protocol_id, rat_id, sessions}], next_cursor}`, newest first; pass `next_cursor` back as `cursor`. Still grouped by `experiment_id` — the archive ids are filters and fields here, not a new grouping |
| `GET /api/v1/catalog/options` | `recorder_id`, `arena_id`, `protocol_id`, `rat_id`, `date_from`, `date_to`, `session_key` | the browse cascade (below): `rigs`, `arenas`, `protocols`, `rats`, `dates`, `sessions`, `recordings` (rows below, plus `new`), `recording_count`, `sync`, `sync_running`, `new_recordings`. Each level lists what exists given the levels above it |
| `GET /api/v1/experiments/{experiment_id}` | `recording_id`, `recorder_id` | `{experiment_id, name, subject_id, recordings: [rows], published_recording: detail \| null, reason}`. `409` if a *named* recording is not retrievable |
| `GET /api/v1/experiments/{experiment_id}/recording` | `recording_id`, `recorder_id` | detail of **any** recording, with `retrievable`, `reason`, `marker` instead of a 409 |

**The browse cascade** follows the archive tree of §4.3 — **arena → protocol →
rat → date → session → recording** — with the rig on top, because which machine
wrote a recording cuts across the tree rather than sitting anywhere in it. This
is what the web UI's sidebar is.

A session is identified by `session_key`, its archive path:
`open_field/angle_navigation/KK3/2026_10_15_session_1`. The session id alone is
not unique — it restarts at `_session_1` for every animal — so the key is what
you pass back as `session_key` to list that session's recordings.

A recording made before the archive ids existed has no arena, protocol or rat.
It is not hidden: it becomes a session of its own keyed `experiment:<id>`, with
those three fields empty, and it drops out as soon as any of the three is
narrowed to a real value — which is correct, because it cannot claim to be one.

Session entry: `session_key`, `session_id`, `arena_id`, `protocol_id`, `rat_id`,
`operator_id`, `experiment_id`, `name`, `subject_id`, `recordings`,
`retrievable_recordings`, `latest_started`, `latest_duration_ns`,
`latest_archive_status`, `latest_marker`.

Recording row: `recording_id`, `experiment_id`, `experiment_name`, `subject_id`,
`recorder_id`, `arena_id`, `protocol_id`, `rat_id`, `operator_id`, `session_id`,
`session_key`, `origin` (`local`\|`synced`), `capture_status`, `archive_status`,
`published`, `complete`, `started_at`, `started_date`, `duration_ns`,
`last_error`, `retrievable`, `reason`, `marker` (`""`, `incomplete`, `local`,
`local, missing`, `in progress`, `failed`).

Recording detail: the row fields plus `cameras: [{camera_id, width, height,
nominal_fps, coverage {start_ns, end_ns}, parts: [...], kinds {video, frames,
keypoints: [analysis_run_id...]}}]` and `analysis_runs: [{analysis_run_id,
model_name, conf_threshold, keypoint_names, skeleton, skeleton_source}]`.
Opening a recording through `/recording` also measures the video timing of older
parts that lack it (§3.5).

### 3.4 Video playback

| Method, path | Parameters | Returns |
|---|---|---|
| `GET /api/v1/experiments/{id}/parts` | `recording_id`, `recorder_id`, `camera_id` | `{experiment_id, recording_id, recorder_id, camera_id, parts, gaps}` |
| `GET /api/v1/experiments/{id}/parts/{part_id}/playback` | `recording_id`, `recorder_id` | `{part_id, part_index, start_ns, duration_s, source, url, expires_at}` |
| `GET /api/v1/experiments/{id}/parts/{part_id}/video` | `recording_id`, `recorder_id` | the local MP4, with `Range` → `206`/`416`. `409` if the part is not on this disk |

Part: `part_id`, `part_index`, `start_ns`/`end_ns` (on the experiment axis),
`offset_s`, `duration_s`, `size_bytes`, `playable`, `playback_sources`
(`["bucket","local"]` subset), `presentation_offset_ns`,
`presentation_offset_applied`, `timing_verified`. Video is split into parts of
about 60 s (`RECORD_PART_SECONDS`), H.264 MP4 with the index at the front.

`playback`: `source: "bucket"` gives a **presigned S3 URL** valid for
`PRESIGN_TTL_S` (900 s; `expires_at`), fetched directly from the bucket with
ranged GETs — request a new one before it expires. `source: "local"` gives a
relative URL to `/video` on this API (`expires_at: null`). The part must belong
to the named recording (`404` otherwise).

### 3.5 Keypoints

`GET /api/v1/experiments/{id}/keypoints?start_s=&end_s=` (+ selection
parameters). Window in seconds on the experiment axis, default `0`–`30`, at most
`KEYPOINTS_MAX_WINDOW_S` (120 s) and `KEYPOINTS_MAX_ROWS` (20 000 rows) —
over the limit is `422`, never a truncated answer.

```json
{
  "experiment_id": "...", "recording_id": "...", "recorder_id": "...",
  "camera_id": "cam0", "analysis_run_id": "analysis_1",
  "keypoint_names": [...], "skeleton": [[0,1], ...],
  "skeleton_source": "recorded",       // | current_model_definition | none
  "source_width": 1280, "source_height": 720,
  "start_ns": "0", "end_ns": "30000000000",
  "default_vis_min": 0.25, "chunks_read": 1,
  "timing_unverified_parts": [],
  "gaps": {"parts_without_data": [], "recording": {...}, "rows_without_video_mapping": 0},
  "frames": [{
    "frame_id": "76", "part_id": "...", "part_index": 0,
    "capture_rel_ns": "40767692", "experiment_time_s": 0.0408,
    "part_time_s": 0.135,               // the frame's timestamp inside its MP4 part
    "status": "detected",               // | no_detection | inference_error | missing_result
    "track_id": 0,                      // 0 = primary animal
    "x": [...], "y": [...],             // source pixels, null where not detected
    "confidence": [...], "valid": [...] // valid = confidence > 0
  }]
}
```

One row per frame × track, sorted by time. To draw keypoints on the video,
match the displayed frame's media time inside part `part_id` to `part_time_s`
(tolerance about 1 ms). Parts recorded before the encoder-delay fix have their
offset added here automatically; one whose offset could not be measured is
listed in `timing_unverified_parts` and will not line up (0.1–0.15 s off).

### 3.6 Exports

An export copies a selection to `EXPORT_DIR` on the API host (in Compose:
`./exports`), then serves the files over HTTP.

Request body (for both POSTs):

```json
{"experiment_id": "experiment_openfield-7", "recording_id": null, "recorder_id": null,
 "camera_id": null, "analysis_run_id": null,
 "from_ns": null, "to_ns": null,          // window; null = whole recording
 "kinds": ["keypoints"],                  // any of video, frames, keypoints
 "format": "parquet"}                     // parquet | csv (tables only)
```

| Method, path | Returns |
|---|---|
| `POST /exports/estimate` | no job, no bucket calls: `{estimate (sentence), objects_total, bytes_total, objects_local, bytes_local, objects_bucket, bytes_bucket, by_kind, missing, window, path, host_path}` |
| `POST /exports` | `202` job (below). Selection errors come back here, not later |
| `GET /exports` | `{exports: [job]}`, newest 50 |
| `GET /exports/{export_id}` | job |
| `GET /exports/{export_id}/files` | `{export_id, files: [{name, kind, size_bytes, sha256, url}]}`; `409` until `state == "done"` |
| `GET /exports/{export_id}/files/{name}` | the file, as an attachment. Only names listed by `/files` |

Job: `export_id`, `state` (`queued`\|`running`\|`done`\|`failed`), `phase`,
`objects_done`/`objects_total`, `bytes_done`/`bytes_total`, `resumed`,
`estimate`, `selection`, `path`, `host_path`, `files` (when done), `error` +
`status` (when failed), `created_at`, `finished_at`. Poll until `done` or
`failed`. **Jobs live in memory** and are forgotten when the API restarts; the
files stay. After a `503` failure, submit the same request again: files already
present are verified by hash and skipped.

Window rules: whole video parts and table chunks overlapping the window are
fetched; tables are then trimmed to the window, but **video parts are never
cut**. Concurrency: `EXPORT_CONCURRENCY` (default 1) jobs run at once, the rest
queue.

### 3.7 Catalog refresh from the bucket

| Method, path | Returns |
|---|---|
| `POST /catalog/sync` | `202 {sync_id, started}`; `started: false` means one is already running (its id). `503` no bucket configured |
| `GET /catalog/sync` | `{running, running_sync_id, latest, last_success}` |

Sync record: `sync_id`, `state` (`running`\|`ok`\|`partial`\|`failed`),
`trigger`, `started_at`, `finished_at`, `pointers` (published recordings seen),
`added`, `known`, `added_recordings` ([recorder_id, experiment_id,
recording_id]), `errors`, `error`. Recordings made on this rig appear without a
refresh; recordings from other rigs appear only after one.

---

## 4. Data formats

### 4.1 Tables (Parquet chunks, one per video part; also export output)

**frames**: `frame_id` int64, `capture_rel_ns` int64, `capture_utc_ns` int64,
`video_part_id` string, `video_frame_index` int64, `video_pts` int64 (µs),
`video_time_ns` int64 (timestamp inside the part's MP4), `recording_status`
(`stored`\|`dropped`), `reason`.

**keypoints**: `frame_id` int64, `capture_rel_ns` int64, `video_time_ns` int64,
`track_id` int32 (0 = primary), `detection_status`, and fixed-size lists of
length K (the keypoint count) `x`, `y` (float32, source pixels), `confidence`
(float32), `valid` (bool). A frame without a detection (`no_detection`,
`inference_error`, `missing_result`) has one row, `track_id` 0, with null
coordinates and `valid` all false. CSV exports flatten the lists to `<name>_x`, `<name>_y`,
`<name>_confidence`, `<name>_valid`.

### 4.2 Export folder

```
exports/<experiment_id>/<recorder_id>/<recording_id>/<camera_id>[_<hhmmss.mmm>-<hhmmss.mmm>]/
                              (the suffix only for a window narrower than the recording)
  video/vid_00000.mp4 ...     whole parts, byte-identical to the archive
  keypoints.parquet | .csv    merged, trimmed to the window
  frames.parquet    | .csv
  export.json                 selection, time axis, coverage, recording gaps,
                              camera, analysis run, video_timing, sources,
                              and every file with its sha256
```

`export.json` → `video_timing.parts.<part_index>`: `presentation_offset_ns` and
`presentation_offset_applied`. When `applied` is false, add the offset to
`video_time_ns` to get the frame's time in that MP4.

### 4.3 Storage layout (disk and bucket)

The bucket is organised by the archive ids of §2.4 (`s3_layout.md`), under
`S3_PREFIX`:

```
experiment_data/<arena_id>/<protocol_id>/
  protocol_metadata.json                   authored input; loaded and pinned by control_hub
  <rat_id>/
    <rat_id>_metadata.json
    <experiment_id>/                       <yyyy_mm_dd>_session_<n>
      <experiment_id>_metadata.json        rewritten as the session's recordings accumulate
      video_tracking/recording_<n>_<yyyy.mm.dd_hh.mm>/
        manifest.json                      immutable description + sha256 of every object
        cameras/<camera_id>/video/vid_<part>.mp4
        cameras/<camera_id>/frames/frames_<part>.parquet
        cameras/<camera_id>/analysis/keypoints_<part>.parquet
experiment_data/_catalog/published/
  <time>-<rig>-<arena>-<protocol>-<operator>-<rat>-<session>.json   publication pointers (bucket only)
```

On the rig (`RECORD_DIR`) the recordings sit at exactly these paths, under
the record root instead of the bucket: `layout.local_path` is
`layout.archive_key` with the separators changed, so upload is a path → key
mapping and not a translation layer. There used to be a second, local-only
tree (`experiments/experiment_<EXPERIMENT_NAME>/recordings/revision_<n>/`); it
is gone, along with `EXPERIMENT_NAME` itself. Each
object's key is recorded **in its manifest** at finalization (`identity`, and
`object_key` per object), so a recording is always published under the keys it
was finalized with, and recordings made before this layout keep theirs.

The three metadata documents are staged locally under
`RECORD_DIR/experiment_data/...`, in exactly the shape shown above.

A recording is published when its pointer exists; recording objects are never
overwritten or deleted. The metadata documents are the deliberate exception —
a session's `recordings` list grows as it proceeds, so they are replaced in
place rather than collision-guarded, and they are not catalogued as archive
objects. External readers should go through the retrieval API rather than the
bucket: it enforces publication state and holds the credentials.

---

## 5. Common integrations

| Goal | Calls |
|---|---|
| React to the rat in real time | `WS /control`; use `objects[primary]`, judge keypoints by `vis_min` |
| Place zone instances from a script | tracker `PUT /static_keypoints {"points": [...]}` → hub `POST /v1/experiment/prepare` (not while recording) |
| Set the scale from a script | tracker `PUT /static_keypoints {"pixels_per_cm": 9.6}` → hub `POST /v1/experiment/prepare`; SOURCE pixels per cm; the gui measures it with **set meterage** |
| Tell the rig which animal is in the arena | hub `PUT /v1/experiment/identity {"rat_id": "KK3"}` (not while recording); tracker `GET /identity` to confirm |
| Point the rat at a feeder, act on the result | controller `WS :8002`: send `set_target`, read `decision` per 100 ms window |
| Show live video with overlay | `WS /stream` |
| Run an experiment | tracker `GET /healthz` (capture `running`) → hub `POST /v1/experiment/recording/start {name, subject_id}` → … → `POST /recording/stop` → poll `GET /archive/latest` until `COMPLETE` |
| Switch source remotely | `POST /config {"mode": "file", "video_path": "/media/x.mp4"}` (not while recording) |
| Find a recording | `POST /catalog/sync` → `GET /catalog/sync` until not `running` → `GET /api/v1/experiments` |
| Browse by animal or protocol | `GET /api/v1/catalog/options` with `arena_id` / `protocol_id` / `rat_id`, then again with the `session_key` of the session you want |
| Analyse keypoints in memory | `GET .../keypoints?start_s=&end_s=` in windows of ≤120 s |
| Get files for offline analysis | `POST /exports/estimate` → `POST /exports` → poll `GET /exports/{id}` → `GET /exports/{id}/files` → download each `url` |
| Play video elsewhere | `GET .../parts` → `GET .../parts/{part_id}/playback` → open `url` (renew before `expires_at`) |

CLI equivalent for scripts on the rig (`python -m recorder <cmd>`, or inside
the `data_retrieval_api` container): `list`, `inspect`, `verify`, `catalog`,
`sync-catalog`, `export <experiment> [--recording --rig --camera --from hh:mm:ss
--to hh:mm:ss --kinds video,frames,keypoints --format parquet|csv --dry-run]`,
`probe-offsets`, `sync`, `recover`.


### Retrying model loading

`GET /healthz` and `GET /metrics` include `model: {state, detail}` with state
`loading`, `ready`, or `error`. `POST /model/reload` retries a failed load
asynchronously and returns HTTP 202 with the loading status. It returns 409
while loading/ready, recording, or shutting down. Poll the status endpoints
for completion. `GET /config` also includes the model status. The native panel
client shows the status and **Reload Model** beside the Source controls on its
Capture tab, alongside **Apply now**, **Save to .env**, and **Apply + Save**.
