# Tests

Plain scripts, no test runner: each one prints `[PASS]` / `[FAIL]` per check,
ends with `ALL PASS` or a list of failures, and exits non-zero on any failure.
Run them from the repo root:

```bash
python tests/test_stage5.py
```

Exploratory probes that talk to real hardware or the real bucket stay in the
git-ignored `scratch/` (`s3_spike.py`, `s3_cors.py`, `fps_probe.py`).

The operator web GUI and its relay, rig-selection, service-health, and browser
tests now live in `msu-neuro-experiment-server/services/gui_web`. This repository
keeps controller health/socket tests and archive browser tests. Run the migrated
GUI suite from its service directory, following its README.

| Suite | Covers | Needs |
|---|---|---|
| `test_stage3.py` | recorder: timing, crash recovery, missing detections, parts and chunks | `av`, `pyarrow` |
| `test_stage4.py` | upload, verification, catalog, publication (in-memory bucket) | `sqlalchemy`, `boto3` |
| `test_stage4_cli.py` | `python -m recorder` archive commands, server archive routes | as above, plus the server (**torch**) from section 9 |
| `test_stage4_degrade.py` | recording keeps working without SQLAlchemy / S3 | the server (**torch**) from section 3 |
| `test_stage4_e2e.py` | records for real, then publishes it | `av`, `pyarrow`, `sqlalchemy` |
| `test_stage5.py` | retrieval queries, export, CLI export, the retrieval API | `fastapi`, `httpx`, `pyarrow`, `sqlalchemy` |
| `test_video_export.py` | real single MP4 exports, trimming across parts, encoder offsets and burned controller overlays | `av`, `Pillow`, `fastapi`, `httpx`, `pyarrow`, `sqlalchemy` |
| `test_stage6_api.py` | the API the archive web UI uses: catalog options, recording detail, playback sources, local video Range/206/416, estimate, export downloads, JSON-only POSTs, skeletons, schema migration | `fastapi`, `httpx`, `pyarrow`, `sqlalchemy` |
| `test_stage6_timing.py` | stored video times equal the MP4's presentation times (x264 with and without B-frames), `probe-offsets` for older parts, `export.json` timing | `av`, `pyarrow`, `sqlalchemy` |
| `web/archive.test.mjs` | the web UI's pure logic: formatting parity with the Python, timeline and gaps, keypoint windows and frame matching, letterbox math, URL fragment (now the session key), and that every element id `app.js` addresses exists in `index.html` | Node 18+: `node --test tests/web/archive.test.mjs` |
| `test_archive_indicator.py` | the gui's `s3 loading status` line | `fastapi`, `opencv-python` |
| `test_panel_ui.py`, `test_panel_gates.py`, `test_panel_labels.py` | control panel widgets, enable-gates, the Detection row's widths | `tkinter` |
| `test_panel_layout.py` | the window on a small screen: which tab each block is on, the State frame surviving the minimum size, the scrollbar appearing only when something is below it and the wheel (and X11's `Button-4/5`) reaching it, hints re-wrapping instead of clipping | `tkinter` |
| `test_panel.py`, `test_conf.py` | `.env` edits, camera controls, `/config` | the server (**torch**) |
| `test_lifecycle.py` | real capture lifecycle idle → file → idle | the server (**torch**), the model, `media/tst_rat.mp4` |
| `test_stop_complete.py` | recordings stopped at random moments are COMPLETE (stop waits for the in-flight frame's result); a result that never comes is still a gap | the server (**torch**), `yolo11n-pose.pt`, `media/tst_rat.mp4` |
| `test_judge.py` | one frame's verdict, including heading and visibility, nose or neck reach for `AT_REWARD_SITE`, and state priority on a 16:9 frame | — |
| `test_controller.py` | the controller window: verdict geometry, the arena map (feeders, target feeder, zone, rat fitted to its box), colours kept apart | `opencv-python`, `numpy` |
| `test_controller_api.py` | the heading API v12: mean of per-frame diffs, the `AT_REWARD_SITE` decision with a moving target, averaged keypoints, the window ratios, `at_reward_site` (any feeder), the relayed arena circle, target distance and `near_wall`, counts, `target_changed`, `set_target` validation; a live socket's cadence and a mid-run target change | `websockets>=13` |
| `test_static_keypoints.py` | the feeders on the server: validation, the file, `GET`/`PUT /static_keypoints` (409 while recording or idle, 422), per-source sets, the aspect check, the frame payload, the manifest `arena` section, ownership rules (stubbed chown) | `fastapi`, `httpx` |
| `test_identity.py` | the archive ids (`s3_layout.md`): validation and path-traversal refusal, the per-rat session counter and its mkdir claim, the `experiment_data/...` object keys, the three metadata documents (feeders counted from the gui, a fixed protocol reporting drift rather than absorbing it), `GET`/`PUT /identity`, and a publication that refuses a manifest with no recorded object key rather than guessing one | `fastapi`, `httpx`; sections 7+ also `boto3`, `sqlalchemy` |
| `test_protocol_readonly.py` | recording preserves manually authored protocol bytes and never creates a protocol; publishing creates rat/session metadata but never creates or replaces an S3 protocol, even with a conflicting local copy | — |
| `test_recording_timezone.py` | local recording/session names, UTC-to-Moscow conversion and midnight rollover, configured offsets, and preservation of UTC capture timestamps | — |
| `test_primary.py` | which detection is the rat | `numpy` |
| `test_env_load.py` | loading .env into the environment for a native run: comments and quotes, an already-set variable winning over the file, ENV_FILE, and the container case where there is no .env to find | — |
| `test_camera_source.py` | which camera `CAM_DEVICE` opens and with which backend: V4L2 paths on Linux, indices and DirectShow on Windows, `CAM_BACKEND` overrides | `opencv-python` |
| `test_store.py` | the live-frame slot: a publish on the capture thread wakes the socket handlers within ms, all of them, with no polling; bursts skip frames rather than queue; idle sockets do not slow a busy thread | — |
| `test_ownership.py` | host-visible file ownership decisions (stubbed chown) | — |
| `test_perms.py` | real POSIX file modes and owners, including the feeder file under a root-owned `config/arena` | **Linux**: run it in the panel image, see its docstring |

Shared fixtures: `stage4_fixture.py` (in-memory S3 double, placeholder
recording), `stage5_fixture.py` (recordings with real Parquet chunks),
`stage5_world.py` (a two-rig catalog with every archive status),
`rat_fixture.py` (synthetic `/control` payloads: a straight rat and three
feeders on a 16:9 frame).

`bench_pipeline.py` is not a suite either: a benchmark against a running
server with a **real camera** - per-step timings, capture-to-client delay, one
PNG in `scratch/`. How to run it: [Benchmarking the
pipeline](../docs/maintenance.md#benchmarking-the-pipeline).

`stage6_demo.py` is not a suite but the browser check's world: two real
recordings of a moving dot with keypoints on it, one behind a fake bucket on
another origin (with signed URLs that expire), one local-only.
`python tests/stage6_demo.py serve` and open http://localhost:8010. The frame
number is painted into the video, so a page script can compare the frame the
overlay chose with the frame on screen.

Suites marked **torch** import `server/server.py`. On a Windows machine whose
Application Control policy blocks torch's DLLs they stop at that point with
`WinError 4551`; everything before it still runs and reports.


`python tests/test_model_reload.py` checks model failure reporting, repeated
failure and recovery, recording guards, and resuming the selected source with
controlled model-loading dependencies (no GPU or S3 required).
