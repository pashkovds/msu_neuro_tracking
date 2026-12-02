"""The recorder: bounded queues in front, encoder and journal behind.

Thread layout, and why it is this shape:

    capture thread  --submit_frame-->  [frame queue]  --> rec-frame-sink
                    --submit_result->  [result queue] --> rec-result-sink
                                                              |
                                            closed parts -->  rec-finalize

`submit_frame` and `submit_result` are called from the capture loop, so they
never touch disk, never block and never raise. They put a packet in a
byte-bounded queue and return - measured at 0.447 ms p95 for a 2.76 MB frame,
which is the memcpy and nothing else.

Everything expensive happens behind the queue: H.264 encode, SQLite commits,
remux, decode-validation, hashing, Parquet. PyAV releases the GIL during
encode, so the sink thread genuinely runs in parallel with inference rather
than time-slicing against it.

The finalize thread exists so that closing a part - remux, full decode
validation, two Parquet writes, three sha256 passes - cannot stall the encoder
for the second or two it takes. Parts are finalized strictly in order by a
single worker, so part 3 can never be published before part 2.

Asymmetric budgets, on purpose: keypoints are ~14,000x smaller than frames, so
the correct degradation under pressure is "keypoints complete, video has gaps",
never the reverse. The keypoints are the measurement; the video is evidence.
"""

import collections
import os
import queue
import threading
import time

from . import chunks as chunk_builder
from . import encoding, manifest, metadata
from .journal import (DROPPED, ENCODER_ERROR, FAILED, Journal, LOCAL_READY,
                      STORED)
from .layout import (DEFAULT_ANALYSIS_RUN_ID, DEFAULT_RECORD_DIR,
                     configure_ownership, local_path, make_tree,
                     record_root_of)
from .queues import ByteBoundedQueue

# 128 MiB ~ 48 frames ~ 1.6 s of slack at 720p30. Thin by design: buffering more
# only delays the moment you find out the sink cannot keep up.
DEFAULT_FRAME_BYTES = int(os.environ.get("RECORD_QUEUE_BYTES", 128 * 1024 * 1024))
# 16 MiB of ~200-byte results is hours. Effectively "never the bottleneck".
DEFAULT_RESULT_BYTES = int(os.environ.get("RECORD_RESULT_QUEUE_BYTES", 16 * 1024 * 1024))

PART_SECONDS = float(os.environ.get("RECORD_PART_SECONDS", "60"))
KEYFRAME_SECONDS = float(os.environ.get("RECORD_KEYFRAME_SECONDS", "2"))
VIDEO_CODEC = os.environ.get("RECORD_VIDEO_CODEC", "libx264")
VIDEO_PRESET = os.environ.get("RECORD_X264_PRESET", "veryfast")
VIDEO_CRF = int(os.environ.get("RECORD_X264_CRF", "23"))
RESULT_GRACE_S = float(os.environ.get("RECORD_RESULT_GRACE_S", "5"))
JOURNAL_BATCH_S = float(os.environ.get("RECORD_JOURNAL_BATCH_S", "1.0"))
VALIDATE_DECODE = os.environ.get("RECORD_VALIDATE_DECODE", "1").lower() \
    not in ("0", "false", "no", "off")
# "disk" writes a real recording; "null" restores the Stage 2 counting sink,
# which is what the throughput A/B comparison needs as its baseline.
RECORD_SINK = os.environ.get("RECORD_SINK", "disk").strip().lower()
STOP_DEADLINE_S = float(os.environ.get("RECORD_STOP_DEADLINE_S", "60"))
# Stamped into every manifest so a recording can be attributed to a machine
# even after it has travelled. Blank is fine locally and refused at publication
# (s3_routines/publish.py) - three rigs share one bucket.
RECORDER_ID = os.environ.get("RECORDER_ID", "").strip()


class _Durations:
    """Tiny nearest-rank percentile tracker over a trailing window."""

    def __init__(self, keep=600):
        self._v = collections.deque(maxlen=keep)
        self._lock = threading.Lock()

    def add(self, ms):
        with self._lock:
            self._v.append(float(ms))

    def snapshot(self):
        with self._lock:
            v = sorted(self._v)
        if not v:
            return {"n": 0, "mean": None, "p50": None, "p95": None,
                    "max": None}
        def at(p):
            return round(v[min(len(v) - 1, max(0, int(round(p * len(v))) - 1))], 3)
        # p50/max stay for clients/gui.py, which indexes them directly and
        # is frozen as the host-side fallback. mean is what the web panel
        # shows alongside p95.
        return {"n": len(v), "mean": round(sum(v) / len(v), 3),
                "p50": at(0.50), "p95": at(0.95), "max": round(v[-1], 3)}


class Recorder:
    """Bounded local enqueue plus a durable sink.

    Acceptance by submit_frame means 'in memory', NOT 'durably saved'. Durable
    is `LOCAL_READY` in the journal, which happens only after the part has been
    remuxed, decoded back, hashed, fsynced and renamed into place.
    """

    def __init__(self, frame_max_bytes=None, result_max_bytes=None,
                 sink_delay_s=0.0, log=print, record_dir=None, sink=None):
        self.frames = ByteBoundedQueue(frame_max_bytes or DEFAULT_FRAME_BYTES,
                                       "frame queue")
        self.results = ByteBoundedQueue(result_max_bytes or DEFAULT_RESULT_BYTES,
                                        "result queue")
        self._log = log
        self._sink_delay_s = float(sink_delay_s)      # >0 simulates a slow sink
        self._sink_kind = (sink or RECORD_SINK)
        self._record_dir = record_dir or DEFAULT_RECORD_DIR

        self._lock = threading.Lock()
        self._running = False
        self._threads = []
        self._draining_threads = []
        self._finalize_q = queue.Queue()
        self._dropped = collections.deque()
        self._drop_lock = threading.Lock()

        self.frames_sunk = 0
        self.results_sunk = 0
        self.bytes_sunk = 0
        self.fatal = None
        self.detection_counts = {}

        # storage state
        self.journal = None
        self.dirs = None
        self.rec_dir = None
        self.ctx = None
        self.keypoint_names = []
        self._part = None
        self._part_index = 0
        self._start_mono_ns = None
        self._parts_ready = 0
        self._parts_failed = 0
        self._missing_result = 0
        self._late_results = 0
        self._last_manifest = None
        self.encode_ms = _Durations()
        self.finalize_ms = _Durations()

    # ------------------------------------------------------------- preflight
    @staticmethod
    def preflight(codec=None):
        """Called at server startup. Raises EncoderUnavailable if we cannot
        encode - discovering that mid-experiment is not acceptable (S10)."""
        if RECORD_SINK != "disk":
            return {"sink": RECORD_SINK, "codec": None}
        info = encoding.require_encoder(codec or VIDEO_CODEC)
        import pyarrow  # noqa: F401  - fail now, not at the first part close
        return {"sink": "disk", **info}

    # ------------------------------------------------------------- lifecycle
    def start(self, session=None, source_width=None, source_height=None,
              nominal_fps=None, model_name=None, model_hash=None,
              keypoint_names=None, conf_threshold=None, camera_settings=None,
              source_mode=None, primary_selection=None, skeleton=None,
              arena=None, identity=None, vis_min=None, infer_device=None,
              protocol_snapshot=None, smart_target_selection=False):
        """Begin recording the given session. `session` is SessionManager.describe().

        `identity` - the four registry ids and the session, from
        recorder/identity.py - is required whenever anything is written to
        disk, because every object's key is built from it. Refused here rather
        than at the manifest: the manifest is written at STOP, and a recording
        that captured half an hour and then failed to describe itself is the
        worst possible moment to find out.
        `protocol_snapshot` is the unwrapped authored protocol adopted by the
        server. It is serialized into the journal before capture threads start,
        so later edits cannot affect finalization or crash recovery.
        """
        with self._lock:
            if self._running:
                return self.status()
            if session is not None and self._sink_kind == "disk" and not identity:
                raise ValueError(
                    "cannot start recording without an identity - the archive "
                    "ids (arena, protocol, rat, operator) and the session they "
                    "resolve to decide every object key. See "
                    "recorder/identity.py; the server resolves this in "
                    "/recording/start.")
            for q in (self.frames, self.results):
                q.open()
                q.reset_counters()
            self.frames_sunk = self.results_sunk = self.bytes_sunk = 0
            self.fatal = None
            self.detection_counts = {}
            self._dropped.clear()
            self._part = None
            self._part_index = 0
            self._parts_ready = self._parts_failed = 0
            self._missing_result = self._late_results = 0
            self._last_manifest = None
            self._finalize_q = queue.Queue()

            if session is not None and self._sink_kind == "disk":
                self._open_storage(session, source_width, source_height,
                                   nominal_fps, model_name, model_hash,
                                   keypoint_names, conf_threshold,
                                   camera_settings, source_mode,
                                   primary_selection, skeleton, arena,
                                   identity, vis_min, infer_device,
                                   protocol_snapshot, smart_target_selection)
            else:
                self.journal = None
                self._start_mono_ns = int(session["started_mono_ns"]) if session \
                    else time.monotonic_ns()

            self._running = True
            self._threads = [
                threading.Thread(target=self._frame_sink, daemon=True,
                                 name="rec-frame-sink"),
                threading.Thread(target=self._result_sink, daemon=True,
                                 name="rec-result-sink"),
                threading.Thread(target=self._finalize_loop, daemon=True,
                                 name="rec-finalize"),
            ]
            for t in self._threads:
                t.start()
        return self.status()

    def _open_storage(self, session, width, height, fps, model_name, model_hash,
                      keypoint_names, conf_threshold, camera_settings,
                      source_mode, primary_selection=None, skeleton=None,
                      arena=None, identity=None, vis_min=None,
                      infer_device_=None, protocol_snapshot=None, smart_target_selection=False):
        # Decided once per recording, so a mount that changed since boot is
        # picked up without a restart.
        configure_ownership(self._record_dir, log=self._log)
        self._start_mono_ns = int(session["started_mono_ns"])
        # The identity resolved at start IS the path - see layout.local_path.
        # `identity` is required here for the same reason Recorder.start refuses
        # without one: there is no second place a recording could go.
        self.rec_dir = local_path(self._record_dir, identity,
                                  session["recording_id"])
        # One analysis run per recording, so its id is fixed rather than
        # claimed. It is still written to the manifest and every chunk.
        analysis_run_id = DEFAULT_ANALYSIS_RUN_ID
        self.dirs = make_tree(self.rec_dir, session["camera_id"])
        self.journal = Journal(os.path.join(self.rec_dir, "journal.sqlite"),
                               batch_seconds=JOURNAL_BATCH_S)
        self.ctx = {
            "experiment_id": session["experiment_id"],
            "recording_id": session["recording_id"],
            "camera_id": session["camera_id"],
            "analysis_run_id": analysis_run_id,
            "source_width": width, "source_height": height,
            "nominal_fps": fps, "model_hash": model_hash,
            "model_name": model_name,
            "timestamp_source": session.get("timestamp_source"),
            "primary_selection": primary_selection,
        }
        self.keypoint_names = list(keypoint_names or [])
        self.journal.set_meta(
            schema_version=1,
            experiment_id=session["experiment_id"],
            recording_id=session["recording_id"],
            camera_id=session["camera_id"],
            analysis_run_id=analysis_run_id,
            name=session.get("name"), subject_id=session.get("subject_id"),
            notes=session.get("notes"),
            started_utc=session.get("started_utc"),
            started_utc_ns=int(session["started_utc_ns"]),
            started_mono_ns=self._start_mono_ns,
            timestamp_source=session.get("timestamp_source"),
            source_mode=source_mode or session.get("source_mode"),
            source_width=width, source_height=height, nominal_fps=fps,
            primary_selection=primary_selection,
            model_name=model_name, model_hash=model_hash,
            # Which device inferred these keypoints. Provenance: a rerun on
            # a different device is a different run, and a recording that
            # cannot say where it was inferred cannot be compared to one
            # that can.
            infer_device=infer_device_,
            keypoint_names=self.keypoint_names, conf_threshold=conf_threshold,
            # the lines a viewer joins the keypoints with; recorded so a later
            # model change cannot redraw an old session with a new shape
            skeleton=[list(e) for e in skeleton] if skeleton else None,
            camera_settings=camera_settings or {},
            # the feeders in force at the start (static_keypoints.md), or None
            arena=arena,
            # JSON serialization freezes the adopted protocol at start. Session
            # metadata and recovery use this, without reading a local or S3
            # protocol that may have changed since the experiment began.
            protocol_snapshot=protocol_snapshot,
            smart_target_selection=smart_target_selection,
            # Where this recording belongs in the archive: the four registry ids
            # and the session they were resolved into (recorder/identity.py).
            # Fixed at the start, so a PUT /identity mid-recording cannot move a
            # run that is already being written.
            identity=dict(identity) if identity else None,
            # The keypoint floor actually in force, not the one .env booted
            # with - it is tunable from the panel, and the session metadata has
            # to record what the run was analysed at.
            vis_min=vis_min,
            video_codec=VIDEO_CODEC, video_preset=VIDEO_PRESET, video_crf=VIDEO_CRF,
            part_seconds=PART_SECONDS, keyframe_seconds=KEYFRAME_SECONDS,
            result_grace_s=RESULT_GRACE_S,
            recorder_info={"validate_decode": VALIDATE_DECODE,
                           "frame_queue_bytes": self.frames.max_bytes,
                           "result_queue_bytes": self.results.max_bytes,
                           # Which machine recorded this. It rides in the
                           # manifest so a rig that learns about the recording
                           # from S3 can attribute it without trusting the
                           # publication pointer that led it there.
                           "recorder_id": RECORDER_ID or None})
        self._log(f"[recorder] writing to {self.rec_dir}")

    def stop(self, timeout=None, capture_status="STOPPED", status_detail=None):
        """Stop accepting, drain, close the part, finalize, write the manifest.

        Bounded by RECORD_STOP_DEADLINE_S (default 60 s). Returns a summary.
        """
        deadline = time.monotonic() + (timeout if timeout is not None
                                       else STOP_DEADLINE_S)
        with self._lock:
            if not self._running:
                return self._last_summary()
            self._running = False
            threads = list(self._threads)
            self._draining_threads = threads
            self._threads = []

        # 1. stop accepting; the sinks keep draining what is already queued
        for q in (self.frames, self.results):
            q.close()
        for t in threads:
            if t.name != "rec-finalize":
                t.join(timeout=max(0.1, deadline - time.monotonic()))

        # 2. close the open part and hand it to the finalizer
        if self._part is not None:
            self._close_part(reason="recording stopped")

        # 3. let the finalizer drain, then let it exit
        self._finalize_q.put(None)
        for t in threads:
            if t.name == "rec-finalize":
                t.join(timeout=max(0.1, deadline - time.monotonic()))
                if t.is_alive():
                    self._log(f"[recorder] finalizer still running at the "
                              f"{STOP_DEADLINE_S:.0f}s deadline - the manifest "
                              f"will report the unfinished parts")

        summary = self._write_manifest(capture_status, status_detail)
        if self.journal is not None:
            self.journal.close()
            self.journal = None
        return summary

    @property
    def running(self):
        return self._running

    # ---------------------------------------------------- capture thread API
    def submit_frame(self, packet):
        """Returns (accepted, reason). Caller must already own `packet.image`."""
        if not self._running:
            return False, "recorder not running"
        ok, reason = self.frames.put(packet, packet.nbytes)
        if not ok:
            # Record WHICH frame was lost. "some frames were dropped" is not a
            # usable statement about an experiment; "frames 1841-1889 have no
            # video, their keypoints are intact" is.
            with self._drop_lock:
                self._dropped.append((packet.frame_id, packet.capture_mono_ns,
                                      packet.capture_utc_ns, reason))
            self._raise_fatal(f"frame queue overflow: {reason}")
        return ok, reason

    def submit_result(self, packet):
        if not self._running:
            return False, "recorder not running"
        st = packet.detection_status
        self.detection_counts[st] = self.detection_counts.get(st, 0) + 1
        ok, reason = self.results.put(packet, packet.nbytes)
        if not ok:
            self._raise_fatal(f"result queue overflow: {reason}")
        return ok, reason

    def _raise_fatal(self, detail):
        if self.fatal is None:
            self.fatal = detail
            self._log(f"[recorder] RECORDING INCOMPLETE - {detail}")
            self._log("[recorder] the experiment is NOT stopped; that decision "
                      "belongs to the controller")
            if self.journal is not None:
                self.journal.event("error", detail)

    # ------------------------------------------------------------ frame sink
    def _frame_sink(self):
        while True:
            item, nbytes = self.frames.get(timeout=0.25)
            self._drain_drops()
            if item is None:
                if not self._running:
                    self._drain_drops()
                    return
                continue
            packet = item
            if self._sink_delay_s:
                time.sleep(self._sink_delay_s)
            try:
                if self.journal is not None:
                    self._encode(packet)
            except Exception as e:                    # never kill the sink
                self._on_encoder_error(packet, e)
            finally:
                self.frames_sunk += 1
                self.bytes_sunk += nbytes
                packet.image = None       # release the 2.76 MB copy promptly

    def _encode(self, packet):
        rel_ns = packet.capture_mono_ns - self._start_mono_ns
        part = self._part
        if part is not None and (
                rel_ns - part.start_rel_ns >= PART_SECONDS * 1e9
                or (part.crop_w, part.crop_h) != (packet.width - packet.width % 2,
                                                  packet.height - packet.height % 2)):
            self._close_part(reason=None)
            part = None
        if part is None:
            part = self._open_part(rel_ns, packet)

        t0 = time.perf_counter()
        mapping = part.append(packet.image, rel_ns, packet.frame_id)
        self.encode_ms.add((time.perf_counter() - t0) * 1000.0)
        self.journal.add_frame(packet.frame_id, rel_ns, packet.capture_utc_ns,
                               STORED, **mapping)

    def _open_part(self, rel_ns, packet):
        idx = self._part_index
        self._part_index += 1
        part = encoding.OpenPart(
            idx, self.dirs["video"], packet.width, packet.height,
            nominal_fps=self.ctx.get("nominal_fps") or 30,
            codec=VIDEO_CODEC, preset=VIDEO_PRESET, crf=VIDEO_CRF,
            keyframe_seconds=KEYFRAME_SECONDS,
            start_rel_ns=rel_ns, first_frame_id=packet.frame_id)
        self._part = part
        self.journal.open_part(idx, part.part_id, rel_ns, packet.frame_id)
        self._log(f"[recorder] part {idx} open at "
                  f"{rel_ns / 1e9:.1f}s ({part.crop_w}x{part.crop_h})")
        return part

    def _close_part(self, reason=None):
        part = self._part
        self._part = None
        if part is None:
            return
        err = part.close()
        if self.journal is not None:
            self.journal.update_part(
                part.index, state="CLOSED", end_rel_ns=part.end_rel_ns(),
                last_frame_id=part.last_frame_id, frame_count=part.frames,
                reason=err or reason)
        # Give inference time to catch up before we call anything missing.
        self._finalize_q.put((part, time.monotonic() + RESULT_GRACE_S))

    def _on_encoder_error(self, packet, exc):
        rel_ns = packet.capture_mono_ns - self._start_mono_ns
        detail = f"encode failed on frame {packet.frame_id}: {exc!r}"
        self._log(f"[recorder] {detail}")
        if self.journal is not None:
            self.journal.add_frame(packet.frame_id, rel_ns, packet.capture_utc_ns,
                                   ENCODER_ERROR,
                                   part_index=self._part.index if self._part else None,
                                   reason=str(exc)[:300])
            self.journal.event("error", detail, rel_ns)
        # One bad frame closes the part rather than poisoning the rest of it;
        # the next frame opens a clean one.
        self._close_part(reason=detail)

    def _drain_drops(self):
        if not self._dropped:
            return
        with self._drop_lock:
            pending, self._dropped = list(self._dropped), collections.deque()
        if self.journal is None:
            return
        part_index = self._part.index if self._part else None
        for frame_id, mono_ns, utc_ns, reason in pending:
            self.journal.add_frame(frame_id, mono_ns - self._start_mono_ns, utc_ns,
                                   DROPPED, part_index=part_index,
                                   reason=reason[:300])

    # ----------------------------------------------------------- result sink
    def _result_sink(self):
        while True:
            item, _ = self.results.get(timeout=0.25)
            if item is None:
                if not self._running:
                    return
                continue
            packet = item
            self.results_sunk += 1
            if self.journal is None:
                continue
            try:
                rel_ns = packet.capture_mono_ns - self._start_mono_ns
                self.journal.add_result(
                    packet.frame_id, rel_ns, packet.detection_status,
                    packet.objects, infer_ms=packet.infer_ms)
            except Exception as e:                    # pragma: no cover
                self._log(f"[recorder] journalling result "
                          f"{packet.frame_id} failed: {e!r}")

    # -------------------------------------------------------- finalize thread
    def _finalize_loop(self):
        while True:
            job = self._finalize_q.get()
            if job is None:
                return
            part, not_before = job
            # wait out the result grace interval, but stay responsive to stop()
            while time.monotonic() < not_before:
                time.sleep(0.05)
            try:
                self._finalize_part(part)
            except Exception as e:                    # pragma: no cover
                import traceback
                self._parts_failed += 1
                self._log(f"[recorder] finalizing part {part.index} failed: {e!r}"
                          + os.linesep + traceback.format_exc())
                if self.journal is not None:
                    self.journal.update_part(part.index, state=FAILED,
                                             reason=str(e)[:300])
                    self.journal.event("error",
                                       f"finalize part {part.index}: {e!r}")

    def _reconcile_pts(self, part_index, info):
        """Measure the encoder's timestamp shift for a finished part and keep
        it with the part, so its chunks are written in presentation time."""
        probe_pts = (info.get("probe") or {}).get("pts")
        if probe_pts is None:
            # RECORD_VALIDATE_DECODE=0: nothing was decoded, nothing measured
            self.journal.event("warning", f"part {part_index}: presentation "
                                          f"timestamps not verified (decode off)")
            return
        offset, reason = chunk_builder.pts_offset(
            self.journal.frames_for_part(part_index), probe_pts)
        self.journal.update_part(part_index, pts_offset=offset)
        if offset is None:
            self.journal.event("warning", f"part {part_index}: {reason}")
            self._log(f"[recorder] part {part_index}: {reason} - its video times "
                      f"are left as encoded and marked unverified")

    def _finalize_part(self, part):
        if self.journal is None:
            return
        t0 = time.perf_counter()
        info = encoding.finalize(part, validate_decode=VALIDATE_DECODE)
        if info["state"] != LOCAL_READY:
            self._parts_failed += 1
            self.journal.update_part(part.index, state=FAILED,
                                     end_rel_ns=info.get("end_rel_ns"),
                                     frame_count=info.get("frame_count"),
                                     reason=info.get("reason"))
            self.journal.event("error", f"part {part.index} not published: "
                                        f"{info.get('reason')}")
            self._raise_fatal(f"video part {part.index} failed validation: "
                              f"{info.get('reason')}")
            # The metadata is still worth having: the keypoints for these
            # frames are intact even though the video is not.
        else:
            self._parts_ready += 1
            self.journal.update_part(
                part.index, state=LOCAL_READY, path=info["path"],
                sha256=info["sha256"], size_bytes=info["size_bytes"],
                end_rel_ns=info["end_rel_ns"], frame_count=info["frame_count"],
                last_frame_id=info["last_frame_id"],
                probe_frame_count=info.get("probe_frame_count"),
                probe_duration_ns=info.get("probe_duration_ns"),
                time_base_num=info["time_base_num"],
                time_base_den=info["time_base_den"])
            self._reconcile_pts(part.index, info)

        _, _, stats = chunk_builder.build_part_chunks(
            self.journal, part.index, self.dirs, self.ctx, self.keypoint_names)
        self._missing_result += stats.get("missing_result", 0)
        self.journal.set_meta(missing_result_total=self._missing_result)
        self.finalize_ms.add((time.perf_counter() - t0) * 1000.0)
        self._log(f"[recorder] part {part.index} {info['state']}: "
                  f"{stats.get('frames')} frames, {stats.get('keypoints')} keypoint "
                  f"rows, {stats.get('missing_result')} missing, "
                  f"{(time.perf_counter() - t0):.1f}s")

    # --------------------------------------------------------------- manifest
    def _write_manifest(self, capture_status, status_detail):
        if self.journal is None:
            self._last_manifest = None
            return self._last_summary()
        self.journal.set_meta(
            fatal=self.fatal,
            late_results_total=self._late_results,
            missing_result_total=self._missing_result,
            queue_rejections={"frames": self.frames.rejected,
                              "frame_bytes": self.frames.rejected_bytes,
                              "results": self.results.rejected})
        doc = manifest.build(self.journal, self.rec_dir, capture_status,
                             status_detail)
        written = manifest.write(doc, self.rec_dir)
        self._last_manifest = {**written, "complete": doc["recording"]["complete"],
                               "parts": len(doc["parts"]),
                               "objects": len(doc["objects"]),
                               "gaps": doc["gaps"], "dir": self.rec_dir}
        self._log(f"[recorder] manifest {os.path.basename(written['path'])}: "
                  f"{len(doc['parts'])} parts, {len(doc['objects'])} objects, "
                  f"complete={doc['recording']['complete']}")
        self._write_session_metadata(doc)
        return self._last_summary()

    def _write_session_metadata(self, doc):
        """The protocol / rat / session documents of s3_layout.md.

        After the manifest, deliberately: these describe the session, the
        manifest describes the recording, and the recording is the thing that
        cannot be reproduced. Nothing here can fail a stop - write_all reports
        problems and returns.
        """
        identity = doc.get("identity")
        if not identity:
            return
        meta = self.journal.meta()
        result = metadata.write_all(
            record_root_of(self.rec_dir), identity,
            camera={"width": meta.get("source_width"),
                    "height": meta.get("source_height"),
                    "fps": meta.get("nominal_fps")},
            tracking={"model_name": meta.get("model_name"),
                      "yolo_conf": meta.get("conf_threshold"),
                      "vis_min": meta.get("vis_min")},
            recording_id=meta.get("recording_id"),
            arena=meta.get("arena"), log=self._log,
            protocol_snapshot=meta.get("protocol_snapshot", metadata.PROTOCOL_UNSET),
            smart_target_selection=meta.get("smart_target_selection", False))
        if self._last_manifest is not None:
            self._last_manifest["session"] = {
                "experiment_id": identity.get("experiment_id"),
                "recordings": result.get("recordings"),
                "protocol_mismatch": result.get("protocol_mismatch"),
            }

    def _last_summary(self):
        return {"manifest": self._last_manifest, "dir": self.rec_dir,
                "parts_ready": self._parts_ready, "parts_failed": self._parts_failed,
                "missing_result": self._missing_result}

    # ----------------------------------------------------------------- status
    def status(self):
        return {
            "running": self._running,
            "finalizing": not self._running and any(t.is_alive() for t in self._draining_threads),
            "sink": self._sink_kind,
            "dir": self.rec_dir,
            "fatal": self.fatal,
            "complete": self.fatal is None and self._parts_failed == 0,
            "frames": {**self.frames.snapshot(), "sunk": self.frames_sunk},
            "results": {**self.results.snapshot(), "sunk": self.results_sunk},
            "bytes_sunk": self.bytes_sunk,
            "detection_counts": dict(self.detection_counts),
            "parts": {"open": None if self._part is None else self._part.index,
                      "ready": self._parts_ready, "failed": self._parts_failed,
                      "pending_finalize": self._finalize_q.qsize()},
            "missing_result": self._missing_result,
            "encode_ms": self.encode_ms.snapshot(),
            "finalize_ms": self.finalize_ms.snapshot(),
            "manifest": self._last_manifest,
        }
