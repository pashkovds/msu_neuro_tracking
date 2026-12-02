// The selection, and the generation counter that keeps late answers from
// drawing over a newer one. No DOM here.

// A counter per thing that can be superseded. Every async step captures the
// value it started with and drops its result if the counter has moved on.
// Aborting fetches is a saving; this is the guarantee.
export class Generation {
  constructor() { this.value = 0; this.dropped = 0; }
  next() { return ++this.value; }
  isCurrent(g) {
    if (g === this.value) return true;
    this.dropped += 1;
    return false;
  }
}

// The fragment keeps the whole view, so a link reproduces it. `exp` is the
// session key - the archive path of one session (s3_layout.md), or
// `experiment:<id>` for a recording made before those ids existed:
//   #exp=open_field/angle_navigation/KK3/2026_10_15_session_1&rec=recording_00001_...
//   &rig=rig-a&cam=cam0&run=analysis_1&t=192.48
//
// `subject` is gone: the animal is `rat` now, and a saved link that still
// carries a subject is simply ignored rather than half-applied.
export const FIELDS = ["rig", "arena", "protocol", "rat", "from", "to",
                       "exp", "rec", "revRig", "cam", "run", "t"];

export function encode(sel) {
  const q = new URLSearchParams();
  for (const k of FIELDS) {
    const v = sel[k];
    if (v === null || v === undefined || v === "") continue;
    q.set(k, k === "t" ? Number(v).toFixed(3).replace(/\.?0+$/, "") : String(v));
  }
  return q.toString();
}

export function decode(hash) {
  const q = new URLSearchParams(String(hash || "").replace(/^#/, ""));
  const out = {};
  for (const k of FIELDS) {
    if (!q.has(k)) continue;
    const v = q.get(k);
    if (k === "t") {
      const n = Number(v);
      if (Number.isFinite(n) && n >= 0) out.t = n;
    } else if (v) {
      out[k] = v;
    }
  }
  return out;
}
