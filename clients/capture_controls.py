"""The capture controls: the Source, Detection and Camera frames.

All three are one object because they share one conversation with the running
server - the 2-second GET /config fills them all in, and `_refresh_enabled`
greys them out against the same document - but they are not all on one tab.
Source is the Capture tab; Detection and Camera are packed into the Settings
tab, above its .env fields, so that everything an operator adjusts between
runs is in a single scrolling column and the Capture tab is just the one
question of where the frames come from. Hence the two parents.

That arrangement puts three frames with three different destinations next to
each other, so their headers have to carry their own weight:

  Source selection ->  .env  AND  POST /config
        Compose reads .env once, at container-create time; the running server
        never sees a later edit. So changing the source needs two things: a
        POST so it happens now, and a write to .env so the next boot agrees.
        Doing only one of them is the mistake that shows up after a restart,
        which is why there are separate Apply and Save buttons rather than one.

  Detection        ->  POST /config now, .env only if you ask
        The threshold is the one setting here you tune by watching the result,
        so the slider applies as you drag it - the capture loop reads it per
        predict call, so there is no restart and no reopened camera. That makes
        saving a separate, deliberate step: the value you settle on after ten
        minutes of nudging is worth keeping, the nine you passed through are
        not. The readout says ".env has 0.30" whenever the live value and the
        saved one have drifted apart.

  Camera settings  ->  config/camera.json, whenever the lens can take it
        The server re-reads this file while running and pushes the values onto
        the open camera. Two conditions, both the server's (it reports them as
        camera.live): the camera has to be the running source, and no recording
        may be open - the manifest names the focus and brightness a run was
        made with and has nowhere to say they changed. Outside that the sliders
        are greyed out rather than writing a file nothing will read.

        This used to be a capture mode of its own, "maintenance", which was
        exactly these two conditions worn as a mode. The warning line under
        the sliders is what is left of it.

The mode row (Idle / Camera / Video file) lives at the top of the Source
frame because it is where the source is chosen. Getting recordings back
out of the archive is not here, and not anywhere in this window: that is the
archive web UI (Stage 6), on its own port.

The hint line beside the autofocus box always says why the sliders are off
when they are off - no camera, nothing running, a recording in progress -
because the frame is otherwise a row of greyed-out sliders with no visible
reason, two tabs away from the mode row that would explain it.
"""

import os
import tkinter as tk
from tkinter import filedialog, ttk

import panel_http
import panel_layout
import panel_settings as settings
import panel_store

# Permanent, not only shown while a recording is open: it is the rule, and an
# operator reads the frame before they are recording, not during.
CAMERA_WARNING = (
    "These reach the lens on the running camera. Not during a run: the "
    "manifest records the focus and brightness the recording STARTED with "
    "and cannot say they changed later, so a recording locks them."
)

SOURCE_TITLE = "Source  -  .env, needs Apply"


class CaptureControls:
    """`app` is the Panel: it owns `root`, the `mode` variable, the last
    server document (`remote`), the worker queue (`_bg` / `_ui`), the poll
    and the message line (`_say`)."""

    def __init__(self, app, parent, tuning_parent=None):
        """`parent` takes the Source frame, `tuning_parent` the Detection and
        Camera ones. Defaulting the second to the first keeps the old
        single-column arrangement available - a window narrow enough that the
        Settings tab is unreadable could put them back."""
        self.app = app
        self.src_dirty = False        # the operator has unapplied source edits
        # per-tunable dirty flags live in self.tune[...]["dirty"]
        self._debounce = None
        self._busy = False
        self._model_busy = False
        # Set while the poll pushes the server's value into the widgets, so a
        # value arriving from the server cannot be mistaken for an operator
        # edit and POSTed straight back every two seconds.
        #
        # Whether that can happen depends on the Tk build: assigning the
        # variable does not fire the scale's -command on 8.6.13 here, but
        # `scale.set(v)` does, and reaching for that instead is the obvious
        # way to write _set_conf. The guard makes the difference not matter.
        self._syncing = False

        self.video_path = tk.StringVar()
        self.loop = tk.BooleanVar(value=True)
        self.realtime = tk.BooleanVar(value=True)
        self.focus = tk.IntVar(value=0)
        self.brightness = tk.IntVar(value=0)
        self.saturation = tk.IntVar(value=32)
        self._saturation_selected = False
        self.autofocus = tk.BooleanVar(value=True)
        # A DoubleVar straight off a Scale shows 0.30000000000000004, so the
        # readout is a separate formatted string rather than the raw variable.
        self.tune = {}
        for key, env_key, field, label, default, locked in settings.TUNABLES:
            self.tune[key] = {
                "env_key": env_key, "field": field, "label": label,
                "default": default, "locked": locked,
                "var": tk.DoubleVar(value=default),
                "txt": tk.StringVar(value=f"{default:.2f}"),
                "dirty": False, "debounce": None,
                "scale": None, "readout": None,
            }
        self._build(parent, tuning_parent if tuning_parent is not None else parent)

    # ------------------------------------------------------------ building

    def _build(self, parent, tuning):
        pad = {"padx": 8, "pady": 3}
        app = self.app

        # ---- Source
        src = ttk.LabelFrame(parent, text=SOURCE_TITLE)
        src.pack(fill="x", **pad)
        self.src_frame = src
        row = ttk.Frame(src)
        row.pack(fill="x", padx=8, pady=(6, 2))
        for value, label in settings.MODES:
            ttk.Radiobutton(row, text=label, value=value, variable=app.mode,
                            command=self._touch_source).pack(side="left", padx=(0, 10))
        frow = ttk.Frame(src)
        frow.pack(fill="x", padx=8, pady=2)
        ttk.Label(frow, text="file:").pack(side="left")
        self.file_entry = ttk.Entry(frow, textvariable=self.video_path)
        self.file_entry.pack(side="left", fill="x", expand=True, padx=4)
        self.video_path.trace_add("write", lambda *_: self._touch_source())
        self.btn_browse = ttk.Button(frow, text="Browse...",
                                     command=self._browse)
        self.btn_browse.pack(side="left")

        crow = ttk.Frame(src)
        crow.pack(fill="x", padx=8, pady=2)
        ttk.Checkbutton(crow, text="loop", variable=self.loop,
                        command=self._touch_source).pack(side="left")
        ttk.Checkbutton(crow, text="play at native FPS", variable=self.realtime,
                        command=self._touch_source).pack(side="left", padx=12)

        brow = ttk.Frame(src)
        brow.pack(fill="x", padx=8, pady=(4, 8))
        self.btn_apply = ttk.Button(brow, text="Apply now",
                                    command=lambda: self._commit(True, False))
        self.btn_save = ttk.Button(brow, text="Save to .env",
                                   command=lambda: self._commit(False, True))
        self.btn_both = ttk.Button(brow, text="Apply + Save",
                                   command=lambda: self._commit(True, True))
        self.btn_model_reload = ttk.Button(brow, text="Reload Model",
                                            command=self._reload_model, state="disabled")
        for b in (self.btn_apply, self.btn_save, self.btn_both, self.btn_model_reload):
            b.pack(side="left", padx=(0, 6))

        self.model_note = ttk.Label(src, text="Model: checking...", wraplength=520,
                                    justify="left")
        self.model_note.pack(fill="x", padx=8, pady=(0, 8))
        panel_layout.follow_width(src, self.model_note)

        # ---- Detection
        # Its own frame rather than another field on Source, because it
        # applies differently: dragging the slider retunes the running
        # detector on the next frame, with no capture restart. Sharing the
        # Source buttons would have meant restarting capture to change a
        # number that does not need it.
        det = ttk.LabelFrame(tuning, text="Detection  -  live, Save writes .env")
        det.pack(fill="x", **pad)
        label_w = max(len(t["label"]) for t in self.tune.values()) + 2
        for key, t in self.tune.items():
            row = ttk.Frame(det)
            row.pack(fill="x", padx=8, pady=(6, 2))
            # sized to the longest label, so every header shows in full and
            # the sliders still start at the same x
            ttk.Label(row, text=t["label"], width=label_w,
                      anchor="w").pack(side="left")
            t["scale"] = ttk.Scale(
                row, from_=0.0, to=1.0, variable=t["var"],
                # default-bind `key` - a closure over the loop variable would
                # leave every slider driving the last tunable
                command=lambda v, k=key: self._on_tune(k, v))
            t["scale"].pack(side="left", fill="x", expand=True, padx=4)
            ttk.Label(row, textvariable=t["txt"], width=5,
                      anchor="e").pack(side="left")
            t["readout"] = ttk.Label(row, text="", width=14, anchor="w",
                                     foreground="#666")
            t["readout"].pack(side="left", padx=(8, 0))

        drow = ttk.Frame(det)
        drow.pack(fill="x", padx=8, pady=(2, 8))
        self.btn_conf_save = ttk.Button(drow, text="Save to .env",
                                        command=self._save_tunables)
        self.btn_conf_save.pack(side="left")
        self.conf_hint = ttk.Label(drow, text="", foreground="#666")
        self.conf_hint.pack(side="left", padx=10)

        # ---- Camera
        cam = ttk.LabelFrame(
            tuning, text="Camera  -  config/camera.json, live on the camera")
        cam.pack(fill="x", **pad)
        warn = ttk.Label(cam, text=CAMERA_WARNING, foreground="#a60",
                         wraplength=520, justify="left")
        warn.pack(fill="x", anchor="w", padx=8, pady=(6, 2))
        panel_layout.follow_width(cam, warn)
        self.focus_actual = self._slider(cam, "focus", self.focus, settings.FOCUS_MAX)
        self.bright_actual = self._slider(cam, "brightness", self.brightness,
                                          settings.BRIGHT_MAX)
        self.saturation_actual = self._slider(cam, "saturation", self.saturation, 255)
        arow = ttk.Frame(cam)
        arow.pack(fill="x", padx=8, pady=(2, 6))
        self.af_box = ttk.Checkbutton(arow, text="autofocus",
                                      variable=self.autofocus,
                                      command=self._touch_camera)
        self.af_box.pack(side="left")
        self.cam_hint = ttk.Label(arow, text="", foreground="#666")
        self.cam_hint.pack(side="left", padx=10)

        self.det_frame, self.cam_frame = det, cam

    def _slider(self, parent, name, var, maximum):
        row = ttk.Frame(parent)
        row.pack(fill="x", padx=8, pady=3)
        ttk.Label(row, text=f"{name:<11}", width=11).pack(side="left")
        scale = ttk.Scale(row, from_=0, to=maximum, variable=var,
                          command=lambda _v: self._touch_camera(name))
        scale.pack(side="left", fill="x", expand=True, padx=4)
        val = ttk.Label(row, textvariable=var, width=4, anchor="e")
        val.pack(side="left")
        actual = ttk.Label(row, text="", width=14, anchor="w",
                           foreground="#666")
        actual.pack(side="left", padx=(8, 0))
        setattr(self, f"_{name}_scale", scale)
        return actual

    # ------------------------------------------------------------- loading

    def _load_local(self):
        """Seed the widgets from the files, before the server is consulted.

        Local files are the panel's own state: it is the only writer of
        camera.json, so there is nothing to reconcile - and this is what lets
        the Camera frame work before the server exists.
        """
        cfg = panel_store.load_camera()
        self.focus.set(int(cfg.get("focus") or 0))
        self.brightness.set(int(cfg.get("brightness") or 0))
        saturation = cfg.get("saturation")
        self._saturation_selected = saturation is not None
        self.saturation.set(int(saturation) if saturation is not None else 32)
        self.autofocus.set(bool(cfg.get("autofocus", cfg.get("focus") is None)))

        env = panel_store.read_env()
        mode = (env.get("SOURCE_MODE") or "").strip().lower()
        self.app.mode.set(mode if mode in settings.SOURCE_MODES else "idle")
        self.video_path.set(env.get("VIDEO_PATH", ""))
        self.loop.set(env.get("VIDEO_LOOP", "1") not in ("0", "false", "no"))
        self.realtime.set(env.get("VIDEO_REALTIME", "1")
                          not in ("0", "false", "no"))
        for key, t in self.tune.items():
            try:
                self._set_tune(key, float(env.get(t["env_key"],
                                                  t["default"])))
            except (TypeError, ValueError):
                self._set_tune(key, t["default"])
            t["dirty"] = False
        self.src_dirty = False
        self._refresh_buttons()

    # -------------------------------------------------------------- source

    def _touch_source(self):
        self.src_dirty = True
        self._refresh_buttons()

    def _browse(self):
        video_dir = settings.VIDEO_DIR
        start = video_dir if os.path.isdir(video_dir) else settings.REPO
        path = filedialog.askopenfilename(
            title="Pick a video file", initialdir=start,
            filetypes=[("Video", "*.mp4 *.avi *.mkv *.mov *.webm"),
                       ("All files", "*.*")])
        if not path:
            return
        container = (self.app.remote or {}).get("video_dir_container")
        translated, err = panel_store.to_container_path(path, container)
        if err:
            self.app._say(err, bad=True)
            return
        self.video_path.set(translated)
        self.app.mode.set("file")
        self._touch_source()

    def _commit(self, apply_now, save_env):
        mode = self.app.mode.get()
        if mode == "file" and not self.video_path.get().strip():
            self.app._say("pick a video file first", bad=True)
            return
        payload = {"mode": mode,
                   "video_path": self.video_path.get().strip(),
                   "video_loop": self.loop.get(),
                   "video_realtime": self.realtime.get()}
        env_changes = {
            "SOURCE_MODE": "" if mode == "idle" else mode,
            "VIDEO_PATH": payload["video_path"],
            "VIDEO_LOOP": "1" if self.loop.get() else "0",
            "VIDEO_REALTIME": "1" if self.realtime.get() else "0",
        }
        self._busy = True
        self._refresh_buttons()
        self.app._bg(self._commit_worker, payload, env_changes, apply_now, save_env)

    def _commit_worker(self, payload, env_changes, apply_now, save_env):
        notes, bad = [], False
        if apply_now:
            doc, err = panel_http.server_post("/config", payload)
            if err:
                notes.append(f"server refused: {err}")
                bad = True
            else:
                notes.append(f"applied: {payload['mode']}")
        if save_env:
            try:
                changed = panel_store.update_env(env_changes)
                notes.append(f"saved to .env: {', '.join(changed)}"
                             if changed else ".env already matched")
            except Exception as e:
                notes.append(f".env write failed: {e}")
                bad = True

        def done():
            self._busy = False
            if not bad:
                self.src_dirty = False
            self.app._say("   |   ".join(notes), bad=bad)
            self._refresh_buttons()
            # Applying a mode changes what is enabled; poll now rather than
            # leaving the camera sliders greyed out for up to POLL_MS after
            # the operator has switched source.
            self.app._bg(self.app._poll_worker)

        self.app._ui(done)

    # -------------------------------------------------------------- camera

    def _touch_camera(self, control=None):
        """Write camera.json, debounced.

        A slider drag fires this on every pixel; without the debounce a single
        drag would be a few hundred file writes, and the server's poll would
        see a different value each time it looked.
        """
        root = self.app.root
        if control == "saturation":
            self._saturation_selected = True
        if self._debounce is not None:
            root.after_cancel(self._debounce)
        self._debounce = root.after(settings.DEBOUNCE_MS, self._write_camera)

    def _write_camera(self):
        self._debounce = None
        auto = self.autofocus.get()
        try:
            saturation = ({"saturation": int(self.saturation.get())}
                          if self._saturation_selected else {})
            panel_store.save_camera(focus=None if auto else int(self.focus.get()),
                                    brightness=int(self.brightness.get()),
                                    autofocus=auto, **saturation)
        except Exception as e:
            self.app._say(f"could not write {settings.CAMERA_CONFIG}: {e}", bad=True)
            return
        # Focus is meaningless while the lens is driving itself; _refresh_enabled
        # owns that, together with the camera.live gate.
        try:
            self._refresh_enabled()
        except tk.TclError:
            pass

    # ----------------------------------------------------------- detection

    def _set_tune(self, key, value):
        """Push a value into a slider without it counting as an operator edit."""
        t = self.tune[key]
        self._syncing = True
        try:
            t["var"].set(float(value))
            t["txt"].set(f"{float(value):.2f}")
        finally:
            self._syncing = False

    def _on_tune(self, key, value):
        if self._syncing:
            return
        t = self.tune[key]
        t["txt"].set(f"{float(value):.2f}")
        t["dirty"] = True
        # Debounced for the same reason the camera sliders are, except the cost
        # here is an HTTP round trip per pixel rather than a file write.
        root = self.app.root
        if t["debounce"] is not None:
            root.after_cancel(t["debounce"])
        t["debounce"] = root.after(settings.DEBOUNCE_MS,
                                   lambda k=key: self._apply_tune(k))

    def _apply_tune(self, key):
        """Push one value to the running server.

        No capture restart either way: yolo_conf is read per predict call, and
        vis_min is only forwarded to the client windows.
        """
        t = self.tune[key]
        t["debounce"] = None
        if self.app.remote is None:
            self.app._say("server unreachable - Save to .env and it will apply "
                          "on the next boot")
            return
        self.app._bg(self._apply_tune_worker, key, round(t["var"].get(), 2))

    def _apply_tune_worker(self, key, value):
        t = self.tune[key]
        # ONE field per request. Sending both would mean a vis_min nudge during
        # a recording also named yolo_conf, which the server refuses - and the
        # whole point of separating them is that vis_min stays adjustable.
        doc, err = panel_http.server_post("/config", {t["field"]: value})

        def done():
            if err:
                self.app._say(f"{t['label']} refused: {err}", bad=True)
            else:
                t["dirty"] = False
                self.app.remote = doc
                self.app._say(f"{t['label']} {value:.2f} - live now, not saved")
            self._refresh_buttons()

        self.app._ui(done)

    def _save_tunables(self):
        """Write both to .env. envfile reports only what actually changed, so
        saving the pair costs nothing when one of them already matched."""
        changes = {t["env_key"]: f"{round(t['var'].get(), 2):.2f}"
                   for t in self.tune.values()}
        try:
            changed = panel_store.update_env(changes)
        except Exception as e:
            self.app._say(f".env write failed: {e}", bad=True)
            return
        self.app._say("saved to .env: "
                      + ", ".join(f"{k}={changes[k]}" for k in changed)
                      if changed else ".env already matched")

    # --------------------------------------------------------- server state

    def apply_remote(self, doc):
        """Adopt what the server just reported (None: it is unreachable)."""
        if doc is None:
            self.focus_actual.config(text="")
            self.bright_actual.config(text="")
            self.saturation_actual.config(text="")
            for t in self.tune.values():
                t["readout"].config(text="")
            self._refresh_buttons()
            return

        camd = doc.get("camera") or {}
        act = camd.get("actual") or {}
        self.focus_actual.config(
            text="" if act.get("focus") is None else f"driver {act['focus']}")
        self.bright_actual.config(
            text="not supported" if "brightness" in act
                 and act["brightness"] is None
                 else ("" if act.get("brightness") is None
                       else f"driver {act['brightness']}"))
        saturation = act.get("saturation")
        if saturation is not None and not self._saturation_selected:
            self.saturation.set(saturation)
        self.saturation_actual.config(
            text=f"driver {saturation}" if saturation is not None else
            ("not supported" if "saturation" in act else ""))
        # The detector numbers, unless the operator is mid-drag: adopting
        # then would yank the slider out from under them.
        det = doc.get("detection") or {}
        for key, t in self.tune.items():
            live = det.get(t["field"])
            if (live is not None and not t["dirty"]
                    and t["debounce"] is None):
                self._set_tune(key, live)
            boot = det.get("boot_" + t["field"])
            # "live but unsaved" is the state worth flagging - it is the
            # one that silently reverts on the next docker compose up.
            t["readout"].config(
                text="" if (boot is None or live is None
                            or abs(float(boot) - float(live)) < 5e-3)
                else f".env has {float(boot):.2f}")

        # Only adopt the server's source config when the operator has no
        # unapplied edits - otherwise the poll would overwrite what they are
        # part-way through choosing.
        mode = doc["source"]["mode"] or "idle"
        if not self.src_dirty and not self._busy:
            self.app.mode.set(mode)
            if doc["source"]["video_path"]:
                self.video_path.set(doc["source"]["video_path"])
            self.loop.set(bool(doc["source"]["video_loop"]))
            self.realtime.set(bool(doc["source"]["video_realtime"]))
            self.src_dirty = False
        self._refresh_buttons()

    def _reload_model(self):
        if self._model_busy or "disabled" in self.btn_model_reload.state():
            return
        self._model_busy = True
        self._refresh_buttons()

        def worker():
            try:
                doc, err = panel_http.server_post("/model/reload", {})
            except Exception as exc:
                doc, err = None, str(exc)
            self.app._ui(lambda: done(doc, err))

        def done(doc, err):
            self._model_busy = False
            if err:
                self.app._say(f"model reload failed: {err}", bad=True, keep=True)
            elif self.app.remote is not None:
                self.app.remote = dict(self.app.remote, model=doc)
            self._refresh_buttons()
            self.app._bg(self.app._poll_worker)

        self.app._bg(worker)

    def _refresh_buttons(self):
        remote = self.app.remote
        up = remote is not None
        recording = bool((remote or {}).get("recording"))
        live = ["!disabled"] if (up and not recording and not self._busy) \
            else ["disabled"]
        model = (remote or {}).get("model") or {}
        model_state = model.get("state")
        retry = up and not recording and not self._model_busy and model_state == "error"
        self.btn_model_reload.state(["!disabled"] if retry else ["disabled"])
        if self._model_busy or model_state == "loading":
            note = "Model: loading... Capture waits until the model is ready."
        elif model_state == "error":
            note = (f"Model load failed: {model.get('detail', 'unknown error')}. "
                    "Fix S3 access or the model file, then press Reload Model.")
        elif model_state == "ready":
            note = "Model: ready"
        else:
            note = "Model: status unavailable" if up else "Model: server unreachable"
        self.model_note.config(text=note, foreground="#b00" if model_state == "error" else "#666")
        self.btn_apply.state(live)
        self.btn_both.state(live)
        # Saving to .env is a local file write: it must keep working with the
        # server down, which is the normal case when setting a rig up.
        self.btn_save.state(["disabled"] if self._busy else ["!disabled"])
        self._refresh_enabled()
        if recording:
            self.app._say("recording in progress - stop it before changing the "
                          "source", bad=False, keep=True)

    def _refresh_enabled(self):
        """Grey out whatever cannot do anything right now.

        Three gates, on deliberately different conditions:

          file box / Browse - the SELECTED mode. Picking "Video file" has to
            light these up straight away, because choosing the file is what
            you do before Apply, not after it.

          focus / brightness - whether the server says a change would reach
            the lens (`camera.live`: running, on the camera, not recording).
            Anywhere else these sliders would write a file nothing reads -
            a control that appears to work and silently does not. The reason
            is the server's to give, so the panel asks rather than deriving
            it from the mode row.

          confidence - whether a recording is open. It is the only thing
            that forbids retuning, because the manifest has already
            recorded the threshold this run was made with.
        """
        def on(flag):
            return ["!disabled"] if flag else ["disabled"]

        remote = self.app.remote
        is_file = self.app.mode.get() == "file"
        self.file_entry.state(on(is_file))
        self.btn_browse.state(on(is_file))

        recording = bool((remote or {}).get("recording"))
        camd = (remote or {}).get("camera") or {}
        # running AND on the camera AND not recording - the server's call
        live = bool(camd.get("live"))
        self.af_box.state(on(live))
        self._brightness_scale.state(on(live))
        self._saturation_scale.state(on(live))
        # focus is additionally meaningless while the lens drives itself
        self._focus_scale.state(on(live and not self.autofocus.get()))
        if live:
            hint = "" if not self.autofocus.get() else "autofocus on"
        elif remote is None:
            hint = "server unreachable"
        elif recording:
            hint = "locked while recording"
        elif (remote.get("source") or {}).get("mode") != "camera":
            hint = "camera mode only - Apply it in Source, on the Capture tab"
        else:
            hint = f"capture is {(remote.get('capture') or {}).get('state', '?')}"
        self.cam_hint.config(text=hint)

        # A recording freezes only the tunables the archive depends on.
        # vis_min is not one of them - it decides what the client windows
        # draw, which nobody has to stop an experiment to change.
        for t in self.tune.values():
            t["scale"].state(on(not (recording and t["locked"])))
        self.conf_hint.config(
            text="recording - confidence is locked, visibility is not"
            if recording
            else ("server down: Save applies on the next boot"
                  if remote is None else ""))
