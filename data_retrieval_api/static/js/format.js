// Pure formatting, ported from the Python the panel used, so the web page
// says exactly what the panel said: recorder/retrieval.py (fmt_hms,
// parse_hms, human_bytes) and clients/records_view.py (local_hm,
// fmt_duration, refresh_message). No DOM here - tests/web imports it in Node.

export const NS = 1_000_000_000n;

// int64 nanoseconds arrive as decimal strings (S8). BigInt keeps them exact;
// Number seconds are only for display and for video.currentTime.
export function toBig(ns) {
  if (typeof ns === "bigint") return ns;
  if (ns === null || ns === undefined || ns === "") return 0n;
  if (typeof ns === "number") return BigInt(Math.trunc(ns));
  return BigInt(String(ns));
}

export function nsToSeconds(ns) {
  const b = toBig(ns);
  const whole = b / NS;
  const frac = b % NS;
  return Number(whole) + Number(frac) / 1e9;
}

export function secondsToNs(s) {
  const whole = Math.floor(s);
  return BigInt(whole) * NS + BigInt(Math.round((s - whole) * 1e9));
}

const pad = (n, w = 2) => String(n).padStart(w, "0");

// ns -> 'hh:mm:ss', or 'hh:mm:ss.fff' when there is a fraction (retrieval.fmt_hms)
export function fmtHms(ns) {
  if (ns === null || ns === undefined || ns === "") return "";
  let b = toBig(ns);
  const sign = b < 0n ? "-" : "";
  if (b < 0n) b = -b;
  const whole = b / NS;
  const frac = b % NS;
  const h = whole / 3600n;
  const m = (whole % 3600n) / 60n;
  const s = whole % 60n;
  let out = `${sign}${pad(h)}:${pad(m)}:${pad(s)}`;
  if (frac) out += "." + pad(frac / 1_000_000n, 3);
  return out;
}

// the player's clock: always milliseconds, from Number seconds
export function fmtClock(seconds) {
  if (!Number.isFinite(seconds)) return "--:--:--.---";
  const neg = seconds < 0;
  const ms = Math.round(Math.abs(seconds) * 1000);
  const h = Math.floor(ms / 3_600_000);
  const m = Math.floor(ms / 60_000) % 60;
  const s = Math.floor(ms / 1000) % 60;
  return `${neg ? "-" : ""}${pad(h)}:${pad(m)}:${pad(s)}.${pad(ms % 1000, 3)}`;
}

const HMS = /^\s*(?:(\d+):)?(?:(\d+):)?(\d+(?:\.\d+)?)\s*$/;

// '1:02:03.5', '02:03', '93' -> BigInt ns. Throws like retrieval.parse_hms.
export function parseHms(text) {
  const m = HMS.exec(String(text ?? ""));
  if (!m) throw new Error(`'${text}' is not a time - use hh:mm:ss, mm:ss or seconds`);
  const [, a, b, sec] = m;
  let h = 0n, mnt = 0n;
  if (a !== undefined && b !== undefined) { h = BigInt(a); mnt = BigInt(b); }
  else if (a !== undefined) { mnt = BigInt(a); }
  const [whole, frac = ""] = sec.split(".");
  if (mnt >= 60n && h) throw new Error(`'${text}': minutes must be below 60`);
  const fracNs = frac ? BigInt((frac + "000000000").slice(0, 9)) : 0n;
  return (h * 3600n + mnt * 60n + BigInt(whole)) * NS + fracNs;
}

// retrieval.human_bytes: 1000-based, whole bytes, one decimal above
export function humanBytes(n) {
  let v = Number(n || 0);
  for (const unit of ["B", "KB", "MB", "GB", "TB"]) {
    if (v < 1000 || unit === "TB") {
      return unit === "B" ? `${v.toFixed(0)} ${unit}` : `${v.toFixed(1)} ${unit}`;
    }
    v /= 1000;
  }
  return `${v.toFixed(1)} TB`;
}

// '2026-09-16T11:32:05+00:00' -> '14:32' in the viewer's time zone
export function localHm(iso) {
  const d = new Date(String(iso ?? ""));
  if (!iso || Number.isNaN(d.getTime())) return "?";
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function localDateTime(iso) {
  const d = new Date(String(iso ?? ""));
  if (!iso || Number.isNaN(d.getTime())) return "";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
         `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function fmtDuration(ns) {
  const s = Number(toBig(ns) / NS);
  const h = Math.floor(s / 3600);
  const m = Math.floor(s / 60) % 60;
  const sec = s % 60;
  return h ? `${h}h${pad(m)}m${pad(sec)}s` : `${m}m${pad(sec)}s`;
}

// One message per refresh outcome (records_view.refresh_message), so nobody
// has to infer success from whether the lists changed. -> {text, bad}
export function refreshMessage(latest, lastSuccess) {
  if (!latest) return { text: "", bad: false };
  if (latest.state === "failed") {
    const tail = lastSuccess
      ? ` - last successful check ${localHm(lastSuccess.finished_at)}` : "";
    return { text: `refresh failed: ${latest.error || "unknown error"}${tail}`, bad: true };
  }
  const at = localHm(latest.finished_at);
  const added = latest.added || 0;
  const byRig = new Map();
  for (const [rig] of latest.added_recordings || []) byRig.set(rig, (byRig.get(rig) || 0) + 1);
  const rigs = [...byRig.entries()].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([r, n]) => `${r}: ${n}`).join(", ");
  if (latest.state === "partial") {
    const errs = latest.errors || [];
    return { text: `catalog updated ${at} - ${added} new, ${errs.length} manifest(s) ` +
                   `unreadable: ${errs.length ? errs[0] : "?"}`, bad: true };
  }
  if (added) {
    return { text: `catalog updated ${at} - ${added} new recording${added !== 1 ? "s" : ""} (${rigs})`,
             bad: false };
  }
  return { text: `catalog up to date, checked ${at}`, bad: false };
}

// records_view._rev_label, minus the panel's column padding
export function recordingLabel(r) {
  const started = (r.started_at || "").slice(0, 16).replace("T", " ");
  const bits = [r.recording_id, started, fmtDuration(r.duration_ns), r.archive_status];
  if (r.marker) bits.push(r.marker);
  if (r.recorder_id) bits.push(r.recorder_id);
  let label = bits.filter(Boolean).join("  -  ");
  if (r.new) label += "  [new]";
  return label;
}
