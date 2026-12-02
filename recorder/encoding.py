"""H.264 encoding, part rotation, and the close-validate-publish dance.

Why parts at all (storage_protocol.md S5): a normal MP4 keeps its index at the
END of the file. One four-hour recording that loses power in hour three is not
"three hours of video" - it is an unindexed blob. Sixty-second parts turn a
power cut into "we lost at most the last minute", and every earlier part is
already validated, hashed and immutable.

Two properties this module is careful about:

  * **PTS come from the capture clock, never from a frame counter.** Multiplying
    a frame index by a nominal 1/30 s looks right and silently compresses time
    whenever the camera actually delivered 14.94 fps - an hour of behaviour
    would be played back as 59.8 minutes and every keypoint would drift
    steadily out of sync with the video. PTS is
    `(capture_mono_ns - part_start_mono_ns)` in microseconds, full stop.

  * **The active file is never overwritten.** Close writes a *new* faststart
    file at a different path, validates it by decoding, hashes it, and only
    then renames it into place. If validation fails, the fragmented original
    is kept as evidence rather than replaced by something unproven.

Each part starts on a keyframe by construction (it is the first frame of a new
file), so part boundaries are always seekable. Boundaries are recorded facts -
the real rel_ns of the first and last frame - and are never recomputed by
dividing elapsed time by a part length.
"""

import hashlib
import os
import uuid
from fractions import Fraction

from .layout import video_fragment_name, video_part_name
from .layout import atomic_publish, exists, fsync_dir, getsize, long_path

TIME_BASE_NUM = 1
TIME_BASE_DEN = 1_000_000          # microseconds

_av = None


def av():
    """Import PyAV lazily so the rest of the package is importable without it."""
    global _av
    if _av is None:
        import av as _module
        _av = _module
    return _av


class EncoderUnavailable(RuntimeError):
    """No usable H.264 encoder. Raised at startup, never mid-experiment."""


def require_encoder(codec_name):
    """storage_protocol.md S10: fail loudly at startup, not on frame 900.

    Discovering a missing encoder halfway through an experiment means the
    animal has already done the thing you were trying to record.
    """
    try:
        module = av()
    except Exception as e:                      # pragma: no cover - import guard
        raise EncoderUnavailable(
            f"PyAV is not installed ({e!r}) - recording cannot encode video. "
            f"pip install av") from e
    try:
        codec = module.codec.Codec(codec_name, "w")
    except Exception as e:
        raise EncoderUnavailable(
            f"no encoder named {codec_name!r} in this PyAV/ffmpeg build "
            f"({e!r}). Set RECORD_VIDEO_CODEC to one that exists "
            f"(libopenh264 and h264_nvenc are the usual alternatives).") from e
    return {"codec": codec.name, "long_name": getattr(codec, "long_name", "")}


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(long_path(path), "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


class OpenPart:
    """One video part being written. Not thread-safe; owned by the frame sink."""

    def __init__(self, index, video_dir, width, height, nominal_fps,
                 codec="libx264", preset="veryfast", crf=23,
                 keyframe_seconds=2.0, start_rel_ns=0, first_frame_id=None):
        self.index = int(index)
        self.part_id = str(uuid.uuid4())
        self.video_dir = video_dir
        self.start_rel_ns = int(start_rel_ns)
        self.first_frame_id = first_frame_id
        self.last_frame_id = first_frame_id
        self.last_rel_ns = int(start_rel_ns)
        self.prev_rel_ns = None
        self.frame_interval_ns = None      # measured, for the exclusive end bound
        self.frames = 0
        self.error = None

        # yuv420p subsamples chroma 2x2, so both dimensions must be even. Crop
        # rather than scale: a crop is a recorded, invertible fact; a rescale
        # silently changes every stored pixel coordinate's meaning.
        self.crop_w = width - (width % 2)
        self.crop_h = height - (height % 2)
        self.cropped = (self.crop_w, self.crop_h) != (width, height)

        self.frag_path = os.path.join(video_dir, video_fragment_name(self.index))
        m = av()
        # fragmented MP4 while active: each fragment carries its own index, so a
        # file that is cut short mid-write is still decodable up to the last
        # complete fragment instead of being an unreadable blob.
        # flush_packets: write each packet straight through instead of sitting
        # in ffmpeg's 32 KB userspace buffer. On a SIGKILL that buffer is simply
        # gone, so without this the file on disk can be a fragment or two behind
        # the frames the journal says were encoded - and recovery then reports a
        # tail loss that only existed because of buffering. Costs write() calls,
        # not fsyncs.
        self._container = m.open(
            self.frag_path, mode="w", format="mp4",
            options={"movflags": "frag_keyframe+empty_moov+default_base_moof",
                     "flush_packets": "1"})
        rate = Fraction(max(1, int(round(nominal_fps or 30))), 1)
        self._stream = self._container.add_stream(codec, rate=rate)
        self._stream.width = self.crop_w
        self._stream.height = self.crop_h
        self._stream.pix_fmt = "yuv420p"

        # BOTH time bases must be microseconds, not just the stream's.
        # `rate=15` leaves the CODEC context on a 1/15 s grid, and the encoder
        # then snaps every timestamp onto it: two frames 66 ms apart that the
        # camera actually delivered 55 ms and 78 ms into the second collapse
        # onto the same tick, and the muxer rejects the second one with
        # "non monotonically increasing dts". That is the nominal-fps
        # assumption sneaking back in one layer below the PTS we compute -
        # real capture is never exactly CFR, so the encoder must be told the
        # stream is VFR and given the full microsecond resolution to work in.
        tb = Fraction(TIME_BASE_NUM, TIME_BASE_DEN)
        self._stream.time_base = tb
        self._stream.codec_context.time_base = tb
        try:
            self._stream.codec_context.framerate = Fraction(0, 1)   # unknown / VFR
        except (AttributeError, ValueError):                        # pragma: no cover
            pass
        opts = {}
        if codec == "libx264":
            gop = max(1, int(round((nominal_fps or 30) * keyframe_seconds)))
            opts = {"preset": str(preset), "crf": str(crf), "g": str(gop)}
        elif codec == "h264_nvenc":
            gop = max(1, int(round((nominal_fps or 30) * keyframe_seconds)))
            opts = {"preset": str(preset), "cq": str(crf), "g": str(gop)}
        self._stream.options = opts
        self._last_pts = -1

    # ------------------------------------------------------------------ write
    def append(self, image_bgr, rel_ns, frame_id):
        """Encode one frame. Returns the mapping row for the frames Parquet."""
        m = av()
        if self.cropped:
            image_bgr = image_bgr[:self.crop_h, :self.crop_w]

        video_time_ns = int(rel_ns) - self.start_rel_ns
        pts = video_time_ns // 1000
        if pts <= self._last_pts:
            # Two frames inside the same microsecond, or a source whose clock
            # did not advance. PTS must be strictly increasing or the muxer
            # drops frames; nudge and record that we did.
            pts = self._last_pts + 1
            video_time_ns = pts * 1000
        self._last_pts = pts

        frame = m.VideoFrame.from_ndarray(image_bgr, format="bgr24")
        frame.pts = pts
        frame.time_base = Fraction(TIME_BASE_NUM, TIME_BASE_DEN)
        for packet in self._stream.encode(frame):
            self._container.mux(packet)

        index = self.frames
        self.frames += 1
        if self.first_frame_id is None:
            self.first_frame_id = frame_id
        self.last_frame_id = frame_id
        if self.prev_rel_ns is not None:
            self.frame_interval_ns = int(rel_ns) - self.prev_rel_ns
        self.prev_rel_ns = int(rel_ns)
        self.last_rel_ns = int(rel_ns)
        return {"video_part_id": self.part_id, "part_index": self.index,
                "video_frame_index": index, "video_pts": pts,
                "video_time_ns": video_time_ns}

    def end_rel_ns(self):
        """Exclusive end of the part, in experiment-relative ns.

        The last frame is *displayed* for one frame interval, so the part does
        not end at its capture time. The interval used is the measured gap
        between the last two frames of this part - never 1/nominal_fps, which
        is exactly the assumption that produces drift.
        """
        step = self.frame_interval_ns or 0
        return self.last_rel_ns + step + (1 if step == 0 else 0)

    def close(self):
        """Flush the encoder and close the fragmented file."""
        try:
            for packet in self._stream.encode(None):
                self._container.mux(packet)
        except Exception as e:                      # pragma: no cover
            self.error = f"encoder flush failed: {e!r}"
        finally:
            try:
                self._container.close()
            except Exception as e:                  # pragma: no cover
                self.error = self.error or f"container close failed: {e!r}"
        return self.error


def probe(path, decode=True):
    """Open the finished file and report what is actually in it.

    This is the independent check for exit criterion 5: the frame count and
    duration here come from decoding the bytes, not from what the encoder was
    told to do.
    """
    m = av()
    info = {"frames": None, "duration_ns": None, "width": None, "height": None,
            "codec": None, "container_time_base": None, "first_pts": None,
            "last_pts": None, "pts": None}
    with m.open(path) as container:
        stream = container.streams.video[0]
        info["width"], info["height"] = stream.codec_context.width, stream.codec_context.height
        info["codec"] = stream.codec_context.name
        if stream.time_base:
            info["container_time_base"] = [stream.time_base.numerator,
                                           stream.time_base.denominator]
        if container.duration:
            # container.duration is in av.time_base units (microseconds)
            info["duration_ns"] = int(container.duration) * 1000
        if decode:
            n = 0
            first = last = None
            pts = []
            for frame in container.decode(stream):
                if first is None:
                    first = frame.pts
                last = frame.pts
                pts.append(frame.pts)
                n += 1
            info["frames"] = n
            info["first_pts"], info["last_pts"] = first, last
            # every presented timestamp, in stream time_base units: what the
            # recorder reconciles the journal's PTS against (chunks.pts_offset)
            info["pts"] = sorted(p for p in pts if p is not None)
        elif stream.frames:
            info["frames"] = int(stream.frames)
    return info


def first_presented_pts_ns(path_or_url, packets=64):
    """The earliest presentation timestamp in the first packets, in ns.

    B-frame reordering can put a later-presented frame first in decode order,
    so the minimum over the first GOP's worth is taken, not the first packet.
    Works on a local path or an http(s) URL (only the front of the file is
    read: parts are faststart).
    """
    m = av()
    with m.open(path_or_url) as container:
        stream = container.streams.video[0]
        tb = stream.time_base
        pts = []
        for packet in container.demux(stream):
            if packet.pts is not None:
                pts.append(packet.pts)
            if len(pts) >= packets:
                break
    if not pts:
        raise ValueError("no video packets")
    return int(min(pts) * tb.numerator * 1_000_000_000 // tb.denominator)


def finalize(open_part, validate_decode=True):
    """Remux to a faststart MP4 at a new path, validate, hash, publish.

    Returns a dict describing the published part, or one with `state='FAILED'`
    and the fragmented file left untouched for salvage.
    """
    frag = open_part.frag_path
    out = {"part_index": open_part.index, "video_part_id": open_part.part_id,
           "frame_count": open_part.frames, "start_rel_ns": open_part.start_rel_ns,
           "end_rel_ns": open_part.end_rel_ns(),
           "first_frame_id": open_part.first_frame_id,
           "last_frame_id": open_part.last_frame_id,
           "time_base_num": TIME_BASE_NUM, "time_base_den": TIME_BASE_DEN,
           "cropped": open_part.cropped,
           "encode_size": [open_part.crop_w, open_part.crop_h]}

    if open_part.frames == 0:
        out.update(state="FAILED", reason="part closed with zero frames")
        _unlink(frag)
        return out
    if not exists(frag):
        out.update(state="FAILED", reason="fragmented file missing after close")
        return out

    published = publish_fragment(frag, open_part.video_dir, open_part.index,
                                 expected_frames=open_part.frames,
                                 validate_decode=validate_decode)
    out.update(published)
    if out["state"] == "LOCAL_READY":
        out["reason"] = open_part.error
    return out


def salvage(frag_path, video_dir, part_index, expected_frames=None):
    """Recover a part whose writer died before close (storage_protocol.md S5).

    The fragmented container is decodable up to its last complete fragment, so
    what survives is real video - but the tail is uncertain by definition, and
    the caller must record it as such rather than publishing it as clean. The
    decoded frame count is never trusted to match what the journal expected:
    the difference IS the gap, and it gets reported.
    """
    out = publish_fragment(frag_path, video_dir, part_index,
                           expected_frames=None, validate_decode=True)
    if out.get("state") != "LOCAL_READY":
        # The remux needs to read the file end to end, and a torn final
        # fragment can make the demuxer reject the whole thing. A fragmented
        # MP4 is already a valid, playable MP4 though - it just has its index
        # spread through the file instead of at the front. So fall back to
        # publishing the fragment itself: worse to seek, infinitely better
        # than discarding video that decodes.
        out = _publish_as_is(frag_path, video_dir, part_index,
                             remux_error=out.get("reason"))
    out["salvaged"] = True
    probe_frames = (out.get("probe") or {}).get("frames")
    if expected_frames is not None and probe_frames is not None:
        out["expected_frames"] = expected_frames
        out["lost_tail_frames"] = max(0, int(expected_frames) - int(probe_frames))
    return out


def _publish_as_is(frag, video_dir, part_index, remux_error=None):
    """Last-resort salvage: hash and publish the fragmented file unchanged.

    Decoded first, so we never publish something that is not video. Whatever
    decodes is what the part contains, and the count is recorded rather than
    assumed.
    """
    if not exists(frag):
        return {"state": "FAILED", "reason": f"no fragment at {frag}"}
    try:
        info = probe(frag, decode=True)
    except Exception as e:
        return {"state": "FAILED",
                "reason": f"remux failed ({remux_error}) and the fragment does "
                          f"not decode either: {e!r}"}
    if not info.get("frames"):
        return {"state": "FAILED",
                "reason": f"remux failed ({remux_error}) and the fragment "
                          f"contains no decodable frames"}
    digest = sha256_file(frag)
    final = os.path.join(video_dir, video_part_name(part_index))
    atomic_publish(frag, final)
    fsync_dir(video_dir)
    return {"state": "LOCAL_READY", "path": final, "sha256": digest,
            "size_bytes": getsize(final), "probe": info,
            "probe_frame_count": info.get("frames"),
            "probe_duration_ns": info.get("duration_ns"), "faststart": False,
            "reason": f"published unremuxed (not faststart): {remux_error}"}


def publish_fragment(frag, video_dir, part_index, expected_frames=None,
                     validate_decode=True):
    """remux -> validate -> hash -> atomic rename. Shared by close and salvage."""
    m = av()
    out = {}
    if not exists(frag):
        return {"state": "FAILED", "reason": f"no fragment at {frag}"}
    remuxed = os.path.join(video_dir, f"vid_{part_index:05d}.faststart.tmp")
    try:
        # Stream copy: no re-encode, so this cannot change a single pixel. It
        # only moves the index to the front of the file so playback can start
        # without downloading the whole object.
        with m.open(frag) as src, m.open(remuxed, mode="w", format="mp4",
                                         options={"movflags": "faststart"}) as dst:
            in_stream = src.streams.video[0]
            # PyAV renamed this: >=10 has add_stream_from_template, older
            # builds only accept add_stream(template=...). Both copy the codec
            # parameters without touching the encoded bitstream.
            if hasattr(dst, "add_stream_from_template"):
                out_stream = dst.add_stream_from_template(in_stream)
            else:
                out_stream = dst.add_stream(template=in_stream)
            for packet in src.demux(in_stream):
                if packet.dts is None:      # flush packet from the demuxer
                    continue
                packet.stream = out_stream
                dst.mux(packet)
    except Exception as e:
        out.update(state="FAILED", reason=f"remux failed: {e!r}")
        _unlink(remuxed)
        return out

    try:
        info = probe(remuxed, decode=validate_decode)
    except Exception as e:
        out.update(state="FAILED", reason=f"validation could not open the file: {e!r}")
        _unlink(remuxed)
        return out

    out["probe"] = info
    if expected_frames is not None and validate_decode \
            and info["frames"] != expected_frames:
        # Do NOT publish. A mismatch means the frame->time mapping in the
        # Parquet would point at frames that are not there.
        out.update(state="FAILED",
                   reason=f"decoded {info['frames']} frames, encoder was given "
                          f"{expected_frames}")
        _unlink(remuxed)
        return out

    digest = sha256_file(remuxed)
    final = os.path.join(video_dir, video_part_name(part_index))
    atomic_publish(remuxed, final)
    _unlink(frag)
    fsync_dir(video_dir)

    out.update(state="LOCAL_READY", path=final, sha256=digest,
               size_bytes=getsize(final),
               probe_frame_count=info.get("frames"),
               probe_duration_ns=info.get("duration_ns"), reason=None)
    return out


def _unlink(path):
    try:
        os.unlink(long_path(path))
    except OSError:
        pass
