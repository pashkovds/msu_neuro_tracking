// Playback of one recording/camera: ~60 s MP4 parts played one at a time on a
// single <video>, keypoints drawn on a canvas above it.
//
//   seek(t)   binary-search the part (timeline.partAt); inside a gap show the
//             gap and offer the next part; else get the part's URL (presigned
//             bucket URL, or the API's local-file route), wait for metadata,
//             set currentTime = t - part start. Keypoint windows are fetched
//             at the same time, not after.
//   frames    requestVideoFrameCallback's metadata.mediaTime - the timestamp
//             of the frame actually on screen - picks the row: exact (part,
//             PTS) match within 1 ms. Which frame a seek shows is the browser's
//             decision (Chrome may show the one before the requested time), so
//             it is never predicted. After a paused seek the frame is the last
//             one reported since the seek was issued - Chrome can report it
//             before `seeked` - or, with no report at all, the frame that was
//             already on screen, since nothing new was presented. A reported
//             time that is no frame's falls back to the frame covering it,
//             labelled reduced precision; so does a browser without rVFC.
//   ended     the next part, if it follows on; a short pause at each boundary
//             is expected (S9).
//   expiry    a bucket URL within 60 s of expiring is re-signed and swapped in
//             at the same position and play state.
//
// Every async step carries a generation number and is dropped if a newer seek
// or selection has started - aborting fetches saves bandwidth, the generation
// check is what guarantees nothing stale is drawn.

import { getJSON, isAbort } from "./api.js";
import { KeypointStore, WINDOW_S, windowFor } from "./keypoints.js";
import { AnnotationStore } from "./annotations.js";
import * as overlay from "./overlay.js";
import { Generation } from "./state.js";
import { clampTime, fromMedia, gapAt, nextSegment, partAt, segmentAfter, toMedia } from "./timeline.js";

export const URL_REFRESH_MARGIN_S = 60;

// Renew a link this long before it expires: 60 s, or a quarter of its
// lifetime if that is shorter - a 90 s TTL must not mean "renew constantly".
export function refreshMarginMs(entry) {
  if (!entry || entry.expiresAt === null) return 0;
  const lifetime = entry.expiresAt - entry.fetchedAt;
  return Math.min(URL_REFRESH_MARGIN_S * 1000, Math.max(0, lifetime / 4));
}
const PAUSED_FRAME_FALLBACK_MS = 400;
// A seek that has not landed by now is stuck, not slow. The usual cause is an
// expired bucket link: the bucket's 403 is an opaque cross-origin response,
// which Chrome blocks (ORB) and the media element retries without ever
// firing `error`. Re-signing and seeking again is the recovery.
const SEEK_WATCHDOG_MS = 8000;

const MEDIA_ERRORS = { 1: "aborted", 2: "network error", 3: "decode error",
                       4: "source not supported or not reachable" };

export class Player {
  constructor({ video, canvas, box, onState, onTime, onKeypoints, onBehavior }) {
    this.video = video;
    video.muted = true;             // no audio track; allows play() without a click
    this.canvas = canvas;
    this.box = box;
    this.onState = onState || (() => {});
    this.onTime = onTime || (() => {});
    this.onKeypoints = onKeypoints || (() => {});
    this.onBehavior = onBehavior || (() => {});
    this.annotations = null;
    this.gen = new Generation();
    this.hasRVFC = typeof video.requestVideoFrameCallback === "function";
    this.opts = { visMin: 0.25, labels: false, showSkeleton: true, allTracks: true };
    this.ctx = null;
    this.index = null;
    this.store = null;
    this.seg = null;
    this.urls = new Map();          // part_id -> {url, source, expiresAt}
    this.wantPlaying = false;
    this.t = null;
    this.lastDraw = null;
    this.settingSource = false;
    this.seeking = null;            // generation of the seek in flight
    this.pendingPausedDraw = null;
    this.seekIssued = null;         // generation whose currentTime has been set
    this.seekReport = null;         // {g, mediaTime}: last frame reported during that seek
    this.onScreen = null;           // {src, mediaTime}: the last frame the browser reported
    this.stats = { framesDrawn: 0, precise: 0, fallback: 0, urlRefreshes: 0, noRow: 0,
                   reportedDuringSeek: 0, unchangedFrame: 0, mediaTimeMismatch: 0 };

    video.addEventListener("ended", () => this.onEnded());
    video.addEventListener("error", () => this.onVideoError());
    video.addEventListener("play", () => this.emitPlayState());
    video.addEventListener("pause", () => this.emitPlayState());
    video.addEventListener("waiting", () => {
      if (this.seg) this.onState({ kind: "buffering", message: "loading video..." });
    });
    video.addEventListener("playing", () => this.emitPlayState());
    // The clock follows the media even when no frame is presented (a hidden
    // tab stops rendering, and with it the frame callbacks). Only the overlay
    // waits for presented frames.
    video.addEventListener("timeupdate", () => {
      if (!this.seg || this.seeking !== null || this.settingSource) return;
      const t = fromMedia(this.seg, video.currentTime);
      if (this.t === null || Math.abs(t - this.t) > 0.25) {
        this.t = t;
        this.onTime(t);
      }
    });
    if (this.hasRVFC) {
      const loop = (_now, meta) => {
        this.onPresented(meta.mediaTime);
        video.requestVideoFrameCallback(loop);
      };
      video.requestVideoFrameCallback(loop);
    } else {
      const tick = () => {
        if (!video.paused) this.onFrame(video.currentTime, false);
        requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
      video.addEventListener("seeked", () => this.onFrame(video.currentTime, false));
    }
    new ResizeObserver(() => this.redraw()).observe(box);
    this.expiryTimer = setInterval(() => this.checkUrlExpiry(), 5000);
    // a background tab's timers are throttled to about once a minute, so a
    // link can expire unnoticed while hidden: check the moment it is back
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") this.checkUrlExpiry();
    });
  }

  // ctx: {experimentId, recordingId, recorderId, cameraId, analysisRunId,
  //       sourceWidth, sourceHeight}
  load(ctx, index, t) {
    this.gen.next();
    this.seeking = null;
    if (this.store) this.store.close();
    if (this.annotations) this.annotations.close();
    this.ctx = ctx;
    this.index = index;
    this.urls.clear();
    this.seg = null;
    this.lastDraw = null;
    this.wantPlaying = false;
    this.video.pause();
    this.video.removeAttribute("src");
    this.video.load();
    overlay.clear(this.canvas);
    this.store = ctx.analysisRunId ? new KeypointStore(
      (a, b, signal) => getJSON(`/api/v1/experiments/${encodeURIComponent(ctx.experimentId)}/keypoints`, {
        recording_id: ctx.recordingId, recorder_id: ctx.recorderId, camera_id: ctx.cameraId,
        analysis_run_id: ctx.analysisRunId, start_s: a, end_s: Math.min(b, index.endS + 1),
      }, { signal }),
      { coverageEndS: index.endS }) : null;
    if (this.store) this.store.onChange = () => this.redraw();
    this.annotations = new AnnotationStore(
      (a, b, signal) => getJSON(`/api/v1/experiments/${encodeURIComponent(ctx.experimentId)}/annotations`, {
        recording_id: ctx.recordingId, recorder_id: ctx.recorderId, camera_id: ctx.cameraId,
        start_s: a, end_s: Math.min(b, index.endS + 1),
      }, { signal }), { coverageEndS: index.endS });
    this.annotations.onChange = () => this.redraw();
    return this.seek(Number.isFinite(t) ? t : index.startS);
  }

  unload() {
    this.gen.next();
    if (this.store) this.store.close();
    if (this.annotations) this.annotations.close();
    this.annotations = null;
    this.onBehavior({ kind: "none" });
    this.store = null;
    this.ctx = null;
    this.index = null;
    this.seg = null;
    this.video.pause();
    this.video.removeAttribute("src");
    this.video.load();
    overlay.clear(this.canvas);
  }

  // ---------------------------------------------------------------- controls
  play() {
    this.wantPlaying = true;
    if (!this.seg) {
      // in a gap or at the end: go to the next part and play from there
      const nxt = this.index && nextSegment(this.index, this.t ?? 0);
      if (nxt) return this.seek(nxt.startS, { play: true });
      return undefined;
    }
    return this.video.play().catch((e) => this.playRefused(e));
  }

  pause() {
    this.wantPlaying = false;
    this.video.pause();
  }

  toggle() { return this.video.paused ? this.play() : this.pause(); }

  setRate(rate) {
    this.video.defaultPlaybackRate = rate;   // survives a part switch
    this.video.playbackRate = rate;
  }

  setOptions(opts) {
    Object.assign(this.opts, opts);
    this.redraw();
  }

  playRefused(e) {
    if (isAbort(e)) return;
    // autoplay policy: nothing wrong, the viewer has to press play
    this.wantPlaying = false;
    this.emitPlayState();
  }

  emitPlayState() {
    if (!this.seg || this.settingSource) return;
    this.onState({ kind: this.video.paused ? "paused" : "playing",
                   part: this.seg.part.part_index, source: this.urls.get(this.seg.part.part_id)?.source });
  }

  // -------------------------------------------------------------------- seek
  async seek(t, { play, retried = false } = {}) {
    if (!this.index) return;
    const g = this.gen.next();
    if (play !== undefined) this.wantPlaying = play;
    t = clampTime(this.index, t);
    this.t = t;
    this.onTime(t);
    // the old overlay goes at once: a late keypoint answer must never draw
    // over the new position, and neither may the previous frame's points
    this.lastDraw = null;
    overlay.clear(this.canvas);
    if (this.annotations) this.annotations.ensure(t);
    this.onBehavior({ kind: "loading" });
    if (this.store) {
      this.store.ensure(t);
      this.onKeypoints({ kind: "loading" });
    }
    const seg = partAt(this.index, t);
    const gap = seg ? null : gapAt(this.index, t);
    if (!seg) {
      this.video.pause();
      this.seg = null;
      this.seeking = null;
      // never leave the last frame before a gap on screen, as if the gap
      // had been recorded
      this.showVideo(false);
      const next = nextSegment(this.index, gap ? gap.endS : t);
      this.onKeypoints({ kind: "none" });
      this.onBehavior({ kind: "none" });
      this.onState(gap ? { kind: "gap", gap, next }
                       : { kind: "ended", next });
      return;
    }
    const offset = Math.max(0, toMedia(seg, t));
    // frames presented before the seek lands belong to the old position
    this.seeking = g;
    this.watchSeek(g, seg, t, retried);
    try {
      // a new part, or this part's link was dropped to be re-signed
      if (this.seg !== seg || !this.video.currentSrc || !this.urls.has(seg.part.part_id)) {
        this.video.pause();
        this.seg = null;
        this.onState({ kind: "loading", message: `loading part ${seg.part.part_index}...` });
        await this.openPart(seg, g);
        if (!this.gen.isCurrent(g)) return;
      }
      await this.seekMedia(offset, g);
      if (!this.gen.isCurrent(g)) return;
      this.seeking = null;
      this.showVideo(true);
      if (this.wantPlaying) {
        await this.video.play().catch((e) => this.playRefused(e));
      } else {
        this.drawPausedFrame(g);
      }
      if (this.gen.isCurrent(g)) this.emitPlayState();
    } catch (e) {
      if (isAbort(e) || !this.gen.isCurrent(g)) return;
      this.seeking = null;          // a failed seek is over: disarm the watchdog
      this.fail(e, () => this.seek(t, { play: this.wantPlaying }), g);
    }
  }

  showVideo(on) {
    this.video.style.visibility = on ? "visible" : "hidden";
  }

  watchSeek(g, seg, t, retried) {
    setTimeout(() => {
      if (!this.gen.isCurrent(g) || this.seeking !== g) return;
      const entry = this.urls.get(seg.part.part_id);
      if (!retried && entry && entry.source === "bucket") {
        this.urls.delete(seg.part.part_id);      // re-sign on the retry
        this.stats.urlRefreshes += 1;
        this.onState({ kind: "refreshing", message: "the video is not responding - renewing its link" });
        this.seek(t, { play: this.wantPlaying, retried: true });
      } else {
        this.fail(new Error("the video is not responding"), () => this.seek(t, { play: this.wantPlaying }), g);
      }
    }, SEEK_WATCHDOG_MS);
  }

  // point the element at a part: its URL, then metadata. A bucket URL that
  // fails is re-signed once before giving up - it may simply have expired.
  async openPart(seg, g) {
    // the media element reports a missing object, a refused signature and an
    // unsupported codec alike (a cross-origin error body is never exposed)
    let entry = await this.urlFor(seg, g);
    if (!this.gen.isCurrent(g)) return;
    try {
      await this.setSource(entry.url, g);
    } catch (e) {
      if (!this.gen.isCurrent(g) || entry.source !== "bucket") throw e;
      entry = await this.urlFor(seg, g, { force: true });
      if (!this.gen.isCurrent(g)) return;
      await this.setSource(entry.url, g);
    }
    if (this.gen.isCurrent(g)) this.seg = seg;
  }

  async urlFor(seg, g, { force = false } = {}) {
    const id = seg.part.part_id;
    const cached = this.urls.get(id);
    const fresh = cached && (cached.expiresAt === null ||
                             cached.expiresAt - Date.now() > refreshMarginMs(cached));
    if (cached && fresh && !force) return cached;
    const ctx = this.ctx;
    const doc = await getJSON(
      `/api/v1/experiments/${encodeURIComponent(ctx.experimentId)}/parts/${encodeURIComponent(id)}/playback`,
      { recording_id: ctx.recordingId, recorder_id: ctx.recorderId });
    const entry = { url: doc.url, source: doc.source, fetchedAt: Date.now(),
                    expiresAt: doc.expires_at ? Date.parse(doc.expires_at) : null };
    if (this.gen.isCurrent(g)) this.urls.set(id, entry);
    if (cached) this.stats.urlRefreshes += 1;
    return entry;
  }

  setSource(url, g) {
    const v = this.video;
    return new Promise((resolve, reject) => {
      const done = (fn, arg) => {
        v.removeEventListener("loadedmetadata", ok);
        v.removeEventListener("error", bad);
        this.settingSource = false;
        fn(arg);
      };
      const ok = () => done(resolve);
      const bad = () => done(reject, new Error(
        `the video could not be loaded (${MEDIA_ERRORS[v.error?.code] || "unknown error"}) - ` +
        "the object may be missing from the bucket, or the browser cannot decode it"));
      this.settingSource = true;
      v.addEventListener("loadedmetadata", ok);
      v.addEventListener("error", bad);
      v.src = url;
      if (!this.gen.isCurrent(g)) done(resolve);
    });
  }

  seekMedia(offset, g) {
    const v = this.video;
    const target = Math.min(offset, Number.isFinite(v.duration) ? Math.max(0, v.duration - 0.001) : offset);
    if (Math.abs(v.currentTime - target) < 0.0005 && v.readyState >= 2) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const done = (fn, arg) => {
        v.removeEventListener("seeked", ok);
        v.removeEventListener("error", bad);
        fn(arg);
      };
      const ok = () => done(resolve);
      const bad = () => done(reject, new Error(
        `seeking failed (${MEDIA_ERRORS[v.error?.code] || "unknown error"})`));
      v.addEventListener("seeked", ok);
      v.addEventListener("error", bad);
      this.seekIssued = g;
      this.seekReport = null;
      v.currentTime = target;
      if (!this.gen.isCurrent(g)) done(resolve);
    });
  }

  // Paused, after a seek landed: which frame is on screen?
  //   - one reported since the seek was issued: that one (Chrome can report
  //     it before `seeked`; a later report supersedes an earlier one)
  //   - otherwise wait briefly for a report; none means nothing new was
  //     presented, so the frame reported last is still on screen
  //   - no report ever for this part (no rVFC, or a hidden tab that does not
  //     render): currentTime, labelled reduced precision
  drawPausedFrame(g) {
    const r = this.seekReport;
    if (r && r.g === g) {
      this.stats.reportedDuringSeek += 1;
      this.onFrame(r.mediaTime, true);
      return;
    }
    this.pendingPausedDraw = g;
    setTimeout(() => {
      if (this.pendingPausedDraw !== g || this.gen.value !== g || !this.seg) return;
      this.pendingPausedDraw = null;
      const s = this.onScreen;
      if (this.hasRVFC && s && s.src === this.video.currentSrc &&
          document.visibilityState === "visible") {
        this.stats.unchangedFrame += 1;
        this.onFrame(s.mediaTime, true);
      } else {
        this.onFrame(this.video.currentTime, false);
      }
    }, this.hasRVFC ? PAUSED_FRAME_FALLBACK_MS : 0);
  }

  // ------------------------------------------------------------------ frames
  // every frame the browser presents (requestVideoFrameCallback)
  onPresented(mediaTime) {
    this.onScreen = { src: this.video.currentSrc, mediaTime };
    if (this.seeking !== null) {
      // part of the seek: it decides the frame once the seek has landed
      if (this.seekIssued === this.seeking) this.seekReport = { g: this.seeking, mediaTime };
      return;
    }
    this.onFrame(mediaTime, true);
  }

  onFrame(mediaTime, precise) {
    if (!this.seg || !this.index || this.settingSource || this.seeking !== null) return;
    if (precise) this.pendingPausedDraw = null;
    const t = fromMedia(this.seg, mediaTime);
    this.t = t;
    this.onTime(t);
    this.drawAt(t, mediaTime, precise);
    if (this.annotations) {
      this.annotations.ensure(t);
      const w = windowFor(t);
      if (t - w.start > (2 / 3) * WINDOW_S) this.annotations.ensure(w.end);
    }
    if (this.store) {
      this.store.ensure(t);
      const w = windowFor(t);
      if (t - w.start > (2 / 3) * WINDOW_S) this.store.ensure(w.end);   // prefetch
    }
  }

  drawAt(t, mediaTime, precise) {
    this.lastDraw = { t, mediaTime, precise, seg: this.seg };
    const meta = this.store?.meta || {};
    const box = this.box.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    overlay.sizeCanvas(this.canvas, box.width, box.height, dpr);
    const sourceW = meta.sourceWidth || this.ctx.sourceWidth;
    const sourceH = meta.sourceHeight || this.ctx.sourceHeight;
    const rect = overlay.videoRect(box.width, box.height,
                                   this.video.videoWidth || sourceW, this.video.videoHeight || sourceH);
    let ann = this.annotations?.lookup(t, this.seg.part.part_id, mediaTime, { covering: !precise });
    let annPrecise = precise;
    if (precise && ann?.state === "ready" && !ann.entry) {
      const covering = this.annotations.lookup(t, this.seg.part.part_id, mediaTime, { covering: true });
      if (covering.entry) { ann = covering; annPrecise = false; }
    }
    if (ann?.state === "none") this.annotations.ensure(t);
    const behavior = ann?.entry?.rows[0]?.behavior || null;
    const behaviorInfo = ann?.state === "error" ? { kind: "error", message: ann.error?.detail || ann.error?.message }
      : ann?.state !== "ready" ? { kind: "loading" }
      : ann.annotations?.behavior_status === "error" ? { kind: "error", message: ann.annotations.message }
      : ann.annotations?.behavior_status !== "available" ? { kind: "missing", message: ann.annotations?.message }
      : { kind: behavior ? "ok" : "no-row", sample: behavior, frameId: ann.entry?.frameId, precise: annPrecise };
    behaviorInfo.geometryWarning = ann?.annotations?.geometry_warning;
    this.onBehavior(behaviorInfo);
    const draw = (entry) => overlay.draw(this.canvas, entry, {
      rect, dpr, sourceW, sourceH, names: meta.names || [], skeleton: meta.skeleton || [],
      ...this.opts, arena: ann?.annotations?.arena, behavior });
    if (!this.store) {
      draw(null);
      this.onKeypoints({ kind: "none" });
      return;
    }
    let r = this.store.lookup(t, this.seg.part.part_id, mediaTime, { covering: !precise });
    if (precise && r.state === "ready" && !r.entry) {
      // The browser reported a time that is no frame's timestamp. Draw the
      // frame covering it, and say the match is not exact, rather than
      // showing "none" for a frame that has keypoints.
      const c = this.store.lookup(t, this.seg.part.part_id, mediaTime, { covering: true });
      if (c.entry) {
        r = c;
        precise = false;
        this.stats.mediaTimeMismatch += 1;
      }
    }
    if (r.state !== "ready") {
      draw(null);
      if (r.state === "none") this.store.ensure(t);
      this.onKeypoints(r.state === "error"
        ? { kind: "error", message: r.error?.detail || r.error?.message, retry: () => {
            this.store.ensure(t); this.redraw(); } }
        : { kind: "loading" });
      return;
    }
    const geometryWarning = this.video.videoWidth && sourceW &&
      (this.video.videoWidth !== sourceW || this.video.videoHeight !== sourceH)
      ? `video is ${this.video.videoWidth}x${this.video.videoHeight} but keypoints are in ` +
        `${sourceW}x${sourceH} pixels - drawn scaled, not verified` : null;
    const entry = r.entry;
    if (!entry) {
      draw(null);
      this.stats.noRow += 1;
      this.onKeypoints({ kind: "no-row", precise, geometryWarning,
                         timingUnverified: !this.seg.timingVerified });
      return;
    }
    const drawn = draw(entry);
    this.stats.framesDrawn += 1;
    this.stats[precise ? "precise" : "fallback"] += 1;
    this.lastMatch = { mediaTime, pts: entry.pts, frameId: entry.frameId, part: this.seg.part.part_index };
    const kind = entry.status === "detected" ? (drawn ? "ok" : "below-floor") : entry.status;
    this.onKeypoints({ kind, frameId: entry.frameId, precise, geometryWarning,
                       skeletonSource: meta.skeletonSource, timingUnverified: !this.seg.timingVerified });
  }

  redraw() {
    const d = this.lastDraw;
    if (d && d.seg === this.seg && this.seg) this.drawAt(d.t, d.mediaTime, d.precise);
  }

  // ----------------------------------------------------------------- events
  onEnded() {
    if (!this.seg || !this.index || this.settingSource) return;
    const seg = this.seg;
    const next = segmentAfter(this.index, seg);
    if (next && next.startS - seg.endS <= this.index.tol) {
      this.seek(next.startS, { play: true });
    } else {
      // a gap follows, or the recording ends: show it, do not play on
      this.seek(Math.min(seg.endS + this.index.tol + 0.001, this.index.endS), { play: false });
    }
  }

  onVideoError() {
    if (this.settingSource || !this.seg) return;   // setSource reports its own
    const entry = this.urls.get(this.seg.part.part_id);
    if (entry && entry.source === "bucket") {
      this.refreshUrl("the video link failed - re-signing it");
      return;
    }
    const t = this.t;
    this.fail(new Error(`playback failed (${MEDIA_ERRORS[this.video.error?.code] || "unknown error"})`),
              () => this.seek(t, { play: this.wantPlaying }), this.gen.value);
  }

  checkUrlExpiry() {
    if (!this.seg) return;
    const entry = this.urls.get(this.seg.part.part_id);
    if (entry && entry.expiresAt !== null && !this.refreshing &&
        entry.expiresAt - Date.now() <= refreshMarginMs(entry)) {
      this.refreshUrl("the video link is about to expire - renewing it");
    }
  }

  // re-sign the current part and swap it in where it was, as it was
  async refreshUrl(message) {
    const seg = this.seg;
    if (!seg || this.refreshing) return;
    this.refreshing = true;
    try {
      await this.swapUrl(seg, message);
    } finally {
      this.refreshing = false;
    }
  }

  async swapUrl(seg, message) {
    const g = this.gen.next();
    const pos = this.video.currentTime;
    const playing = !this.video.paused || this.wantPlaying;
    this.seeking = g;
    this.onState({ kind: "refreshing", message });
    try {
      const entry = await this.urlFor(seg, g, { force: true });
      if (!this.gen.isCurrent(g)) return;
      await this.setSource(entry.url, g);
      if (!this.gen.isCurrent(g)) return;
      await this.seekMedia(pos, g);
      if (!this.gen.isCurrent(g)) return;
      this.seeking = null;
      if (playing) await this.video.play().catch((e) => this.playRefused(e));
      else this.drawPausedFrame(g);
      if (this.gen.isCurrent(g)) this.emitPlayState();
    } catch (e) {
      if (isAbort(e) || !this.gen.isCurrent(g)) return;
      this.fail(e, () => this.seek(fromMedia(seg, pos), { play: playing }), g);
    }
  }

  fail(e, retry, g) {
    const status = e.status;
    const state = { kind: "error", status, message: e.detail || e.message, retry };
    if (status === 409) state.kind = "not-retrievable";
    if (status === 503) {
      state.kind = "unavailable";
      if (e.retryAfter) {
        state.retryIn = e.retryAfter;
        setTimeout(() => { if (this.gen.isCurrent(g)) retry(); }, e.retryAfter * 1000);
      }
    }
    this.onState(state);
  }
}
