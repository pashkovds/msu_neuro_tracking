// The recording's time axis: which part plays at a given moment, where the
// gaps are, and the strip under the player that shows both plus the export
// window. The index functions are pure (tests/web); TimelineView is the canvas.
//
// Time is experiment time in Number seconds - the recording's own axis,
// capture_rel_ns / 1e9. A part's media time is `t - startS + offsetS`: the
// encoder's B-frame delay makes each file present its first frame offsetS
// after 0 (presentation_offset_ns; 0 when unknown, and then timingVerified
// is false and the page says so).

import { nsToSeconds } from "./format.js";

// Consecutive parts meet with a one-frame hole (the next part starts at its
// first frame's capture time). Anything under this is a boundary, not a gap.
export const BOUNDARY_TOLERANCE_S = 0.5;

// parts: the recording detail's camera.parts; coverage: camera.coverage
export function buildIndex(parts, coverage, tol = BOUNDARY_TOLERANCE_S) {
  const startS = nsToSeconds(coverage?.start_ns ?? 0);
  const endS = nsToSeconds(coverage?.end_ns ?? 0);
  const segments = [];
  const gaps = [];
  const timed = (parts || [])
    .filter((p) => p.start_ns !== null && p.start_ns !== undefined &&
                   p.end_ns !== null && p.end_ns !== undefined)
    .map((p) => ({ part: p, startS: nsToSeconds(p.start_ns), endS: nsToSeconds(p.end_ns),
                   offsetS: nsToSeconds(p.presentation_offset_ns ?? 0),
                   timingVerified: p.timing_verified !== false }))
    .sort((a, b) => a.startS - b.startS || a.part.part_index - b.part.part_index);

  for (const s of timed) {
    const sources = s.part.playback_sources || [];
    if (s.part.has_video && sources.length) {
      segments.push(s);
    } else {
      gaps.push({
        startS: s.startS, endS: s.endS, partIndex: s.part.part_index,
        reason: !s.part.has_video
          ? `part ${s.part.part_index} has no stored video (${s.part.state || "unknown"})`
          : `part ${s.part.part_index} is neither in the bucket nor on this machine's disk`,
      });
    }
  }
  // holes nothing covers: before the first part, between parts, after the last
  const covered = timed.map((s) => [s.startS, s.endS]);
  let cursor = startS;
  for (const [a, b] of covered) {
    if (a - cursor > tol) gaps.push({ startS: cursor, endS: a, partIndex: null, reason: "no video recorded" });
    cursor = Math.max(cursor, b);
  }
  if (endS - cursor > tol) gaps.push({ startS: cursor, endS, partIndex: null, reason: "no video recorded" });
  // a part's catalogued end can overlap the next part's first frame: playable
  // video always wins, so a gap stops where the next playable part starts
  for (const g of gaps) {
    const after = segments.find((s) => s.startS > g.startS);
    if (after && after.startS < g.endS) g.endS = after.startS;
  }
  gaps.sort((a, b) => a.startS - b.startS);
  return { segments, gaps: gaps.filter((g) => g.endS > g.startS), startS, endS, tol };
}

// last segment starting at or before t (binary search over start times)
function floorSegment(segments, t) {
  let lo = 0, hi = segments.length - 1, found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (segments[mid].startS <= t) { found = mid; lo = mid + 1; } else { hi = mid - 1; }
  }
  return found;
}

// the segment that plays at t, or null (a gap, or outside the recording)
export function partAt(index, t) {
  const segs = index.segments;
  if (!segs.length || !Number.isFinite(t)) return null;
  const i = floorSegment(segs, t);
  if (i >= 0 && t < segs[i].endS) return segs[i];
  // inside the one-frame hole before the next part: that part, from its start
  const next = segs[i + 1];
  if (next && next.startS - t <= index.tol && t >= index.startS - index.tol) return next;
  // exactly at (or a hair past) the very end of the last part
  if (i === segs.length - 1 && i >= 0 && t - segs[i].endS <= index.tol && !gapAt(index, t)) {
    return segs[i];
  }
  return null;
}

export function gapAt(index, t) {
  for (const g of index.gaps) {
    if (t >= g.startS && t < g.endS) return g;
  }
  return null;
}

// the first playable segment starting at or after t - "jump to next part".
// A part's catalogued end can run a frame past the next part's start, so a
// gap ending at part N's end must still find part N+1: hence the tolerance.
export function nextSegment(index, t) {
  return index.segments.find((s) => s.startS >= t - index.tol) || null;
}

export function segmentAfter(index, seg) {
  const i = index.segments.indexOf(seg);
  return i >= 0 ? index.segments[i + 1] || null : null;
}

// experiment time <-> the part's media time (video.currentTime, mediaTime)
export const toMedia = (seg, t) => t - seg.startS + seg.offsetS;
export const fromMedia = (seg, mediaTime) => seg.startS + mediaTime - seg.offsetS;

export function clampTime(index, t) {
  return Math.min(Math.max(t, index.startS), index.endS);
}

// ------------------------------------------------------------------- canvas

export class TimelineView {
  constructor(canvas, { onSeek, onWindow }) {
    this.canvas = canvas;
    this.onSeek = onSeek;
    this.onWindow = onWindow;
    this.index = null;
    this.position = null;
    this.window = null;               // [fromS, toS] for the export
    this.hover = null;
    this.drag = null;
    this.ctx = canvas.getContext("2d");
    new ResizeObserver(() => this.draw()).observe(canvas);
    canvas.addEventListener("pointerdown", (e) => this.down(e));
    canvas.addEventListener("pointermove", (e) => this.move(e));
    canvas.addEventListener("pointerup", (e) => this.up(e));
    canvas.addEventListener("pointerleave", () => { this.hover = null; this.draw(); });
  }

  setIndex(index) { this.index = index; this.draw(); }
  setPosition(t) { this.position = t; this.draw(); }
  setWindow(fromS, toS) {
    this.window = Number.isFinite(fromS) && Number.isFinite(toS) ? [fromS, toS] : null;
    this.draw();
  }

  timeAt(clientX) {
    const r = this.canvas.getBoundingClientRect();
    const f = Math.min(Math.max((clientX - r.left) / Math.max(r.width, 1), 0), 1);
    return this.index.startS + f * (this.index.endS - this.index.startS);
  }

  down(e) {
    if (!this.index) return;
    this.canvas.setPointerCapture(e.pointerId);
    this.drag = { x: e.clientX, t: this.timeAt(e.clientX), moved: false };
  }

  move(e) {
    if (!this.index) return;
    this.hover = this.timeAt(e.clientX);
    if (this.drag && Math.abs(e.clientX - this.drag.x) > 4) {
      this.drag.moved = true;
      const t = this.hover;
      this.window = [Math.min(this.drag.t, t), Math.max(this.drag.t, t)];
    }
    this.draw();
  }

  up(e) {
    if (!this.drag) return;
    const d = this.drag;
    this.drag = null;
    if (d.moved && this.window) this.onWindow(this.window[0], this.window[1]);
    else this.onSeek(this.timeAt(e.clientX));
    this.draw();
  }

  draw() {
    const c = this.canvas, ctx = this.ctx;
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.round(c.clientWidth * dpr));
    const h = Math.max(1, Math.round(c.clientHeight * dpr));
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
    const css = getComputedStyle(c);
    const col = (name, fb) => css.getPropertyValue(name).trim() || fb;
    ctx.clearRect(0, 0, w, h);
    if (!this.index || this.index.endS <= this.index.startS) return;
    const { startS, endS } = this.index;
    const x = (t) => ((t - startS) / (endS - startS)) * w;
    const barTop = Math.round(h * 0.3), barH = Math.round(h * 0.45);

    ctx.fillStyle = col("--track", "#ddd");
    ctx.fillRect(0, barTop, w, barH);
    ctx.fillStyle = col("--part", "#6a8");
    for (const s of this.index.segments) {
      ctx.fillRect(x(s.startS), barTop, Math.max(1, x(s.endS) - x(s.startS) - dpr), barH);
    }
    for (const g of this.index.gaps) {
      const gx = x(g.startS), gw = Math.max(2 * dpr, x(g.endS) - gx);
      ctx.fillStyle = col("--gap", "#c44");
      ctx.globalAlpha = 0.25;
      ctx.fillRect(gx, barTop, gw, barH);
      ctx.globalAlpha = 1;
      ctx.save();
      ctx.beginPath();
      ctx.rect(gx, barTop, gw, barH);
      ctx.clip();
      ctx.strokeStyle = col("--gap", "#c44");
      ctx.lineWidth = dpr;
      for (let k = gx - barH; k < gx + gw; k += 6 * dpr) {
        ctx.moveTo(k, barTop + barH);
        ctx.lineTo(k + barH, barTop);
      }
      ctx.stroke();
      ctx.restore();
    }
    if (this.window) {
      const a = x(Math.max(this.window[0], startS)), b = x(Math.min(this.window[1], endS));
      ctx.strokeStyle = col("--accent", "#246");
      ctx.lineWidth = 2 * dpr;
      ctx.beginPath();
      ctx.moveTo(a, 1); ctx.lineTo(a, h - 1);
      ctx.moveTo(b, 1); ctx.lineTo(b, h - 1);
      ctx.moveTo(a, 2 * dpr); ctx.lineTo(b, 2 * dpr);
      ctx.moveTo(a, h - 2 * dpr); ctx.lineTo(b, h - 2 * dpr);
      ctx.stroke();
    }
    for (const [t, color, width] of [[this.hover, col("--muted", "#888"), dpr],
                                     [this.position, col("--fg", "#000"), 2 * dpr]]) {
      if (t === null || t === undefined) continue;
      ctx.strokeStyle = color;
      ctx.lineWidth = width;
      ctx.beginPath();
      ctx.moveTo(x(t), 0);
      ctx.lineTo(x(t), h);
      ctx.stroke();
    }
  }
}
