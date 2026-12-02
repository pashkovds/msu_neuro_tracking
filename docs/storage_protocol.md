# Storage protocol: Python experiment recorder and archive viewer

## 1. Assignment and scope

Implement a runnable Python application with two modes:

1. **store** runs on the camera/YOLO host during an experiment. It accepts original frames and YOLO keypoint results, writes a recoverable local recording, and asynchronously archives finalized files in S3-compatible storage. Remote storage must not sit in the inference or WebSocket delivery path.
2. **serve** exposes an HTTP API and a minimal browser GUI for browsing completed experiments, playing video, seeking, and showing synchronized keypoints.

Use **S3 for video and Parquet objects, PostgreSQL for the experiment catalog**. Use local SQLite only as the recorder's durable outbox and recovery journal. The application must work against a configurable S3-compatible endpoint, not just AWS. Do not require ScyllaDB, ClickHouse, Redis, Kafka, Kubernetes, or a frontend build system.

This document is an implementation specification, not an already implemented or tested application. The implementing agent must deliver code, migrations, configuration examples, a runnable synthetic demo, and the focused acceptance checks below. Inspect an existing repository and integrate with its conventions before creating a new project. Do not replace an existing camera owner or YOLO pipeline.

Primary workload: significant accumulated data across experiments, relaxed archival delay, interactive retrieval of one selected experiment. Initial scope is one host and one animal per camera, with camera IDs and analysis-run IDs in the schema to permit expansion. Archived playback need not run during acquisition. The browser GUI is local to the Python API; no hosted website is required.

## 2. Architecture and responsibilities

| Component | Responsibility |
| --- | --- |
| Existing tracker adapter | Assign/forward frame identity, publish original frames and detection results to recording without waiting for cloud I/O |
| Recorder worker process | Own encoder, frame/result association, local journal, and bounded buffers |
| Upload worker | Upload finalized immutable objects; retry; reconcile PostgreSQL; publish completed revision |
| Local spool | Retain recording files and journal while offline or awaiting confirmation |
| S3 | Store video parts, keypoint chunks, timing maps and revision manifest |
| PostgreSQL | Store searchable experiment metadata and object/time indexes; never frame images or every keypoint |
| FastAPI service | Catalog lookup, playback URLs, bounded time-range keypoint retrieval |
| Plain HTML/CSS/JavaScript | Experiment list, video controls, canvas overlay and status |

Keep recording separate from each live client's queue. A single queue with multiple consumers is work distribution, not broadcast. Dropping an outdated live-preview frame must not implicitly drop its recording copy. Keep raw frame memory ownership explicit: copy into a bounded owned buffer or transfer a shared-memory slot with an acknowledgement before reuse.

Recommended libraries: FastAPI/Uvicorn, Pydantic settings, SQLAlchemy + psycopg and Alembic, boto3, PyArrow, PyAV with an FFmpeg build supporting H.264, and standard-library SQLite/logging. OpenCV may be used by the synthetic/USB adapter. Pin compatible versions during implementation and document the FFmpeg dependency; do not silently assume an H.264 encoder is available. Use CPU encoding as a portable baseline; GPU encoding is optional and must be benchmarked against YOLO contention.

## 3. Configurable starting defaults

These are engineering starting points, not measured guarantees.

| Setting | Initial value or rule |
| --- | --- |
| Video part duration | 60 seconds; rotate near a frame boundary into a new independently decodable file |
| Keypoint/timing chunk duration | 60 seconds, aligned to video parts |
| Video format | H.264, MP4, yuv420p; original image geometry where possible |
| Keyframe interval | Approximately 1–2 seconds; document quality/size trade-off |
| Video quality | Configurable CRF/preset; validate that scientific detail is retained |
| Parquet compression | Zstandard |
| Upload concurrency | 2 files; configurable, independently bounded from encoder buffers |
| Local checkpoint interval | 1 second for metadata journal; this is not a promise that active video bytes are power-loss durable |
| Frame queue budget | Explicit byte cap, initially 128 MiB; derive frame capacity from dimensions and dtype |
| Late-result grace | 5 seconds after a part closes; configurable |
| GUI keypoint fetch window | 30 seconds with next-window prefetch |
| Maximum API time window | 120 seconds plus explicit row/response-byte limits |
| Server decoded-chunk cache | LRU with 256 MiB byte budget; include immutable revision in cache key |
| Local free-space reserve | Configurable, initially max(5 GiB, estimated 2 minutes of recording) |
| Full-queue/disk policy | Mark recording incomplete and stop accepting archive data; notify controller immediately |

The default overflow policy does not stop the animal experiment or hardware automatically: return a structured fatal recording status to the controlling application, which owns that decision. An explicitly enabled lossy policy may continue with recorded gap events. Never silently delete unuploaded material or claim lossless capture under sustained overload.

## 4. Identity, timing, and recorder integration contract

Generate experiment UUID and recording revision UUID locally so capture can start without PostgreSQL. A restart starts a new revision; do not append uncertain data to an old active encoder. Preserve and recover the interrupted revision.

Provide a small Python integration API, with the following intended shape (names may follow repository conventions):

```python
recorder = Recorder(config)
handle = recorder.start_experiment(metadata, camera_definitions, analysis_definition)
frame_status = handle.submit_frame(frame_packet)       # bounded local enqueue only
result_status = handle.submit_result(result_packet)    # bounded local enqueue only
snapshot = handle.status()
handle.stop_capture()                                 # drain/finalize locally
recorder.flush_uploads(timeout_seconds=30)             # separate, optional wait
```

Both submission methods return an explicit accepted/rejected reason. Acceptance means admitted to local memory, not durably saved. Document thread safety and ownership. Do not call network libraries or encoders directly inside submission. Never create one unbounded asyncio task per frame.

Frame packet fields:

- `experiment_id`, `recording_revision`, `camera_id`, `frame_id` (monotonic int64 per camera/revision, assigned before YOLO).
- `capture_mono_ns` and `capture_utc_ns`; capture time source (`camera_hardware` or `host_receive`). If only host receive time exists, label it honestly.
- Owned BGR/RGB array and declared pixel format, original width and height.

Result packet fields:

- Same frame identity, `analysis_run_id`, `track_id` (0 for initial single-animal implementation).
- `detection_status`: `detected`, `no_detection`, `inference_error`, or `skipped`.
- Ordered keypoint arrays with coordinates/confidences and validity; include model/config hash in analysis metadata.

Define experiment-relative time as `capture_mono_ns - experiment_start_mono_ns`. UTC is for cataloging, not ordering or video synchronization. Monotonic clocks from different hosts are not comparable; multiple-host synchronization is outside this MVP.

Encode using explicit presentation timestamps (PTS) derived from relative capture time, with a declared rational time base, e.g. 1/1,000,000. For each part, video PTS starts near zero and a separate `part_start_ns` maps it onto the experiment timeline. Handle quantization collisions deterministically and record the resulting PTS. Do not rely on nominal FPS to infer timestamps, and do not silently compress time when frames are dropped. If using a constant-frame-rate backend, explicitly record duplication/drop mappings and implement the same retrieval semantics; variable timestamps via PyAV are preferred.

After finalization, use ffprobe/PyAV to validate the displayed-frame timeline and reconcile the stored mapping with actual presentation timestamps. B-frames and encoding delay must not cause frame/result mismatches. Results associate by frame ID, never by arrival order.

Record original images without baked-in keypoint overlays. Transform YOLO coordinates back from any letterbox/crop to original image coordinates. Record geometry transforms if padding or resizing is needed for encoding. A later viewing proxy must retain an explicit mapping to the original timeline and geometry.

## 5. Local storage, crash recovery, and upload ordering

Use a private spool directory with per-experiment/revision directories and a SQLite WAL-mode journal. Configure SQLite synchronous durability deliberately (FULL for journal commits). Journal transactions must not run in the caller's capture/WebSocket event loop.

Video is written as short active fragments in a recoverable container, preferably fragmented MP4, and remuxed to a normal faststart MP4 after closing each 60-second part. Remux to a different temporary path; never overwrite the only active/source file. Validate decode, duration, and frame mapping, fsync finalized bytes, atomically rename on the same filesystem, then fsync the directory before marking the object ready in the journal. Preserve sufficient temporary disk space for remuxing.

For each part, append frame/result metadata to a recoverable local journal as it arrives. SQLite tables or length-delimited records with checksums are acceptable; prefer SQLite for the MVP. Periodically commit the small metadata batches. On closure, join expected frame IDs with received results after the bounded grace interval. Persist missing-result statuses. A late result after immutable closure must be logged and retained for a future analysis revision, not silently rewrite published bytes.

Write timing and keypoints to `.parquet.tmp`, close the writer, validate schema/counts, fsync, rename, fsync parent, then enqueue upload. An active Parquet writer is not a recoverable database; regeneration must use the local journal after a crash.

Object job states:

`LOCAL_READY -> UPLOADING -> REMOTE_VERIFIED -> CATALOGED -> LOCAL_GC_ELIGIBLE`

Persist attempts, checksum, byte length, object key and last error. A process dying in UPLOADING returns that job to reconciliation, not to a duplicate identity.

Upload protocol:

1. Compute SHA-256 and bytes for an immutable finalized local object; key includes revision and content hash.
2. Upload using boto3 with bounded timeouts/retries; use multipart only above configurable threshold. No network filesystem mount is used for recording.
3. Verify remote length and integrity. Prefer a provider-supported end-to-end checksum. Custom SHA-256 metadata plus HEAD length is an identity check, not independent byte verification. If the provider lacks checksum validation, stream a GET and hash once before marking REMOTE_VERIFIED. Do not interpret multipart ETag as an MD5 checksum.
4. Upsert its PostgreSQL object/index row in a transaction. Retry indefinitely within operator-configured operational limits while keeping local bytes. Authentication/configuration errors need prominent actionable status, not a hot retry loop.
5. After capture stops and every required object is verified/cataloged, write an immutable revision manifest; upload/verify it last, then publish the revision in a PostgreSQL transaction.
6. Delete local data only when all corresponding archive dependencies and the manifest are confirmed, publication is committed, and retention policy permits. Default to retaining local data at least until the full revision is published. Use a grace period for subsequent automatic cleanup.

There is no transaction spanning S3 and PostgreSQL. Make every step idempotent using unique constraints and immutable keys. If S3 succeeds and the database fails, retry cataloging the same object. If a database commit succeeds but its response is lost, verify the existing row. A conflicting size/hash for an existing identity is an error, not an overwrite. Use a single recorder lease/file lock per revision and one upload job claimant; parallel file jobs are allowed.

On restart, discover incomplete local jobs, validate finalized files, regenerate Parquet from the journal, and attempt salvage of closed video fragments. Never assume the active video tail survived. Record precise known gaps and mark uncertain tails. Publish a recovered interrupted experiment as INCOMPLETE when useful portions are available. Never promote it to COMPLETE merely because some objects uploaded.

On SIGINT/SIGTERM: stop accepting new frames; drain bounded queues; wait the result grace; flush encoders and metadata; finalize jobs; exit within a documented deadline leaving durable pending uploads. Network outages must not prevent shutdown. A separate `sync` command resumes uploads later.

Durability limitation: queued frames, uncommitted metadata, and the active video fragment may be lost on crash/power failure. Report the configured checkpoint and observed recovery behavior. Local disk buffering protects against remote outages, not loss of the recording host. Stronger remote durability is outside the default latency requirement.

## 6. Archive objects and Parquet schemas

Object key pattern:

```text
experiment_data/{arena_id}/{protocol_id}/{rat_id}/{experiment_id}/
  video_tracking/{recording_id}/
    cameras/{camera_id}/video/vid_{part_index:05d}.mp4
    cameras/{camera_id}/frames/frames_{part_index:05d}.parquet
    cameras/{camera_id}/analysis/keypoints_{part_index:05d}.parquet
    manifest.json
```

The camera ID in paths must be a validated internal identifier, never arbitrary path input. References contain bucket/key and optional provider version ID; never persist expiring presigned URLs. Object Content-Type must be correct, especially `video/mp4` and `application/json`. Use online/immediately retrievable storage classes for interactive playback.

**frames Parquet:** one row per captured frame known to the recorder, including frames with no stored video where known. Types:

| Column | Type / meaning |
| --- | --- |
| frame_id | int64 |
| capture_rel_ns, capture_utc_ns | int64 |
| video_part_id | string, nullable for an unstored frame |
| video_frame_index | int64, nullable; presentation-order index within part |
| video_pts | int64, nullable; ticks in the part time base |
| video_time_ns | int64, nullable; presentation time within part |
| recording_status | string: stored / dropped / encoder_error |
| reason | nullable string |

**keypoints Parquet:** one row per frame/track in the MVP, including explicit no-detection or missing-result rows. `track_id=0` is a single-animal slot, not a promise of identity tracking.

| Column | Type / meaning |
| --- | --- |
| frame_id, capture_rel_ns | int64 |
| video_time_ns | nullable int64; same mapped part timeline as frames |
| track_id | int32 |
| detection_status | string; additionally `missing_result` when closure times out |
| x, y, confidence | fixed-size list<float32>[K], with null elements for invalid points |
| valid | fixed-size list<bool>[K] |

Parquet metadata includes schema version, experiment/revision/camera/part/analysis IDs, ordered keypoint names, coordinate convention, source width/height, model hash and time base. Use top-left origin, x rightward, y downward, original-image pixels. Serialize missing numeric values as JSON null at the API, not NaN. Sort rows by mapped video time then frame ID/track ID; retain rows without video mapping for offline analysis, but exclude them from playback overlays.

Keep row groups bounded (e.g. target 8–32 MiB uncompressed; small chunks naturally use one group). Do not create a file per frame or per keypoint. Larger/longer experiments may tune chunk duration independently after measurement. PostgreSQL must locate the exact chunk objects without listing or scanning the full bucket.

The immutable JSON manifest contains schema version, capture start/end, terminal status, camera metadata, analysis metadata, per-part offsets/time bases, object checksums/lengths, time ranges, counts, gaps and provenance. It is sufficient to reconstruct the published catalog. Include a `rebuild-catalog --manifest ...` command; bulk enumeration is an administrative recovery task, never a GUI request path.

## 7. PostgreSQL catalog and migrations

Implement Alembic migrations with these logical tables. Use UUID for IDs, bigint for nanoseconds, timestamptz for wall-clock catalog times, JSONB for small configuration/provenance fields, and explicit checks/foreign keys.

| Table | Essential fields and constraints |
| --- | --- |
| experiments | id PK, name, subject_id nullable, created_at, started_at, published_revision_id nullable |
| revisions | id PK, experiment_id FK, capture_status, archive_status, ended_at, duration_ns, manifest_object_id nullable, gap summary, schema_version |
| cameras | composite PK(revision_id,camera_id), width, height, nominal_fps, timestamp_source |
| analysis_runs | id PK, revision_id, model/config hashes, keypoint_names, metadata |
| objects | id PK, revision_id, bucket, object_key, provider_version nullable, sha256, size_bytes, kind, UNIQUE(bucket,object_key) |
| video_parts | id PK, revision_id, camera_id, part_index, start_ns, end_ns exclusive, time_base_num/den, frame_count, object_id FK, UNIQUE(revision_id,camera_id,part_index) |
| chunks | id PK, revision_id, camera_id, part_id FK, analysis_run_id nullable, kind frames/keypoints, start_ns, end_ns exclusive, row_count, object_id FK |

Use a non-null discriminator or suitable unique indexes for timing chunks with null analysis_run_id; do not assume a nullable UNIQUE key prevents duplicates. Enforce that referenced cameras, analyses and objects belong to the same revision in constraints where practical and always in validated transactional publication.

Separate capture status (`RECORDING`, `STOPPED`, `INTERRUPTED`) from archive status (`PENDING`, `UPLOADING`, `COMPLETE`, `INCOMPLETE`, `FAILED`). A stopped experiment can still be uploading. Only COMPLETE and explicitly published INCOMPLETE revisions are viewable. Publication validates every referenced object, expected part coverage, row counts, and gap declarations.

Indexes: experiment listing by `(started_at DESC,id DESC)`; optional subject/date index; parts by `(revision_id,camera_id,start_ns)`; chunks by `(revision_id,camera_id,kind,analysis_run_id,start_ns)`. For interval queries use `start_ns < requested_end AND end_ns > requested_start` plus identity filters. At this scope a B-tree with identity prefix is sufficient; measure before adding range indexes.

Do not store one PostgreSQL row per frame/keypoint. Back up PostgreSQL independently, and retain immutable manifests. Analysis reruns create new analysis IDs and a new immutable published revision/manifest referencing reusable video objects; they must not mutate the scientific provenance of a published run. Full rerun editing UI is outside MVP.

## 8. HTTP API contract

Serve same-origin static GUI at `/` and JSON API under `/api/v1`. Use FastAPI's generated OpenAPI documentation. Use pooled PostgreSQL connections. Boto3, PyArrow, disk access and encoding are blocking: place them in bounded worker threads/processes, not directly inside async handlers. A synchronous FastAPI route is acceptable for a blocking operation with explicit concurrency controls.

| Method and path | Behavior |
| --- | --- |
| GET /health/live | Process liveness |
| GET /health/ready | Database connectivity/readiness; remote checks bounded and cached |
| GET /api/v1/experiments?limit=50&cursor=... | Stable cursor pagination; optional subject/date/status filters; small metadata only |
| GET /api/v1/experiments/{id} | Published revision, camera/analysis lists, status, duration, gap summary |
| GET /api/v1/experiments/{id}/parts?camera_id=...&revision_id=... | Ordered playable parts with offsets/durations; metadata only |
| GET /api/v1/experiments/{id}/parts/{part_id}/playback?revision_id=... | Authorized presigned URL, expires_at, start_ns as decimal string, duration_s |
| GET /api/v1/experiments/{id}/keypoints?revision_id=...&camera_id=...&analysis_run_id=...&start_s=0&end_s=30 | Exact half-open experiment-time range; include only requested rows, grouped by frame |

Return 404 for absent/not-visible identities, 409 for unavailable publication state, 422 for invalid intervals or unsupported schema, and 503 for temporary archive failures with retry guidance. Never return an apparently successful empty result for an S3 error. Empty results are valid only for a known empty interval and must include relevant gap/no-detection status.

Use decimal strings for int64 nanoseconds and IDs that could exceed JavaScript safe-integer precision. Seconds for browser playback may be JSON floats; derive them consistently from mapped PTS. The keypoints response includes `revision_id`, `camera_id`, `analysis_run_id`, `keypoint_names`, `source_width`, `source_height`, `frames`, and `gaps`. Each frame includes frame_id string, part_id, experiment_time_s, part_time_s, status, track_id, and ordered point arrays. Enforce maximum rows/bytes; return an explicit 422 asking for a shorter interval if exceeded, never silently truncate an overlay window.

For a request, query only overlapping chunk indexes, fetch/cache those immutable Parquet files, filter rows, and serialize the selected interval. Cache by object checksum/revision, bound memory and disk, and coalesce concurrent downloads of the same object. Do not read every chunk for an experiment on each request. Distinguish cache miss, missing object, schema failure and no detection.

Presigned URL TTL starts at 15 minutes, configurable. The viewer refreshes expired URLs while preserving seek position. Sign against an endpoint reachable from the browser; container-only DNS names will not work. Never give AWS/S3 credentials to JavaScript. The API must ensure part ownership before signing; it must not accept arbitrary bucket/key parameters.

Prefer direct HTTP range playback from S3 so Python does not proxy all video bytes. Verify `Range` produces 206 and correct Content-Range on the chosen provider. Configure bucket CORS for the exact GUI origin with GET/HEAD and needed Range headers, exposing Content-Range, Accept-Ranges and ETag when required. Do not mark the bucket public. If direct playback cannot work, implement a bounded streaming proxy preserving Range/206/416 and disconnect cancellation; never buffer a complete video in RAM. This proxy is optional, not a mandatory MVP feature.

## 9. Minimal working browser GUI

Deliver `index.html`, `app.js` and `style.css` served by FastAPI; no React requirement. The runnable demo must actually load objects through S3 and catalog metadata through PostgreSQL, not replace them with fake in-memory services.

Required controls and behavior:

1. Paginated experiment list showing name/date/subject/duration/archive status.
2. Experiment selection with camera and analysis-run selectors.
3. HTML video element with play/pause, playback rate, current experiment time and global seek slider.
4. Canvas keypoint overlay with confidence threshold and show/hide labels.
5. Visible loading/error/missing-keypoints/incomplete-recording status and retry action.

The initial archive consists of independent ~60-second MP4 parts. Map global seek time to the corresponding part with a binary search, set its playback URL, wait for loadedmetadata, and seek to `global_time - part_start`. On part end load the next part. A small pause at a part boundary is acceptable in the MVP and must be documented. Seeking into a declared gap shows a gap state and offers the next available part. Do not falsely play the previous frame as if the missing interval were recorded. Seamless HLS/MSE or post-session consolidation is a later optimization.

Fetch a 30-second keypoint window around the target; prefetch the next window and retain a bounded few nearby windows. Abort obsolete fetches and use a selection/seek generation token so late responses cannot draw over a new experiment. Video and keypoint requests start concurrently. Missing/loading results clear the old overlay immediately.

Use `video.requestVideoFrameCallback` and its `metadata.mediaTime` to select the matching mapped part PTS; do not use network arrival time or a 30 Hz setInterval. Use a small rounding tolerance (e.g. 1 ms) for equality after conversion; never select arbitrarily distant nearest rows across a gap. Handle paused seeking with seeked plus the next decoded frame callback. A fallback using currentTime is allowed with a visible reduced-precision note. Browsers can skip displayed frames and callbacks may be one display refresh late: this is an interactive review viewer, not a guaranteed frame-accurate scientific annotation tool.

Canvas dimensions must account for devicePixelRatio, actual displayed video rectangle and letterboxing. Convert original-image coordinates using stored geometry transforms and displayed video scale. Test resized windows, non-square source video and confidence/missing detections. Do not interpolate missing scientific observations in the default viewer.

## 10. CLI, demo, and project deliverables

Use a package layout separating `recorder`, `journal`, `encoding`, `parquet_io`, `s3_store`, `catalog`, `api`, `static`, `demo`, `cli`, `migrations` and `tests`. The implementing agent may adapt names, but keep these responsibilities isolated and the tracker integration callable without starting another camera capture.

Provide these commands with help text (illustrative package name `experiment_archive`):

```bash
python -m experiment_archive migrate
python -m experiment_archive store --source synthetic --duration 130 --name demo
python -m experiment_archive sync --until-idle
python -m experiment_archive serve --host 127.0.0.1 --port 8000
python -m experiment_archive recover
python -m experiment_archive rebuild-catalog --manifest <manifest-reference>
```

Synthetic mode generates a moving marker/animal-shaped object and known keypoints at 30 FPS, labels frame IDs in the synthetic pixels, and injects a configurable no-detection interval. It must exercise the same recorder/upload code as the real adapter, produce at least three parts and chunk boundaries, and require neither a USB camera nor YOLO weights. An optional USB standalone mode may own the camera only when explicitly selected. Real YOLO integration consumes the existing tracker output; do not add a second inference pass.

Deliver `.env.example`, dependency lock/requirements, README and local Compose setup for PostgreSQL plus a pinned S3-compatible test service. No production endpoint or secret may be embedded. The demo defaults to localhost-only API/database/object-service exposure. A remotely exposed deployment requires authentication and per-experiment authorization; do not describe the local unauthenticated example as safe for internet deployment.

Configuration must cover database URL, S3 endpoint/region/bucket/addressing style/credential chain, browser-reachable signing endpoint if needed, TLS verification/custom CA, spool path/limits, encoding settings, upload retries/concurrency, retention, chunk sizes, result grace, cache budgets and API limits. Never disable TLS verification as the normal solution for custom endpoints. Bind credentials to environment/provider credential mechanisms and redact secrets/presigned query strings from logs.

README must contain exact installation/startup commands, bucket/CORS initialization, migration and synthetic ingestion sequence, URL to open, tracker integration example, recovery/sync procedure, and how to locate archived objects. Fail startup clearly when encoders or required configuration are absent. Store mode may queue work while PostgreSQL/S3 are offline if local configuration and storage are valid.

## 11. Observability and meaningful acceptance checks

Expose/log capture acceptance, rejected/gap counts, encoder throughput, queue bytes, spool usage/free space, checkpoint age, upload backlog/oldest age, failed jobs, API latency, S3 fetch bytes, and cache hit/miss counts. Keep structured logs keyed by experiment/revision/camera/frame where relevant. Report local capture completion separately from remote publication.

Implement and run the following tests; use synthetic data and a real local S3-compatible service/PostgreSQL for integration tests:

| Check | Required result |
| --- | --- |
| Happy path | 130-second synthetic experiment publishes; all objects validate; GUI plays and overlays known marker |
| Seek and boundaries | Seek to 10, 59.9, 60.1 and 125 seconds; select correct part and frame/points; no stale overlay |
| Timing integrity | Irregular capture timestamps and out-of-order inference results preserve associations and video time; no nominal-FPS drift |
| Missing detection | Explicit no_detection/missing_result rows clear overlay; no zero-coordinate phantom points |
| Network outage | Disable S3/PostgreSQL independently during capture; recording continues within spool capacity and later sync publishes once |
| Upload/catalog split | Crash after upload but before DB commit, and after DB commit before acknowledgement; retries produce no duplicate identities |
| Process crash | Kill recorder mid-part; closed parts recover; active-tail uncertainty is reported as INCOMPLETE |
| Disk/queue saturation | Enforce tiny limits; reject explicitly, notify controller and retain unuploaded data without RAM growth |
| Playback delivery | Confirm HTTP 206 range reads; opening experiment does not download every video part |
| Keypoint retrieval | A 30-second request touches only overlapping chunks; response caps and bounded caching work |
| Integrity failure | Corrupt or truncate an object; retrieval/publication fails visibly, not as empty valid data |
| GUI race | Rapid seek/experiment switching cannot display old results; expired URL refresh preserves position |

Measure p50/p95 submission time and tracking FPS with recording disabled/enabled on the same host. Initial targets: p95 submit under 5 ms and less than 5% tracking throughput regression under sustainable load; these are goals to measure, not guaranteed performance. If unmet, identify copying/encoding/I/O contention before changing the storage architecture.

On a documented local/wired setup target first playable frame plus matching overlay under 2 seconds and random seek under 1 second after metadata loads. Report cold-cache and warm-cache separately, dimensions/bitrate/network/client, and bytes fetched. Report misses honestly; distant S3 latency/bandwidth can dominate. Measure long-session index lookup with synthetic catalog entries to ensure retrieval is scoped to the selected experiment rather than archive size.

Implementation order: schemas/configuration -> recorder and journal -> synthetic integration -> upload/reconciliation -> API -> GUI -> fault tests and measurements. Finish with a runnable end-to-end demo, not only class stubs. Optional later work: consolidated faststart playback MP4, adaptive streaming, viewing proxies, archive analytics via DuckDB/ClickHouse, and multi-animal or multi-host timing.

## 12. Reference documentation

Use these primary references and check the exact installed library/provider version while implementing:

- [S3 GetObject and Range](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)
- [S3 multipart upload lifecycle and checksums](https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html)
- [S3 storage classes and immediate versus restore-required access](https://docs.aws.amazon.com/AmazonS3/latest/userguide/storage-class-intro.html)
- [FFmpeg MP4 fragmentation and faststart](https://ffmpeg.org/ffmpeg-formats.html#MOV_002fMPEG_002d4_002fISOMBFF-muxers)
- [PyArrow Parquet writing and reading](https://arrow.apache.org/docs/python/parquet.html)
- [FastAPI static files](https://fastapi.tiangolo.com/tutorial/static-files/)
- [Browser video frame callbacks and mediaTime](https://developer.mozilla.org/en-US/docs/Web/API/HTMLVideoElement/requestVideoFrameCallback)

Chunk sizes, schema choices, durability policies and performance targets above are project design decisions, not vendor guarantees. Verify checksum, CORS and Range behavior on the actual S3-compatible provider.
