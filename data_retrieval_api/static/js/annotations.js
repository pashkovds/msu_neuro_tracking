import { KeypointStore } from "./keypoints.js";

// Reuse the part/PTS lookup and bounded window cache. Behavior samples are
// linked server-side to constituent frame IDs, including part-crossing windows.
export class AnnotationStore extends KeypointStore {
  constructor(fetchWindow, opts) {
    super(async (a, b, signal) => {
      const doc = await fetchWindow(a, b, signal);
      const samples = new Map((doc.samples || []).map((s) => [s.seq, s]));
      return { ...doc, frames: (doc.frames || []).map((f) => ({
        ...f, status: "stored", behavior: samples.get(f.behavior_seq) || null,
      })) };
    }, opts);
  }
}

export function behaviorText(info) {
  if (info.kind === "loading") return "Behavior: loading…";
  if (info.kind === "error") return `Behavior unavailable: ${info.message}`;
  if (info.kind === "missing") return info.message || "No behavior analysis archived for this recording.";
  if (info.kind === "no-row") return "No behavior analysis for this frame.";
  if (!info.sample) return "Behavior: choose a recorded frame.";
  const s = info.sample;
  return [
    `State: ${s.state ?? "unknown"}`,
    `stimulus_recommendation: ${JSON.stringify(s.stimulus_recommendation)}`,
    `reward_recommendation: ${JSON.stringify(s.reward_recommendation)}`,
    `Target: ${s.target_reward_site == null ? "none" : s.target_reward_site} · trial: ${s.trial_id ?? "unknown"}`,
    `Frame ${info.frameId} · behavior window ${s.first_frame_id}–${s.last_frame_id}` +
      (info.precise === false ? " · reduced precision" : ""),
  ].join("\n");
}

export function zoneShapes(arena, target) {
  if (!arena) return [];
  const targetName = target == null ? null : String(target).startsWith("feeder_") ? String(target) : `feeder_${target}`;
  return (arena.zones || []).filter((z) => Number.isFinite(z.x) && Number.isFinite(z.y))
    .map((z) => ({ ...z, target: z.name === targetName }));
}
