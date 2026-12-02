"""Stream archived camera parts into one trimmed H.264 MP4."""

import bisect
import json
import math
import os
from fractions import Fraction

from . import retrieval as rt
from .layout import long_path


def draw_keypoints(image, rows, camera, skeleton, vis_min):
    """Draw measured joints and edges; missing/low-confidence joints stay absent."""
    from PIL import ImageDraw
    draw = ImageDraw.Draw(image)
    sx = image.width / (camera.get("width") or image.width)
    sy = image.height / (camera.get("height") or image.height)
    colors = ["#ffcc00", "#00e0ff", "#ff5ad1", "#7dff5a", "#ff8a3d"]
    for row in rows:
        if row.get("detection_status") != "detected":
            continue
        points = []
        for x, y, confidence in zip(row.get("x") or [], row.get("y") or [],
                                    row.get("confidence") or []):
            visible = all(v is not None and math.isfinite(v) for v in (x, y, confidence)) and confidence >= vis_min
            points.append((x*sx, y*sy) if visible else None)
        color = colors[(row.get("track_id") or 0) % len(colors)]
        for a, b in skeleton:
            if 0 <= a < len(points) and 0 <= b < len(points) and points[a] and points[b]:
                draw.line((points[a], points[b]), fill=color, width=2)
        for point in points:
            if point:
                x, y = point
                draw.ellipse((x-4, y-4, x+4, y+4), fill=color, outline="black", width=1)
    return image


def draw_controller(image, arena, sample, frame_id, message):
    """Burn the archive player's zone geometry and controller text into pixels."""
    from PIL import ImageDraw, ImageFont
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=max(12, image.height // 45))
    sx = image.width / (arena.get("source_width") or image.width)
    sy = image.height / (arena.get("source_height") or image.height)

    def ring(x, y, radius, color, width=2):
        draw.ellipse(((x-radius)*sx, (y-radius)*sy,
                      (x+radius)*sx, (y+radius)*sy), outline=color, width=width)

    circle = arena.get("circle")
    if circle:
        ring(circle["x"], circle["y"], circle["r"], "#e6f0ff")
        margin = arena.get("wall_margin_px") or 0
        if 0 < margin < circle["r"]:
            ring(circle["x"], circle["y"], circle["r"]-margin, "#e6f0ff")
    target = (sample or {}).get("target_reward_site")
    target = str(target) if str(target).startswith("feeder_") else f"feeder_{target}"
    for zone in arena.get("zones") or []:
        active = zone["name"] == target
        color = "#ffad33" if active else "#56b1ff"
        x, y = zone["x"], zone["y"]
        if zone.get("radius_px") is not None:
            ring(x, y, zone["radius_px"], color, 3 if active else 2)
        draw.ellipse((x*sx-4, y*sy-4, x*sx+4, y*sy+4), fill=color)
        draw.text((x*sx+8, y*sy+8), zone["name"] + (" TARGET" if active else ""),
                  font=font, fill=color, stroke_width=1, stroke_fill="black")
    if sample:
        lines = [f"State: {sample['state'] or 'unknown'}",
                 "stimulus_recommendation: " + json.dumps(sample.get("stimulus_recommendation"), ensure_ascii=False),
                 "reward_recommendation: " + json.dumps(sample.get("reward_recommendation"), ensure_ascii=False),
                 f"Target: {sample.get('target_reward_site')} | trial: {sample.get('trial_id')}",
                 f"Frame {frame_id} | behavior window {sample['first_frame_id']}-{sample['last_frame_id']}"]
    else:
        lines = [message if frame_id is not None else "No controller result for this video frame."]
    # Wrap long recommendations to fit even small camera images.
    wrapped = []
    for line in lines:
        while line:
            n = len(line)
            while n > 1 and draw.textlength(line[:n], font=font) > image.width-16:
                n -= 1
            wrapped.append(line[:n])
            line = line[n:]
    text = "\n".join(wrapped)
    box = draw.multiline_textbbox((8, 8), text, font=font, spacing=3)
    draw.rectangle((0, 0, min(image.width, box[2]+8), min(image.height, box[3]+8)), fill="black")
    draw.multiline_text((8, 8), text, font=font, fill="white", spacing=3)
    return image


def write_video(catalog, p, fetched, dest, store=None, progress=None):
    try:
        import av
    except ImportError as e:
        raise rt.ArchiveUnavailable("Merged MP4 export requires PyAV (pip install av).") from e
    from . import parquet_io as pqio
    from .annotations import AnnotationReader

    videos = [i for i in p["items"] if i["kind"] == "video"]
    if not videos:
        raise rt.InvalidRequest("No video parts are available in this interval.")
    overlay = p["selection"]["controller_overlay"]
    keypoints_overlay = p["selection"].get("keypoints_overlay", False)
    try:
        vis_min = float(os.environ.get("VIS_MIN", "0.25"))
    except ValueError:
        vis_min = 0.25
    vis_min = min(1.0, max(0.0, vis_min)) if math.isfinite(vis_min) else 0.25
    analysis = p.get("analysis") or {}
    skeleton, _ = rt.skeleton_for(analysis.get("keypoint_names") or [], analysis.get("skeleton")) if keypoints_overlay else ([], None)
    annotations = None
    if overlay or keypoints_overlay:
        try:
            import PIL  # noqa: F401
        except ImportError as e:
            raise rt.ArchiveUnavailable("Video overlay export requires Pillow.") from e
    if overlay:
        rec, _ = rt.resolve_recording(catalog, p["selection"]["experiment_id"],
                                     p["selection"]["recording_id"], p["selection"]["recorder_id"])
        annotations = AnnotationReader().read(catalog, rec, p["camera"]["camera_id"], store)
        if annotations["behavior_status"] == "error":
            raise rt.ArchiveInconsistent(annotations["message"])
    lo, hi = p["window"]["from_ns"], p["window"]["to_ns"]
    tmp = dest + ".part"
    count, next_pts, last_pts = 0, 0, -1
    time_base = Fraction(1, 1_000_000)
    try:
        with av.open(long_path(tmp), "w", format="mp4", options={"movflags": "+faststart"}) as output:
            encoder = None
            for item in videos:
                part = item["part_index"]
                rows = []
                path = fetched.get(("frames", part))
                if path:
                    with open(long_path(path), "rb") as f:
                        rows = [r for r in pqio.pq().read_table(f).to_pylist()
                                if r.get("video_time_ns") is not None]
                    rows.sort(key=lambda r: r["video_time_ns"])
                times = [r["video_time_ns"] for r in rows]
                keypoints = {}
                if keypoints_overlay and ("keypoints", part) in fetched:
                    with open(long_path(fetched[("keypoints", part)]), "rb") as f:
                        for r in pqio.pq().read_table(f).to_pylist():
                            if r.get("video_time_ns") is not None:
                                keypoints.setdefault(r["video_time_ns"], []).append(r)
                keypoint_times = sorted(keypoints)
                timing = p.get("video_timing", {}).get(part, {})
                shift = 0 if timing.get("presentation_offset_applied") else timing.get("presentation_offset_ns")
                shift = None if shift is None else int(shift)
                first_media, segment_origin = None, None
                with av.open(long_path(fetched[("video", part)])) as source:
                    stream = source.streams.video[0]
                    rate = stream.average_rate or Fraction(str(p["camera"].get("nominal_fps") or 25))
                    frame_us = max(1, round(1_000_000 / rate))
                    for frame in source.decode(stream):
                        if frame.pts is None:
                            raise rt.ArchiveInconsistent("Video frame has no presentation timestamp.")
                        media = round(frame.pts * frame.time_base * rt.NS)
                        if first_media is None:
                            first_media = media
                            if shift is None:
                                shift = media - times[0] if times else 0
                        stored_time = media - shift
                        at = bisect.bisect_left(times, stored_time)
                        candidates = rows[max(0, at-1):at+1]
                        row = min(candidates, key=lambda r: abs(r["video_time_ns"]-stored_time)) if candidates else None
                        if row and abs(row["video_time_ns"]-stored_time) > 1_000_000:
                            row = None
                        capture = row["capture_rel_ns"] if row else item["start_ns"] + media-first_media
                        if not lo <= capture < hi:
                            continue
                        if encoder is None:
                            encoder = output.add_stream("libx264", rate=rate)
                            encoder.width, encoder.height = frame.width + frame.width % 2, frame.height + frame.height % 2
                            encoder.pix_fmt = "yuv420p"
                            encoder.time_base = time_base
                            # Capture intervals vary, including across part boundaries.
                            # A codec left on the nominal-rate grid rounds distinct
                            # timestamps together, producing invalid MP4 packet DTS.
                            encoder.codec_context.time_base = time_base
                            encoder.options = {"crf": "18", "preset": "fast"}
                        if segment_origin is None:
                            segment_origin = media
                            segment_start = next_pts
                        pts = segment_start + round((media-segment_origin)/1000)
                        if pts <= last_pts:
                            raise rt.ArchiveInconsistent("Video presentation timestamps are not increasing.")
                        if overlay or keypoints_overlay:
                            image = frame.to_image()
                        if overlay:
                            sample = annotations["index"].at(row["frame_id"]) if row and annotations["index"] else None
                            image = draw_controller(image, annotations["arena"], sample,
                                                    row["frame_id"] if row else None,
                                                    "No behavior analysis for this frame." if annotations["index"] else annotations["message"])
                        if keypoints_overlay:
                            at = bisect.bisect_left(keypoint_times, stored_time)
                            candidates = keypoint_times[max(0, at-1):at+1]
                            matched = min(candidates, key=lambda t: abs(t-stored_time)) if candidates else None
                            tracks = keypoints[matched] if matched is not None and abs(matched-stored_time) <= 1_000_000 else []
                            if row:
                                tracks = [r for r in tracks if r["frame_id"] == row["frame_id"]]
                            draw_keypoints(image, tracks, p["camera"], skeleton, vis_min)
                        if overlay or keypoints_overlay:
                            frame = av.VideoFrame.from_image(image)
                        frame = frame.reformat(width=encoder.width, height=encoder.height, format="yuv420p")
                        frame.pts, frame.time_base = pts, time_base
                        for packet in encoder.encode(frame):
                            output.mux(packet)
                        next_pts = pts + frame_us
                        last_pts = pts
                        count += 1
                        if progress and count % 100 == 0:
                            progress()
                if progress:
                    progress()
            if encoder is None:
                raise rt.InvalidRequest("No video frames fall within the selected interval.")
            for packet in encoder.encode():
                output.mux(packet)
        os.replace(long_path(tmp), long_path(dest))
    except Exception:
        if os.path.exists(long_path(tmp)):
            os.unlink(long_path(tmp))
        raise
    return {"frames": count, "duration_ns": str(next_pts*1000),
            "controller_overlay": overlay,
            "keypoints_overlay": keypoints_overlay,
            "keypoints_vis_min": vis_min if keypoints_overlay else None,
            "analysis_run_id": analysis.get("analysis_run_id") if keypoints_overlay else None,
            "parts": [i["part_index"] for i in videos],
            "timeline": "Available parts concatenated in order; gaps omitted.",
            "behavior_status": annotations["behavior_status"] if annotations else None}
