// Keypoint windows: fetched 30 s at a time, a few kept, looked up by the
// displayed frame's media time. `windowFor`, `indexFrames` and `frameAt` are
// pure (tests/web); KeypointStore owns the fetches.
//
// Lookup is by (part, PTS inside that part), never by experiment time: the
// API gives every row `part_id` and `part_time_s` (its video_time_ns), and
// the browser's requestVideoFrameCallback gives `mediaTime` in the same
// part-relative seconds. So a part whose first frame came late still lines up.

export const WINDOW_S = 30;
// S9: a small tolerance for equality after conversion. The MP4 stores PTS in
// microseconds, video_time_ns in nanoseconds - they differ by < 1 us.
export const MATCH_TOLERANCE_S = 0.001;

// windows are aligned to multiples of WINDOW_S, so nearby seeks share one
export function windowFor(t, windowS = WINDOW_S) {
  const start = Math.max(0, Math.floor(t / windowS) * windowS);
  return { start, end: start + windowS };
}

// API frames (one row per frame x track) -> Map(part_id -> [{pts, frameId,
// status, rows}]) sorted by pts
export function indexFrames(frames) {
  const byPart = new Map();
  for (const f of frames || []) {
    if (!f.part_id) continue;
    let list = byPart.get(f.part_id);
    if (!list) { list = []; byPart.set(f.part_id, list); }
    const last = list[list.length - 1];
    if (last && last.frameId === f.frame_id) {
      last.rows.push(f);
      if (f.status === "detected") last.status = "detected";
    } else {
      list.push({ pts: f.part_time_s, frameId: f.frame_id, status: f.status, rows: [f] });
    }
  }
  for (const list of byPart.values()) list.sort((a, b) => a.pts - b.pts);
  return byPart;
}

// The frame displayed at `mediaTime` in `partId`, or null. Never the nearest
// row from further away than the tolerance: a missing row must show as
// missing, not as a neighbour's keypoints.
export function frameAt(byPart, partId, mediaTime, tol = MATCH_TOLERANCE_S) {
  const list = byPart && byPart.get(partId);
  if (!list || !list.length || !Number.isFinite(mediaTime)) return null;
  let lo = 0, hi = list.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (list[mid].pts < mediaTime) lo = mid + 1; else hi = mid;
  }
  let best = list[lo];
  if (lo > 0 && Math.abs(list[lo - 1].pts - mediaTime) < Math.abs(best.pts - mediaTime)) {
    best = list[lo - 1];
  }
  return Math.abs(best.pts - mediaTime) <= tol ? best : null;
}

// For the currentTime fallback, where the time is only as good as the last
// timeupdate: the frame whose display interval contains t (the last one with
// pts <= t), if the next frame is not already due.
export function frameCovering(byPart, partId, t) {
  const list = byPart && byPart.get(partId);
  if (!list || !list.length) return null;
  let lo = 0, hi = list.length - 1, found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (list[mid].pts <= t + MATCH_TOLERANCE_S) { found = mid; lo = mid + 1; } else { hi = mid - 1; }
  }
  if (found < 0) return null;
  const nxt = list[found + 1];
  const typical = nxt ? nxt.pts - list[found].pts : 0.1;
  return t - list[found].pts <= Math.max(typical, 0.2) ? list[found] : null;
}

export class KeypointStore {
  // fetchWindow(startS, endS, signal) -> Promise<keypoints response>
  constructor(fetchWindow, { windowS = WINDOW_S, maxWindows = 4, coverageEndS = Infinity } = {}) {
    this.fetchWindow = fetchWindow;
    this.windowS = windowS;
    this.maxWindows = maxWindows;
    this.coverageEndS = coverageEndS;
    this.windows = new Map();       // start -> {state, byPart, error, controller, used}
    this.meta = null;               // names, skeleton, source size, default_vis_min
    this.tick = 0;
    this.onChange = null;
    this.closed = false;
  }

  ensure(t) {
    const { start, end } = windowFor(t, this.windowS);
    if (start >= this.coverageEndS) return null;
    let w = this.windows.get(start);
    if (w) {
      w.used = ++this.tick;
      if (w.state !== "error") return w;
      this.windows.delete(start);   // retry a failed window on the next ask
    }
    const controller = new AbortController();
    w = { start, end, state: "loading", byPart: null, error: null, controller, used: ++this.tick };
    this.windows.set(start, w);
    this.evict();
    this.fetchWindow(start, end, controller.signal).then((doc) => {
      if (this.closed || this.windows.get(start) !== w) return;
      w.byPart = indexFrames(doc.frames);
      w.state = "ready";
      w.gaps = doc.gaps;
      w.annotations = doc.annotations || null;
      if (!this.meta) {
        this.meta = {
          names: doc.keypoint_names || [], skeleton: doc.skeleton || [],
          skeletonSource: doc.skeleton_source, defaultVisMin: doc.default_vis_min,
          sourceWidth: doc.source_width, sourceHeight: doc.source_height,
        };
      }
      if (this.onChange) this.onChange(w);
    }, (e) => {
      if (this.closed || this.windows.get(start) !== w || e.name === "AbortError") return;
      w.state = "error";
      w.error = e;
      if (this.onChange) this.onChange(w);
    });
    return w;
  }

  // keep at most maxWindows, dropping the least recently used idle ones
  evict() {
    while (this.windows.size > this.maxWindows) {
      let victim = null;
      for (const w of this.windows.values()) {
        if (!victim || w.used < victim.used) victim = w;
      }
      victim.controller.abort();
      this.windows.delete(victim.start);
    }
  }

  // -> {state: 'ready'|'loading'|'error'|'none', entry, error}
  lookup(t, partId, mediaTime, { covering = false } = {}) {
    const { start } = windowFor(t, this.windowS);
    const w = this.windows.get(start);
    if (!w) return { state: "none", entry: null, error: null };
    if (w.state !== "ready") return { state: w.state, entry: null, error: w.error };
    w.used = ++this.tick;
    const entry = covering ? frameCovering(w.byPart, partId, mediaTime)
                           : frameAt(w.byPart, partId, mediaTime);
    return { state: "ready", entry, error: null, annotations: w.annotations };
  }

  close() {
    this.closed = true;
    for (const w of this.windows.values()) w.controller.abort();
    this.windows.clear();
  }
}
