// The keypoint overlay: a canvas stacked over the <video>, never drawing the
// video itself (so the page never needs CORS from the bucket). `videoRect`
// and `toCanvas` are pure (tests/web).
import { zoneShapes } from "./annotations.js";

// The rectangle the video actually occupies inside its element box under
// `object-fit: contain` - the letterbox math. All values in CSS pixels.
export function videoRect(boxW, boxH, videoW, videoH) {
  if (!(boxW > 0 && boxH > 0 && videoW > 0 && videoH > 0)) return { x: 0, y: 0, w: 0, h: 0 };
  const scale = Math.min(boxW / videoW, boxH / videoH);
  const w = videoW * scale, h = videoH * scale;
  return { x: (boxW - w) / 2, y: (boxH - h) / 2, w, h };
}

// original-image pixels (top-left origin, x right, y down; parquet_io's
// convention) -> CSS pixels inside the element box
export function toCanvas(rect, sourceW, sourceH, x, y) {
  return [rect.x + (x * rect.w) / sourceW, rect.y + (y * rect.h) / sourceH];
}

// backing store in device pixels, drawing in CSS pixels
export function sizeCanvas(canvas, cssW, cssH, dpr) {
  const w = Math.max(1, Math.round(cssW * dpr));
  const h = Math.max(1, Math.round(cssH * dpr));
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  canvas.style.width = `${cssW}px`;
  canvas.style.height = `${cssH}px`;
}

const TRACK_COLORS = ["#ffcc00", "#00e0ff", "#ff5ad1", "#7dff5a", "#ff8a3d"];

// Which points and edges to draw for one row - the same rule as
// clients/gui.py: a joint below the floor is not found, and a skeleton line
// needs both of its ends found. Pure, so the rule itself is tested.
export function visible(row, visMin, skeleton) {
  const n = (row.x || []).length;
  const ok = [];
  for (let i = 0; i < n; i++) {
    const x = row.x[i], y = row.y[i];
    const c = row.confidence ? row.confidence[i] : null;
    ok.push(x !== null && y !== null && x !== undefined && y !== undefined &&
            Number.isFinite(x) && Number.isFinite(y) && c !== null && c !== undefined && c >= visMin);
  }
  const edges = (skeleton || []).filter(([a, b]) => ok[a] && ok[b]);
  return { points: ok, edges };
}

export function clear(canvas) {
  canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
}

export function drawArena(ctx, arena, target, opts) {
  if (!arena || !opts.rect.w) return;
  const w = arena.source_width || opts.sourceW, h = arena.source_height || opts.sourceH;
  if (!(w > 0 && h > 0)) return;
  const at = (x, y) => toCanvas(opts.rect, w, h, x, y);
  const ring = (x, y, radius, extra = 0) => {
    const [cx, cy] = at(x, y);
    ctx.beginPath();
    ctx.ellipse(cx, cy, radius * opts.rect.w / w + extra,
                radius * opts.rect.h / h + extra, 0, 0, Math.PI * 2);
    ctx.stroke();
  };
  ctx.save();
  ctx.beginPath();
  ctx.rect(opts.rect.x, opts.rect.y, opts.rect.w, opts.rect.h);
  ctx.clip();
  const circle = arena.circle;
  if (circle && [circle.x, circle.y, circle.r].every(Number.isFinite) && circle.r >= 0) {
    ctx.strokeStyle = "rgba(230,240,255,0.7)";
    ctx.lineWidth = 1.5;
    ring(circle.x, circle.y, circle.r);
    if (arena.wall_margin_px > 0 && circle.r > arena.wall_margin_px) {
      ctx.setLineDash([5, 5]);
      ring(circle.x, circle.y, circle.r - arena.wall_margin_px);
      ctx.setLineDash([]);
    }
  }
  ctx.font = "13px system-ui, sans-serif";
  for (const zone of zoneShapes(arena, target)) {
    const [x, y] = at(zone.x, zone.y);
    const color = zone.target ? "#ffad33" : "#56b1ff";
    ctx.strokeStyle = color;
    ctx.lineWidth = zone.target ? 3 : 1.5;
    if (zone.radius_px !== null && Number.isFinite(zone.radius_px) && zone.radius_px >= 0) {
      ring(zone.x, zone.y, zone.radius_px);
      if (zone.target) ring(zone.x, zone.y, zone.radius_px, 5);
    } else if (zone.target) ring(zone.x, zone.y, 0, 10);
    ctx.beginPath();
    ctx.arc(x, y, 4, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    const label = `${zone.name}${zone.target ? " · TARGET" : ""}`;
    ctx.strokeStyle = "rgba(0,0,0,0.85)";
    ctx.lineWidth = 4;
    ctx.strokeText(label, x + 8, y + 18);
    ctx.fillText(label, x + 8, y + 18);
  }
  ctx.restore();
}

// entry: keypoints.frameAt's result; opts: {rect, dpr, sourceW, sourceH,
// names, skeleton, visMin, labels, showSkeleton, allTracks}
export function draw(canvas, entry, opts) {
  const ctx = canvas.getContext("2d");
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!opts.rect.w) return 0;
  ctx.setTransform(opts.dpr, 0, 0, opts.dpr, 0, 0);
  if (opts.showZones !== false) drawArena(ctx, opts.arena, opts.behavior?.target_reward_site, opts);
  if (!entry || entry.status !== "detected") return 0;
  let rows = entry.rows.filter((r) => r.status === "detected" && r.x);
  if (!opts.allTracks && rows.length) {
    // the first track: the recorder's primary selection writes the judged
    // animal as the lowest track id
    const first = Math.min(...rows.map((r) => r.track_id ?? 0));
    rows = rows.filter((r) => (r.track_id ?? 0) === first);
  }
  let drawn = 0;
  ctx.lineWidth = 2;
  ctx.font = "11px system-ui, sans-serif";
  for (const row of rows) {
    const color = TRACK_COLORS[(row.track_id ?? 0) % TRACK_COLORS.length];
    const { points, edges } = visible(row, opts.visMin, opts.skeleton);
    const at = (i) => toCanvas(opts.rect, opts.sourceW, opts.sourceH, row.x[i], row.y[i]);
    if (opts.showSkeleton) {
      ctx.strokeStyle = color;
      ctx.globalAlpha = 0.85;
      ctx.beginPath();
      for (const [a, b] of edges) {
        const [ax, ay] = at(a), [bx, by] = at(b);
        ctx.moveTo(ax, ay);
        ctx.lineTo(bx, by);
      }
      ctx.stroke();
      ctx.globalAlpha = 1;
    }
    points.forEach((ok, i) => {
      if (!ok) return;
      const [px, py] = at(i);
      ctx.fillStyle = color;
      ctx.strokeStyle = "rgba(0,0,0,0.7)";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(px, py, 4, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      drawn += 1;
      if (opts.labels && opts.names[i]) {
        const label = `${opts.names[i]} ${row.confidence[i].toFixed(2)}`;
        ctx.lineWidth = 3;
        ctx.strokeStyle = "rgba(0,0,0,0.75)";
        ctx.strokeText(label, px + 6, py - 6);
        ctx.fillStyle = "#fff";
        ctx.fillText(label, px + 6, py - 6);
      }
    });
  }
  return drawn;
}
