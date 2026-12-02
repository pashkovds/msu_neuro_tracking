// Stage 6: the archive web UI's pure logic, in Node - no browser needed.
//
//     node --test tests/web/archive.test.mjs
//
// The formatting cases are the Python originals' own output (recorder/
// retrieval.py, clients/records_view.py), so the page says what the panel said.

process.env.TZ = "UTC";

import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";

import * as F from "../../data_retrieval_api/static/js/format.js";
import { indexFrames, frameAt, frameCovering, KeypointStore, windowFor } from "../../data_retrieval_api/static/js/keypoints.js";
import { sizeCanvas, toCanvas, videoRect, visible } from "../../data_retrieval_api/static/js/overlay.js";
import { refreshMarginMs } from "../../data_retrieval_api/static/js/player.js";
import { decode, encode, Generation } from "../../data_retrieval_api/static/js/state.js";
import { buildIndex, clampTime, gapAt, nextSegment, partAt, segmentAfter } from "../../data_retrieval_api/static/js/timeline.js";
import { query } from "../../data_retrieval_api/static/js/api.js";

const ns = (s) => String(BigInt(Math.round(s * 1000)) * 1_000_000n);

// ------------------------------------------------------------------ format
test("fmtHms matches retrieval.fmt_hms", () => {
  const py = {
    "0": "00:00:00", "1": "00:00:00.000", "999999999": "00:00:00.999",
    "1000000000": "00:00:01", "59999000000": "00:00:59.999", "3600000000000": "01:00:00",
    "3725250000000": "01:02:05.250", "-1500000000": "-00:00:01.500",
    "123456789012345": "34:17:36.789",
  };
  for (const [n, want] of Object.entries(py)) assert.equal(F.fmtHms(n), want, n);
  assert.equal(F.fmtHms(null), "");
});

test("parseHms matches retrieval.parse_hms, errors included", () => {
  const py = {
    "93": 93000000000n, "02:03": 123000000000n, "1:02:03.5": 3723500000000n,
    "00:01:30.250": 90250000000n, "0.000000001": 1n, "10:00": 600000000000n,
  };
  for (const [t, want] of Object.entries(py)) assert.equal(F.parseHms(t), want, t);
  assert.throws(() => F.parseHms("abc"), { message: "'abc' is not a time - use hh:mm:ss, mm:ss or seconds" });
  assert.throws(() => F.parseHms("1:60:00"), { message: "'1:60:00': minutes must be below 60" });
  assert.throws(() => F.parseHms(""), /is not a time/);
  assert.equal(F.parseHms(F.fmtHms("3725250000000")), 3725250000000n, "round trip");
});

test("humanBytes matches retrieval.human_bytes", () => {
  const py = { "0": "0 B", "999": "999 B", "1000": "1.0 KB", "76310": "76.3 KB",
               "1234567": "1.2 MB", "999999999": "1000.0 MB", "5000000000000": "5.0 TB",
               "12345678901234": "12.3 TB" };
  for (const [n, want] of Object.entries(py)) assert.equal(F.humanBytes(n), want, n);
});

test("int64 nanoseconds stay exact past 2^53", () => {
  const big = "9007199254740993123";              // > Number.MAX_SAFE_INTEGER
  assert.equal(F.toBig(big), 9007199254740993123n);
  assert.equal(F.fmtHms(big), "2501999:47:34.740", "retrieval.fmt_hms gives the same");
  assert.ok(Math.abs(F.nsToSeconds("59980552000") - 59.980552) < 1e-9);
  assert.equal(F.secondsToNs(90.25), 90250000000n);
});

test("fmtDuration and fmtClock", () => {
  assert.equal(F.fmtDuration(ns(130)), "2m10s");
  assert.equal(F.fmtDuration(ns(3725)), "1h02m05s");
  assert.equal(F.fmtClock(3725.25), "01:02:05.250");
  assert.equal(F.fmtClock(NaN), "--:--:--.---");
});

test("refreshMessage: one distinct message per outcome (records_view.refresh_message)", () => {
  const at = "2026-09-16T14:32:05+00:00";
  const ok = F.refreshMessage({ state: "ok", finished_at: at, added: 3,
    added_recordings: [["rig-d", "e", "r"], ["rig-c", "e", "r1"], ["rig-c", "e", "r2"]] }, null);
  assert.deepEqual(ok, { text: "catalog updated 14:32 - 3 new recordings (rig-c: 2, rig-d: 1)", bad: false });
  assert.deepEqual(F.refreshMessage({ state: "ok", finished_at: at, added: 1,
    added_recordings: [["rig-a", "e", "r"]] }, null).text, "catalog updated 14:32 - 1 new recording (rig-a: 1)");
  assert.deepEqual(F.refreshMessage({ state: "ok", finished_at: at, added: 0 }, null),
                   { text: "catalog up to date, checked 14:32", bad: false });
  assert.deepEqual(F.refreshMessage({ state: "partial", finished_at: at, added: 0,
    errors: ["catalog/published/x.json: bad"] }, null),
    { text: "catalog updated 14:32 - 0 new, 1 manifest(s) unreadable: catalog/published/x.json: bad", bad: true });
  assert.deepEqual(F.refreshMessage({ state: "failed", error: "503: bucket unreachable" },
                                    { finished_at: "2026-09-16T09:05:00Z" }),
    { text: "refresh failed: 503: bucket unreachable - last successful check 09:05", bad: true });
  assert.deepEqual(F.refreshMessage({ state: "failed" }, null), { text: "refresh failed: unknown error", bad: true });
  assert.deepEqual(F.refreshMessage(null, null), { text: "", bad: false });
  assert.equal(F.localHm("nonsense"), "?");
});

test("recordingLabel", () => {
  assert.equal(F.recordingLabel({ recording_id: "recording_00002_x", started_at: "2026-09-16T09:00:00+00:00",
    duration_ns: ns(180), archive_status: "UPLOADING", marker: "in progress", recorder_id: "rig-b", new: true }),
    "recording_00002_x  -  2026-09-16 09:00  -  3m00s  -  UPLOADING  -  in progress  -  rig-b  [new]");
});

// ------------------------------------------------------------------- state
test("URL fragment round trip, and generations", () => {
  // `exp` is the session key of s3_layout.md - the archive path of one session
  const sel = { arena: "open_field", rat: "KK3",
                exp: "open_field/angle_navigation/KK3/2026_10_15_session_1",
                rec: "recording_00001_2026.09.15_10.00", revRig: "rig-a",
                cam: "cam0", run: "analysis_1", t: 192.48, rig: "", protocol: null };
  const h = encode(sel);
  assert.equal(h, "arena=open_field&rat=KK3&exp=open_field%2Fangle_navigation%2FKK3%2F2026_10_15_session_1"
                  + "&rec=recording_00001_2026.09.15_10.00&revRig=rig-a&cam=cam0&run=analysis_1&t=192.48");
  assert.deepEqual(decode(`#${h}`), {
    arena: "open_field", rat: "KK3",
    exp: "open_field/angle_navigation/KK3/2026_10_15_session_1",
    rec: "recording_00001_2026.09.15_10.00", revRig: "rig-a", cam: "cam0",
    run: "analysis_1", t: 192.48 });
  // a recording from before the archive ids is a session of its own
  assert.deepEqual(decode("#exp=experiment%3Aexperiment_openfield"),
                   { exp: "experiment:experiment_openfield" });
  // a saved link from the old scheme: `subject` is gone, and is ignored
  // rather than half-applied
  assert.deepEqual(decode("#subject=rat-7&rat=KK3"), { rat: "KK3" });
  assert.deepEqual(decode("#t=-4&exp="), {});
  assert.equal(encode({ t: 60 }), "t=60");
  const g = new Generation();
  const a = g.next(), b = g.next();
  assert.equal(g.isCurrent(a), false);
  assert.equal(g.isCurrent(b), true);
  assert.equal(g.dropped, 1);
});

// Not pure logic, but the one failure this file can catch that no Python test
// can: app.js addresses the markup by id, and a filter renamed in one file and
// not the other throws on the first click with nothing to show for it.
test("every element id app.js asks for exists in index.html", () => {
  const read = (p) => readFileSync(new URL(p, import.meta.url), "utf8");
  const html = read("../../data_retrieval_api/static/index.html");
  const ids = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]));
  const wanted = [...read("../../data_retrieval_api/static/js/app.js")
    .matchAll(/\$\("([^"]+)"\)/g)].map((m) => m[1]);
  assert.ok(wanted.length > 20, `found only ${wanted.length} ids in app.js`);
  const missing = [...new Set(wanted)].filter((id) => !ids.has(id));
  assert.deepEqual(missing, []);
  // and the cascade's own controls are there, in tree order
  for (const id of ["f-rig", "f-arena", "f-protocol", "f-rat", "f-from", "f-to",
                    "f-rec", "f-cam", "f-run"]) {
    assert.ok(ids.has(id), `index.html has no #${id}`);
  }
});

test("catalog.js binds exactly the filters it sends to the API", () => {
  const src = readFileSync(new URL(
    "../../data_retrieval_api/static/js/catalog.js", import.meta.url), "utf8");
  // the listener loop and the request must name the same set
  const bound = src.match(/for \(const name of \[([^\]]+)\]\)/)[1]
    .split(",").map((s) => s.trim().replace(/"/g, ""));
  assert.deepEqual(bound, ["rig", "arena", "protocol", "rat", "from", "to"]);
  for (const f of bound) {
    assert.ok(new RegExp(`f\\.${f}\\b`).test(src),
              `catalog.js binds ${f} but never sends it`);
  }
});

test("query() skips empty values", () => {
  assert.equal(query({ a: 1, b: "", c: null, d: undefined, e: "x y" }), "?a=1&e=x+y");
  assert.equal(query({}), "");
});

// ---------------------------------------------------------------- timeline
// three parts like the recorder writes them: each ends a frame past the next
// one's start (end_ns includes the last frame's duration)
function parts(spec) {
  return spec.map(([i, a, b, extra = {}]) => ({ part_id: `p${i}`, part_index: i, start_ns: ns(a), end_ns: ns(b),
    has_video: true, state: "UPLOADED", playback_sources: ["bucket"], ...extra }));
}
const THREE = parts([[0, 0, 60.019], [1, 60.0, 120.087], [2, 120.071, 130.0]]);
const COVER = { start_ns: ns(0), end_ns: ns(130) };

test("partAt: S10's seek targets pick the right part", () => {
  const idx = buildIndex(THREE, COVER);
  assert.equal(idx.gaps.length, 0);
  const at = (t) => partAt(idx, t)?.part.part_index ?? null;
  assert.equal(at(10), 0);
  assert.equal(at(59.9), 0);
  assert.equal(at(60.1), 1);
  assert.equal(at(125), 2);
  assert.equal(at(0), 0);
  assert.equal(at(130), 2, "the very end");
  assert.equal(at(131), null);
});

test("the one-frame hole between parts belongs to the next part, not a gap", () => {
  const idx = buildIndex(parts([[0, 0, 59.98], [1, 60.05, 120]]), { start_ns: ns(0), end_ns: ns(120) });
  assert.equal(idx.gaps.length, 0);
  assert.equal(partAt(idx, 60.0).part.part_index, 1);
  assert.equal(segmentAfter(idx, idx.segments[0]).part.part_index, 1);
});

test("declared gaps: a missing stretch, a failed part, an unplayable part", () => {
  const idx = buildIndex(parts([[0, 0, 60], [1, 60, 120, { has_video: false, state: "FAILED" }],
                                [2, 120.07, 180], [3, 185, 240], [4, 240, 300, { playback_sources: [] }]]),
                         { start_ns: ns(0), end_ns: ns(310) });
  const gaps = idx.gaps.map((g) => [g.startS, +g.endS.toFixed(2), g.reason]);
  assert.deepEqual(gaps, [
    [60, 120, "part 1 has no stored video (FAILED)"],
    [180, 185, "no video recorded"],
    [240, 300, "part 4 is neither in the bucket nor on this machine's disk"],
    [300, 310, "no video recorded"],
  ]);
  assert.equal(partAt(idx, 90), null);
  assert.equal(gapAt(idx, 90).partIndex, 1);
  assert.equal(partAt(idx, 120.08).part.part_index, 2, "video wins where the failed part's end overlaps");
  assert.equal(gapAt(idx, 182).reason, "no video recorded");
  assert.equal(nextSegment(idx, gapAt(idx, 90).endS).part.part_index, 2);
  assert.equal(nextSegment(idx, 180).part.part_index, 3);
  assert.equal(nextSegment(idx, 240), null, "nothing playable after");
  assert.equal(clampTime(idx, -5), 0);
  assert.equal(clampTime(idx, 999), 310);
});

test("a failed part whose catalogued end overlaps the next part still finds it", () => {
  const idx = buildIndex(parts([[0, 0, 60.02], [1, 60.0, 120.087, { has_video: false }], [2, 120.071, 180]]),
                         { start_ns: ns(0), end_ns: ns(180) });
  const g = gapAt(idx, 90);
  assert.ok(g.endS <= 120.071 + 1e-9);
  assert.equal(nextSegment(idx, g.endS).part.part_index, 2);
});

// --------------------------------------------------------------- keypoints
function frames(partId, pts, extra = {}) {
  return pts.map((t, i) => ({ frame_id: String(1000 + i), part_id: partId, part_time_s: t, status: "detected",
                              track_id: 0, x: [1, 2], y: [3, 4], confidence: [0.9, 0.1], ...extra }));
}

test("windowFor aligns to 30 s", () => {
  assert.deepEqual(windowFor(0), { start: 0, end: 30 });
  assert.deepEqual(windowFor(29.999), { start: 0, end: 30 });
  assert.deepEqual(windowFor(30), { start: 30, end: 60 });
  assert.deepEqual(windowFor(-1), { start: 0, end: 30 });
});

test("frameAt: exact within 1 ms, never a distant neighbour", () => {
  const by = indexFrames([...frames("p1", [0.0, 0.066683, 0.13301, 0.2]), ...frames("p2", [0.0])]);
  assert.equal(frameAt(by, "p1", 0.066683).frameId, "1001");
  assert.equal(frameAt(by, "p1", 0.0667).frameId, "1001", "17 us off: the microsecond container timebase");
  assert.equal(frameAt(by, "p1", 0.0678), null, "1.1 ms off is not this frame");
  assert.equal(frameAt(by, "p1", 0.1), null, "between frames: nothing");
  assert.equal(frameAt(by, "p1", 5), null, "past the last row: nothing, not the last row");
  assert.equal(frameAt(by, "p3", 0), null);
  assert.equal(frameAt(by, "p2", 0).frameId, "1000", "per part");
  assert.equal(frameCovering(by, "p1", 0.1).frameId, "1001", "fallback: the frame on screen at t");
  assert.equal(frameCovering(by, "p1", 3), null, "fallback: not a stale frame across a hole");
});

test("indexFrames groups tracks of one frame; any detection marks it detected", () => {
  const rows = [
    { frame_id: "7", part_id: "p", part_time_s: 1, status: "no_detection", track_id: null, x: null },
    { frame_id: "8", part_id: "p", part_time_s: 1.1, status: "detected", track_id: 0, x: [1] },
    { frame_id: "8", part_id: "p", part_time_s: 1.1, status: "detected", track_id: 1, x: [2] },
  ];
  const list = indexFrames(rows).get("p");
  assert.equal(list.length, 2);
  assert.equal(list[1].rows.length, 2);
  assert.equal(list[0].status, "no_detection");
});

test("KeypointStore: bounded LRU, aborts evicted fetches, retries errors, ignores late answers", async () => {
  const calls = [];
  const pending = new Map();
  const store = new KeypointStore((a, b, signal) => {
    calls.push(a);
    return new Promise((resolve, reject) => {
      pending.set(a, { resolve, reject, signal });
    });
  }, { maxWindows: 4, coverageEndS: 200 });
  for (const t of [5, 35, 65, 95]) store.ensure(t);
  store.ensure(10);                                     // cache hit, refreshes window 0
  assert.deepEqual(calls, [0, 30, 60, 90]);
  store.ensure(125);                                    // evicts the least recently used: 30
  assert.equal(store.windows.size, 4);
  assert.ok(!store.windows.has(30));
  assert.equal(pending.get(30).signal.aborted, true);
  pending.get(0).resolve({ frames: frames("p", [5.0]), keypoint_names: ["a", "b"], skeleton: [[0, 1]],
                           skeleton_source: "recorded", default_vis_min: 0.3, source_width: 640, source_height: 360 });
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(store.lookup(5, "p", 5.0).entry.frameId, "1000");
  assert.equal(store.meta.defaultVisMin, 0.3);
  assert.equal(store.lookup(5, "p", 5.5).entry, null);
  assert.equal(store.lookup(65, "p", 1).state, "loading");
  pending.get(60).reject(Object.assign(new Error("boom"), { detail: "503: down" }));
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(store.lookup(65, "p", 1).state, "error");
  store.ensure(65);                                     // a failed window is fetched again
  assert.deepEqual(calls.slice(-1), [60]);
  assert.notEqual(store.ensure(205), null, "a window that starts inside the recording");
  assert.equal(store.ensure(215), null, "nothing past the recording");
  store.close();
  pending.get(60).resolve({ frames: frames("p", [65]) });
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(store.windows.size, 0, "a response after close changes nothing");
});

// ----------------------------------------------------------------- overlay
test("videoRect: letterboxing in wide, tall and exact boxes", () => {
  assert.deepEqual(videoRect(1280, 360, 640, 360), { x: 320, y: 0, w: 640, h: 360 });   // pillarbox
  assert.deepEqual(videoRect(640, 720, 640, 360), { x: 0, y: 180, w: 640, h: 360 });    // letterbox
  assert.deepEqual(videoRect(1280, 720, 640, 360), { x: 0, y: 0, w: 1280, h: 720 });
  assert.deepEqual(videoRect(0, 720, 640, 360), { x: 0, y: 0, w: 0, h: 0 });
  // non-square source in a square box
  const r = videoRect(500, 500, 1920, 1080);
  assert.ok(Math.abs(r.w - 500) < 1e-9);
  assert.ok(Math.abs(r.h - 281.25) < 1e-9 && Math.abs(r.y - 109.375) < 1e-9);
});

test("toCanvas maps original-image pixels into the drawn rectangle", () => {
  const rect = videoRect(1280, 360, 640, 360);
  assert.deepEqual(toCanvas(rect, 640, 360, 0, 0), [320, 0]);
  assert.deepEqual(toCanvas(rect, 640, 360, 640, 360), [960, 360]);
  assert.deepEqual(toCanvas(videoRect(320, 720, 640, 360), 640, 360, 320, 180), [160, 360]);
});

test("sizeCanvas: device pixels for the backing store, CSS pixels for layout", () => {
  const c = { width: 0, height: 0, style: {} };
  sizeCanvas(c, 640.4, 360, 2);
  assert.deepEqual([c.width, c.height, c.style.width, c.style.height], [1281, 720, "640.4px", "360px"]);
  sizeCanvas(c, 640, 360, 1.25);
  assert.deepEqual([c.width, c.height], [800, 450]);
});

test("visible: the gui.py rule - below the floor is not found, a line needs both ends", () => {
  const row = { x: [10, 20, null, 40, NaN], y: [1, 2, 3, 4, 5], confidence: [0.9, 0.2, 0.9, 0.25, 0.9] };
  const v = visible(row, 0.25, [[0, 1], [0, 3], [2, 3], [3, 4]]);
  assert.deepEqual(v.points, [true, false, false, true, false], "no (0,0) or NaN phantoms, >= floor counts");
  assert.deepEqual(v.edges, [[0, 3]]);
  assert.deepEqual(visible({ x: [1], y: [1], confidence: [null] }, 0, []).points, [false]);
});

// ------------------------------------------------------------------ player
test("annotations match displayed frames across parts and leave missing behavior empty", async () => {
  const { AnnotationStore, behaviorText, zoneShapes } = await import("../../data_retrieval_api/static/js/annotations.js");
  const sample = { seq: "6060", state: "AT_REWARD_SITE", target_reward_site: 'feeder_2',
    first_frame_id: "7954", last_frame_id: "7955", trial_id: "s-0002",
    stimulus_recommendation: { sound: { state: "on" } }, reward_recommendation: { feed_now: true } };
  const store = new AnnotationStore(async () => ({ samples: [sample], annotations: { behavior_status: "available" },
    frames: [{ frame_id: "7954", part_id: "a", part_time_s: 60.05, behavior_seq: "6060" },
             { frame_id: "7955", part_id: "b", part_time_s: 0.065, behavior_seq: "6060" },
             { frame_id: "7956", part_id: "b", part_time_s: 0.1, behavior_seq: null }] }));
  store.ensure(60);
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(store.lookup(60, "a", 60.05).entry.rows[0].behavior, sample);
  assert.equal(store.lookup(60, "b", 0.065).entry.rows[0].behavior.target_reward_site, "feeder_2");
  assert.equal(store.lookup(60, "b", 0.1).entry.rows[0].behavior, null);
  assert.equal(store.lookup(60, "b", 0.3).entry, null);
  assert.match(behaviorText({ sample, frameId: "7955" }), /State: AT_REWARD_SITE/);
  assert.match(behaviorText({ sample, frameId: "7955" }), /reward_recommendation:.*true/);
  assert.equal(zoneShapes({ zones: [{ name: "feeder_1", x: 1, y: 2 }, { name: "feeder_2", x: 3, y: 4 }] }, 2)[1].target, true);
  assert.ok(zoneShapes({ zones: [{ name: "feeder_2", x: 1, y: 2 }] }, null).every((z) => !z.target));
  store.close();
});

test("zones draw without detections, scale radii in letterboxed video and mark the target", async () => {
  const { draw } = await import("../../data_retrieval_api/static/js/overlay.js");
  const rings = [], labels = [];
  const ctx = { setTransform() {}, clearRect() {}, save() {}, restore() {}, beginPath() {},
    rect() {}, clip() {}, arc() {}, stroke() {}, fill() {}, setLineDash() {}, strokeText() {},
    ellipse(...args) { rings.push(args); }, fillText(text) { labels.push(text); } };
  const canvas = { width: 1280, height: 720, getContext: () => ctx };
  const opts = { rect: videoRect(640, 720, 1920, 1080), sourceW: 1920, sourceH: 1080, dpr: 2,
    arena: { source_width: 1920, source_height: 1080,
      zones: [{ name: "feeder_2", x: 960, y: 540, radius_px: 100 }] }, behavior: { target_reward_site: 'feeder_2' } };
  assert.equal(draw(canvas, { status: "no_detection" }, opts), 0);
  assert.equal(rings.length, 2);
  assert.deepEqual(rings[0].slice(0, 2), [320, 360]);
  assert.ok(Math.abs(rings[0][2] - 100 / 3) < 1e-9);
  assert.ok(Math.abs(rings[0][3] - 100 / 3) < 1e-9);
  assert.equal(labels[0], "feeder_2 · TARGET");
  rings.length = 0;
  draw(canvas, null, { ...opts, showZones: false });
  assert.equal(rings.length, 0);
});

test("URL renewal margin: 60 s, or a quarter of a short lifetime", () => {
  const now = 1_000_000;
  assert.equal(refreshMarginMs({ fetchedAt: now, expiresAt: now + 900_000 }), 60_000);
  assert.equal(refreshMarginMs({ fetchedAt: now, expiresAt: now + 40_000 }), 10_000);
  assert.equal(refreshMarginMs({ fetchedAt: now, expiresAt: null }), 0, "local files never expire");
});

test("media time <-> experiment time uses each part's presentation offset", async () => {
  const { toMedia, fromMedia } = await import("../../data_retrieval_api/static/js/timeline.js");
  const idx = buildIndex(parts([[0, 0, 60, { presentation_offset_ns: "151000000", timing_verified: true }],
                                [1, 60.0, 120, { presentation_offset_ns: null, timing_verified: false }]]),
                         { start_ns: ns(0), end_ns: ns(120) });
  const [a, b] = idx.segments;
  assert.equal(a.offsetS, 0.151);
  assert.equal(a.timingVerified, true);
  assert.ok(Math.abs(toMedia(a, 10) - 10.151) < 1e-9, "the file shows t=10 s at media time 10.151");
  assert.ok(Math.abs(fromMedia(a, 10.151) - 10) < 1e-9);
  assert.equal(b.offsetS, 0, "unknown offset: 0, flagged");
  assert.equal(b.timingVerified, false);
  assert.ok(Math.abs(fromMedia(b, toMedia(b, 75.5)) - 75.5) < 1e-9);
});
