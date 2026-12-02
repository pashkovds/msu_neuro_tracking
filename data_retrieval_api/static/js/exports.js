// The Export section: what to fetch, what it will cost, the request, and the
// jobs with their download links. The estimate is POST /exports/estimate -
// the same plan() the export then runs - so the number shown is the number
// transferred.

import { getJSON, isAbort, postJSON } from "./api.js";
import { fmtHms, humanBytes, nsToSeconds, parseHms, secondsToNs } from "./format.js";
import { Generation } from "./state.js";

const KINDS = ["video", "frames", "keypoints"];
const DEBOUNCE_MS = 300;

export class ExportPanel {
  // els: {kinds: {video, frames, keypoints}, format, from, to, whole, estimate,
  //       request, msg, jobs}
  constructor(els, { onWindow }) {
    this.els = els;
    this.onWindow = onWindow;
    this.sel = null;
    this.estimateGen = new Generation();
    this.timer = null;
    this.planOk = false;
    this.jobs = new Map();          // export_id -> job doc
    this.polling = false;
    for (const k of KINDS) els.kinds[k].addEventListener("change", () => this.changed());
    els.format.addEventListener("change", () => this.changed());
    els.controllerOverlay.addEventListener("change", () => this.changed());
    els.keypointsOverlay.addEventListener("change", () => this.changed());
    for (const input of [els.from, els.to]) input.addEventListener("input", () => this.changed());
    els.whole.addEventListener("click", () => this.setWholeRecording());
    els.request.addEventListener("click", () => this.request());
    this.loadJobs();
  }

  // sel: catalog selection {detail, camera, run, recording} or null
  setSelection(sel) {
    this.sel = sel;
    const cam = sel && sel.camera;
    const kinds = cam ? cam.kinds : { video: false, frames: false, keypoints: [] };
    const available = {
      video: !!kinds.video,
      frames: !!kinds.frames,
      keypoints: !!(sel && sel.run && (kinds.keypoints || []).includes(sel.run.analysis_run_id)),
    };
    for (const k of KINDS) {
      const box = this.els.kinds[k];
      box.disabled = !available[k];
      if (!available[k]) box.checked = false;
      box.closest("label").title = available[k] ? "" : `this recording has no ${k} for the selection`;
    }
    if (!KINDS.some((k) => this.els.kinds[k].checked) && available.keypoints) {
      this.els.kinds.keypoints.checked = true;
    }
    if (cam) this.setWholeRecording({ silent: true });
    else { this.els.from.value = ""; this.els.to.value = ""; }
    this.changed();
  }

  setWholeRecording({ silent = false } = {}) {
    const cam = this.sel && this.sel.camera;
    if (!cam) return;
    this.els.from.value = fmtHms(cam.coverage.start_ns);
    this.els.to.value = fmtHms(cam.coverage.end_ns);
    if (!silent) this.changed();
    else this.onWindow(nsToSeconds(cam.coverage.start_ns), nsToSeconds(cam.coverage.end_ns));
  }

  // from the timeline strip: a dragged window
  setWindowSeconds(fromS, toS) {
    this.els.from.value = fmtHms(secondsToNs(Math.round(fromS * 1000) / 1000));
    this.els.to.value = fmtHms(secondsToNs(Math.round(toS * 1000) / 1000));
    this.changed();
  }

  selection() {
    const s = this.sel;
    if (!s || !s.detail) throw new Error("choose a recording");
    const kinds = KINDS.filter((k) => this.els.kinds[k].checked);
    if (!kinds.length) throw new Error("tick at least one of video / frames / keypoints");
    const from = parseHms(this.els.from.value);
    const to = parseHms(this.els.to.value);
    const keypointsOverlay = kinds.includes("video") && !this.els.keypointsOverlay.disabled && this.els.keypointsOverlay.checked;
    return {
      experiment_id: s.detail.experiment_id, recording_id: s.detail.recording_id,
      recorder_id: s.detail.recorder_id || null, camera_id: s.camera ? s.camera.camera_id : null,
      analysis_run_id: (kinds.includes("keypoints") || keypointsOverlay) && s.run ? s.run.analysis_run_id : null,
      from_ns: String(from), to_ns: String(to), kinds, format: this.els.format.value,
      video_mode: "merged",
      controller_overlay: kinds.includes("video") && this.els.controllerOverlay.checked,
      keypoints_overlay: keypointsOverlay,
    };
  }

  changed() {
    this.els.controllerOverlay.disabled = !this.els.kinds.video.checked;
    this.els.keypointsOverlay.disabled = !this.els.kinds.video.checked ||
      !this.sel?.run || this.els.kinds.keypoints.disabled;
    const tables = this.els.kinds.frames.checked || this.els.kinds.keypoints.checked;
    this.els.format.disabled = !tables;
    this.planOk = false;
    this.updateButton();
    try {
      this.onWindow(nsToSeconds(parseHms(this.els.from.value)), nsToSeconds(parseHms(this.els.to.value)));
    } catch { /* not a time yet - the estimate says so */ }
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.estimate(), DEBOUNCE_MS);
  }

  async estimate() {
    const g = this.estimateGen.next();
    const d = this.sel && this.sel.detail;
    if (!d) return this.say(this.els.estimate, "", null);
    if (!d.retrievable) return this.say(this.els.estimate, `not retrievable: ${d.reason}`, true);
    let sel;
    try {
      sel = this.selection();
    } catch (e) {
      return this.say(this.els.estimate, e.message, true);
    }
    this.say(this.els.estimate, "estimating...", null);
    try {
      const doc = await postJSON("/exports/estimate", sel);
      if (!this.estimateGen.isCurrent(g)) return;
      this.planOk = true;
      this.say(this.els.estimate, `will transfer ${doc.estimate}`, false);
    } catch (e) {
      if (isAbort(e) || !this.estimateGen.isCurrent(g)) return;
      this.say(this.els.estimate, `${e.status}: ${e.detail}`, true);
    }
    this.updateButton();
  }

  updateButton() {
    const busy = [...this.jobs.values()].some((j) => j.local && ["queued", "running"].includes(j.state));
    this.els.request.disabled = !this.planOk || busy;
  }

  async request() {
    let sel;
    try {
      sel = this.selection();
    } catch (e) {
      return this.say(this.els.msg, e.message, true);
    }
    this.els.request.disabled = true;
    this.say(this.els.msg, "sending the request...", null);
    try {
      const job = await postJSON("/exports", sel);
      job.local = true;
      this.jobs.set(job.export_id, job);
      this.say(this.els.msg, "", null);
      this.renderJobs();
      this.poll();
    } catch (e) {
      this.say(this.els.msg, `export refused - ${e.status}: ${e.detail}`, true);
    }
    this.updateButton();
  }

  async loadJobs() {
    try {
      const doc = await getJSON("/exports");
      for (const j of doc.exports || []) {
        if (!this.jobs.has(j.export_id)) this.jobs.set(j.export_id, j);
      }
      this.renderJobs();
      this.poll();
    } catch { /* the health banner reports an unreachable API */ }
  }

  async poll() {
    if (this.polling) return;
    this.polling = true;
    try {
      for (;;) {
        const active = [...this.jobs.values()].filter((j) => ["queued", "running"].includes(j.state));
        if (!active.length) break;
        await new Promise((r) => setTimeout(r, 1000));
        for (const j of active) {
          try {
            const doc = await getJSON(`/exports/${j.export_id}`);
            doc.local = j.local;
            this.jobs.set(j.export_id, doc);
            if (doc.state === "done") await this.loadFiles(doc);
          } catch (e) {
            j.state = "lost";
            j.error = `lost track of the export - ${e.detail}`;
          }
        }
        this.renderJobs();
        this.updateButton();
      }
    } finally {
      this.polling = false;
    }
  }

  async loadFiles(job) {
    try {
      job.files = (await getJSON(`/exports/${job.export_id}/files`)).files;
    } catch (e) {
      job.filesError = e.detail;
    }
  }

  renderJobs() {
    const ul = this.els.jobs;
    ul.replaceChildren();
    const jobs = [...this.jobs.values()].sort((a, b) => (a.created_at < b.created_at ? 1 : -1));
    for (const j of jobs.slice(0, 20)) {
      const li = document.createElement("li");
      li.className = `job ${j.state}`;
      const sel = j.selection || {};
      const head = document.createElement("div");
      head.className = "job-head";
      head.textContent = `${sel.experiment_id || "?"} / ${sel.recording_id || "?"} · ` +
        `${(sel.kinds || []).join(", ")} · ${sel.from || ""}-${sel.to || ""}`;
      const body = document.createElement("div");
      body.className = "job-body";
      const total = Number(j.bytes_total || 0);
      if (j.state === "queued" || j.state === "running") {
        const bar = document.createElement("progress");
        bar.max = 1;
        bar.value = total ? Number(j.bytes_done || 0) / total : 0;
        body.append(bar, ` export ${j.phase || j.state}: ${j.objects_done || 0}/${j.objects_total || 0} objects, ` +
          `${humanBytes(j.bytes_done)} of ${humanBytes(total)}` +
          (j.resumed ? ` (${j.resumed} already there)` : ""));
      } else if (j.state === "done") {
        body.append(`export done -> ${j.host_path || j.path}`);
        if (j.files) {
          const files = document.createElement("div");
          files.className = "files";
          for (const f of j.files) {
            const a = document.createElement("a");
            a.href = f.url;
            a.download = f.name.split("/").pop();
            a.textContent = `${f.name} (${humanBytes(f.size_bytes)})`;
            files.append(a);
          }
          body.append(files);
        } else if (j.filesError) {
          body.append(` - downloads unavailable: ${j.filesError}`);
        } else {
          this.loadFiles(j).then(() => this.renderJobs());
        }
      } else if (j.state === "failed") {
        body.textContent = `export failed (${j.status}): ${j.error}` +
          (j.status === 503 ? "  - run it again to resume" : "");
      } else {
        body.textContent = j.error || j.state;
      }
      li.append(head, body);
      ul.append(li);
    }
  }

  say(el, text, bad) {
    el.textContent = text;
    el.className = `msg${bad === true ? " bad" : bad === false ? " good" : ""}`;
  }
}
