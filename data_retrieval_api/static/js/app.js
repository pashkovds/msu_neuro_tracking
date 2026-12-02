// Wiring: sidebar -> player + timeline + export, the URL fragment, the health
// banner, the controls and the keyboard. Exposed as `window.archive` for
// debugging (and for the browser checks in storage_plan.md Stage 6).

import { getJSON } from "./api.js";
import { behaviorText } from "./annotations.js";
import { CatalogPanel } from "./catalog.js";
import { ExportPanel } from "./exports.js";
import { fmtClock, nsToSeconds } from "./format.js";
import { Player } from "./player.js";
import { decode, encode } from "./state.js";
import { buildIndex, TimelineView } from "./timeline.js";

const $ = (id) => document.getElementById(id);

const initial = decode(location.hash);
let index = null;
let selectionKey = null;
let scrubbing = false;
let visInitialised = false;

// ------------------------------------------------------------------ banner
function banner(text, kind = "bad") {
  const el = $("health");
  el.textContent = text || "";
  el.hidden = !text;
  el.className = `banner ${kind}`;
}

async function checkHealth() {
  try {
    const doc = await getJSON("/health/ready");
    const a = doc.archive || {};
    if (a.ok === false) banner(`the bucket is unreachable: ${a.error}. Local recordings still play.`, "warn");
    else banner("");
  } catch (e) {
    if (e.status === 0) banner(`${e.detail} - is the data_retrieval_api service running?`);
    else banner(`not ready: ${e.detail}`);
  }
}

// ------------------------------------------------------------------ player
const stageMsg = $("stage-msg");
function showStageMessage(text, action = null, kind = "") {
  stageMsg.hidden = !text;
  stageMsg.className = `stage-msg ${kind}`;
  stageMsg.querySelector("p").textContent = text || "";
  const btn = stageMsg.querySelector("button");
  btn.hidden = !action;
  if (action) {
    btn.textContent = action.label;
    btn.onclick = action.run;
  }
}

const player = new Player({
  video: $("video"), canvas: $("overlay"), box: $("stage"),
  onBehavior: (info) => {
    $("behavior-state").value = behaviorText(info) + (info.geometryWarning ? `\nZones: ${info.geometryWarning}` : "");
    $("behavior-state").classList.toggle("bad", info.kind === "error");
  },
  onTime: (t) => {
    if (!scrubbing) $("seek").value = String(t);
    $("clock").textContent = fmtClock(t);
    timeline.setPosition(t);
    scheduleFragment();
  },
  onState: (s) => {
    const play = $("play");
    play.textContent = s.kind === "playing" ? "Pause" : "Play";
    const st = $("play-state");
    st.className = "";
    switch (s.kind) {
      case "playing":
      case "paused":
        showStageMessage("");
        st.textContent = `${s.kind} · part ${s.part} · ${s.source === "local" ? "from this machine's disk" : "from the bucket"}`;
        break;
      case "loading": case "buffering": case "refreshing":
        st.textContent = s.message;
        if (s.kind === "refreshing") showStageMessage("");
        break;
      case "gap":
        st.textContent = "gap";
        showStageMessage(
          `No video from ${fmtClock(s.gap.startS)} to ${fmtClock(s.gap.endS)}: ${s.gap.reason}. ` +
          "Nothing is shown for this interval - it was not recorded, or cannot be played here.",
          s.next ? { label: `Jump to ${fmtClock(s.next.startS)}`, run: () => player.seek(s.next.startS) } : null,
          "gap");
        break;
      case "ended":
        st.textContent = "end of recording";
        showStageMessage(s.next ? "" : "End of the recording.",
                         s.next ? null : { label: "Back to the start", run: () => player.seek(index.startS) });
        break;
      case "not-retrievable":
        st.textContent = "not retrievable";
        showStageMessage(s.message, null, "bad");
        break;
      case "unavailable":
        st.textContent = "archive unavailable";
        showStageMessage(`The archive is unavailable: ${s.message}` +
                         (s.retryIn ? ` Retrying in ${s.retryIn} s.` : ""), { label: "Retry", run: s.retry }, "bad");
        break;
      default:
        st.textContent = "error";
        showStageMessage(s.message, s.retry ? { label: "Retry", run: s.retry } : null, "bad");
    }
  },
  onKeypoints: (k) => {
    // the slider starts at the server's VIS_MIN - the floor the live windows use
    const meta = player && player.store && player.store.meta;
    if (!visInitialised && meta && meta.defaultVisMin !== undefined && meta.defaultVisMin !== null) {
      visInitialised = true;
      $("vis").value = String(meta.defaultVisMin);
      applyOverlayOptions();
    }
    const el = $("kp-state");
    const texts = {
      ok: `keypoints: frame ${k.frameId}`,
      "below-floor": `keypoints: frame ${k.frameId}, every joint below the visibility floor`,
      no_detection: "keypoints: no detection in this frame",
      missing_result: "keypoints: no result was recorded for this frame",
      inference_error: "keypoints: inference failed on this frame",
      skipped: "keypoints: frame was not analysed",
      "no-row": "keypoints: none for this frame",
      loading: "keypoints: loading...",
      error: `keypoints: failed - ${k.message}`,
      none: "",
    };
    let text = texts[k.kind] ?? `keypoints: ${k.kind}`;
    if (k.precise === false && ["ok", "below-floor", "no-row", "no_detection", "missing_result"].includes(k.kind)) {
      text += " (reduced precision: matched by currentTime)";
    }
    if (k.skeletonSource === "current_model_definition") text += " · skeleton from current model definition";
    if (k.timingUnverified) {
      text += " · this part's video timing could not be measured, so keypoints may not be shown " +
              "or may belong to a nearby frame (see the API log; python -m recorder probe-offsets)";
    }
    if (k.geometryWarning) text += ` · ${k.geometryWarning}`;
    el.textContent = text;
    el.className = ["error", "missing_result", "inference_error"].includes(k.kind) ? "bad"
      : k.kind === "no_detection" || k.kind === "no-row" || k.timingUnverified ? "warn" : "";
  },
});

const timeline = new TimelineView($("timeline"), {
  onSeek: (t) => player.seek(t),
  onWindow: (a, b) => exportPanel.setWindowSeconds(a, b),
});

const exportPanel = new ExportPanel({
  controllerOverlay: $("x-controller-overlay"),
  keypointsOverlay: $("x-keypoints-overlay"),
  kinds: { video: $("k-video"), frames: $("k-frames"), keypoints: $("k-keypoints") },
  format: $("x-format"), from: $("x-from"), to: $("x-to"), whole: $("x-whole"),
  estimate: $("estimate"), request: $("request"), msg: $("export-msg"), jobs: $("jobs"),
}, { onWindow: (a, b) => timeline.setWindow(a, b) });

// ----------------------------------------------------------------- catalog
const catalog = new CatalogPanel({
  refresh: $("refresh"), syncMsg: $("sync-msg"), info: $("catalog-info"),
  rig: $("f-rig"), arena: $("f-arena"), protocol: $("f-protocol"),
  rat: $("f-rat"), from: $("f-from"), to: $("f-to"),
  expList: $("exp-list"), expCount: $("exp-count"), expMore: $("exp-more"),
  rec: $("f-rec"), revNote: $("rec-note"), cam: $("f-cam"), run: $("f-run"),
}, {
  initial,
  onError: (e) => {
    if (!e) return;
    banner(e.status === 0 ? `${e.detail} - is the data_retrieval_api service running?` : e.detail);
  },
  onSelection: (sel) => {
    exportPanel.setSelection(sel);
    const d = sel && sel.detail;
    const key = sel && sel.camera ? [d.experiment_id, d.recorder_id, d.recording_id, sel.camera.camera_id,
                                     sel.run ? sel.run.analysis_run_id : ""].join("|") : null;
    if (key === selectionKey) return;
    selectionKey = key;
    if (!sel || !sel.camera) {
      player.unload();
      index = null;
      timeline.setIndex(null);
      $("title").textContent = "Choose a recording";
      $("incomplete").hidden = true;
      $("duration").textContent = "";
      showStageMessage(d && !sel.camera ? "This recording has no camera." : "");
      scheduleFragment();
      return;
    }
    $("title").textContent = [d.experiment_name || d.experiment_id, d.recorder_id, d.recording_id,
                              sel.camera.camera_id, d.archive_status].filter(Boolean).join(" · ");
    const incomplete = d.archive_status === "INCOMPLETE" || d.complete === false;
    $("incomplete").hidden = !incomplete;
    if (incomplete) {
      const g = d.gaps || {};
      const bits = [];
      if (g.frames_dropped) bits.push(`${g.frames_dropped} frames dropped`);
      if (g.missing_result) bits.push(`${g.missing_result} frames without a result`);
      if ((g.parts_failed || []).length) bits.push(`${g.parts_failed.length} part(s) failed`);
      if (g.fatal) bits.push(`stopped: ${g.fatal}`);
      $("incomplete").textContent = `Incomplete recording${bits.length ? ": " + bits.join(", ") : ""}. ` +
        "What is missing is shown as missing, never filled in.";
    }
    if (!d.retrievable) {
      player.unload();
      index = buildIndex(sel.camera.parts, sel.camera.coverage);
      timeline.setIndex(index);
      showStageMessage(`This recording cannot be played: ${d.reason}`, null, "bad");
      $("play-state").textContent = "not retrievable";
      scheduleFragment();
      return;
    }
    index = buildIndex(sel.camera.parts, sel.camera.coverage);
    timeline.setIndex(index);
    const seek = $("seek");
    seek.min = String(index.startS);
    seek.max = String(index.endS);
    $("duration").textContent = fmtClock(index.endS);
    showStageMessage("");
    const t0 = Number.isFinite(initial.t) ? initial.t : index.startS;
    delete initial.t;
    visInitialised = false;
    player.load({
      experimentId: d.experiment_id, recordingId: d.recording_id, recorderId: d.recorder_id,
      cameraId: sel.camera.camera_id, analysisRunId: sel.run ? sel.run.analysis_run_id : null,
      sourceWidth: sel.camera.width, sourceHeight: sel.camera.height,
    }, index, t0);
    if (!sel.run) $("kp-state").textContent = "this recording has no keypoints";
    scheduleFragment();
  },
});

// --------------------------------------------------------------- fragment
let fragmentTimer = null;
function scheduleFragment() {
  if (fragmentTimer) return;
  fragmentTimer = setTimeout(() => {
    fragmentTimer = null;
    const hash = encode({ ...catalog.selectionParams(), t: index ? player.t : null });
    if (hash !== location.hash.slice(1)) history.replaceState(null, "", `#${hash}`);
  }, 1000);
}

// ---------------------------------------------------------------- controls
$("play").addEventListener("click", () => player.toggle());
$("rate").addEventListener("change", (e) => player.setRate(Number(e.target.value)));
const seekInput = $("seek");
seekInput.addEventListener("input", () => {
  scrubbing = true;
  $("clock").textContent = fmtClock(Number(seekInput.value));
});
seekInput.addEventListener("change", () => {
  scrubbing = false;
  player.seek(Number(seekInput.value));
});

function applyOverlayOptions() {
  const vis = $("vis");
  $("vis-val").textContent = Number(vis.value).toFixed(2);
  player.setOptions({
    visMin: Number(vis.value), labels: $("opt-labels").checked,
    showSkeleton: $("opt-skeleton").checked, allTracks: $("opt-tracks").checked,
    showZones: $("opt-zones").checked,
  });
}
for (const id of ["vis", "opt-labels", "opt-skeleton", "opt-tracks", "opt-zones"]) {
  $(id).addEventListener("input", applyOverlayOptions);
}
applyOverlayOptions();

document.addEventListener("keydown", (e) => {
  if (e.target.closest("input, select, textarea, button") && e.key !== "Escape") return;
  if (!index) return;
  const step = e.shiftKey ? 30 : 5;
  if (e.key === " ") { e.preventDefault(); player.toggle(); }
  else if (e.key === "ArrowRight") { e.preventDefault(); player.seek((player.t ?? 0) + step); }
  else if (e.key === "ArrowLeft") { e.preventDefault(); player.seek((player.t ?? 0) - step); }
});


window.archive = { player, catalog, exportPanel, timeline, get index() { return index; }, nsToSeconds };

checkHealth();
setInterval(checkHealth, 30000);
catalog.load();
