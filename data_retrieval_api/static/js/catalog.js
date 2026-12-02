// The sidebar: filters, session list, recording / camera / analysis run, and
// Refresh from bucket. Everything comes from the API - the page never reads
// the catalog file (that is what made the panel's direct read fragile).
//
// The levels are the archive tree of s3_layout.md - arena, protocol, rat,
// date, session, recording - with the rig on top, because which machine wrote
// a recording cuts across the tree rather than sitting anywhere in it. Each
// filter narrows the ones below it and keeps any choice that is still valid:
// the choices are `retrieval.options()` served by GET /api/v1/catalog/options.
//
// A recording made before those ids existed has no arena, protocol or rat. It
// is its own session, labelled by its experiment_id, and stays visible until
// one of the three is narrowed to a value it cannot claim.

import { getJSON, isAbort, postJSON } from "./api.js";
import { fmtDuration, localDateTime, localHm, refreshMessage, recordingLabel } from "./format.js";
import { Generation } from "./state.js";

const ANY = "";
const PAGE = 50;

function fillSelect(select, items, current, { anyLabel = null } = {}) {
  const values = items.map((i) => i.value);
  select.replaceChildren();
  if (anyLabel !== null) select.append(new Option(anyLabel, ANY));
  for (const i of items) {
    const o = new Option(i.label, i.value);
    if (i.disabled) o.disabled = true;
    select.append(o);
  }
  const keep = current !== undefined && current !== null &&
               (values.includes(current) || (anyLabel !== null && current === ANY));
  select.value = keep ? current : (anyLabel !== null ? ANY : (values[0] ?? ""));
  select.disabled = !items.length && anyLabel === null;
  return select.value;
}

export class CatalogPanel {
  // els: {refresh, syncMsg, info, rig, arena, protocol, rat, from, to,
  //       expList, expCount, expMore, rec, revNote, cam, run}
  constructor(els, { onSelection, onError, initial = {} }) {
    this.els = els;
    this.onSelection = onSelection;
    this.onError = onError || (() => {});
    this.wanted = { ...initial };   // from the URL fragment, used once each
    this.filters = { rig: initial.rig || ANY, arena: initial.arena || ANY,
                     protocol: initial.protocol || ANY, rat: initial.rat || ANY,
                     from: initial.from || ANY, to: initial.to || ANY };
    this.exp = null;                // the selected session_key
    this.recordings = [];
    this.recording = null;
    this.detail = null;
    this.shown = PAGE;
    this.optionsGen = new Generation();
    this.detailGen = new Generation();
    this.syncId = null;
    this.lastSync = null;
    this.refreshOutcome = null;

    for (const name of ["rig", "arena", "protocol", "rat", "from", "to"]) {
      els[name].addEventListener("change",
        () => this.filterChanged(name, els[name].value));
    }
    els.expMore.addEventListener("click", () => { this.shown += PAGE; this.renderExperiments(); });
    els.rec.addEventListener("change", () => this.recordingChanged(els.rec.value));
    els.cam.addEventListener("change", () => this.emit());
    els.run.addEventListener("change", () => this.emit());
    els.refresh.addEventListener("click", () => this.refresh());
  }

  // ------------------------------------------------------------- options
  async load() {
    const g = this.optionsGen.next();
    const f = this.filters;
    let o;
    try {
      o = await getJSON("/api/v1/catalog/options", {
        recorder_id: f.rig, arena_id: f.arena, protocol_id: f.protocol,
        rat_id: f.rat, date_from: f.from, date_to: f.to,
        session_key: this.exp,
      });
    } catch (e) {
      if (isAbort(e) || !this.optionsGen.isCurrent(g)) return;
      this.els.info.textContent = "";
      this.onError(e);
      return;
    }
    if (!this.optionsGen.isCurrent(g)) return;
    this.options = o;
    this.onError(null);
    this.lastSync = o.sync;
    this.renderSyncIdle(o);
    const plain = (v) => ({ value: v, label: v });
    this.filters.rig = fillSelect(this.els.rig, o.rigs.map(plain),
                                  this.filters.rig, { anyLabel: "any" });
    this.filters.arena = fillSelect(this.els.arena, o.arenas.map(plain),
                                    this.filters.arena, { anyLabel: "any" });
    this.filters.protocol = fillSelect(this.els.protocol, o.protocols.map(plain),
                                       this.filters.protocol, { anyLabel: "any" });
    this.filters.rat = fillSelect(this.els.rat, o.rats.map(plain),
                                  this.filters.rat, { anyLabel: "any" });
    const dates = o.dates.map(plain);
    this.filters.from = fillSelect(this.els.from, dates, this.filters.from, { anyLabel: "any" });
    this.filters.to = fillSelect(this.els.to, dates, this.filters.to, { anyLabel: "any" });
    this.experiments = o.sessions;
    if (this.wanted.exp && o.sessions.some((e) => e.session_key === this.wanted.exp)) {
      const exp = this.wanted.exp;
      delete this.wanted.exp;
      if (exp !== this.exp) return this.selectExperiment(exp);
    }
    if (this.exp && !o.sessions.some((e) => e.session_key === this.exp)) {
      // a filter above removed it
      this.exp = null;
      this.recordings = [];
      this.recording = null;
      this.detail = null;
      this.renderRecordings();
      this.onSelection(null);
    } else if (this.exp) {
      this.recordings = o.recordings;
      this.renderRecordings();
    }
    this.renderExperiments();
  }

  filterChanged(name, value) {
    this.filters[name] = value;
    this.shown = PAGE;
    this.load();
  }

  renderExperiments() {
    const list = this.els.expList;
    list.replaceChildren();
    const exps = this.experiments || [];
    for (const e of exps.slice(0, this.shown)) {
      const li = document.createElement("li");
      li.setAttribute("role", "option");
      li.tabIndex = 0;
      li.dataset.id = e.session_key;
      li.setAttribute("aria-selected", String(e.session_key === this.exp));
      const name = document.createElement("div");
      name.className = "exp-name";
      // the session id names it; a recording from before the archive tree has
      // none, so it falls back to the experiment it was recorded under
      name.textContent = e.session_id || e.name || e.experiment_id;
      const meta = document.createElement("div");
      meta.className = "exp-meta";
      const status = e.latest_archive_status + (e.latest_marker ? ` (${e.latest_marker})` : "");
      // where it sits in the archive; "no archive ids" says plainly that this
      // one predates the tree rather than leaving three blanks
      const where = [e.arena_id, e.protocol_id, e.rat_id].filter(Boolean).join(" / ")
        || (e.subject_id ? `no archive ids · ${e.subject_id}` : "no archive ids");
      meta.textContent = [localDateTime(e.latest_started), where,
                          fmtDuration(e.latest_duration_ns), status,
                          `${e.recordings} rec${e.recordings === 1 ? "" : "s"}`].filter(Boolean).join(" · ");
      li.append(name, meta);
      const pick = () => this.selectExperiment(e.session_key);
      li.addEventListener("click", pick);
      li.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); pick(); } });
      list.append(li);
    }
    this.els.expCount.textContent = exps.length ? `${exps.length}` : "";
    this.els.expMore.hidden = exps.length <= this.shown;
    if (!exps.length) {
      const li = document.createElement("li");
      li.className = "empty";
      li.textContent = this.options && this.options.recording_count
        ? "no session matches these filters" : "the catalog has no recordings yet";
      list.append(li);
    }
  }

  async selectExperiment(id) {
    this.exp = id;
    this.recording = null;
    this.renderExperiments();
    await this.load();
    if (this.exp !== id) return;
    const wantRev = this.wanted.rec;
    const wantRig = this.wanted.revRig;
    delete this.wanted.rec;
    delete this.wanted.revRig;
    const pick = (wantRev && this.recordings.find((r) => r.recording_id === wantRev &&
                   (!wantRig || r.recorder_id === wantRig)))
      || this.recordings.find((r) => r.retrievable) || this.recordings[0];
    if (pick) this.recordingChanged(this.revKey(pick));
  }

  revKey(r) { return `${r.recorder_id}|${r.recording_id}`; }

  renderRecordings() {
    const items = this.recordings.map((r) => ({ value: this.revKey(r), label: recordingLabel(r) }));
    fillSelect(this.els.rec, items, this.recording ? this.revKey(this.recording) : null);
    if (!items.length) {
      this.els.rec.replaceChildren(new Option(this.exp ? "no recordings" : "choose a session", ""));
      this.els.rec.disabled = true;
    }
  }

  // ------------------------------------------------------------ recording
  async recordingChanged(key) {
    const r = this.recordings.find((x) => this.revKey(x) === key);
    if (!r) return;
    this.recording = r;
    this.els.rec.value = key;
    this.els.revNote.textContent = r.retrievable ? "" : `cannot be requested: ${r.reason}`;
    this.els.revNote.classList.toggle("bad", !r.retrievable);
    const g = this.detailGen.next();
    this.els.cam.disabled = this.els.run.disabled = true;
    let d;
    try {
      d = await getJSON(`/api/v1/experiments/${encodeURIComponent(r.experiment_id)}/recording`,
                        { recording_id: r.recording_id, recorder_id: r.recorder_id });
    } catch (e) {
      if (isAbort(e) || !this.detailGen.isCurrent(g)) return;
      this.els.revNote.textContent = `could not load the recording: ${e.detail}`;
      this.els.revNote.classList.add("bad");
      this.detail = null;
      this.onSelection(null);
      return;
    }
    if (!this.detailGen.isCurrent(g)) return;
    this.detail = d;
    fillSelect(this.els.cam, d.cameras.map((c) => ({
      value: c.camera_id,
      label: `${c.camera_id}  ${c.width || "?"}x${c.height || "?"} @ ${c.nominal_fps ? Number(c.nominal_fps).toFixed(1) : "?"}`,
    })), this.wanted.cam || this.els.cam.value);
    fillSelect(this.els.run, d.analysis_runs.map((a) => ({
      value: a.analysis_run_id,
      label: `${a.analysis_run_id}  ${a.model_name || ""}  conf ${a.conf_threshold ?? "?"}`,
    })), this.wanted.run || this.els.run.value);
    if (!d.analysis_runs.length) {
      this.els.run.replaceChildren(new Option("no keypoints", ""));
      this.els.run.disabled = true;
    }
    delete this.wanted.cam;
    delete this.wanted.run;
    this.emit();
  }

  emit() {
    if (!this.detail) return;
    const cam = this.detail.cameras.find((c) => c.camera_id === this.els.cam.value) || null;
    const run = this.detail.analysis_runs.find((a) => a.analysis_run_id === this.els.run.value) || null;
    this.onSelection({ detail: this.detail, camera: cam, run, recording: this.recording });
  }

  selectionParams() {
    return { rig: this.filters.rig, arena: this.filters.arena,
             protocol: this.filters.protocol, rat: this.filters.rat,
             from: this.filters.from, to: this.filters.to, exp: this.exp,
             rec: this.recording?.recording_id, revRig: this.recording?.recorder_id,
             cam: this.els.cam.value || null, run: this.els.run.value || null };
  }

  // ---------------------------------------------------------------- sync
  renderSyncIdle(o) {
    const good = o.sync && o.sync.last_success;
    this.els.info.textContent = `${o.recording_count} recording${o.recording_count === 1 ? "" : "s"} · ` +
      (good ? `last bucket check ${localHm(good.finished_at)}` : "never checked against the bucket");
    // a finished refresh's outcome stays until the next refresh; the idle
    // line never replaces it (the panel had exactly this bug once)
    if (!this.refreshOutcome && !this.syncId) this.els.syncMsg.textContent = "";
    if (o.sync_running && !this.syncId) {
      this.els.refresh.disabled = true;
      this.els.syncMsg.textContent = "a refresh is already running...";
      this.els.syncMsg.className = "msg";
      this.pollSync(null);
    }
  }

  async refresh() {
    this.els.refresh.disabled = true;
    this.refreshOutcome = null;
    this.setSyncMsg("refreshing from bucket...", null);
    try {
      const doc = await postJSON("/catalog/sync", {});
      this.syncId = doc.sync_id;
      this.pollSync(doc.sync_id);
    } catch (e) {
      this.els.refresh.disabled = false;
      const good = this.lastSync && this.lastSync.last_success;
      const tail = good ? ` - last successful check ${localHm(good.finished_at)}` : "";
      this.finishRefresh(`refresh failed: ${e.status ? `${e.status}: ` : ""}${e.detail}${tail}`, true);
    }
  }

  async pollSync(syncId) {
    for (;;) {
      await new Promise((r) => setTimeout(r, 1000));
      let doc;
      try {
        doc = await getJSON("/catalog/sync");
      } catch (e) {
        this.syncId = null;
        this.els.refresh.disabled = false;
        return this.finishRefresh(`refresh failed: ${e.detail}`, true);
      }
      const latest = doc.latest || {};
      if (doc.running || (syncId !== null && latest.sync_id !== syncId) || latest.state === "running") continue;
      this.syncId = null;
      this.els.refresh.disabled = false;
      const { text, bad } = refreshMessage(latest, doc.last_success);
      this.finishRefresh(syncId === null ? "" : text, bad);
      return this.load();
    }
  }

  finishRefresh(text, bad) {
    this.refreshOutcome = text || null;
    this.setSyncMsg(text, bad);
  }

  setSyncMsg(text, bad) {
    this.els.syncMsg.textContent = text;
    this.els.syncMsg.className = `msg${bad === true ? " bad" : bad === false ? " good" : ""}`;
  }
}
