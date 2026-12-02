# Storage plan — staged delivery

Companion to [`storage_protocol.md`](storage_protocol.md). That document is the
target design; this one is the order we build it in, what each stage must prove
before the next starts, and where we deliberately diverge from the spec.

**Guiding rule:** the scientific requirement is *recoverable local recordings
with trustworthy frame↔keypoint↔time association*. Everything else — S3,
Postgres, a browser viewer — is distribution, and distribution comes after
capture is proven.

Stages 0–3 deliver that. Stages 4–6 are distribution and are worth re-deciding
once 0–3 exist.

---

## Divergences from `storage_protocol.md` (decided up front)

| Spec says | We do | Why |
| --- | --- | --- |
| PostgreSQL for the catalog | Per-machine SQLite, synced from the S3 manifests, behind SQLAlchemy | Three recording machines, but each writes **only its own** experiments and none are edited after recording. That is append-only writing to disjoint keys, not concurrent mutation — it needs no lock server. See [Multi-machine operation](#multi-machine-operation). |
| Browser GUI (§9) as MVP | Deferred to Stage 6, after capture and retrieval exist; the Stage 5 panel covered retrieval in the meantime | The browser viewer (canvas overlay, devicePixelRatio, letterbox math, seek generation tokens, presigned-URL refresh) needed Stage 5's API underneath it. Stage 6 builds it as the archive web UI and retires the panel's S3 records mode. |
| Streaming Range proxy is "optional, not mandatory MVP" | Range/CORS behaviour is **proven in Stage 0**, before any recorder code | If presigned + Range doesn't work on our provider, §8 and §9 both change shape. That must not be discovered in week three. |
| API caps keypoint retrieval at 120 s windows | Same cap for the *overlay* path, **plus** a bulk export command | A 120 s cap is right for playback and wrong for analysis. "Give me the whole session as one Parquet/CSV" is the actual lab workflow and the spec has no path for it. |
| Recorder as a separate worker process | In-process thread, in the existing server process | §2's table says process, §4's API is in-process. A separate process needs shared memory with acknowledgement — a large complexity fork for no benefit at one camera. Revisit only if Stage 3 measurements demand it. |

Everything else in `storage_protocol.md` stands as written, in particular:
content-hash object keys and idempotent cataloging, real checksum verification
(never multipart ETag as MD5), PTS from capture time rather than nominal FPS,
`no_detection` vs `missing_result` as distinct statuses, and never promoting an
interrupted revision to `COMPLETE`.

---

## Multi-machine operation

**Requirement.** Three machines run the experiment software. Each records its own
experiments and wants to browse the whole catalog. Experiments are infrequent.
Confirmed with the user: **recordings are never edited after the fact**, and
**periodic/manual sync is acceptable** (no need for machine B to see machine A's
experiment within seconds).

That combination is what makes a lock server unnecessary.

### Why SQLite is sufficient here

Each machine writes only its own experiments, and nothing is ever updated. So
this is not three writers contending for one database — it is three machines
appending disjoint, immutable facts to a common pile. There is no row two
machines can both want to change, so there is nothing to arbitrate.

**Never put a shared writable SQLite file on S3.** S3 has no locking and replaces
whole objects: two machines doing download-edit-upload silently discards
everything one of them did since downloading. That failure is invisible — no
error, no corruption, just missing experiments. The design below never does this.

### The shared truth is the manifests, not a database file

The immutable per-experiment manifest on S3 is already required (§6), and §6
already states it is sufficient to reconstruct the published catalog. So:

| | |
| --- | --- |
| **Source of truth** | the manifests on S3 — one per revision, written once, never rewritten |
| **Each machine's SQLite** | a *derived local index* for fast queries. Rebuildable at any time |

A machine's catalog stops being precious. Stale → sync. Corrupt → delete and
rebuild. This is log-based replication, which is the right shape for append-only
disjoint data.

### Publication marker

Add a small flat index prefix so sync is one cheap listing instead of a recursive
crawl of `experiments/`:

```text
experiment_data/_catalog/published/{started_utc_iso}-{experiment_id}.json
```

A few hundred bytes: recorder id, experiment/revision id, name, subject, start
time, duration, terminal status, and the manifest's bucket/key.

> **Diverged, twice.** The name is wider than this - see `pointer_key` in
> `s3_routines/publish.py`: readable revision ids made `{started_utc}-{id}`
> collidable, so the recorder and the revision are in the name too. And the
> prefix moved *inside* `experiment_data/` rather than sitting beside it, so
> that one bucket prefix is the whole of what this project writes; a lifecycle
> or replication rule written against `experiment_data/` cannot miss the index
> that makes the rest findable. `_catalog` is safe there because a registry id
> may not begin with an underscore (`identity._ID_RE`), so no arena can ever
> be filed on top of the pointers.

**This object is written last** — after the manifest is uploaded and verified,
as the final step of publication (§5.5). Its presence *is* the definition of
"published and visible to other machines." A revision still uploading has no
pointer and correctly stays invisible.

Keys are unique per experiment (UUID), so two machines publishing at the same
moment cannot collide.

### Sync

```bash
python -m recorder sync-catalog          # pull in everything new from S3
```

List the `experiment_data/_catalog/published/` prefix, skip pointers whose `experiment_id` is
already present locally, fetch those manifests, insert. `INSERT OR IGNORE` on the
revision UUID makes re-running it free and interrupting it harmless.

**Do a full prefix listing, not an incremental `StartAfter`.** The keys begin
with a wall-clock timestamp from whichever machine recorded them, and machine
clocks drift. A machine whose clock runs slow would write a key that sorts
*before* one already ingested, and `StartAfter` would skip it permanently — a
silent, unrecoverable omission. At a few hundred experiments a full listing is
milliseconds; take the robust option. If the prefix ever grows enough to matter,
rewind by a wide margin (e.g. 30 days) rather than resuming from the exact last
key.

A manifest that is missing or fails schema validation is reported and skipped —
never allowed to abort the whole sync.

### Catalog additions for this

- `recorder_id` on `revisions` — which machine recorded it. Set from a new
  `RECORDER_ID` env var (e.g. `rig-a`); required, no silent default, so an
  unlabelled machine is a startup error rather than a mystery later.
- `origin` on `revisions` — `local` (this machine recorded it) vs `synced`
  (learned from S3). Lets a machine distinguish "my spool holds these bytes" from
  "these live only in S3."
- `synced_at` timestamp, for showing how stale a view is.

### Recording never depends on any of this

Experiment and revision IDs are generated locally (§4) and uploads spool (§5). S3
unreachable, or the other machines switched off, degrades to "can't browse right
now" — never "can't record." S3 being the meeting point rather than any one PC is
the point: no machine has to be online for another to work.

### When this stops being enough

Switch the catalog to PostgreSQL when **shared mutable state** appears — review
flags, annotations, renaming, anything where two machines could change the same
experiment. At that point there is a real conflict to arbitrate and the ceremony
earns its cost.

The migration is a connection-string change plus testing, because everything goes
through SQLAlchemy, and **no data is at risk** — the manifests were the source of
truth all along, so a Postgres catalog is rebuilt by pointing `sync-catalog` at
the same bucket.

---

## Stage 0 — Provider spike (no recorder code)

**Goal:** find out what `s3.regru.cloud` actually supports before the design
depends on it.

A throwaway script under `scratch/` (git-ignored). Upload one ~50 MB MP4 by
hand, then answer:

1. Does a ranged `GET` return **206** with a correct `Content-Range`?
2. Does a **presigned** GET work from a browser origin — and can bucket **CORS**
   be configured for `GET`/`HEAD` with `Range`, exposing `Content-Range`,
   `Accept-Ranges`, `ETag`?
3. What checksum support exists? Native `ChecksumSHA256` on `PutObject`, or do
   we fall back to stream-GET-and-hash to reach `REMOTE_VERIFIED`?
4. Does `HEAD` report the length we expect after a multipart upload, and what
   does the ETag look like?
5. Which `S3_ADDRESSING_STYLE` works (we already carry this env var for weights
   in [`shared/model_loader.py`](shared/model_loader.py)).

**Exit criteria:** a short findings section appended to this file. If (1) or (2)
fail, Stage 5 becomes "bounded streaming proxy" instead of "presigned direct
playback", and Stage 6's cost estimate roughly doubles — decide then, not later.

**Not in this stage:** anything written to `server/`.

---

## Stage 1 — Frame identity, monotonic time, experiment lifecycle

**Goal:** make the existing pipeline *recordable* without recording anything yet.
Useful on its own; unblocks every later stage.

### What gets built

**Monotonic capture time.** [`server/server.py:212`](server/server.py:212)
currently uses `t_capture = time.time()` — wall clock. Spec §4 requires
ordering on a monotonic source. Capture both:

```python
capture_mono_ns = time.monotonic_ns()   # ordering, PTS, video sync
capture_utc_ns  = time.time_ns()        # cataloging only
```

Keep `t_capture` in the WS payloads for client compatibility; add the two new
fields alongside. `timestamp_source` is `host_receive` — we have no camera
hardware timestamps, and §4 says to label that honestly.

**Frame identity.** `frame_id` already exists and is already assigned before
`model.predict()` ([`server/server.py:211`](server/server.py:211)) — this is
exactly what the spec wants. Formalize it as int64 per `(camera_id, revision)`
and add `camera_id` (default `cam0`) and `recording_revision` to the payloads.

**Experiment lifecycle.** Does not exist at any layer today, and the spec never
says who owns it. Decision: **the controller owns it**, matching the real
`experiment_controller`. Add to the server:

```
POST /recording/start   {name, subject_id?, notes?}  -> {experiment_id, revision_id}
POST /recording/stop                                  -> {status, counts}
GET  /recording/status                                -> snapshot (spec §4 handle.status())
```

HTTP rather than a new WS message type — start/stop are request/response with a
result, and `/control` is a one-way push stream today.

**Guard:** reject `POST /recording/start` when `SOURCE_MODE=file`. Recording a
re-paced replay of an existing file produces synthetic timestamps and misleading
provenance; the spec has no concept of it. Allow it only behind an explicit
`ALLOW_RECORD_FROM_FILE=1` for testing, and stamp
`timestamp_source=synthetic_replay` in the manifest when used.

### Files touched
`server/session.py` (new), `server/server.py`, `server/Dockerfile`,
`.env.example`, `README.md`

Deviation from the outline above: the lifecycle lives in its own
`server/session.py` rather than inside `server.py`, matching the project's
per-service layout. Stage 2's recorder consumes it.

### Exit criteria — ✅ met

- ✅ `/recording/status` reports a live `experiment_id`/`revision_id` after start.
- ✅ Payloads carry `camera_id`, `frame_id`, `capture_mono_ns`, `capture_utc_ns`,
  `timestamp_source` and a `recording` block.
- ✅ Both clients run unchanged — they read payload fields with `.get()` and
  defaults, so the additions are backward compatible.

Also delivered beyond the outline:
- `INTERRUPTED` on capture death or end-of-file mid-recording, so a cut-short run
  never looks like a clean stop (§5).
- Nanosecond values serialized as decimal strings (§8) — `time_ns()` is ~1.8e18
  and `monotonic_ns()` passes 2^53 after ~104 days of uptime, so JSON numbers
  would lose precision.
- `capture_state` health tracking, so `/recording/start` refuses when there is no
  capture running rather than silently recording nothing.

---

## Stage 2 — Fan-out: recording path separate from live preview

**Goal:** resolve the one structural conflict between the spec and the current
architecture, in isolation, before an encoder exists.

`LatestStore` ([`server/server.py:76`](server/server.py:76)) is a deliberate
latest-wins slot: a frame no client polled in time is simply gone. That is the
*correct* design for live preview and the *wrong* one for recording — spec §2,
"Dropping an outdated live-preview frame must not implicitly drop its recording
copy."

### What gets built

In `capture_worker`, after inference, publish to **two** sinks:

- `store.publish(...)` — unchanged, still latest-wins, still lossy by design.
- `recorder.submit_frame(packet)` / `recorder.submit_result(packet)` — bounded
  queue, **owned copy** of the frame (`frame.copy()`; ultralytics may retain a
  reference, and the capture buffer is reused).

Both submit methods return an explicit accepted/rejected reason (§4). Rejection
is counted and surfaced in `/recording/status`, never silent.

**Queue budget.** §3 suggests 128 MiB. At 1280×720 BGR that is 2.64 MiB/frame →
**~48 frames ≈ 1.6 s at 30 fps**. That is thin; make it configurable
(`RECORD_QUEUE_BYTES`) and derive frame capacity from actual dimensions at
start, logging the computed value.

**Overflow policy.** Default per §3: mark the recording incomplete, stop
accepting archive data, report a structured fatal status via
`/recording/status`. **Do not stop the experiment or the camera** — the
controlling application owns that decision.

This stage's recorder is a **null sink**: it accepts packets, counts them,
enforces the byte cap, and discards. No encoder, no disk.

### Files touched
`recorder/` (new: `packets.py`, `queues.py`, `recorder.py`),
`server/metrics.py` (new), `server/server.py`, `server/Dockerfile`,
`clients/gui.py`, `.env.example`, `README.md`

### Delivered

- **Two queues, asymmetric budgets.** Frames 128 MiB (~48 frames at 720p),
  results 16 MiB (hours). Measured ratio: 2,764,800 vs 192 bytes/packet.
  Under pressure this degrades to *keypoints complete, video has gaps* rather
  than gaps in both — the keypoints are the measurement, the video is evidence.
- **Frames are submitted before inference runs**, so a model failure costs the
  result but never the picture.
- **Per-frame inference errors no longer kill capture.** Caught, counted
  (throttled logging), recorded as `inference_error` — kept distinct from
  `no_detection`, because "the rat was hidden" and "our model threw" must never
  arrive as the same empty row.
- **`GET /metrics`** — fps over a trailing window, plus p50/p95/max for
  inference, recorder submit, JPEG encode and total loop time.
- **GUI toggle** — `R` starts/stops recording, `M` prints server metrics. A REC
  dot with elapsed time, and the indicator turns amber (`REC!`) the moment a
  recording goes incomplete. HTTP calls run on a worker thread so an unreachable
  server cannot stall the render loop; refusals show the server's own 409 text.

### Exit criteria — ✅ met
- ✅ **Tracking FPS with the null sink attached is indistinguishable from FPS
  without it.** Measured 2026-09-14 on the Linux GPU rig with the real camera:
  `capture.fps` **14.94 with recording off and 14.94 with it on** — a 0 %
  regression against a 5 % budget.
  - The mechanism, not just the number: `source=camera` means no pacing sleep,
    yet the frame period is 66.9 ms while `loop_ms` p95 is only 15.1 ms. The
    missing ~52 ms is inside `cap.read()`, outside the measured window. The
    capture thread is blocked on the camera for ~78 % of every frame, so a
    0.45 ms copy has nowhere to cost anything. **The camera is the throughput
    ceiling, not inference and not the recorder.**
  - Supporting numbers: `submit_ms` p95 **0.447 ms** (≈6.2 GB/s for the 2.76 MB
    copy — a plain memcpy rate, 11× inside the 5 ms target), `jpeg_ms` p95
    1.624 ms, `infer_ms` p95 **15.77 ms**, `loop_ms` p50/p95/max
    12.27 / 15.15 / 23.57 ms over 600 samples.
  - Caveat carried into Stage 3: this passes with the **null sink**. The 52 ms
    of per-frame headroom is what the encoder will spend, and it spends it on
    the sink thread rather than the capture thread. Re-measure at the end of
    Stage 3 rather than assuming this result transfers.
- ✅ Shrinking `RECORD_QUEUE_BYTES` produces explicit rejections and a fatal
  status with no RAM growth. Verified: 54/60 frames rejected against a 5-frame
  budget, peak usage exactly at the cap, `complete=false`, and **results still
  100% accepted** throughout.

### Measuring the Stage 3 gate

Same host, same source, camera not video file (`VIDEO_REALTIME=1` paces the loop
and would measure the pacing code instead of the pipeline):

```bash
curl localhost:8000/metrics                      # baseline, recording OFF
curl -X POST localhost:8000/recording/start -d '{}' -H 'Content-Type: application/json'
sleep 60
curl localhost:8000/metrics                      # recording ON
curl -X POST localhost:8000/recording/stop
```

Or press `M` in the GUI window at each point. Compare `capture.fps` and
`capture.submit_ms.p95`. Targets (§11): p95 submit < 5 ms, < 5 % FPS regression.
If missed, the escalation order is preset → 15 fps recording → reduced encode
resolution with the geometry transform recorded → NVENC → separate process.

---

## Stage 3 — Local recorder: video parts, journal, Parquet chunks

**Goal:** recoverable local recordings on disk. **This is the milestone that
satisfies the actual scientific requirement.** No network anywhere in it.

### What gets built

**Encoder** (`recorder/encoding.py`). PyAV, H.264, yuv420p, ~60 s parts,
keyframe every 1–2 s, explicit PTS from `capture_mono_ns - experiment_start_mono_ns`
at time base 1/1,000,000. Write fragmented MP4 while active; on part close,
remux to a faststart MP4 **at a different path**, validate decode/duration/frame
mapping with PyAV, fsync, atomic rename, fsync the directory, then mark
`LOCAL_READY` in the journal. Never overwrite the only copy of the active file.

Fail startup loudly if no H.264 encoder is available (§10) — do not discover it
mid-experiment.

**Journal** (`recorder/journal.py`). SQLite, WAL mode, `synchronous=FULL` on
journal commits, committed on a worker thread — never in the capture thread or
an asyncio loop (§5). Per-frame and per-result metadata appended as it arrives,
batched ~1 s.

**Result association.** By `frame_id`, never arrival order (§4). On part close,
wait the grace interval (default 5 s), then join expected frame IDs against
received results and persist `missing_result` for the gaps. A result arriving
after closure is logged and retained for a future analysis revision — it never
rewrites published bytes.

**Parquet** (`recorder/parquet_io.py`). Schemas exactly as §6: `frames` and
`keypoints`, zstd, one row group per chunk at this size. Write `.parquet.tmp` →
close → validate schema/counts → fsync → rename → fsync parent.

**Deviation from §6 — object naming.** §6 writes
`{part_index}-{sha256}.parquet` under `analysis/{analysis_run_id}/`. We write
`video/vid_{part:05d}.mp4`, `frames/frames_{part:05d}.parquet` and
`analysis/keypoints_{part:05d}.parquet`,
for the same reason the revision ids became readable: the people who go looking
in this tree are looking for part 7 of a recording, not for a hash. The sha256
of every object is still in `manifest.json` and `recorder-cli verify` is what
re-checks it, so nothing that depended on the hash existing has been lost —
only the habit of reading it off the filename.

Changed after Stage 4, on request: video parts used to keep
`{part_index:05d}-{sha256}.mp4` (an `.mp4` is the object most likely to travel
without its manifest) and keypoints sat under an `analysis_{n}/` directory.
Both went, so the three files of a part are `vid_`/`frames_`/`keypoints_` with
the same number. `analysis_run_id` is still written to the manifest and every
chunk. What was given up: a loose video file no longer names its own hash, and
a future re-analysis can no longer land in a sibling `analysis_2/` directory —
it will need distinct file names, and the publication collision guard is what
stops it overwriting a published key. Recordings made earlier keep their old
names; everything reads paths from the manifest.

The cost is that a name is no longer content-addressed, so a rewrite of part 7
*replaces* part 7 rather than landing beside it under a new hash. That is the
behaviour we want locally (recovery rebuilding an unpublished chunk), but it
sharpens the Stage 4 requirement already recorded below: **publication must
refuse a key that already exists** rather than trust the name to be free.

Coordinates go in as **original-image pixels, top-left origin** — tap
`res.keypoints.data` *before* the `/w, /h` normalization at
[`server/server.py:161`](server/server.py:161). No letterbox correction needed:
ultralytics already returns original-image coordinates.

**Which detection is the rat.** One animal per arena, but the detector
sometimes returns two. `_rank_candidates` treats everything within
`PRIMARY_CONF_MARGIN` of the best score as tied and breaks the tie by box
area; the winner is **track 0**. The runners-up stay in the chunk as track 1,
2, … rather than being filtered out, on the same principle as `missing_result`
and NULL-not-zero: a selection written on top of the evidence can be revisited,
one written instead of it cannot. `analysis.primary_selection` in the manifest
and in each chunk's embedded metadata records which rule was in force, so
`track_id == 0` can be read as "the rat" without guessing.

`KEYPOINT_NAMES` ([`server/server.py:68`](server/server.py:68)) goes into the
Parquet metadata as the ordered keypoint names, along with schema version, IDs,
source dimensions, model hash and time base.

**Provenance addition (not in the spec):** include the active camera settings —
focus, autofocus, resolution, fps — from `config/camera.json` in the manifest.
We built focus calibration in maintenance mode; a recording whose focus value
isn't recorded isn't reproducible.

**Manifest** (§6). Written locally at stop; uploaded in Stage 4.

**Recovery** (`recorder recover`). On restart: find incomplete revisions,
validate finalized files, regenerate Parquet from the journal, salvage closed
video fragments, never assume the active tail survived, record precise known
gaps, publish as `INCOMPLETE` when useful portions exist.

**Shutdown** (SIGINT/SIGTERM): stop accepting frames, drain, wait the grace,
flush encoder and metadata, finalize, exit within a documented deadline.

### Files touched
`recorder/` (`encoding.py`, `journal.py`, `parquet_io.py`, `manifest.py`,
`recover.py`), `recorder/cli.py`, `.env.example`, `README.md`

### What was delivered

`recorder/` grew from two queues into the full local pipeline:

| Module | Does |
| --- | --- |
| `layout.py` | Path layout mirroring the §6 S3 key pattern, id validation, fsync/atomic-rename helpers |
| `journal.py` | SQLite WAL journal, `synchronous=FULL`, batched ~1 s on a worker thread |
| `encoding.py` | PyAV H.264, ~60 s parts, close → remux faststart → decode-validate → sha256 → atomic rename |
| `parquet_io.py` | The §6 `frames` and `keypoints` schemas, zstd, one row group per chunk |
| `chunks.py` | Part closure: join results to frames **by frame_id**, after a grace interval |
| `manifest.py` | The immutable per-revision manifest: every object, hash, length, time range and gap |
| `recover.py` | Post-crash salvage; `cli.py` exposes `list / recover / inspect / verify / preflight` |

Server side: startup encoder preflight (recording is refused with 503 if no
H.264 encoder exists), automatic recovery of unfinished revisions at boot, a
shutdown hook that finalizes an active recording, provenance captured from the
capture device that actually opened, and keypoints tapped in **original-image
pixels** before the wire normalization.

### Identity: readable names, not UUIDs

Changed after Stage 3 landed, on request. Names are readable rather than
random: a counter from 1, claimed by creating the directory so a number can
never be handed out twice, plus the UTC minute the recording started. The
manifest is `manifest.json` rather than `manifest-<sha256>.json`, with its hash
recorded inside the document.

**Superseded — one layout.** This originally produced *two* identities: a local
`experiment_<EXPERIMENT_NAME>/revisions/revision_<n>` tree and, after
`s3_layout.md`, a separate archive tree under the four registry ids. They were
identical when the plan was written and diverged when only the archive side
changed, which left a translation step (`recording_name`) between a recording's
name on disk and its name in the bucket — and with it a class of bug where a
recording is filed correctly in one and wrongly in the other.

There is now one:

```text
experiment_data/<arena_id>/<protocol_id>/<rat_id>/<yyyy_mm_dd>_session_<n>/
  video_tracking/recording_<nnnnn>_<yyyy.mm.dd_hh.mm>/
```

`layout.local_path` is `layout.archive_key` with the separators changed, so
upload is a path → key mapping and not a translation layer — which is what §6
asked for in the first place. `revision_<n>` and `EXPERIMENT_NAME` are both
gone; the recording number is now allocated within a **session**, and a session
spans recordings until one of the four ids changes. `recorder/catalog.py`'s
session row is keyed on the registry identity rather than on a machine's own
name, so two rigs recording one rat in one session converge on one row.

The two parts guard different things: the counter stops one machine reusing a
number, the stamp stops two machines colliding. UTC rather than local time, so
the names stay unambiguous across a DST change.

**Carry this into Stage 4.** UUIDs guaranteed that two machines could never
collide. The minute stamp makes it *unlikely* instead: the counters are
per-machine, so both rigs reach `revision_1` and the stamp is the only thing
separating them — two rigs starting the same-named experiment inside the same
minute would still produce the same key. Publication must therefore **verify it
is not overwriting an existing key** rather than trusting the name to be free.
Adding the `recorder_id` the [multi-machine
section](#multi-machine-operation) already calls for would close the gap
completely; so would going back to UUIDs, at the cost of the readability this
change was made for.

**Resolved in Stage 4** by the third option: publication refuses any key that
already holds different bytes, so a collision is a loud, actionable error
instead of a silent overwrite. `recorder_id` is still recorded on every
revision and in every manifest, and `S3_PREFIX` gives each rig its own subtree
for anyone who wants the collision to be impossible rather than merely
detected.

A side benefit: paths got ~70 characters shorter, which takes the Windows
MAX_PATH problem from "routinely hit" to "hard to reach".

### Output ownership

Also added after Stage 3: the container runs as root, so on a Linux host every
recording arrived as `root:root` and needed `sudo` to touch. Every file and
directory the recorder creates is now handed to a host user — `RECORD_UID` /
`RECORD_GID`, else the owner of the recordings directory itself — and given
`RECORD_FILE_MODE` / `RECORD_DIR_MODE` (0664 / 0775 by default). Ownership is
applied to the *temporary* file before the atomic rename, so an object never
appears at its published name with the wrong owner. A refused chown warns once
and never fails the recording. `python -m recorder fix-permissions` repairs
trees written before this existed.

### Exit criteria

1. ⬜ **CPU contention.** Measure tracking FPS and p50/p95 `submit_frame` time
   with recording **off** vs **on**, same host, same source. Target per §11: p95
   submit < 5 ms, < 5 % throughput regression. Not yet measured *with the
   encoder attached* — Stage 2's pass was against the null sink.
   **This is the real risk.** The sibling `msu-neuro-videoserver` already hit
   12 FPS from a serial CPU-side pipeline while the GPU sat near-idle; H.264
   encode plus a 2.64 MiB/frame copy lands on that same contended path. PyAV
   releases the GIL during encode, so a thread is viable in principle — measure,
   don't assume. If the target is missed, per §11 identify copying/encoding/I/O
   contention *before* changing the architecture. Options in order: lower the
   encode preset, drop to 15 fps recording, encode at reduced resolution with the
   geometry transform recorded, NVENC (benchmarked against YOLO for GPU
   contention), and only then a separate process.
   - The camera delivers 14.94 fps and the capture thread is blocked in
     `cap.read()` for ~78 % of every frame, so there is ~52 ms of headroom per
     frame for the encoder to spend. Encode measured at **0.31 ms p50 /
     0.61 ms p95** per 320×240 frame in the test harness; 720p will be several
     times that and still nowhere near the headroom. Expect a pass — but it is
     an expectation, not a measurement, until it is run on the rig.
2. ✅ **Timing integrity.** Verified with ±20 ms of injected jitter and results
   delivered shuffled in batches of nine: `video_time_ns` tracked capture time
   with **max drift 0 ns over 1950 frames**, `video_pts` was exactly
   `video_time_ns // 1000`, frame indices were contiguous from 0 within every
   part, and every detected row carried its own frame's coordinates
   (0 mismatches of 1932).
   - This criterion found a real bug. Passing `rate=15` to `add_stream` leaves
     the *codec context* on a 1/15 s grid even when the stream's time base is
     microseconds, so the encoder snapped jittered timestamps onto that grid,
     two frames collided on one tick, and the muxer rejected the second with
     "non monotonically increasing dts". The nominal-fps assumption one layer
     below the PTS we compute. Both time bases are now 1 µs and the framerate is
     declared unknown (VFR).
3. ✅ **Crash recovery.** Killed with a part open: the closed part was
   re-verified by hash, the open part's fragment was salvaged, **15 tail frames
   were identified as lost and journalled as `dropped`**, chunks were rebuilt
   from the journal, and the revision was published `INTERRUPTED` with
   `complete=false`. Re-running recovery is a no-op.
4. ✅ **Missing detection.** `no_detection` (10), `inference_error` (3) and
   `missing_result` (5) all present as distinct statuses, one keypoints row per
   frame, non-detections carrying no coordinates at all, and **zero valid points
   at (0, 0)**. A `conf=0` keypoint inside an otherwise good detection stores as
   NULL, not as the origin.
5. ✅ **130 s → 4 parts**, all `LOCAL_READY`, decoded frame count equal to
   encoded frame count for every part (600/600, 600/600, 601/601, 149/149), part
   durations genuinely varying rather than exactly 40 s, chunk boundaries equal
   to part boundaries, and `verify` re-hashing all 12 objects clean.

Footprint: **2.0 MB for 130 s** at 320×240 — 1.1 MB video, 144 kB Parquet for
1950 keypoint rows.

**If Stage 3 passes, the project has what it actually needs.** Stages 4–6 are
optional from a scientific standpoint and should be re-justified before starting.

---

## Stage 4 — Upload, verification, catalog

**Goal:** finalized local objects reach S3 and become findable.

**Upload worker** (`s3_routines/s3_store.py`). SHA-256 + byte length per immutable
object; key includes revision and content hash (§6 key pattern). boto3 with
bounded timeouts/retries, multipart above a configurable threshold, reusing the
`S3_*` env conventions already established in
[`shared/model_loader.py`](shared/model_loader.py). Concurrency 2, bounded
independently of the encoder queue. Correct `Content-Type` — `video/mp4`,
`application/json`.

**Verification** per Stage 0's findings: native checksum if the provider
supports it, otherwise stream a GET and hash once before `REMOTE_VERIFIED`.
Never treat a multipart ETag as MD5.

**Catalog** (`recorder/catalog.py`). SQLAlchemy over SQLite, tables per §7's
logical model (`experiments`, `revisions`, `cameras`, `analysis_runs`,
`objects`, `video_parts`, `chunks`) with the §7 unique constraints and indexes.
Capture status (`RECORDING`/`STOPPED`/`INTERRUPTED`) stays separate from archive
status (`PENDING`/`UPLOADING`/`COMPLETE`/`INCOMPLETE`/`FAILED`).

**Job states** `LOCAL_READY → UPLOADING → REMOTE_VERIFIED → CATALOGED →
LOCAL_GC_ELIGIBLE`, persisted with attempts/checksum/length/key/last-error. A
process dying in `UPLOADING` goes back to reconciliation, not to a new identity.

**Publication.** Manifest uploaded and verified last, then the revision is
published in one transaction after validating every referenced object, expected
part coverage, row counts and gap declarations. Local bytes are deleted only
after publication commits and retention permits — default to retaining until
then, then a grace period.

**Then the publication pointer** — `experiment_data/_catalog/published/{started_utc}-{id}.json`,
written after the manifest verifies, as the last step. See
[Multi-machine operation](#multi-machine-operation): its presence is what makes a
revision visible to the other two machines.

**Commands:** `sync --until-idle` (drain uploads), `sync-catalog` (pull other
machines' experiments in), `rebuild-catalog --manifest <ref>` (recover one).

### What was delivered

| Module | Does |
| --- | --- |
| `s3_store.py` | boto3 with bounded timeouts, multipart above a threshold, download-and-hash verification, and the collision guard |
| `catalog.py` | the S7 tables behind SQLAlchemy over SQLite; ids derived, never generated; publication validation |
| `publish.py` | the six-step publication order, `sync`, `sync-catalog`, `rebuild-catalog`, `gc`, and the server's background publisher |

Server side: a single publisher thread so `/recording/stop` still returns as
soon as the bytes are local, a backlog scan at startup, `GET /archive/status`,
`POST /archive/sync`, and an `archive` block on `/metrics`.

**Local storage stayed a first-class destination.** `LOAD_RECORDS_TO_S3=0` (the
default) runs the same pipeline with the upload and pointer steps removed: the
revision is still validated and catalogued, as `LOCAL_ONLY`. Nothing in Stages
2-3 learned about S3, so an unreachable bucket cannot cost an experiment.

### Divergences from the outline above

| Planned | Built | Why |
| --- | --- | --- |
| Pointer `{started_utc_iso}-{experiment_id}.json` | `{time}-{rig}-{arena}-{protocol}-{operator}-{rat}-{session}.json`, stamp compacted to `20260915T123304Z`, under `experiment_data/_catalog/published/` | The planned name was collidable, and the four registry ids are what makes it not: a session number is only unique within one rat, so the ids above it have to be in the name. Arena included although it is not in the leaf — one rat on one protocol can reach `session_1` in two arenas on the same day. Colons in an ISO string are also awkward in a URL and on Windows, and the sort order is identical without them. The recording number is deliberately absent; `{time}` separates recordings within a session, and `write_pointer` refuses to overwrite a pointer naming a different one rather than trusting that. |
| `archive_status` from S7's five values | plus `LOCAL_ONLY` | `PENDING` means "on its way". A recording we chose not to upload is not on its way anywhere, and a year later the catalog still has to tell the two apart. |
| `RECORDER_ID` required at startup | required **to publish**; a warning locally | Making a local-only rig refuse to record without a machine name buys nothing - there is only one machine, and nothing it writes will ever be attributed. Publication is where the three-rigs-one-bucket problem actually exists, so that is where the refusal is. |
| recorder id closes the key-collision gap | the **existence check** closes it | Putting the rig into the key would have broken the property that a local path and an object key are the same string. Instead `put_verified` refuses any key already holding different bytes - the guarantee the plan asked for, without the translation layer. `S3_PREFIX` is there for anyone who wants per-rig separation as well. |

### Exit criteria

All six are exercised by `tests/test_stage4.py` (123 checks) and
`tests/test_stage4_cli.py` (72 checks) against an **in-memory S3 double** -
chosen because every one of these is a failure a real bucket will not produce
on demand.

- ✅ **Outage then resume.** Nothing in the capture path calls S3, so a
  recording made during an outage is already complete on disk; `sync` finds it
  by its manifest and publishes it. Verified: a three-revision backlog drains,
  and a second `sync` does nothing. The startup scan does the same without
  anyone typing the command.
- ✅ **Crash mid-publication.** Killed after two objects reached the bucket:
  no pointer was written, the revision stayed `PENDING` (retryable, not
  `FAILED`), and the retry recognised its own earlier uploads, finished, and
  produced exactly one revision identity and seven object rows.
- ✅ **Corruption is visible.** An object truncated after upload fails
  verification with its length named, publication stops, and no pointer
  appears. The same check fires on a local file whose length no longer matches
  the manifest - those bytes are never uploaded at all.
- ✅ **Auth errors stop rather than loop.** `InvalidAccessKeyId` produces one
  failed request per in-flight worker, no backoff, the revision parked `FAILED`
  with the reason, and the background publisher shut down. A 500 *is* retried,
  and then succeeds.
- ✅ **Multi-machine.** B ingests A's revision as `origin=synced` with the
  bucket recorded, running `sync-catalog` twice changes nothing, and a revision
  that is still uploading is invisible to B.
- ✅ **Clock skew.** A rig publishing with its clock a day behind writes a
  pointer that sorts *before* one B has already ingested; the full prefix
  listing still finds it. This is the case `StartAfter` would have skipped
  permanently and silently.

⬜ **Not yet done: a run against the real bucket.** Everything above is proven
against the double. What the double cannot prove is the provider's own
behaviour under our uploader - multipart on a 60 s 720p part, whether
`Metadata` survives a multipart completion on reg.ru, and real verification
bandwidth. Stage 0 answered the protocol questions with a hand-written script;
this is the same questions asked by the production code path, and it should be
run before Stage 4 is called done on the rig.

---

## Stage 5 — Retrieval API and bulk export

**Goal:** get recorded data back out, programmatically and from the control
panel.

FastAPI service (`data_retrieval_api/`), separate process from the capture server — it must not
contend with inference. Endpoints per §8 (`/health/live`, `/health/ready`,
experiments list with cursor pagination, experiment detail, parts, playback,
keypoints), with §8's status-code contract: 404 absent/not-visible, 409 bad
publication state, 422 invalid interval or oversized window, 503 temporary
archive failure. **Never** an apparently-successful empty result for an S3 error.

int64 nanoseconds and IDs serialize as decimal strings. Blocking work (boto3,
PyArrow, disk) goes in bounded worker threads, not async handlers.

Chunk selection queries only overlapping chunk indexes, caches decoded chunks by
content hash + revision under a byte budget, and coalesces concurrent downloads
of the same object. Never read every chunk for an experiment per request.

**Playback URLs:** presigned, TTL 15 min, signed against a browser-reachable
endpoint, ownership checked server-side — the API never accepts arbitrary
bucket/key. Credentials never reach JavaScript. Shape depends on Stage 0: direct
Range playback if it works, bounded streaming proxy (preserving Range/206/416
and disconnect cancellation, never buffering a whole video in RAM) if it doesn't.

**Bulk export — our addition, not in §8:**

```bash
python -m recorder export <experiment_id> --format parquet|csv --out <path>
```

Whole-session keypoints in one file. The 120 s API cap is correct for overlays
and wrong for analysis; this is the workflow the lab actually has.

### Retrieval from the panel — "S3 records" mode

The operator should not need a terminal to get a session back. The control
panel gets a fifth mode, **S3 records**, next to Idle / Camera / Video file /
Maintenance, that builds a retrieval request from what the catalog knows and
hands it to the API.

**It is a panel view, not a capture source.** Selecting it swaps the Source,
Detection and Camera frames for a Records frame; it never writes `SOURCE_MODE`,
never POSTs `/config`, and leaves whatever the server is doing alone - a
recording in progress keeps recording. Selecting any other mode swaps back with
the previous selection intact. The Apply / Save buttons do not apply to it and
are hidden rather than greyed.

**Where the choices come from: the local catalog, read-only.** The panel opens
`catalog.sqlite` and fills each field from what is actually there, so the user
picks from real values instead of typing ids:

| Field | Values from | Narrowed by |
| --- | --- | --- |
| Rig | `revisions.recorder_id` (distinct), plus "any" | - |
| Date range | min/max `revisions.started_at`; from/to date pickers clamped to it | rig |
| Subject | `experiments.subject_id` (distinct) | rig, dates |
| Experiment | `experiments.experiment_id`, newest first, with name and revision count | rig, dates, subject |
| Revision | `revisions.revision_id` for that experiment, labelled with `started_at`, duration and `archive_status` | experiment |
| Camera | `cameras.camera_id` for that revision, with width x height @ fps | revision |
| Analysis run | `analysis_runs.analysis_run_id`, with model name and `conf_threshold` | revision |
| Time window | from/to as `hh:mm:ss` offsets from the revision start, bounded by the first/last `video_parts` span; gaps from `revisions.gaps` drawn on a strip under the fields | revision, camera |
| Data | checkboxes: video / frames / keypoints - each disabled if that revision has no such objects | revision, camera |
| Format | parquet / csv (keypoints and frames); video is always the stored MP4 parts | data |

Each field narrows the ones below it, and changing a field clears only the
selections it invalidates (changing the time window does not reset the
camera). A field left at "any" does not narrow. Defaults: newest experiment,
its latest published revision, the only camera if there is one, the whole
revision as the window.

Before anything is requested the frame shows what the selection will cost,
computed from the catalog alone: the parts and chunks that overlap the window
(the same overlap query the API uses), their summed `size_bytes`, and how many
are already on local disk versus only in the bucket. This is where "you are
about to pull 14 GB of video" gets noticed.

**Which revisions are retrievable.** Listed, but not all selectable:

| `archive_status` | In the list | Retrievable |
| --- | --- | --- |
| `COMPLETE` | yes | yes - from the bucket, or local bytes if still present |
| `LOCAL_ONLY` | yes, marked *local* | yes, from local disk only; disabled with the reason if `local_dir` is gone |
| `PENDING` / `UPLOADING` | yes, marked *in progress* | no - "not published yet" |
| `INCOMPLETE` / `FAILED` | yes, marked | no - with `last_error` shown |

Hiding the unpublished ones would make a recording look lost while it is still
uploading; showing them as selectable would contradict the API's 409.

**The panel never talks to S3.** The panel container deliberately has no S3
credentials (see `docker-compose.yaml`), and that stays true. The request goes
to the Stage 5 API, which holds the credentials, re-validates the selection
against its own catalog, and writes the result to the export directory:

```
POST /exports   {experiment_id, revision_id, camera_id, analysis_run_id,
                 from_ns, to_ns, kinds: [...], format}
  -> 202 {export_id}
GET  /exports/{export_id}  -> {state, objects_done, objects_total,
                               bytes_done, bytes_total, path, error}
```

An export is a job, not a request held open: whole-session video does not fit
in an HTTP timeout. The panel polls it on its existing poll loop and shows
progress, then the output path; the §8 status codes surface verbatim as the
message (409 not published, 422 bad window, 503 archive unavailable) - never
as an empty result. One export runs at a time per API process by default, so a
retrieval cannot starve the publisher's uploads of bandwidth.

The job runs the same code as `python -m recorder export` (`recorder/export.py`),
extended with the window, camera and kind filters, so a panel export and a CLI
export of the same selection are byte-identical. Output lands in
`exports/{experiment_id}/{revision_id}/{camera_id}/` using the recording's own
file names (`vid_00000.mp4`, `keypoints_00000.parquet` or the single merged
`keypoints.{parquet,csv}`), plus an `export.json` recording the selection and the
sha256 of every file. Existing files with the right hash are skipped, so a
repeated or interrupted export resumes instead of downloading again.

**Freshness.** The catalog only knows other rigs' revisions after
`sync-catalog`. The Records frame has a *Refresh from bucket* button that calls
`POST /catalog/sync` on the API - again, the listing happens where the
credentials are - then re-reads the catalog.

The refresh reports its outcome explicitly; the user never has to infer it from
the lists changing:

| Moment | Records frame shows |
| --- | --- |
| running | button disabled, "refreshing from bucket..." |
| success, new data | "catalog updated 14:32 - 3 new revisions (rig-b: 2, rig-c: 1)", and the new revisions are marked *new* in the lists until the next refresh |
| success, nothing new | "catalog up to date, checked 14:32" |
| partial | "catalog updated 14:32 - 3 new, 1 manifest unreadable: <pointer key>" |
| failure | "refresh failed: <reason>" in red (API down, 503 bucket unreachable, auth error); the lists keep the previous catalog, and the last successful check time stays visible |

A sync is a job like an export, so a slow first sync does not hit an HTTP
timeout: `POST /catalog/sync` returns 202 and the panel polls
`GET /catalog/sync` for `{state, checked_at, added, skipped, errors}`.

"Last checked" is **not** `max(revisions.synced_at)`: that only moves when a
revision is added, so a successful sync that found nothing would look exactly
like one that never ran. The API records the time of every successful check in
a `catalog_syncs` table (`started_at`, `finished_at`, `added`, `errors`), and the
frame shows the latest successful one at all times.

**Reading the catalog safely.** The catalog is SQLite in WAL mode with the
server's publisher writing to it, so:

- the panel opens it `mode=ro` through `recorder/catalog.py`'s own models, so
  there is one schema definition, not a second copy of the column names in the
  panel; that adds `sqlalchemy` to `clients/Dockerfile.panel` (still no boto3);
- WAL readers need the `-wal`/`-shm` files beside the database, so the panel
  mounts the recordings **directory**, not the file. A read-only bind mount of
  a WAL database generally cannot be read (SQLite needs to create or update
  `-shm`) - confirm on the rig, but plan for it: the mount is read-write and the
  read-only guarantee is the connection mode; the panel writes nothing there;
- every query runs on a worker thread and hands results back through the
  panel's existing `_ui_q`, like the HTTP calls - a slow disk must not freeze
  the window;
- a missing catalog (fresh machine, `RECORD_DIR` elsewhere) shows "no catalog
  at <path>" with the path it looked at, not an empty list that looks like "no
  recordings".

**New wiring:**

| Where | What |
| --- | --- |
| `docker-compose.yaml` | `data_retrieval_api` service: `env_file: .env`, recordings mounted, `${EXPORT_DIR_HOST:-./exports}:/app/exports`, port 8001, no GPU. `panel`: recordings directory mount, `API_URL=http://data_retrieval_api:8001`, `PANEL_CATALOG_DB`. |
| `.env.example` | `EXPORT_DIR_HOST`, `API_PORT`, `EXPORT_CONCURRENCY=1` |
| `clients/panel.py` | `("s3", "S3 records")` in `MODES`; Records frame; catalog reader thread; export polling |
| `recorder/export.py` | window / camera / kind filters, `export.json`, resume by hash |
| `data_retrieval_api/` | `/exports`, `/exports/{id}`, `/catalog/sync` in addition to §8 |
| `docs/retrieve_experiment.md` | "Getting a recording back" - panel first, CLI second |

### What was delivered

| Where | Does |
| --- | --- |
| `recorder/retrieval.py` | the queries all three callers share: the panel's filter cascade (`options`), which revisions can be requested (`retrievability`), and `plan`, which finds the objects overlapping a window in SQL, says where each one comes from and what it costs, and raises the S8 error for anything it cannot fulfil. Also the chunk cache and the S8 keypoint window |
| `recorder/export.py` | fetch (local copy or bucket download, hashed before it gets its final name), merge, trim to the window, `export.json`; resumable by hash |
| `recorder/catalog.py` | `catalog_syncs` table; `Catalog(readonly=True)` over `mode=ro` |
| `s3_routines/publish.py` | `recorded_sync_catalog`: every sync, CLI or API, leaves a row with its outcome |
| `s3_routines/s3_store.py` | `download_to` (streamed, hashed, `.part` then rename), `get_verified`, `presign_get`, and `ObjectMissing` / `IntegrityError` split out of the transient errors |
| `recorder/cli.py` | `export` (with `--from/--to/--kinds/--format/--rig/--dry-run`); `sync-catalog` now recorded |
| `data_retrieval_api/` | the FastAPI service and its own slim image: S8 endpoints, `/exports`, `/catalog/sync` |
| `clients/records_view.py`, `clients/catalog_reader.py` | S3 records mode (`RecordsView`), refresh messages, export progress; read-only catalog access (split out of `panel.py`) |
| compose / `.env.example` | `data_retrieval_api` service (code in `data_retrieval_api/`); the panel gets the recordings directory, `API_URL` and `PANEL_CATALOG_DB`, still no `env_file` |

`recorder/__init__.py` now imports lazily, so `import recorder.retrieval`
does not pull in numpy and PyAV. The panel image has neither.

### Divergences from the outline above

| Planned | Built | Why |
| --- | --- | --- |
| `INCOMPLETE` not requestable | a **published** `INCOMPLETE` revision is requestable, and marked *incomplete* | S7 says published INCOMPLETE revisions are viewable, and an interrupted recording is exactly what someone needs back. What cannot be requested is what is not published: `PENDING`, `UPLOADING`, `FAILED`. |
| estimate == "bytes the export actually writes" | estimate == **bytes transferred** | The window selects whole objects. Tables are then trimmed and merged, so the files written are smaller than what was fetched, and no estimate made before reading the rows could know by how much. What you are about to pull from the bucket is the number worth warning about, and that one is exact: the test compares it with the bytes the fake bucket served. |
| `exports/{experiment}/{revision}/{camera}/` | `exports/{experiment}/{rig}/{revision}/{camera}[_{from}-{to}]/` | Two rigs can have the same revision id, so the rig is part of the path. The window suffix means two different windows of one recording never overwrite each other's merged tables. |
| per-part `keypoints_00000.parquet` or merged | always merged `keypoints.{parquet,csv}` / `frames.{parquet,csv}`; video parts kept per part | One file per session is the analysis workflow. Video cannot be merged or trimmed without re-encoding. |
| (not planned) | retrieval reads `S3_BUCKET` whatever `LOAD_RECORDS_TO_S3` says | A rig that never uploads can still fetch what the others published. |
| (not planned) | the same revision id on two rigs, with no rig given → `422` | Answering from whichever row came first would silently return another rig's experiment. |
| (not planned) | a catalogued object missing from the bucket, or with changed bytes → `500 archive inconsistent` | S8 lists no code for it. It is not a temporary 503 (retrying will not bring the bytes back) and it must never look like an empty interval. |
| (not planned) | export jobs are kept in memory | An API restart forgets the job list, but not the files. Resubmitting resumes by hash. |
| `GET /` static GUI | not built | That is Stage 6, served by its own `archive_web` service. |

### Exit criteria

`tests/test_stage5.py` (97 checks) exercises the retrieval queries, export,
CLI and API against the two-rig world in `tests/stage5_world.py`: real
Parquet chunks and an in-memory bucket. `tests/test_stage5_panel.py`
(48 checks, three consecutive clean runs) drives the real panel headlessly
against the real API, served by uvicorn over HTTP. Both images were also built and run: the panel image reads
a catalog read-only without boto3 or numpy present, and the `data_retrieval_api` image served
`/health/*` and completed a bucket export on Linux.

- ✅ **A 30 s keypoint request touches only overlapping chunks; caps and caching
  hold.** A 65–95 s request fetches exactly `keypoints_00001.parquet`. A repeat
  is served from the cache with no fetch. A 50–80 s window fetches only the
  uncached neighbour. More than 120 s, or more than `KEYPOINTS_MAX_ROWS` rows, is
  a 422, never a truncated answer. Four concurrent requests for one chunk cause
  one download. A bucket outage is a 503 with `Retry-After`, not an empty 200.
- ✅ **Opening an experiment does not download every video part.** Experiment
  detail, the parts list and the experiment listing make zero bucket calls.
- ✅ **HTTP 206 confirmed on the playback path.** Stage 0 confirmed a presigned
  URL plus `Range` returns 206 on reg.ru. The API signs only parts it has
  checked belong to that revision (tested: a part from another revision is a
  404). Closed in Stage 6: a URL signed by this code for an archived part
  returned 206 and played and seeked in Chrome from another origin.
- ✅ **Panel, fields.** Rig × subject in the panel, and rig × date range ×
  subject × experiment in `options()`, all compared with a direct SQLite query:
  the panel offers exactly what is present. `UPLOADING`, `FAILED` and a
  `LOCAL_ONLY` revision with its folder gone are listed with their reason, and
  *Request* stays disabled for them.
- ✅ **Panel, while recording.** With the server reporting a recording, switching
  to S3 records and back posted nothing and left `.env` byte-identical. The
  server's mode arriving on the poll does not switch the view back. Catalog
  reads ran from three threads while another connection wrote, with no errors.
  This found a real crash: the read-only engine was on SQLAlchemy's
  single-thread pool, and disposing it while another thread was mid-query
  segfaulted. It is now a `QueuePool`, opened once.
- ✅ **Panel, estimate** (reworded; see divergences). The panel's estimate, the
  plan, and the bytes the bucket served all equal 76 310 bytes, for a 00:00:30–00:01:30
  window across two 60 s parts.
- ✅ **Panel, errors.** Unpublished revisions cannot be requested. A 503
  mid-export shows `export failed (503) ... run it again to resume`, and the
  rerun skips the part that had arrived. A window outside the recording shows
  the 422 text. A missing catalog shows `no catalog at <path>`.
- ✅ **Panel, refresh feedback.** New data, nothing new, an unreadable manifest,
  a bucket failure and the API being down each give their own message.
  "Checked" advances on the no-op refresh, and stays at the last successful
  check after the failure. This found a second bug: the catalog reload that
  follows every refresh replaced the outcome with the idle "last checked" line
  a moment later, so the operator would never have seen it. The outcome now
  stays until the next refresh.
- ✅ **Panel, credentials.** `docker compose config` lists `API_URL`, `DISPLAY`,
  `PANEL_CATALOG_DB` and `SERVER_URL` for the panel, and nothing else. A panel
  that has loaded the catalog has no boto3 or botocore in `sys.modules`, in the
  container as well as natively.
- ✅ **Parity.** An API export and a `python -m recorder export` of the same
  selection produce byte-identical `export.json` files (it carries no
  timestamp), and so identical file hashes.

**Read-only mount, partly confirmed.** A catalog with no `-wal`/`-shm` files
beside it was readable through a `:ro` mount. The case the read-write mount
exists for is a live writer holding a WAL, and that was not reproduced across
the Docker Desktop bind mount here. The mount stays read-write, and the
read-only guarantee is the connection mode.

---

## Stage 6 — Archive web UI: browse, retrieve, play back

**Goal:** one browser page that does everything the panel's S3 records mode
does today — pick a recording from the catalog, see what it costs, export it,
refresh from the bucket — and adds what the panel cannot: **playing a recording
back with its keypoints drawn over the video**, from any machine on the lab
network, without Python installed.

**Re-decided after Stage 5.** The old split (6a Python playback client, 6b
browser GUI "only if someone else needs it") is replaced by this single stage.
Stage 5 already built most of what §9 needs on the server side (presigned
playback with an ownership check, bounded keypoint windows, parts with
offsets), so the browser is no longer "the same effort as Stages 1–3". It is
also the only way to get retrieval off the rig's desktop. 6a is dropped: a
second viewer to maintain for no reader the web page does not already serve.

### Shape

```
 browser ──── http://<host>:8002 ────► archive_web  (nginx: static files + reverse proxy)
    │                                      │  /            -> index.html, app.js, style.css
    │                                      │  /api/, /exports, /catalog  -> data_retrieval_api:8001
    │                                      │
    │                                 data_retrieval_api  (unchanged role: catalog, S3 creds,
    │                                      │               export jobs, keypoint windows, signing)
    │                                      │
    └── <video src=presigned URL> ─────────┴──► bucket (s3.regru.cloud), Range/206, no credentials
```

| Decision | Choice | Why |
| --- | --- | --- |
| Where the page is served | new `archive_web` service: stock `nginx:alpine` with the static files and a `proxy_pass` to the API | One origin for the page and the API, so **no CORS on the API at all**. The API process stays a data service: no static routes, no templating. nginx already handles `Range`/206 and streaming correctly for the local-video path. |
| Why not serve it from FastAPI | kept as the fallback if a second container is unwanted (`StaticFiles` at `/`) | Equivalent for one user. nginx is chosen because the local-video proxy below must stream multi-GB files with `Range` and disconnect handling, which nginx does by default and uvicorn needs care for. |
| Framework | none: plain ES modules, `index.html` + `app.js` + `style.css` (§9) | No build step, nothing to install on the rig, the files are the deployment. |
| Catalog access | **only through the API** | The browser cannot open SQLite, and the panel's direct read-only catalog access is exactly what caused the WAL/Windows `disk I/O error`. With the API as the only reader and writer, both problems disappear. |
| Credentials | unchanged: only `data_retrieval_api` has them; nginx and JavaScript never do | §8. The page gets presigned URLs and nothing else. |

### Panel features and where they go

Parity is the first deliverable: the web UI must replace the panel's S3
records mode completely before playback work starts.

| Panel S3 records mode today | How it works in the panel | Web UI equivalent | Needs from the API |
| --- | --- | --- | --- |
| Filter cascade: rig, dates, subject, experiment, revision | `retrieval.options()` in-process over a catalog snapshot | same cascade in the left sidebar; each select narrows the ones below, keeps still-valid choices | **new** `GET /api/v1/catalog/options` |
| Revision labels: started, duration, status marker, *new* | snapshot rows + `added_revisions` of the last sync | same labels; *new* badge | options response carries `marker`, `reason`, `new` |
| Camera, analysis run, time window, kinds, format | `revision_options()` in-process | same controls; window as `hh:mm:ss` inputs plus a draggable range on the timeline | extend `GET /api/v1/experiments/{id}` to describe **any** named revision, including unretrievable ones with their reason |
| Gap / coverage strip | `draw_strip` on a Tk canvas | the timeline under the player (one component, used for both the export window and seeking) | parts + gaps (exists) |
| Estimate before requesting | `retrieval.plan()` in-process | same text, same numbers, debounced | **new** `POST /exports/estimate` (the plan, no job) |
| Request export, progress, output path | `POST /exports`, poll `GET /exports/{id}` | same, plus an exports list | exists; list gains `created_at` ordering (exists) |
| Getting the files | a host path, readable only on the rig | a **download link per file** as well as the rig path | **new** `GET /exports/{id}/files/{name}` |
| Refresh from bucket and its five outcome messages | `POST /catalog/sync`, poll `GET /catalog/sync`, `refresh_message()` | same messages, same colours; port `refresh_message` to JS with the same test cases | exists |
| Missing catalog / API down | `no catalog at <path>` / `API unreachable` | banner with the same text; the rest of the page disabled, not empty | `/health/ready` (exists) |

### API changes (`data_retrieval_api/`)

| Endpoint | Change | Notes |
| --- | --- | --- |
| `GET /api/v1/catalog/options?recorder_id&date_from&date_to&subject_id&experiment_id` | **new** | `rt.options()` over `load_snapshot()`, plus `sync` status and the `new` flag. `local_dir` is never sent. The snapshot is cached briefly and invalidated when a sync finishes, so moving a dropdown does not re-read the catalog per keystroke. |
| `GET /api/v1/experiments/{id}?revision_id&recorder_id` | **extended** | For a named revision, return cameras, analysis runs, kinds, coverage and parts even when it is not retrievable, with `retrievable: false` and `reason`, so the page can show why *Request* is disabled. Today an unretrievable named revision is a 409 and the page would learn nothing else about it. |
| `POST /exports/estimate` | **new** | `rt.plan()` + `describe_estimate()` for an `ExportRequest` body; same 404/409/422 as `POST /exports`. Also what the panel used to compute locally. |
| `GET /exports/{id}/files` and `GET /exports/{id}/files/{name}` | **new** | Lists and serves only the files named in that export's `export.json`: never a path from the request, so no traversal. Streamed with `Range`, `Content-Disposition: attachment`. Works only while the job is known or `export.json` exists on disk. |
| `GET /api/v1/experiments/{id}/parts` | **fix** `playable` | Today `playable` is `source == "bucket"`, and `plan()` prefers a local copy, so a part that is in the bucket **and** still on disk is reported unplayable. Report `playable` and `playback_sources: ["bucket", "local"]` from what exists, independent of the export preference. |
| `GET /api/v1/experiments/{id}/parts/{part_id}/playback` | **extended** | Returns `{source: "bucket", url, expires_at}` as today, or, for a `LOCAL_ONLY` revision whose files are present, `{source: "local", url: "/api/v1/experiments/{id}/parts/{part_id}/video", expires_at: null}`. Bucket first when both exist, so the rig's disk is not the default path for remote viewers. |
| `GET /api/v1/experiments/{id}/parts/{part_id}/video` | **new** | Streams the local MP4 with `Range`/206/416, after the same ownership check as `playback`. Never reads a whole part into memory, stops on client disconnect. This is the §8 streaming proxy, scoped to local files only: bucket video still goes browser → bucket directly. |
| `GET /api/v1/experiments/{id}/keypoints` | **extended** | Add `skeleton` (edge list) and `default_vis_min` next to `keypoint_names`, so the page does not hard-code the rat model. Frames keep their current shape. |
| `POST` endpoints | **hardened** | Reject any body that is not `application/json` (415). With the page and API on one origin that is what stops a plain cross-site form post from starting exports or syncs. |

**The skeleton moves to data.** Today the edge list exists only as
`SKELETON` in `clients/gui.py`. Store it with the analysis run
(`analysis_runs.skeleton`, JSON, written from the same constant moved to
`shared/`), recorded in the manifest's analysis block for new recordings. Older
revisions without it fall back to the constant, labelled "skeleton from current
model definition".

### The page

```
┌──────────────────┬──────────────────────────────────────────────────────┐
│ Archive          │  openfield-7 · rig-a · revision_3 · cam0 · COMPLETE  │
│ [Refresh bucket] │ ┌──────────────────────────────────────────────────┐ │
│ catalog updated… │ │               <video> + <canvas> overlay          │ │
│                  │ └──────────────────────────────────────────────────┘ │
│ Rig      [any v] │  ▶ 00:03:12.480 / 00:41:07   rate [1x v]  vis ─●──   │
│ From/To  [..][..]│  ███████░░░██████████████░████████████  timeline     │
│ Subject  [any v] │   parts, gaps (hatched), export window (bracket)     │
│ Experiment list  │  status: playing part 3 · keypoints ok               │
│  (paginated)     ├──────────────────────────────────────────────────────┤
│ Revision [.. v]  │ Export: kinds [x]video [x]keypoints [ ]frames         │
│ Camera   [.. v]  │ window [00:03:00]-[00:05:00]  format [parquet v]      │
│ Analysis [.. v]  │ ≈ 2 parts, 14.2 MB (1 local, 1 bucket)   [Request]    │
│                  │ Exports: #a41f done · 3 files ↓  #9c02 running 41%    │
└──────────────────┴──────────────────────────────────────────────────────┘
```

Selection lives in the URL fragment
(`#exp=…&rev=…&rig=…&cam=…&run=…&t=192.48`), so a link reproduces the exact
view and position.

| Module (`archive_web/static/js/`) | Responsibility | Pure, testable without a browser |
| --- | --- | --- |
| `api.js` | fetch wrapper: JSON, `AbortController`, int64 strings kept as strings, S8 status → typed error with the server's `detail` | — |
| `catalog.js` | sidebar cascade, experiment list pagination, sync button and messages | `refreshMessage()` |
| `timeline.js` | part index, binary search time → part, gaps, export window bracket | `partAt()`, `gapAt()` |
| `player.js` | `<video>` part switching, seek, URL expiry refresh, rVFC loop, states | — |
| `keypoints.js` | 30 s window cache, prefetch, frame lookup by media time | `windowFor()`, `frameAt()` |
| `overlay.js` | canvas sizing, letterbox math, drawing points, skeleton and labels | `videoRect()`, `toCanvas()` |
| `exports.js` | estimate, request, job list polling, download links | — |
| `state.js` | selection, URL fragment, **generation token** | `encode()`/`decode()` |

### Playback model

Per §9, made concrete against what Stage 5 stores:

- **Time bases.** Global position is experiment time in seconds, derived from
  the parts' `start_ns` strings (`BigInt` for arithmetic, `Number` seconds only
  for display and `currentTime`). Keypoint frames carry `part_id` and
  `part_time_s` (`video_time_ns`, the PTS inside that part). Frames are looked
  up by **(part, PTS)**, never by experiment time, so a part with a late first
  frame still lines up.
- **Seek.** `partAt(t)` is a binary search over part start times. Inside a
  declared gap, show a *gap* state with the gap's bounds and a *jump to next
  part* action; never hold the last frame. Otherwise set the part's URL (reuse
  it if it is already loaded), wait for `loadedmetadata`, and set
  `currentTime = t - part_offset_s`. On `ended`, load the next part: a short
  pause at each ~60 s boundary is accepted and documented, as §9 allows.
- **Generation token.** Every selection change and every seek increments a
  counter. Every async result (playback URL, keypoint window, metadata event)
  checks the counter it started with and is dropped if it is stale. In-flight
  fetches are also aborted, but the token is what makes a late response
  harmless.
- **Overlay sync.** `video.requestVideoFrameCallback((now, meta) => …)` and
  `meta.mediaTime` pick the frame: exact match on the part's PTS within
  **1 ms**. No match means *no keypoints for this frame* and the canvas is
  cleared. It never draws the nearest row from further away, and never draws
  across a gap. Paused seeks draw on `seeked` plus the next frame callback.
  Where rVFC is missing, fall back to `currentTime` on `timeupdate` with a
  visible "reduced precision" note.
- **Keypoint windows.** Fetch the 30 s window containing the target, aligned
  to 30 s boundaries so neighbouring seeks share it, and prefetch the next one
  when playback passes 2/3 of the current. Keep at most 4 windows in memory.
  Video and keypoint requests start concurrently. A window being loaded shows
  *loading keypoints*; the old overlay is cleared at once, not left in place.
- **Playback URL expiry.** Refresh a presigned URL when it is within 60 s of
  `expires_at`, or when the element errors after it has expired. Restore
  `currentTime` and the paused/playing state. The generation token still
  applies.
- **States shown**, each with a retry where it makes sense: loading video,
  loading keypoints, gap, no detection (`status == "no_detection"`: frame
  analysed, nothing found), missing result (`missing_result`: never analysed),
  incomplete revision (banner, from `archive_status == INCOMPLETE` and
  `revision.gaps`), part not published, bucket unavailable (503, honour
  `Retry-After`), URL expired.

### Overlay

- Canvas sized to the element's CSS box × `devicePixelRatio`, and resized with
  a `ResizeObserver`, not on window resize alone.
- **Letterbox math.** The drawn video rectangle is the element box fitted to
  `videoWidth : videoHeight` (`object-fit: contain`). Map points with
  `rect.x + x * rect.w / source_width`, `source_width/height` from the keypoints
  response. Coordinates are original-image pixels (`parquet_io`: top-left
  origin, x right, y down), and the encoder does not rescale today. If a part's
  `videoWidth` ever differs from `source_width`, show a warning rather than
  guessing a transform.
- Points below the **visibility slider** (default `default_vis_min`) are not
  drawn, and a skeleton edge is drawn only when both ends are above it: the
  same rule as `clients/gui.py`, so the two viewers agree. Toggles: labels,
  skeleton, all tracks versus the judged track. No bounding box: detection
  boxes are not recorded (only keypoints), and the page does not pretend
  otherwise.
- Missing observations are never interpolated.

### Exposure and security

- **localhost by default.** `archive_web` publishes `127.0.0.1:${ARCHIVE_WEB_PORT:-8002}:80`.
  `data_retrieval_api` stops publishing `8001` on all interfaces and binds it to
  `127.0.0.1` too; the panel and nginx reach it on the compose network. Opening
  the UI to the lab network is a deliberate `.env` change (`ARCHIVE_WEB_BIND=0.0.0.0`),
  documented with the warning from `storage_protocol.md`: the UI is
  **unauthenticated**, anyone who can reach it can read every recording and
  start exports. Authentication and per-experiment authorization are out of
  scope for this stage, and the docs must not call a network-exposed instance
  safe.
- **Remote viewers and presigned URLs.** URLs are signed against
  `S3_PUBLIC_ENDPOINT_URL` (already supported). The viewer's browser fetches
  video from the bucket itself, so it needs internet access to
  `s3.regru.cloud`, not just access to the rig.
- **Content Security Policy** from nginx: `default-src 'self'`,
  `media-src 'self' https://<bucket endpoint>`, no inline script. Presigned
  URLs travel only in `/playback` response bodies, which nginx does not log
  (and must not be configured to), and the browser takes them straight to the
  bucket. The API already redacts them from its own logs.
- Downloads and local video are served only for objects the API resolved
  itself (export manifest entries, owned parts), never for a path or key taken
  from the request.

### Bucket CORS — re-decided: not required

Stage 0 marked the missing CORS rule as the blocker for this stage. With this
design it is not:

- a `<video src>` pointing at a presigned URL is a plain media load. Without a
  `crossorigin` attribute, the browser does not send a CORS preflight or
  require `Access-Control-Allow-Origin`, and `Range` requests for seeking are
  made by the media stack, not by page JavaScript;
- the overlay is drawn on a separate canvas stacked over the video. The page
  never draws video pixels into the canvas (`drawImage(video)`), never reads
  response headers with `fetch`, and uses no MSE/HLS, so the canvas is never
  "tainted" and nothing needs CORS exposure.

**Rule for the implementation:** no `crossorigin` on the element, no
`drawImage(video)`, no `fetch()` of bucket URLs. Any later feature that needs
one of those (frame snapshots, MSE gapless playback) brings the CORS rule back,
added with `scratch/s3_cors.py` so the reg.ru console rule is preserved.
Confirm this in the spike below before relying on it.

### The panel after Stage 6

Once the web UI passes the parity criteria below, S3 records mode leaves the
panel. The panel goes back to the four capture modes, with an **Archive…**
button that opens `http://localhost:${ARCHIVE_WEB_PORT}` in the default browser.

| Removed | Consequence |
| --- | --- |
| `clients/records_view.py`, `clients/catalog_reader.py`, `RECORDS_MODE` / `"s3"` in `MODES`, `API_URL` / `PANEL_CATALOG_DB` in `panel_settings.py` | panel back to capture control only |
| `sqlalchemy` and `recorder/` in `clients/Dockerfile.panel` | smaller image, no catalog code in a client |
| `panel`: recordings mount, `API_URL`, `PANEL_CATALOG_DB`, `depends_on: data_retrieval_api` | the panel container touches no archive data |
| `tests/test_stage5_panel.py` | replaced by the web tests; its 48 checks are the checklist the web tests must cover |
| `CATALOG_JOURNAL_MODE=DELETE` in `docker-compose.windows.yaml` | no longer needed: nothing outside a container opens the catalog. The setting stays, for running the CLI natively beside the containers. |

Removal is a separate commit after the parity tests pass, so it can be held
back if the web UI is not ready to replace the panel on a given rig.

### Spike first (half a day, before any UI code)

1. A static page served from nginx plays a real presigned part from
   `s3.regru.cloud` with seeking, **with the bucket's CORS config unchanged**,
   in Chrome and Firefox. Confirms the CORS re-decision.
2. On that part, `requestVideoFrameCallback`'s `mediaTime` equals the stored
   `video_time_ns` of the displayed frame within 1 ms, over a few hundred
   frames. The parts are variable-frame-rate with host timestamps, and this is
   the assumption the overlay stands on. If it fails, the fallback is to look up
   by nearest PTS within half the median frame interval, with a visible
   precision note.
3. Published parts are faststart H.264 `yuv420p` (the remux in `encoding.py`);
   confirm that both `libx264` and `h264_nvenc` output starts playing without
   reading to the end of the file (a few Range requests, not a full download).
4. nginx → uvicorn local-video path: 206 on a mid-file range, 416 past the end,
   and the transfer stops when the tab closes.

### Files touched

| Where | What |
| --- | --- |
| `archive_web/` (new) | `Dockerfile` (`nginx:alpine`), `nginx.conf` (static, proxy, CSP, log format), `static/index.html`, `static/style.css`, `static/js/*.js` |
| `data_retrieval_api/app.py` | `/api/v1/catalog/options`, `/exports/estimate`, `/exports/{id}/files[/{name}]`, `/parts/{id}/video`; extended experiment detail, parts, playback, keypoints; JSON-only POSTs |
| `recorder/retrieval.py` | revision detail for unretrievable revisions, playable sources per part, snapshot cache hook |
| `recorder/catalog.py`, `recorder/manifest.py` | `analysis_runs.skeleton` (schema version bump, back-filled as null) |
| `shared/skeleton.py` (new) | the edge list, used by `clients/gui.py` and the recorder |
| `docker-compose.yaml` | `archive_web` service; `data_retrieval_api` port bound to localhost; panel wiring removed (after parity) |
| `docker-compose.windows.yaml` | `archive_web` needs nothing Windows-specific; drop the catalog override (after parity) |
| `.env.example` | `ARCHIVE_WEB_PORT=8002`, `ARCHIVE_WEB_BIND=127.0.0.1`, `KEYPOINT_WINDOW_S=30`, `PLAYBACK_URL_REFRESH_S=60` |
| `clients/panel*.py`, `clients/Dockerfile.panel` | S3 records mode removed, *Archive…* button (after parity) |
| `docs/retrieve_experiment.md` | rewritten web-first: open the page, browse, play, export; CLI and HTTP API after |
| `tests/test_stage6_api.py` (new) | new and changed endpoints against `stage5_world` |
| `tests/web/` (new) | `node --test` for the pure JS modules; a Playwright run for the browser checks, optional and skipped when not installed |

### What was delivered

| Where | Does |
| --- | --- |
| `data_retrieval_api/static/` | the page: `index.html`, `style.css`, `js/` (`api`, `state`, `format`, `timeline`, `keypoints`, `overlay`, `player`, `catalog`, `exports`, `app`), served by the API at `/`; `app.py` adds the CSP (`media-src` derived from the S3 endpoint), `nosniff`, `no-referrer` |
| `data_retrieval_api/app.py` | `/api/v1/catalog/options` (cached snapshot, dropped when a sync ends), `/api/v1/experiments/{id}/revision`, `/exports/estimate`, `/exports/{id}/files[/{name}]`, `/parts/{id}/video` (Range); parts report `playback_sources` and timing; playback returns bucket or local; keypoints carry `skeleton`, `skeleton_source`, `default_vis_min`, `timing_unverified_parts`; JSON-only POSTs (415); `ARCHIVE_WEB_STATIC` serves the page natively |
| `recorder/retrieval.py` | `revision_detail`, `part_for_playback` (ownership), `playback_sources`, `local_copy`, `skeleton_for`, `part_timing`, `probe_offsets`; keypoint `part_time_s` in each file's media time |
| `recorder/chunks.py`, `recorder.py`, `recover.py`, `encoding.py`, `journal.py`, `manifest.py` | **the timing fix** (see divergences): every finished part's decoded timestamps are reconciled with the journal's; the constant encoder shift is stored per part and applied to `video_pts` / `video_time_ns` in its chunks; the manifest records `presentation_offset_ns` / `presentation_offset_applied` |
| `recorder/catalog.py` | `analysis_runs.skeleton`; `video_parts.presentation_offset_ns` / `presentation_offset_applied`; additive columns are added to an existing catalog on open |
| `recorder/cli.py` | `probe-offsets`: measures the shift of parts recorded before the fix, from disk or a signed URL, catalog only |
| `shared/skeleton.py` | the edge list, now used by the gui, recorded by the server, and the archive's fallback |
| `clients/` | S3 records mode removed (`records_view.py`, `catalog_reader.py` deleted, no SQLAlchemy or recorder in the panel image); **Open archive...** in the State frame (since removed: it opened a URL and nothing else) |
| compose | page and API on one port, `127.0.0.1:${API_PORT:-8001}`; the panel loses its recordings mount and API variables; the Windows override no longer needs `CATALOG_JOURNAL_MODE` |
| tests | `test_stage6_api.py` (53 checks), `test_stage6_timing.py` (24), `tests/web/archive.test.mjs` (23, Node), `stage6_demo.py` (a playable world with the frame number painted into the video); `test_stage5_panel.py` retired with the mode it tested |

### Divergences from the outline above

| Planned | Built | Why |
| --- | --- | --- |
| extend `GET /api/v1/experiments/{id}` to describe unretrievable revisions | new `GET .../revision` | The S8 detail endpoint's 409 for a named unpublished revision is a Stage 5 contract with its own test; the page's need is a different question, so it got its own route. |
| spike item 2: mediaTime matches `video_time_ns` within 1 ms, else fall back to nearest PTS | **it did not match**, and the cause was in the recorder, so the recorder was fixed | With the default x264 preset (veryfast, B-frames) libx264 shifts every timestamp in a part by its reorder delay, 0.10 to 0.15 s and different per part under a variable frame rate. Files presented frame N one or two frames later than the Parquet said. Muxer flags (`negative_cts_offsets`, `avoid_negative_ts`) do not remove it. The recorder now measures the shift against the decoded file and writes the tables in presentation time (S6's "reconcile the stored mapping with actual presentation timestamps"). Archived parts cannot be rewritten, so `probe-offsets` puts their shift in the catalog and the API applies it. A nearest-PTS fallback would have hidden a systematic lag, not fixed it. |
| `currentTime` fallback "with a visible note" | kept, and it is **not exact with B-frames** | A paused seek to a frame's exact PTS can still present the previous frame. The overlay is exact only from `requestVideoFrameCallback`, which does fire for paused seeks in a visible tab; the fallback is used when it does not come (background tab, old browser) and says "reduced precision". |
| `ARCHIVE_WEB_BIND` for the page only | `API_BIND` for page and API | The API had been published on all interfaces since Stage 5, and after the merge below they are one port. |
| new `archive_web` service: nginx with the static files and a proxy to the API | **built, then merged into `data_retrieval_api`**: the API serves the page at `/` and sets the security headers itself | The split isolated nothing: nginx forwarded every API route, so exposing the page exposed the API, and the API held the credentials either way. What it cost was a second image, proxy configuration (Docker's resolver, buffering) and a second port. Same origin, same CSP, same checks; the one thing lost is restarting the page without restarting the API (whose export jobs live in memory). If the archive is opened beyond a trusted network, TLS and a login belong in a reverse proxy in front again. |
| (not planned) | a seek watchdog: a seek that has not landed in 8 s re-signs its URL once | An expired signed URL's 403 is an opaque cross-origin response; Chrome blocks it (ORB) and the media element retries silently instead of firing `error`. Proactive renewal avoids it normally; the watchdog covers a tab that was in the background when the link expired (timers there run once a minute). |
| (not planned) | the video element is `muted` | Recordings have no audio, and an unmuted element may not start playing without a click, which the automatic switch to the next part needs. |
| (not planned) | during a gap the video element is hidden | Otherwise the last frame before the gap stays on screen as if it were current. |
| Firefox in the spike | Chrome only | Firefox is not available on this machine. |

### Exit criteria

Verified with `tests/stage6_demo.py`: real recordings made by the real recorder
(PyAV, libx264 veryfast with B-frames) of a white dot moving on a Lissajous path,
keypoints on the dot, the frame number painted into the pixels, capture jitter of
±20 ms, and known no-detection, no-result and low-confidence stretches. One
recording sits behind a fake bucket on another origin with URLs that really
expire (403); one is local-only. Browser checks ran in Chrome (the Claude
desktop browser pane), natively and through the `archive_web` nginx container (since merged into the API). A page
script compared the frame id the overlay drew with the id decoded from the
video's pixels.

**Parity (gate before removing the panel mode):** met; the mode is removed.

- ✅ `/api/v1/catalog/options` equals a direct SQLite query for all 36 rig ×
  subject × date-range combinations, and equals `rt.options()` for revisions.
- ✅ Estimate == `plan()` == bytes the fake bucket served == the job's
  `bytes_done`, and the estimate makes zero bucket calls. (The 76 310-byte
  number belonged to the panel test's selection; this suite checks the same
  equality on its own window.)
- ✅ An export from the page completed, each of its files downloaded with a
  matching sha256, as an attachment. Traversal, other formats and absolute
  names are 404; an unfinished job is 409. Byte parity with the CLI is the
  Stage 5 check on the same `run_export`.
- ✅ Unretrievable revisions are listed with reason and marker; `/revision`
  returns their detail with `retrievable: false`; the page disables *Request*.
- ✅ Refresh messages are the panel's `refresh_message`, ported line for line,
  with a unit test per outcome; a real refresh from the page showed
  `catalog up to date, checked 16:53`, and the idle "last bucket check" line
  does not replace an outcome.
- ✅ Form, text/plain, multipart and bodyless POSTs are 415 on every POST route,
  through nginx as well.

**Playback:**

- ✅ **Happy path.** Both recordings play from bucket and local sources;
  playing across a part boundary loads the next part and keeps playing
  (0.9 s including the switch).
- ✅ **Seek and boundaries.** 38 seeks, including 10, 59.9, 60.0, 60.1 s and 20
  random ones, all selected the right part. With frame callbacks (visible tab)
  the overlay's frame equalled the painted frame every time, B-frames included;
  during playback 4 of 4 callbacks matched exactly (the pane rendered briefly).
  Without them (hidden tab) the fallback was off by one frame on 7 of 38 seeks,
  and said so.
- ✅ **Gaps** (a declared gap simulated by marking a part as having no video):
  seeking in shows the interval, the reason and *Jump to*, the video is hidden,
  and playing into it stops there.
- ✅ **Missing detections.** `no_detection` and `missing_result` frames leave a
  blank canvas with different labels; a tail below the floor drops the point and
  its line (7 of 8); unit tests pin that null/NaN coordinates never draw.
- ✅ **Race.** 20 seeks and 5 experiment switches in 3 s: only the final
  selection was on screen, overlay frame == painted frame, 8 stale results
  dropped.
- ✅ **URL expiry.** With a 40 s TTL the link was renewed in place, keeping the
  position. A link left to expire, then seeked, recovered through the watchdog
  (re-signed, landed at 115 s, frame 1725).
- ✅ **Letterboxing.** Pillarboxed 1700×520 at devicePixelRatio 1.5 and a
  375–560 px wide phone layout at 2: the nose point on the dot (screenshot, and
  canvas alpha at the computed position), no horizontal scroll.
- ✅ **Local-only.** Plays through `/parts/{id}/video` with 206, a mid-file
  range byte-identical to the file, 416 past the end, through nginx; another
  revision's part is 404.
- ✅ **Delivery.** Opening an experiment makes one ranged request for part 0
  only (the first frame), not "no video bytes" as written above: showing the
  first frame is worth one part's header. Seeking to 125 s makes ranged requests
  for part 2 only. **Real bucket:** a URL signed by `ObjectStore.presign_get`
  for an archived part returned 206 to a ranged GET, and a page on another
  origin loaded it in a plain `<video>`, seeked to the end and played, with the
  bucket's CORS configuration untouched. That also closes the Stage 5 item.
- ⬜ **Performance.** Measured only on this machine through nginx with local
  files: 0.10 s from choosing a recording to the first part seeked and 0.12 s to
  keypoints ready; random seeks 6–170 ms (warm windows 6–65 ms). Not yet
  measured against the real bucket over the rig's network, which is what §10's
  targets are about.
- ✅ **Exposure.** `docker compose config` publishes 8001 (page and API) on
  127.0.0.1; `.env.example`, compose comments and the docs state there is no
  login.

**Also verified:** the CSP (`media-src` the reg.ru endpoint and its
subdomains) caused no violations; the panel image imports without SQLAlchemy or
the recorder, and `test_perms` passes in it; the server and gui images load
`shared/skeleton.py`.

---

## Cross-cutting

**Secrets.** Unchanged from current practice: `.env` is git-ignored,
`.env.example` ships blank secret fields, no endpoint or credential is ever
committed. Redact presigned query strings and secrets from logs.
(`win_dry_run.ps1` is git-ignored because it holds real S3 keys — keep it that
way.)

**Layout.** New code follows the existing per-service convention (`server/`,
`clients/`, `maintenance/`, `shared/`): add `recorder/`, `s3_routines/`, at Stage 5
`data_retrieval_api/` (which also serves the Stage 6 page).
Anything used by more than one service goes in `shared/`.

**Config.** All new settings land in `.env.example` with comments, matching the
existing style. `RECORDER_ID` (required — which machine this is), spool path and
limits, encoding settings, upload retries/concurrency, retention, chunk sizes,
result grace, cache budgets, API limits. Never disable TLS verification as the
normal answer to a custom endpoint.

**Three machines share one bucket.** All three use the same bucket and
credentials, so object keys must never collide: every key carries a UUID and a
content hash, which guarantees it. `RECORDER_ID` is required at startup rather
than defaulted, so no experiment is ever attributed to an unknown machine.

**Observability** (§11) from Stage 3 onward: capture acceptance, rejected/gap
counts, encoder throughput, queue bytes, spool usage and free space, checkpoint
age, upload backlog and oldest age, failed jobs. Structured logs keyed by
experiment/revision/camera/frame. Report **local capture completion separately
from remote publication** — they are different facts and conflating them is how
data quietly goes missing.

**Durability, stated honestly.** Queued frames, uncommitted metadata and the
active video fragment can be lost on crash or power failure. Local spooling
protects against remote outages, not against loss of the recording host. Say so
in the README rather than implying lossless capture.

---

## Stage 0 findings

Run against `s3.regru.cloud`, bucket `rnd-behavioral-experiments`, with a
38.3 MB test MP4. Probe script: `scratch/s3_spike.py` (git-ignored).

| Question | Result | Consequence |
| --- | --- | --- |
| Ranged GET → 206 + Content-Range | ✅ 206, correct `Content-Range`, mid-file range OK | Seeking works; no proxy needed |
| Presigned GET from browser origin | ✅ signed URL + `Range` → 206, unauthenticated | **Stage 5 keeps presigned direct playback**; the §8 streaming-proxy fallback is not required |
| Bucket CORS | ⚠️ 1 rule present, but preflight → 403, no `Allow-Origin` | Not needed for plain `<video>` playback (Stage 6). See below |
| Native SHA-256 checksum | ❌ not supported | **Stage 4 must stream a GET and hash** to reach `REMOTE_VERIFIED` (§5.3) |
| Multipart ETag / HEAD length | ETag `1f9600…-2` (suffixed); HEAD length matches sum of parts | ETag is **not** an MD5 — length is an identity check only, never integrity |
| Working addressing style | ✅ both `virtual` and `path` | No constraint; leave `S3_ADDRESSING_STYLE` unset |
| Content-Type | ✅ `video/mp4` preserved, including through multipart | Uploader must still set it explicitly (§6) |

**Verdict: Stages 1–5 proceed as planned.** The two gating questions (Range,
presigned) both passed, so no design changes fall out of this spike.

**Cost this surfaced:** no native checksums means every archived object is
downloaded once to verify it before `REMOTE_VERIFIED`. On a 60 s 720p part that
is acceptable, but it roughly doubles upload-path bandwidth — budget for it in
Stage 4 and consider verifying on a bounded worker so it never competes with the
encoder.

**Open item — CORS preflight (was thought to gate Stage 6; re-decided there as not required for `<video>` playback).** Diagnosed: the bucket has
exactly one rule, allowing origin `https://cloud.reg.ru` — the provider's own web
console, created with the bucket. Our origin isn't listed, so the 403 is correct
behaviour, not a misconfiguration. `AllowedHeaders` is already `*`, but
`ExposeHeaders` is empty, so `Content-Range` / `Accept-Ranges` / `ETag` would not
reach page JavaScript even from an allowed origin.

CORS is enforced by browsers alone: it does not affect the recorder, uploads or the
API. Nothing before Stage 6 is blocked.

If a later feature does need it (see Stage 6, *Bucket CORS*), the fix is to **add** a rule (`GET`/`HEAD`, `Range`,
exposing `Content-Range`/`Accept-Ranges`/`ETag`/`Content-Length`) for the GUI's
exact origin. Note that `put_bucket_cors` replaces the *entire* configuration —
the reg.ru console rule must be carried forward or file management in their web
UI breaks. `scratch/s3_cors.py` does this merge and is read-only without
`--apply`.
