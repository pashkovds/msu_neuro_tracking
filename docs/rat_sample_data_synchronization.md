# Recording synchronization audit

Input directory: `C:\Users\User\Documents\MSU\rat_sample_data`

Inspected the behavior JSON `Bobe_ratdemo_rat_2026.10.09_12.13.json`, both frames Parquet files, and both keypoints Parquet files. No input files were modified.

## Conclusion

These artifacts support exact linkage between behavior windows and recorded frames/keypoints. They do not require estimating a timezone offset or matching records by arrival order. Behavior results are window-level measurements, so exact linkage does not make them independent per-frame classifications.

All five files identify:

- experiment_id: `2026_10_09_session_4`
- recording_id: `recording_00002_2026.10.09_09.13`

The JSON filename uses Moscow local time. Its internal recording_id retains a UTC-based folder name. The recorded start timestamp corresponds to `2026-10-09T12:13:25.279+03:00` / `09:13:25.279 UTC`. Names differ, but the shared internal identifiers agree.

## Verified inventory and integrity

| File | Rows / samples | Frame range |
| --- | ---: | --- |
| frames_00000.parquet | 1,789 | 6166–7954 |
| frames_00001.parquet | 1,177 | 7955–9131 |
| keypoints_00000.parquet | 2,383 | 6166–7954 |
| keypoints_00001.parquet | 1,495 | 7955–9131 |
| Behavior JSON samples | 995 | last_frame_id 6166–9130 |

There are 2,966 unique, consecutive frames; all have recording_status=stored. There are 3,878 keypoint rows, all with detection_status=detected. Every frame has a track_id=0 row. Additional detections produce 881 track_id=1 rows, 29 track_id=2 rows, and two track_id=3 rows. Every keypoint row matches a frame, with identical capture_rel_ns and video_time_ns. No orphan keypoints were found.

## Exact synchronization checks

- All 995 behavior last_frame_id values occur in the frames data.
- All 995 JSON samples[].rel_ns values exactly equal capture_rel_ns of their last_frame_id.
- All 995 capture_utc_ns_last values exactly equal that frame's capture_utc_ns.
- All 994 first_frame_id values within the recording have exactly matching capture_utc_ns_first values.
- All behavior samples have the same experiment_id and recording_id as the Parquet metadata.
- Behavior seq values are consecutive from 5067 to 6061.
- Adjacent behavior frame ranges are consecutive, with no gaps or overlaps.
- 2,965 recorded frames belong to exactly one behavior window.
- For all 994 fully recorded windows, metrics.back_px agrees with the arithmetic mean of track_id=0 back keypoints, within rounding to 0.1 pixel (maximum Euclidean discrepancy 0.070461 px).

## Recommended joins

First concatenate the two files of each Parquet kind. Add experiment_id, recording_id, camera_id and analysis_run_id from each file's schema metadata to the rows when combining recordings or analyses.

1. Frames to keypoints: join on recording/camera scope plus frame_id. Preserve track_id and analysis_run_id because there may be several keypoint rows per frame.
2. Behavior endpoint to frame: within the matching recording, join sample.last_frame_id = frame.frame_id. This gives one exact anchor per behavior sample.
3. Behavior window to constituent frames: within the matching recording, use sample.first_frame_id <= frame.frame_id <= sample.last_frame_id. Store behavior_seq, bas_trial_id, first_frame_id and last_frame_id alongside the window label so its granularity remains explicit.
4. Behavior sample to trial summary: join sample.session_id = session_metrics.session_id within the recording. The four values s-0001 through s-0004 are behavior trials, distinct from the recording/session identifier used at the JSON root.
5. Hardware intent to behavior: payload.params.bas_trigger.seq = sample.seq within the recording. All 17 intent_sent events have a matching sample (14 sound commands, three reward commands).
6. Hardware acknowledgement to intent: payload.intent_id. All 17 intent_ack events match an intent_sent event. Command, acknowledgement and capture times represent different stages; keep them separate.

For retrospective plots, a window label can be attached to its constituent frames with the explicit qualification that it is a window-level result. For reconstructing the live control state, use publication/event time and carry the latest available result forward; attaching a window label backward to its frames would imply availability before computation completed.

## Boundary cases and clocks

- First behavior window: frames 6164–6166. Recording starts at 6166, so 6164 and 6165 are absent. That first window's aggregate cannot be reconstructed completely from these files.
- Last behavior window ends at 9130. Frame 9131 is recorded, has keypoints, but is outside every behavior window. Leave its behavior label missing for an exact retrospective merge. Carrying the previous state forward is an explicit interpolation choice.
- Controller publication windows are 94.6–105.7 ms and contain two to four frames. Use the explicit frame endpoints; do not reconstruct boundaries by subtracting window_ms from a timestamp.
- capture_rel_ns is a recording-wide clock and continues across video parts. It spans 0.017867347–99.470668255 seconds in the frame data.
- video_frame_index and video_time_ns restart in each video part. Frame 7954 has video_frame_index=1788 and video_time_ns=60.048322861 s in part 0; frame 7955 has video_frame_index=0 and video_time_ns=0.065 s in part 1. Use video_part_id together with either field.
- video_pts uses the stored time base 1/1,000,000 seconds. video_time_ns uses nanoseconds. These represent playback presentation timing, including encoder offsets, and should not be substituted for capture_rel_ns.
- UTC capture endpoints match exactly across JSON and frames. Converting capture UTC to recording-relative time via capture_utc_ns - started_utc_ns differs from stored capture_rel_ns by -245 to +17,345 ns; use the existing exact relative field for joins.
- published_utc_ns occurs 11.356–75.264 ms after capture_utc_ns_last (median 35.690 ms), including processing/transport delay and any inter-host clock difference. It is not the frame's capture timestamp.
- Hardware ts_utc_ns permits time alignment with captured frames, subject to host clock synchronization and command/device latency. The exact seq/intent_id links identify causation without claiming the exact physical actuation frame.
- Environment recording_start and recording_stop events have their own ts_utc_ns. In this export the stop payload's rel_ns repeats the initial value; its last_rel_ns contains the terminal behavior anchor. Do not use stop payload.rel_ns as the stop time.
- Timestamp metadata is synthetic_replay: these clocks align this recording's replay/capture and behavior pipeline, rather than establish the original source video's historical filming time.
- JSON nanosecond timestamps are strings; parse them as 64-bit integers (Python int or JavaScript BigInt), not floating-point JavaScript Number.

## Spatial interpretation and provenance

JSON arena_layout uses source_pixels at 1920×1080; Parquet metadata uses original_image_pixels_top_left_xy at the same dimensions. Spatial overlay needs no resolution scaling at source size. Back is keypoint index 4; the full names are nose, l_eye, r_eye, neck, back, tail, f_l_paw, f_r_paw.

The server's source selects the primary detection per frame by confidence and box area, making it track_id=0. Higher track_id values are alternate detections, not evidence of distinct rats or persistent tracked animal identities. Using all detections to calculate the primary rat trajectory would duplicate frames and change the result.

The behavior JSON does not explicitly bind itself to camera_id, analysis_run_id or model_hash, although its IDs, exact timestamps, frame windows and reproduced back means strongly establish the link to these files. Multiple cameras or reanalyses would require preserving or adding that provenance instead of joining solely on recording_id/frame_id.

No video files or recording manifest were supplied. Frames contain an exact mapping to video_part_id, video_frame_index and video_time_ns, but this audit did not independently decode video or resolve part IDs to video filenames.
