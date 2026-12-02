# Getting a recording back

Three ways in, all running the same code underneath:

- **the archive web UI** (Stage 6): browse, play back with keypoints drawn on
  the video, export. Nothing to install, just a browser;
- `python -m recorder export`, for scripts;
- the retrieval API's HTTP endpoints, for anything else.

The size the page shows before you export is computed by the same function the
export then runs, and a web export and a CLI export of the same selection write
identical files.

## The archive web UI

### Start it

This is the `retrieval` scenario, independent of recording: a machine that
only looks at recordings needs nothing else.

```bash
docker compose --profile retrieval up -d
```

Then open **http://localhost:8001**. On Windows/macOS add
`-f docker-compose.yaml -f docker-compose.windows.yaml` before `--profile`.
Stop it with `docker compose --profile retrieval down`.

`data_retrieval_api` serves the page and the API it calls from the same port.
It holds the S3 credentials (from `.env`) and the catalog; the page never sees
either. It needs `S3_BUCKET` even on a rig that never uploads, if that rig
should see other rigs' recordings. Video goes from the bucket straight to your
browser on short-lived signed links; nothing is downloaded first.

By default it listens on **this machine only**. To let colleagues open the page
from their own computers, set `API_BIND=0.0.0.0` in `.env`, allow port 8001
through the firewall, and recreate `data_retrieval_api`. **There is no login:**
anyone who can reach the port can watch every recording and start exports, so
only do this on a trusted lab network or behind a VPN. A remote viewer needs
just a current Chrome, Edge or Firefox, plus internet access to the bucket
endpoint (`s3.regru.cloud`).

### Find a recording

The sidebar, top to bottom:

1. **Refresh from bucket** brings in recordings other rigs have published. The
   line under it always says how it went:

   | You see | Meaning |
   |---|---|
   | `refreshing from bucket...` | in progress; the button is greyed out |
   | `catalog updated 14:32 - 3 new recordings (rig-b: 2, rig-c: 1)` | new recordings arrived; they are marked `[new]` until the next refresh |
   | `catalog up to date, checked 14:32` | the check ran and found nothing new |
   | `catalog updated 14:32 - 1 new, 1 manifest(s) unreadable: ...` | partly worked: the rest were added, the named one was skipped |
   | `refresh failed: <reason> - last successful check 14:32` (red) | the API is down, the bucket is unreachable, or the credentials were refused; the lists keep the previous catalog |

   Recordings made on this rig appear without a refresh. The catalog is one file
   on this machine, so one person's refresh updates it for everyone who opens
   the page.

2. **Rig, From / To, Subject** narrow the **Experiments** list. Each filter
   offers only what the catalog has for the choices above it, and keeps any
   choice below it that is still valid. Each experiment shows its newest
   recording's date, subject, duration and archive status.

3. **Recording, Camera, Analysis run.** Every recording is listed, but not all of
   them can be played or exported:

   | Marked | Play and export |
   |---|---|
   | `COMPLETE` | yes: from the bucket, or from this disk if the files are still here |
   | `INCOMPLETE - incomplete` | yes: a published recording that was interrupted; a banner lists what is missing |
   | `LOCAL_ONLY - local` | yes, from this machine's disk only |
   | `LOCAL_ONLY - local, missing` | no: the folder is gone and there is no other copy |
   | `PENDING` / `UPLOADING - in progress` | not yet: it is still being published |
   | `FAILED - failed` | no: the reason is shown under the list |

The address bar keeps the whole selection and position
(`#exp=...&rev=...&cam=...&t=192.48`), so a copied link opens the same moment
of the same recording.

### Play it

- **Play / Pause**, the **seek bar**, **Rate** (0.25x to 4x), and the clock in
  experiment time. Keys: space, and the arrows (±5 s, with shift ±30 s).
- **The strip under the player** shows the ~60 s video parts. Hatched red means
  no video there. Click to seek; drag across it to set the export window.
- **Keypoints** are drawn on the frame they belong to, matched by the frame's
  own timestamp, never "the nearest one". The **Visibility** slider starts at
  the server's `VIS_MIN` and hides joints below it; a skeleton line is drawn
  only when both of its ends are visible (the same rule as the live `gui`
  window). Also: **skeleton**, **labels** (name and confidence), **all tracks**.
- **Status line:** where the video comes from (bucket or this disk), and what
  is known about the current frame. `no detection` means analysed, nothing
  found; `no result was recorded` means never analysed. These are different
  facts. Missing points are never filled in.
- **Behavior analysis textbox:** the state, stimulus recommendation, reward
  recommendation, target feeder and trial for the displayed frame. Labels come
  from the behavior window containing its frame ID, not from publication time
  or filenames. The window bounds remain visible because these are window-level
  results. Frames outside recorded behavior windows show no behavior result.
- **Experimental zones:** named static points from the recording manifest, with
  approach-radius rings and an orange target marker selected by the same behavior
  window. The arena outline and recorded wall margin are drawn too. Toggle
  **experimental zones** to hide them independently of keypoints. Coordinates and
  radii scale with the video, including letterboxing.

The viewer reads behavior JSON exports from the session's `behavior_analysis/`
directory in the bucket or local archive (a recording-local `behavior_analysis/`
directory is also supported). It selects an export by recording ID, experiment,
animal/arena/protocol identity and capture-start timestamp. Copies with different
local-time filenames therefore still match correctly. Missing or unreadable
behavior data is reported in the textbox while video/keypoints remain usable.

The textbox displays the behavior results saved during the experiment; it does
not recalculate them from keypoints during playback. New controller results use
**neck → nose** orientation, with **back → neck** when the nose is unavailable
and fallback is enabled. Updating the controller does not change behavior
results in existing archives. See [Controller behaviour](behaviour_controller.md#target-and-verdict-correct--incorrect).

Metadata is cached for 60 seconds; reopen the recording after a later behavior
upload to refresh the browser's annotation windows.

The controller can publish an empty window with both frame IDs set to `null`
when no frames arrived during that publishing tick. These samples are excluded
from frame matching, so they cannot replace valid labels even if their `rel_ns`
repeats the preceding sample's timestamp. The annotations API retains them in
`annotations.behavior_diagnostics.empty_windows`, with `empty_window_count`.
Samples with just one null frame ID, missing bounds, reversed/overlapping
windows, duplicate sequence numbers or conflicting recording identity remain
errors.

Zone radii saved in `manifest.json` take precedence over the current protocol so
old recordings retain their original experimental geometry. Where a recorded
radius is missing, the viewer reads `protocol_metadata.json` thresholds (including
`feeder_radius_approach_px`) as a fallback. It never edits or uploads protocol
metadata. Zone positions require the manifest's `arena.static_keypoints` block;
missing radii are left unknown rather than invented.

After updating this feature in a Docker installation, rebuild the retrieval
service and refresh the browser page:

```bash
docker compose --profile retrieval up -d --build data_retrieval_api
```

On Windows/macOS include `-f docker-compose.yaml -f docker-compose.windows.yaml`
as described above. A native installation needs a restart of
`python -m data_retrieval_api` followed by a browser refresh.

What else you may see:

| On the page | Meaning |
|---|---|
| a short pause every ~60 s | the next video part loading; expected |
| **No video from ... to ...** with *Jump to* | a gap: nothing was recorded there, or that part cannot be played. The last frame before it is not left on screen |
| `(reduced precision: matched by currentTime)` | the browser did not report the displayed frame (usually a background tab), so the overlay may be one frame off until playback resumes in a visible tab |
| `this part's video timing could not be measured` | a part recorded before Stage 6 whose encoder delay the API could not read when the recording was opened (the API log says why: bucket unreachable, file missing). Its keypoints are then mostly not shown, because stored frame times are 0.1-0.15 s off the file's. Fix the cause and reopen, or run `python -m recorder probe-offsets` (below) |
| `skeleton from current model definition` | an older recording that did not store its own skeleton |
| **Incomplete recording: ...** banner | the recording was interrupted or lost frames; the list says what |
| **the video could not be loaded** | the object is missing from the bucket, or the browser cannot decode it. *Retry* signs a fresh link |
| **The archive is unavailable** | the bucket is unreachable; it retries by itself |

Signed links expire after `PRESIGN_TTL_S` (15 min). The page renews them before
that and keeps your position, so a long session does not stop.

### Export it

The **Export** box works on the selected recording:

1. Tick **video**, **frames** and/or **keypoints**; **Format** (parquet or CSV)
   applies to the tables. A kind this recording does not have is disabled.
   Video exports produce a single H.264 MP4. Check **Include controller overlay
   in MP4** to burn in arena zones, the target feeder and recorded controller
   state, stimulus/reward recommendations, trial and behavior frame window.
   Missing controller results are labeled explicitly.
   Check **Include keypoints and skeleton in MP4** to burn in the selected
   analysis run's joints and skeleton. This can be combined with the controller
   overlay. Points below `VIS_MIN` (default 0.25) and frames without recorded
   detections stay unmarked. Keypoint data needed for drawing is included in the
   transfer estimate even if the keypoints table export is unchecked.
2. **From / To** in `hh:mm:ss`, or drag on the strip, or *whole recording*.
3. Read the estimate, for example
   `will transfer 6 object(s), 1.2 GB - video 2x 1.1 GB, ...; 6 from the bucket (1.2 GB)`.
   The window selects whole parts: any part that overlaps it is fetched. Tables
   and video are then trimmed to the window. Video is re-encoded and merged;
   frame tables needed for timing are included in the transfer estimate even
   if you export only video. Encoding progress follows the transfer phase.
4. **Request export.** Progress shows objects and bytes. When done, each file
   is a **download link**, and the path on the rig is shown too. An error shows
   the API's status and message: `409` not published, `422` a bad window, `503`
   the bucket is unreachable. After a `503`, **request it again**: files that
   already arrived are checked by hash and skipped.

Export jobs are listed for everyone using the page, but they are kept in the
API's memory: restarting the service forgets the list, not the files.

## What an export contains

```
exports/2026_09_16_session_2/rig-a/recording_00003_2026.09.16_10.12/cam0_000030-000130_merged/
  video/video.mp4             selected frames merged into one MP4
  keypoints.parquet | .csv    every overlapping chunk, merged and trimmed to the window
  frames.parquet    | .csv
  export.json                 the selection, time axis, gaps, and the sha256 of every file
```

The `_000030-000130` suffix is added only for a partial window, so exports of
two different windows of one recording never overwrite each other. Merged
video adds `_merged`, or `_merged_controller` when the overlay is selected.
Keypoint overlays also add `_keypoints_<analysis_run_id>` so they have their
own output folder.
The MP4 starts at zero and concatenates available parts in order, omitting
recording gaps; `export.json` retains the original selection and gap details.
Native exports require PyAV and Pillow; the API Docker image includes both.
The CLI retains original part exports; API clients can request those with
`video_mode: "parts"`. Times in the
tables are `capture_rel_ns`, nanoseconds since capture started, which is the
same axis as the window; `video_time_ns` is each frame's timestamp inside its
video part. In CSV a missing coordinate is an **empty cell, never 0**, and
every frame keeps its row even when nothing was detected.

For parts recorded before Stage 6, `video_time_ns` is the time the encoder was
given, not the time the file presents the frame (see *Video timing* below);
`export.json` lists each part's `presentation_offset_ns` so an analysis can add
it.

## From the command line

```bash
docker compose exec data_retrieval_api python -m recorder export experiment_openfield-7 --kinds keypoints --format csv
docker compose exec data_retrieval_api python -m recorder export 2026_09_16_session_2 --recording recording_00003_2026.09.16_10.12 --rig rig-a --from 00:10:00 --to 00:12:00 --kinds video,keypoints --dry-run
```

The first exports the whole newest recording's keypoints. `--dry-run` prints the
estimate and stops. `--rig` is needed only when two rigs recorded the same
recording id. Run it in `data_retrieval_api`, which has the credentials and
writes to `./exports`. Run natively, set `EXPORT_DIR` or pass `--out`.

## Video timing, and `probe-offsets`

With B-frames (the recorder's default x264 preset), the encoder shifts every
timestamp in a video part by its reorder delay, 0.1 to 0.15 s, different per
part. Since Stage 6 the recorder measures that shift on every finished part and
writes the frames and keypoints tables in the file's real timestamps, so
nothing downstream has to know. The manifest records it per part as
`presentation_offset_ns` with `presentation_offset_applied: true`.

Parts recorded **before** Stage 6 carry the unshifted times. Their files cannot
be rewritten (archived objects are immutable), so the catalog learns the shift
instead, and the API applies it when serving keypoints. Without it the page
shows almost no keypoints for such a recording: its exact frame match compares
the file's frame times with stored times 0.1-0.15 s away.

**The API measures the shift itself** the first time the page opens such a
recording, before answering, so the first keypoint window is already shifted.
If that fails (bucket unreachable, file missing), the page says the timing
could not be measured, the API log says why, and the API tries again after
5 minutes. To measure everything at once instead:

```bash
docker compose run --rm --no-deps --entrypoint python data_retrieval_api -m recorder probe-offsets
```

It reads the first packets of each unmeasured part, from this disk if the part
is here, otherwise from the bucket over a signed URL (a few ranged requests,
not the whole file), and writes only the catalog. A part whose manifest says the shift is
already applied is never measured again, so the correction can't be applied
twice.

## The HTTP API

`http://localhost:8001/docs` lists everything. Integers that can exceed
JavaScript's safe range (nanoseconds, ids) are sent as JSON strings. Every
`POST` must be `application/json`, or it is refused with `415`; that is what
keeps a page on another site from starting jobs here.

| Endpoint | Returns |
|---|---|
| `GET /api/v1/catalog/options?recorder_id=&date_from=&date_to=&subject_id=&experiment_id=` | the filter cascade: rigs, dates, subjects, experiments, and the chosen experiment's recordings |
| `GET /api/v1/experiments?limit=&cursor=&recorder_id=&subject_id=&date_from=&date_to=` | experiments, newest first, with cursor pagination |
| `GET /api/v1/experiments/{id}` | its recordings with their status, and the published one's cameras, analysis runs and parts |
| `GET /api/v1/experiments/{id}/recording?recording_id=&recorder_id=` | any recording in detail (retrievable or not, with the reason): cameras, parts with playback sources and timing, analysis runs with skeletons |
| `GET /api/v1/experiments/{id}/parts?recording_id=&recorder_id=` | the video parts in order, with offsets, `playable`, `playback_sources` |
| `GET /api/v1/experiments/{id}/parts/{part_id}/playback` | where to play that part: `{source: "bucket", url, expires_at}` (a signed link, 15 min) or `{source: "local", url}` |
| `GET /api/v1/experiments/{id}/parts/{part_id}/video` | a local part's MP4, with `Range` / 206 / 416 |
| `GET /api/v1/experiments/{id}/keypoints?start_s=&end_s=` | up to 120 s of keypoints with `part_time_s` in each file's media time, the skeleton and `default_vis_min`; reads only the chunks that overlap |
| `GET /api/v1/experiments/{id}/annotations?start_s=&end_s=&recording_id=&recorder_id=&camera_id=` | frame-to-behavior window links, state/recommendations/target, named zones and recorded radii; uses each frame's part media time and works without a keypoint analysis run |
| `POST /exports/estimate` | what an export would transfer, without starting it |
| `POST /exports`, `GET /exports`, `GET /exports/{id}` | export jobs |
| `GET /exports/{id}/files`, `GET /exports/{id}/files/{name}` | a finished export's files (only those named in its `export.json`) |
| `POST /catalog/sync`, `GET /catalog/sync` | Refresh from bucket, and the outcome of the last check |

Status codes: `404` no such experiment, recording, camera, part or file. `409` it
exists but is not published, or not retrievable from here. `415` a POST that is
not JSON. `422` a bad or too-long window, or more rows than
`KEYPOINTS_MAX_ROWS`; the answer is never silently truncated. `503` the bucket
is unreachable, with `Retry-After`. An S3 error is never returned as an empty
success.

## Running it without Docker

```bash
set -a; . ./.env; set +a
RECORD_DIR=./recordings EXPORT_DIR=./exports python -m data_retrieval_api
```

Open **http://localhost:8001**, as with Compose.

To try the page without a camera or a bucket, `python tests/stage6_demo.py serve`
records two synthetic sessions (a moving dot with keypoints on it) and serves
them at http://localhost:8010, one from a fake bucket on another origin and one
from local disk.
