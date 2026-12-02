"""What the capture loop hands to the recorder.

Two streams, deliberately separate (storage_protocol.md S4):

  frames   the picture  -> becomes video.   ~2.6 MB each at 720p
  results  the keypoints -> becomes a table. ~100 bytes each

They are ~27,000x apart in size, which is why they get separate budgets, and
they are rejoined later by frame_id - NEVER by arrival order. Arrival order
works right up until inference is slow or batched, and then every row is
silently off by a frame or two.
"""

import numpy as np

# storage_protocol.md S4. 'missing_result' is added later, at part closure,
# for frames no result ever arrived for - it is not a value capture can emit.
DETECTED = "detected"
NO_DETECTION = "no_detection"
INFERENCE_ERROR = "inference_error"
SKIPPED = "skipped"
DETECTION_STATUSES = (DETECTED, NO_DETECTION, INFERENCE_ERROR, SKIPPED)


class FramePacket:
    """One captured image. `image` MUST be a copy the recorder can keep.

    The capture buffer is reused by the driver, so handing over the original
    array would hand over a window onto whatever is captured next - the
    recording would come out scrambled and look like data corruption rather
    than the aliasing bug it is.
    """

    __slots__ = ("experiment_id", "recording_id", "camera_id", "frame_id",
                 "capture_mono_ns", "capture_utc_ns", "timestamp_source",
                 "image", "width", "height", "pixel_format")

    def __init__(self, experiment_id, recording_id, camera_id, frame_id,
                 capture_mono_ns, capture_utc_ns, timestamp_source,
                 image, pixel_format="bgr24"):
        self.experiment_id = experiment_id
        self.recording_id = recording_id
        self.camera_id = camera_id
        self.frame_id = frame_id
        self.capture_mono_ns = capture_mono_ns
        self.capture_utc_ns = capture_utc_ns
        self.timestamp_source = timestamp_source
        self.image = image
        self.height, self.width = image.shape[:2]
        self.pixel_format = pixel_format

    @property
    def nbytes(self):
        return int(self.image.nbytes) if isinstance(self.image, np.ndarray) else 0


class ResultPacket:
    """Inference output for one frame. Tiny compared to the frame.

    `objects` carries keypoints in ORIGINAL-IMAGE PIXELS under the key
    `keypoints_px`, not the normalized [0, 1] coordinates the WebSocket sends
    (storage_protocol.md S6). The two are not interchangeable: normalized
    coordinates only mean anything alongside the exact width and height they
    were divided by, and an archive is read years later by someone who has the
    Parquet and not the server that wrote it.
    """

    __slots__ = ("experiment_id", "recording_id", "camera_id", "frame_id",
                 "capture_mono_ns", "analysis_run_id", "detection_status",
                 "objects", "infer_ms")

    def __init__(self, experiment_id, recording_id, camera_id, frame_id,
                 capture_mono_ns, detection_status, objects,
                 analysis_run_id=None, infer_ms=None):
        self.experiment_id = experiment_id
        self.recording_id = recording_id
        self.camera_id = camera_id
        self.frame_id = frame_id
        self.capture_mono_ns = capture_mono_ns
        self.analysis_run_id = analysis_run_id
        self.detection_status = detection_status
        self.objects = objects
        self.infer_ms = infer_ms

    @property
    def nbytes(self):
        # ~100 bytes per object; never the reason a queue fills
        return 64 + 128 * len(self.objects or ())
