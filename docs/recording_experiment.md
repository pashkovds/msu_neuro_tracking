# Recording an experiment

**Stages 1-4 of [`storage_plan.md`](../storage_plan.md).** Recordings are written
to disk: video in ~60 s H.264 parts, keypoints in Parquet, plus a manifest that
lists every object with its hash, time range and any gaps. Uploading them to S3
is a separate, optional step — see
[Publishing to S3, or not](#publishing-to-s3-or-not-stage-4).

| Call | Does |
|---|---|
| `POST /recording/start` | begins a recording; returns `experiment_id` (the session) + `recording_id` |
| `POST /recording/stop` | ends it; finalizes to disk; returns the manifest summary |
| `GET /recording/status` | recording or not, for how long, how many frames |

```bash
curl -X POST localhost:8000/recording/start \
     -H "Content-Type: application/json" \
     -d '{"name":"openfield-7","subject_id":"R-07"}'

curl localhost:8000/recording/status
curl -X POST localhost:8000/recording/stop
```

The body is optional — `POST /recording/start` with no body auto-names the
experiment `experiment-<timestamp>`.

**Or use one of the two live views** — the record button in the web gui, or `R`
in the OpenCV window. Both show a red `REC` while it runs, and the OpenCV one
turns amber (`REC!`) if the recording goes incomplete. Which window to use, and
what each can do, is [live_view.md](live_view.md).

Note that **recording is refused until the four registry ids are set** —
Environment, Protocol, Rat, Operator — because they decide where the recording
is archived and cannot be corrected afterwards. The web gui has fields for
them; otherwise `PUT /identity`.

Under the frame counter the gui also shows **`s3 loading status: <status>`** for
the newest recording on this machine, refreshed every 3 s: amber `PENDING` /
`UPLOADING` while it is on its way, green `COMPLETE` when it is uploaded and
verified, red `FAILED` when it needs you, grey `LOCAL_ONLY` when uploads are off.
The line is hidden until there is a recording to report on. See
[Statuses, kept on two axes](#statuses-kept-on-two-axes) for all of them.

## What a recording contains (Stage 3)

Stopping writes a self-describing directory:

```
recordings/experiment_data/open_field/angle_navigation/KK3/2026_09_14_session_2/
  video_tracking/recording_00003_2026.09.14_11.40/
  manifest.json                                the index
  journal.sqlite                               local only, never uploaded
  cameras/cam0/video/vid_00000.mp4             ~60 s H.264 parts
  cameras/cam0/frames/frames_00000.parquet     frame -> video time mapping
  cameras/cam0/analysis/keypoints_00000.parquet   the keypoints
```

Names say what things are. Every part object is `<kind>_<part>` —
`vid_00007.mp4`, `frames_00007.parquet` and `keypoints_00007.parquet` are the
three files for part 7. The analysis run that produced the keypoints
(`analysis_1`) is recorded in the manifest and in each chunk's metadata rather
than as a folder. The five-digit part index is padded so `ls` and an S3 listing
both come back in order; unpadded, part 10 sorts before part 2.

No filename carries a hash. Every sha256 is recorded in `manifest.json`, where
`python -m recorder verify <recording-dir>` re-checks it — so a video part
copied out of the tree on its own should travel with its manifest if anyone
needs to prove which bytes it is.

Recordings made before this naming keep their old file names
(`00000-<sha256>.mp4`, `analysis/analysis_1/`). Nothing renames them, and
nothing needs to: `verify`, `inspect` and publication all read paths from the
manifest.

## Which detection is the rat

There is one animal in the arena, but the detector sometimes reports two —
the rat plus a shadow, a reflection off the perspex, or a clump of bedding.
One of them has to be *the* rat.

Highest confidence wins, **except** that anything within `PRIMARY_CONF_MARGIN`
(default `0.10`) of the best score counts as tied, and a tie goes to the larger
box. Taking the plain argmax on confidence fails in the case that actually
happens — a crisp little false positive scoring a hair above the real animal —
and taking the largest box fails on the shadow the rat casts along a wall.
Set the margin to `0` for strictly-highest-confidence, or `1.0` for
strictly-largest-box.

The winner becomes **track 0** and is the only object the live view draws
(`GUI_PRIMARY_ONLY=0` sends all of them). The archive keeps the runners-up
behind it as track 1, 2, … — selecting is a judgement, and a judgement written
on top of the evidence can be revisited later while one written instead of it
cannot. For one row per frame, filter `track_id == 0`:

```python
import pyarrow.parquet as pq
rat = pq.read_table('keypoints_00000.parquet').to_pandas()
rat = rat[rat.track_id == 0]
```

The rule in force is recorded in `manifest.json` under `analysis.
primary_selection` and in every keypoints chunk's embedded metadata, so a
reader can tell an arena that held one rat from one where the runners-up were
ranked away.

## Names

A recording's name is its place. The four ids you set in the gui
(Environment, Protocol, Rat, Operator) choose the branch; the **session** and
the **recording** are numbered for you:

```
experiment_data/<arena>/<protocol>/<rat>/<yyyy_mm_dd>_session_<n>/
  video_tracking/recording_<nnnnn>_<yyyy.mm.dd_hh.mm>/
```

A session spans recordings. The first run under a given set of ids claims it,
and every run after it joins the same one, so three runs with one rat are
`recording_00001`–`00003` in a single folder. Changing any of the four ids ends
it: moving to another rat and back claims `session_2` rather than reopening
`session_1`. Restarting the server ends it too.

Two guards against two different problems. The **number** is claimed by creating
its directory — `mkdir` fails if the name is taken, so two starts at the same
moment cannot both get it. The **stamp** keeps separate machines apart: their
counters are independent and both reach `recording_00001`, so they would have to
record the same rat, in the same session, inside the same minute to produce the
same name. Session dates and recording folder names use `RECORDING_TIMEZONE`,
which defaults to Moscow local time (`+03:00`). Set it in the capture server's
`.env` and recreate the server container after changing it. For example,
09:13 UTC is named 12:13 locally. UTC timestamps in manifests and frame metadata,
and monotonic elapsed video timing, are unchanged. Existing folders keep their
names; only newly allocated names use this setting.

This is the only tree. The path a recording is written to on the rig is the
object key it gets in the bucket, character for character.

Data files keep their sha256 in the filename — they are immutable, so the name
doubles as proof of what is inside. The manifest is plain `manifest.json`, with
its own sha256 recorded in the document instead.

The layout mirrors the S3 key pattern it will be uploaded under in Stage 4, so
nothing has to be translated later. The minute stamp makes a cross-machine
collision unlikely rather than impossible, so publication in Stage 4 should
still refuse to write over an existing key instead of trusting the name to be
free.

**Why parts and not one file.** An MP4 keeps its index at the *end*. A
four-hour recording that loses power in hour three is not three hours of video,
it is an unindexed blob. Sixty-second parts turn the same power cut into "we
lost at most the last minute", and every earlier part has already been
validated, hashed and closed. Each part starts on a keyframe, so boundaries are
seekable, and part durations are *recorded facts* — never `n × 60 s`.

**Why the video timestamps are trustworthy.** Presentation timestamps come from
the capture clock, not from a frame counter. Multiplying a frame index by a
nominal 1/30 s looks correct and silently compresses time whenever the camera
actually delivers 14.94 fps: an hour of behaviour would play back as 59.8
minutes and every keypoint would drift steadily out of sync with the video.
Each part is closed, remuxed to a faststart file **at a new path**, decoded back
to confirm the frame count matches, hashed, fsynced, and only then renamed into
place. The active file is never overwritten by something unproven.

**Why there is a row for every frame.** These are four different facts and they
never collapse into one empty row:

| `detection_status` | means |
|---|---|
| `detected` | the model found the animal |
| `no_detection` | the model ran and found nothing — the rat was hidden |
| `inference_error` | the model raised; this says nothing about the animal |
| `missing_result` | no result ever arrived for a frame we definitely captured |

Any `missing_result` frame makes the recording `INCOMPLETE`. Stopping does not
cause one: stop waits (up to `RECORD_STOP_RESULT_WAIT_S`, 3 s) for the keypoints
of the frame being inferred at that moment. Recordings made before that fix
may show exactly one, on their last frame; that frame has video and no
keypoints, and nothing else is missing.

Missing coordinates are stored as **NULL, never 0.0**. A zero is a real point in
the top-left corner of the arena, and `df.fillna(0)` is how a missing nose
becomes a rat that teleported into the corner four hundred times. Coordinates
are original-image pixels, top-left origin — not the normalized values the
WebSocket sends, which mean nothing without the exact dimensions they were
divided by.

Results are joined to frames **by `frame_id`, never by arrival order**, after a
5 s grace interval (inference runs behind capture, so at the moment a part
rotates its last results are still in flight). A result arriving after closure
is logged and kept, but never rewrites published bytes.

**Queues.** The two streams get deliberately lopsided budgets — a 720p frame is
~2.7 MB, a set of keypoints ~200 bytes. Under pressure a recording degrades to
*keypoints complete, video has gaps*, never gaps in both: the keypoints are the
measurement, the video is evidence. On overflow the recorder **refuses loudly** —
marks the recording incomplete, reports it, and keeps the experiment running.
Stopping an animal experiment is not the storage layer's decision.

## Who owns the files

The container runs as root, so by default anything it writes to a bind mount
lands on the host as `root:root` — and you would need `sudo` to open, move or
delete your own recordings. The recorder hands every file and directory it
creates to a real host user before anyone sees it.

It works out who that is, in order:

1. `RECORD_UID` / `RECORD_GID` in `.env`, if set.
2. Otherwise, whoever owns the recordings directory. A bind mount shows the
   **host's** numeric owner inside the container, so this needs no configuration
   at all — provided the directory exists on the host first:

```bash
mkdir -p recordings
```

3. If Docker created `./recordings` for you it is root-owned too, so there is
   nothing to inherit. The server says so at startup and tells you what to set:

```bash
echo "RECORD_UID=$(id -u)" >> .env && echo "RECORD_GID=$(id -g)" >> .env
```

Modes default to `0664` for files and `0775` for directories — group-writable,
the usual answer for a shared lab machine. `RECORD_FILE_MODE=0666` and
`RECORD_DIR_MODE=0777` make them writable by anyone if you would rather not
think about it.

A refused `chown` never fails a recording. The data is still written and still
correct; it just keeps the container's ownership, and a warning says so once.

For recordings made before any of this, or after changing `RECORD_UID`:

```bash
docker compose exec server python -m recorder fix-permissions
```

The alternative — running the whole container as your user via `user:` in
`docker-compose.yaml` — also works, but it needs the container user to be in the
host's `video` group to open the camera, and Ultralytics expects a writable
`$HOME`. Handing over the output is the smaller change.

## Inspecting and recovering

```bash
docker compose exec server python -m recorder list
```

```bash
docker compose exec server python -m recorder inspect /app/recordings/experiment_data/open_field/angle_navigation/KK3/2026_09_14_session_2/video_tracking/recording_00003_2026.09.14_11.40 --rows 5
```

`verify` re-hashes every object the manifest lists; `preflight` checks the
encoder and Parquet stack; `recover --all` salvages anything left unfinished.

Recovery runs automatically at server startup. It assumes the active tail did
**not** survive and checks everything else rather than trusting it: finished
parts are re-hashed, the open part's fragment is salvaged for whatever decodes,
frames the file turns out not to contain are journalled as lost, chunks are
rebuilt from the journal, and the recording is published `INTERRUPTED` with
`complete=false`. It is never promoted to a clean terminal state just because it
stopped.

```bash
docker compose exec server python -m recorder recover --all
```

## Publishing to S3, or not (Stage 4)

**The switch is the `upload to S3` checkbox in the web gui**, and it is off
until you tick it. What `.env` decides is whether this machine *can* upload at
all — the bucket, the credentials and `RECORDER_ID` below. Two different
questions, answered in two different places on purpose:

| | Set in | Because |
|---|---|---|
| **Can** this machine upload? | `.env` on the capture host | credentials, and the identity of the machine |
| **Should** this run be uploaded? | the gui, per run | the same rig records throwaway tests and real sessions on the same day |

Off by default, and deliberately asymmetric: an accidental upload cannot be
taken back out of a bucket several rigs share, whereas a recording left local
publishes later with one command (`python -m recorder sync`).

The server builds its S3 client at startup whenever the bucket, the credentials
and `RECORDER_ID` are all present, and uploads nothing until asked. The
checkbox is refused while a recording runs — it decides where that recording
ends up. `UPLOAD_TO_S3_DEFAULT=1` in `.env` makes the server come up with the
box already ticked, for a rig that publishes everything.

`LOAD_RECORDS_TO_S3` keeps one job: the archive CLI below, which has no gui to
ask.

Local-only is a complete destination, not a degraded one. The recording is still
written, decode-validated, hashed and indexed; it just does not travel. Nothing
in the capture path asks whether an upload succeeded, so **a bucket that is
unreachable can never cost you an experiment** — the bytes wait on disk and
publish later.

### Setting up uploads, step by step

**1. What you need first.**

- A bucket, and an access key that can **write** to it. The recorder uses
  `PutObject` (plus the multipart calls for large parts), `GetObject` /
  `HeadObject` to verify what it wrote, and `ListBucket` to find other rigs'
  experiments. It never deletes anything in the bucket.
- The endpoint and keys go in the same `S3_*` block the model weights already
  use. If `MODEL_S3_URI` downloads fine, the endpoint and keys are right — but
  check that the key is not read-only; a key that is only ever used for the
  weights often is.
- One name per machine: `rig-a`, `rig-b`, `rig-c`. Letters, digits, `.`, `-`, `_`.

**2. Edit `.env`.**

```bash
# ─── S3 connection (already there for the weights) ───
S3_ENDPOINT_URL=https://s3.regru.cloud
S3_ACCESS_KEY_ID=<key with write access>
S3_SECRET_ACCESS_KEY=<secret>

# ─── Archive ───
RECORDER_ID=rig-a                         # unique per machine
S3_BUCKET=rnd-behavioral-experiments      # may be the same bucket as the weights
# S3_PREFIX=recordings                    # optional: keep the archive under a folder
# UPLOAD_TO_S3_DEFAULT=1                  # boot with the gui's box already ticked
LOAD_RECORDS_TO_S3=1                      # for `python -m recorder sync` only
```

Those three — bucket, credentials, `RECORDER_ID` — are what make uploading
*possible*. Whether a given run is uploaded is still the gui's checkbox.

`RECORDER_ID` is required because three rigs share one bucket, and an uploaded
experiment that cannot be attributed to a machine is one nobody can trust. With
a bucket set and no rig id the server says so loudly at startup, greys the gui's
checkbox out, and **keeps recording**; the recordings publish as soon as you set
it.

Every other archive setting has a sensible default — see the *Archive* block in
[`.env.example`](../.env.example) for concurrency, multipart size, retries and
verification.

**3. Rebuild and recreate the server.** The image gained SQLAlchemy in this
stage, and Compose only reads `.env` when a container is created — a plain
restart would keep the old settings.

```bash
docker compose build server
docker compose up -d --force-recreate server
```

**4. Check the startup line.**

```bash
docker compose logs server | grep archive
```

| You see | Meaning |
|---|---|
| `[server] archive: s3://rnd-behavioral-experiments/ as recorder_id=rig-a` | uploads are on |
| `[server] archive: local only (LOAD_RECORDS_TO_S3=0) ...` | the flag did not reach the container — recreate it (step 3) |
| `[server] UPLOADS DISABLED - LOAD_RECORDS_TO_S3=1 but RECORDER_ID is unset ...` | set `RECORDER_ID` |
| `[server] UPLOADS DISABLED - S3_BUCKET is not set ...` | set `S3_BUCKET` |

Credentials are **not** tested at startup — the first request that uses them
is the first upload. So do step 5 before relying on it.

**5. Make a short test recording.** Capture must be running from the camera
(recording from a video file is refused):

```bash
curl -X POST localhost:8000/recording/start \
     -H "Content-Type: application/json" -d '{"name":"s3-smoke-test"}'
sleep 10
curl -X POST localhost:8000/recording/stop
docker compose logs --since 2m server | grep archive
```

A working setup logs, within a few seconds of the stop:

```
[archive] 3 object(s) to upload for recording_00004_2026.09.16_10.12
[archive] published recording_00004_2026.09.16_10.12 as COMPLETE -> experiment_data/_catalog/published/20260916T101200Z-rig-a-open_field-angle_navigation-ab-KK3-2026_09_16_session_1.json
```

A credentials or permission problem logs `PUBLICATION REFUSED` followed by
`STOPPING PUBLISHER` with the provider's error code (`InvalidAccessKeyId`,
`SignatureDoesNotMatch`, `AccessDenied`, `NoSuchBucket`). It is deliberately not
retried: fix `.env`, repeat step 3, and the recording publishes on the next
start — its bytes never left the disk.

The smoke-test recording is a real recording in the bucket. Nothing here deletes
from S3, so remove it through the provider's console if you do not want to keep
it.

**6. Confirm it from the outside.**

```bash
curl localhost:8000/archive/status                                # publisher + backlog
docker compose exec server python -m recorder catalog             # archive column: COMPLETE
docker compose exec server python -c "from s3_routines.s3_store import ObjectStore; [print(o['key']) for o in ObjectStore.from_env().list_keys('experiment_data/_catalog/published/')]"
```

Or just watch the gui: `s3 loading status:` goes `PENDING` → `UPLOADING` →
`COMPLETE`. The last command lists the publication pointers in the bucket using the
server's own credentials — each one is a recording the other rigs can see.

**7. Publish what you recorded before turning this on.** Recordings made while
`LOAD_RECORDS_TO_S3=0` are catalogued `LOCAL_ONLY` and stay that way until you
ask:

```bash
docker compose exec server python -m recorder sync
```

The server also scans for unpublished recordings at every start, so a restart
after step 3 picks them up too. Either way, each is uploaded exactly once.

**8. The other rigs.** Repeat steps 2–6 on each machine with its **own**
`RECORDER_ID`, then pull each other's experiments into the local catalog:

```bash
docker compose exec server python -m recorder sync-catalog
docker compose exec server python -m recorder catalog              # origin column: synced
```

`sync-catalog` is manual — run it whenever you want a fresh view. It only reads
from the bucket.

Two rigs recording the same rat in the same session is the only way to a
clashing key; give each its own `S3_PREFIX` if that is a thing your lab does.
Nothing can be overwritten either way — a clashing key stops publication with a
`KeyCollision` naming the key — but it is better never to hit that.

**Pausing or turning it off.**

- `ARCHIVE_ON_STOP=0` — keep uploads configured but stop publishing
  automatically; recordings wait until you run `sync`.
- `LOAD_RECORDS_TO_S3=0` — back to local only. Recordings already in the bucket
  stay there; new ones are catalogued `LOCAL_ONLY`.
- `python -m recorder sync --local` — catalogue locally this once without
  uploading, whatever the flag says.

Recreate the server (step 3) after changing either variable.

### What publication does, in order

1. Ingest the manifest into the local catalog, so the identity exists first.
2. Upload every object — 2 at a time, multipart above `S3_MULTIPART_THRESHOLD_MB`.
3. Verify each one **by streaming it back and hashing it**. This provider
   supports no native checksum ([Stage 0 findings](../storage_plan.md#stage-0-findings))
   and a multipart ETag is not an MD5, so a download *is* the verification. It
   roughly doubles upload-path bandwidth, which is the price of knowing.
4. Upload and verify `manifest.json` **last**. It names every other object, so
   putting it up first would promise something not yet true.
5. Publish in one catalog transaction, after validating part coverage, row
   counts and declared gaps.
6. Write `experiment_data/_catalog/published/<time>-<rig>-<arena>-<protocol>-<operator>-<rat>-<session>.json` last of
   all. **Its presence is the definition of "visible to the other machines".**
   A recording still uploading has no pointer and correctly stays invisible.

Every step is idempotent — object identity is `(bucket, key)` plus a content
hash, recording identity is a UUID5 of `(rig, session, recording)` — so a crash
anywhere in that sequence is resolved by running it again. Nothing is ever
published twice, and nothing acquires a second identity.

**A key that already holds different bytes is never overwritten.** Publication
stops with a message naming the key and telling you to give each rig its own
`RECORDER_ID` or `S3_PREFIX`. This matters because readable recording ids make
collision conceivable: two rigs recording one rat in one session both reach
`recording_00001`, and only the minute stamp separates them.

The publication pointer has its own guard. It is named by the second a
recording started, not by its number, so two recordings in one session starting
inside the same second would want the same pointer; rather than overwrite it —
which would make the first invisible to every other machine — publication
refuses and says so.

### Commands

```bash
docker compose exec server python -m recorder sync
```

Publishes everything that is owed. This is the resume path: run it after an
outage and the recordings made through it publish exactly once. Safe to run at
any time — it takes a per-recording lock and only touches recordings that already
have a manifest. The server also does this automatically when a recording stops
(`ARCHIVE_ON_STOP=1`) and scans for a backlog at every startup.

```bash
docker compose exec server python -m recorder catalog          # what we have
docker compose exec server python -m recorder sync-catalog     # what the others have
```

`sync-catalog` lists the pointer prefix, fetches manifests it has not seen, and
inserts them with `origin=synced` — those live only in S3. Running it twice
changes nothing. A pointer whose manifest is missing or malformed is reported
and skipped; one bad object never aborts the sync.

It deliberately does a **full prefix listing** rather than resuming from the last
key. The keys start with the recording machine's wall clock, and machine clocks
drift — a rig running slow would write a key that sorts *before* one already
ingested, and an incremental resume would skip it permanently and silently.

```bash
docker compose exec server python -m recorder rebuild-catalog --manifest <dir|file|s3://...>
```

The catalog is a **derived index**, never a second source of truth. Stale? Sync.
Corrupt? Delete it and rebuild. The manifests are what the archive actually is.

### Statuses, kept on two axes

`capture_status` (`RECORDING` / `STOPPED` / `INTERRUPTED`) says what happened in
the arena. `archive_status` (`LOCAL_ONLY` / `PENDING` / `UPLOADING` / `COMPLETE`
/ `INCOMPLETE` / `FAILED`) says where the bytes are. They are different facts and
conflating them is how data quietly goes missing: a stopped experiment can still
be uploading, and an interrupted one with real data in it is worth publishing —
as `INCOMPLETE`, never as `COMPLETE`.

`LOCAL_ONLY` is ours, not in the spec. It is deliberately not spelled `PENDING`,
because pending means "on its way" and a local-only recording is not on its way
anywhere. A year from now the catalog still distinguishes "we chose not to
upload this" from "the upload never finished".

```bash
curl localhost:8000/archive/status
```

### Deleting local copies

Never by default. `RECORD_RETENTION_HOURS=0` means keep everything forever,
which is the right default for recordings that cannot be repeated — local disk
protects you against a remote outage, not against losing this machine.

```bash
docker compose exec server python -m recorder gc --older-than 168      # dry run
docker compose exec server python -m recorder gc --older-than 168 --apply
```

Only published recordings are eligible, and a `LOCAL_ONLY` one never is — there
is no second copy. The journal and manifest are kept regardless: they are
kilobytes, and they are what `verify` and `rebuild-catalog` read.

While a recording is active, every `/control` and `/stream` payload carries a
`recording` block with the experiment/recording IDs and `rel_ns` (nanoseconds
since the experiment started). When idle, `recording` is `null`.

## Two clocks

Every frame is stamped with both, and each is used only for what it is good at:

| Field | Clock | Used for |
|---|---|---|
| `capture_mono_ns` | `time.monotonic_ns()` — only ever counts forward | ordering, relative time, video sync |
| `capture_utc_ns` | `time.time_ns()` — wall clock | cataloging ("this ran on Sept 11") |

The wall clock can step backwards when the OS syncs time, which would make two
frames claim the later one came first. It is never used for ordering.

Both are JSON **strings**, not numbers: they exceed the JavaScript safe-integer
range and would silently lose precision. `timestamp_source` says where the time
came from — `host_receive` means we stamped the frame on arrival rather than the
camera stamping it, which is the honest description of what a UVC camera gives us.

## Refusals (all HTTP 409)

| Situation | Why |
|---|---|
| capture not running | nothing to record |
| already recording | one session at a time; stop first |
| `SOURCE_MODE=file` | replaying a video produces timestamps invented by the player. The result would look real without being real. Override with `ALLOW_RECORD_FROM_FILE=1` for testing — it is then labelled `synthetic_replay` |

If capture dies mid-recording, the session ends as `INTERRUPTED`, never
`STOPPED` — a run that was cut short must never look like a clean finish.

---

## Control panel

A small tkinter window, in two tabs:

- **Capture** — the one question of where the frames come from: idle, camera
  or video file. Acts on the **running** server, on Apply.
- **Settings** — everything else that is tuned or configured, in three blocks,
  top to bottom in the order each takes effect:
  **Detection** (the thresholds, live as you drag) -> **Camera** (focus and
  brightness, through a file the server re-reads) -> **Startup settings**
  (the `.env` values read when a service starts, which reach nothing that is
  already running).

Each block's header names its own destination, because they are genuinely
different places. Keeping "does this happen now?" answerable per block is why
they are blocks and not one flat list of controls.

**Both tabs scroll.** The Settings column is about 900px of content, more than
a laptop screen, and the window deliberately opens smaller than that and
smaller than it used to (minimum 600x420) rather than taller than the display:
a window taller than the desktop cannot be dragged back into view, and the
rows past the bottom edge would be unreachable. The scrollbar appears only on
the tab that needs it. Wheel, `Button-4`/`Button-5` under X11, or drag the bar.

The **State** frame — capture state, geometry, the message line, *Open
archive* — is outside both tabs and outside the scrolling area, and is packed
so that the tabs, not it, lose the space on a short window. It is the answer
to "is the server even there", so nothing may hide it exactly when something
is wrong.

**It comes up with `docker compose --profile recording up`** (service `panel`) — normally you do not
start it yourself. Two things to know about that:

- It runs as `${RECORD_UID}:${RECORD_GID}` from `.env`. Leave those blank and it
  runs as root, and the `.env` and `camera.json` it writes become root-owned —
  files you then need `sudo` to edit back. Set them once:
  `echo "RECORD_UID=$(id -u)" >> .env` (and `RECORD_GID`).
- Its file picker browses `/media`, the same mount the server sees, so the path
  it sends is already the path the server will open.

**On the host instead** — the only option on Windows/macOS, where the X11
passthrough these services use is unavailable:

```bash
python clients/panel.py
```

It then edits `./.env` and `./config/camera.json` directly, browses host paths,
and translates them to `/media/...` before sending them. Either way it needs only
Python with tkinter — no OpenCV, no torch, nothing from `requirements`.

### The blocks save to different places, on purpose

| Block | Tab | Saves to | Takes effect |
|---|---|---|---|
| **Source** — mode, video file, loop, realtime | Capture | `.env` **and** `POST /config` | on Apply |
| **Detection** — bbox / keypoint confidence | Settings | `POST /config`, `.env` on request | **as you drag**; Save keeps it for the next boot |
| **Camera** — focus, brightness, autofocus | Settings | `config/camera.json` | **immediately**, no restart — unless a recording is open, which locks them |
| **Startup settings** — model, device, chunk, ids | Settings | `.env` only | `MODEL_S3_URI` on the next server start; `CAM_DEVICE` on the next `docker compose up -d` (Compose reads it when the container is **created**) |

Changing Pose model, Inference device, Camera device, Record chunk duration,
Allow recording from a video file, Recorder ID, or S3 bucket shows the red
**To take effect - restart server!** reminder in State. Save the changes to
`.env` before restarting; Docker deployments need the server container
recreated. The reminder stays visible for the rest of the panel session,
including after Reload, ordinary status messages, and connection failures.
Detection and Camera tuning do not raise this reminder.

The Camera block carries a warning rather than a mode: its sliders reach the
lens on the running camera, and a recording locks them, because the manifest
records the settings a run started with and cannot say they changed. The hint
beside the autofocus box always says why they are off when they are off — no
camera, nothing running, a recording in progress — because greyed-out sliders
with no visible reason read as broken.

The asymmetry is the whole design. `config/camera.json` is bind-mounted into
the container and the running server re-reads it on a poll — 200 ms in
camera mode, 1 s otherwise — so writing the file *is* changing the
setting. What the server then does with it depends on the moment: there has to
be a lens to apply it to, and no recording open (`GET /config`'s
`camera.live`). One writer, one source of truth, and **the Camera half keeps working
with the server down**, which is the normal case when setting a rig up.

`.env` is the opposite: Compose reads it once, at container-create time, and
the running server never sees a later edit. So changing the source needs two
things — a `POST /config` so it happens now, and an `.env` write so the next
boot agrees. Hence separate **Apply now** and **Save to .env** buttons rather
than one: doing only one of them is the mistake that shows up after a restart.

### The startup settings (the `.env` fields)

[`clients/panel_fields.py`](../clients/panel_fields.py) is where fields go —
one entry per setting, and the box grows a row. Each row is a label, a widget
and a hint, and the hints re-wrap to the window's width rather than setting a
minimum width of their own.

| Field | `.env` key | Notes |
|---|---|---|
| **Pose model** | `MODEL_S3_URI` | Type the model **folder name**, e.g. `rat_openfield1`; it is stored as `s3://rnd-behavioral-experiments/rat_detection/yolo_models/<name>/train/weights/best.pt`. Blank means "no S3 model" and the server falls back to `MODEL_PATH`. A full URI or a local path pasted in is kept exactly as typed. |
| **Inference device** | `INFER_DEVICE` | `auto` (the default) means "the GPU if there is a usable one". The word *auto* is never written — it is not a device, and passing it to torch would fail — so it is stored as blank. `cpu` forces the CPU, which is 10–30x slower per frame. Editable: a second GPU is `1`. |
| **Camera device** | `CAM_DEVICE` | The **host** device Compose maps to `/dev/video0` inside the server. The dropdown is scanned from `/sys/class/video4linux`, so it lists the host's cameras even when the panel is in a container (`/sys` is mounted there; `/dev` is not). The box stays editable: a native Windows run wants an index (`0`), and a camera that is unplugged right now must still be selectable. |
| **Record chunk, s** | `RECORD_PART_SECONDS` | One video part per chunk; a power cut costs at most this many seconds. Defaults to `60`. |
| **Allow recording from a video file** | `ALLOW_RECORD_FROM_FILE` | A closed `false` / `true` dropdown, and normally stays `false`: the timestamps would come from the replay pacing rather than a camera, so the result looks real without being real. Written as the word. |
| **Recorder id** | `RECORDER_ID` | Which machine this is — it goes into every uploaded experiment, because several rigs share one bucket. Defaults to `PC_345`. |
| **S3 bucket** | `S3_BUCKET` | Where the archive lives. Defaults to `rnd-behavioral-experiments`. The credentials and endpoint stay in the `S3_*` block and are **not** editable here. |

Everything except the camera device is read by the **server process** at
startup, so in Docker it needs `docker compose up -d` (Compose builds the
container's environment from `.env` at create time). The tab says so under
the Save button, naming only the settings you actually changed.

Two properties worth knowing, because this file also holds the S3
credentials:

- **Save writes only what you edited.** Untouched keys are not rewritten, and
  a value this panel does not recognise — a model URI from another bucket, a
  local `.pt` path — is shown in full and stored back byte-identical.
- **A field with a default is never left empty.** `RECORDER_ID`, `S3_BUCKET`
  and `RECORD_PART_SECONDS` come up filled in when `.env` has them blank or
  commented out, and the next Save keeps them. That *is* a change to the
  file; it is the one the defaults exist to make.

The one trap here is `_flag` in [`server/config.py`](../server/config.py): it
calls only `0`/`false`/`no`/`off` false, so a **blank** 
`ALLOW_RECORD_FROM_FILE=` reads as **on**. That is why this field is a
two-word dropdown rather than a tickbox - the box shows `true` for a blank
value, which is what the server does, and there is no unticked-looking state
that silently means on. Saving writes the word and ends the ambiguity.

### Frame size and FPS are not in the panel

They can only be set when the capture is *opened*, so they stay in `.env` as
`CAM_WIDTH` / `CAM_HEIGHT` / `CAM_FPS` and need a restart. The panel shows what
the driver actually gave you next to what was asked for:

```
1280x720 @ 14.94 fps   (asked 1280x720 @ 30 - edit CAM_* in .env, needs a restart)
```

which is usually how you find out a camera quietly ignored the request.

### The modes

- **Camera** — production. The USB camera, recording allowed.
- **Video file** — replay. Recording is refused unless
  `ALLOW_RECORD_FROM_FILE=1`, because a replayed file has no real timestamps.
- **Maintenance** — the camera with focus and brightness applied live from
  `camera.json`. **Recording is refused**: the lens is moving under your hand,
  and nothing in the manifest would say when it changed.
- **Idle** — nothing open. This is also what the server now does at boot when
  `SOURCE_MODE` is blank, instead of guessing at a camera.

Focus and brightness are the server's job rather than a separate process's
because a USB camera is exclusive: while the server holds `/dev/video0`,
nothing else can open it, so a second container could never take over. That is
also why the panel writes a file instead of touching the camera: the server is
the only thing holding it.

### Getting recordings back

Not in the panel, at all: browsing, playback and exports are the archive web
UI at http://localhost:8001 ([Getting a recording back](retrieve_experiment.md)).
Open that address in a browser.

The panel used to carry an **Open archive...** button in the State frame. It
opened a URL and did nothing else, so what it really provided was the address
— and an address belongs in this page, which already has it. It was removed,
along with the `ARCHIVE_URL` variable that pointed it (the port is `API_PORT`).
The State frame is a reading now, with no controls in it.

### Changing the source while recording

Refused, with a 409. A source change mid-recording would make the manifest
describe a camera that stopped being the source halfway through. The panel
greys out **Apply** and says why.
