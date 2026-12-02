"""videoserver_mwe - control panel.

A small desktop window for the things an operator changes between runs:

  Capture tab    where the frames come from - camera or a video file

  Settings tab   everything that is tuned or configured, top to bottom in the
                 order it takes effect:
                   Detection  the confidence thresholds, live as you drag
                   Camera     focus, brightness and saturation via config/camera.json
                   Startup    the .env values read when a service starts

Each block names its own destination in its header, because they genuinely
differ: one POSTs to the running server, one writes a file the server re-reads,
and one is only read at startup. Keeping "does this happen now?" answerable per
block is why they are blocks and not one flat list of controls.

The Settings tab is taller than a laptop screen, so both tabs scroll - see
panel_layout. The State frame is deliberately NOT in a tab and NOT in the
scrolling area: it is the answer to "is the server even there", and anything
that could hide it would hide it exactly when something is wrong.

Getting recordings back out - browsing, playback, exports - is the archive web
UI (data_retrieval_api, port 8001 by default; see docs/retrieve_experiment.md).
Nothing about it is here: the panel had an "Open archive" button for a while,
which opened a URL and nothing else, and a button whose whole content is an
address belongs in the documentation that already carries it.

Run it on the machine that holds the repo, not inside the container:

    python clients/panel.py
    SERVER_URL=ws://localhost:8000 python clients/panel.py

This file is only the window: the State frame, the poll loop and the
worker-thread plumbing. The rest is split by responsibility:

    panel_settings.py     paths, URLs and constants from the environment
    panel_http.py         transport: the capture server
    panel_store.py        persistence: .env and config/camera.json
    capture_controls.py   the Source / Detection / Camera frames
    settings_controls.py  the .env fields on the Settings tab
    panel_fields.py       which .env keys that box offers - add settings here
    panel_devices.py      the cameras this machine has, for CAM_DEVICE
    panel_layout.py       the scrolling column, and text that re-wraps

Frame size and FPS are not here. They can only be set when the capture is
opened, so they stay in .env as CAM_WIDTH / CAM_HEIGHT / CAM_FPS and need a
restart. The State frame shows what the driver actually gave you next to what
was asked for, which is usually how you find out a camera ignored the request.
"""

import queue
import threading
import tkinter as tk
from tkinter import ttk

import panel_settings as settings  # first: puts shared/ on sys.path
import panel_http  # noqa: E402
import panel_layout  # noqa: E402
from capture_controls import CaptureControls  # noqa: E402
from settings_controls import SettingsControls  # noqa: E402

# Room left for the title bar and the taskbar: winfo_screenheight is the whole
# display, not the part a window can actually occupy, and there is no portable
# way to ask for the work area.
SCREEN_MARGIN = 120


class Panel:
    def __init__(self, root):
        self.root = root
        root.title("videoserver - control panel")
        # Width is a real constraint: a Detection row has to fit its header,
        # the slider, the value and the ".env has 0.30" drift note without the
        # scale being squeezed off. Height is not, any more - the tabs scroll,
        # so this is "small enough for a 768px laptop" rather than "tall
        # enough for the content", which no longer fits any screen.
        root.minsize(600, 390)

        self.remote = None            # last GET /config, or None if unreachable
        # Worker threads hand results back through here rather than
        # calling root.after themselves. tkinter is not thread-safe, and
        # `after` is itself unsafe to call off the main thread - it calls
        # createcommand, which raises "main thread is not in main loop".
        # It happens to work while the mainloop is spinning, which is the
        # worst kind of bug: fine in a smoke test, intermittent in use.
        self._ui_q = queue.Queue()
        # The selected capture source; the radio buttons live in the capture
        # controls, the poll reads it here.
        self.mode = tk.StringVar(value="idle")

        pad = {"padx": 8, "pady": 3}
        # State FIRST, from the bottom. Packing order is what decides who
        # loses space when the window is too small: the packer satisfies
        # earlier children first and clips later ones, so with the notebook
        # packed first the State frame would be the part squeezed off a short
        # screen. It is the one frame that must never be the part that goes.
        # Nothing but state goes in here. The one control it ever held was
        # "Open archive", which opened a URL - not state, and 35px of the
        # window's height that no tab can scroll.
        st = ttk.LabelFrame(root, text="State")
        st.pack(side="bottom", fill="x", **pad)
        self.state_frame = st

        tabs = ttk.Notebook(root)
        tabs.pack(fill="both", expand=True, **pad)
        self.tabs = tabs
        self.capture_tab = ttk.Frame(tabs)
        self.settings_tab = ttk.Frame(tabs)
        tabs.add(self.capture_tab, text="Capture")
        tabs.add(self.settings_tab, text="Settings")

        # A scrolling column per tab. Capture's is short enough that its
        # scrollbar stays hidden; Settings' is the reason this exists.
        self.capture_scroll = panel_layout.Scrollable(self.capture_tab)
        self.settings_scroll = panel_layout.Scrollable(self.settings_tab)

        # Detection and Camera go into the Settings column, and they go in
        # FIRST: they take effect now or on the next file read, while the .env
        # fields below them take effect on the next start. Reading order is
        # how soon it happens.
        self.capture = CaptureControls(self, self.capture_scroll.body,
                                       self.settings_scroll.body)
        self.settings = SettingsControls(self, self.settings_scroll.body)
        self.state_lbl = ttk.Label(st, text="connecting...", justify="left",
                                   anchor="w")
        self.state_lbl.pack(fill="x", padx=8, pady=(6, 2))
        self.geom_lbl = ttk.Label(st, text="", justify="left", anchor="w",
                                  foreground="#444")
        self.geom_lbl.pack(fill="x", padx=8, pady=1)
        self.restart_lbl = ttk.Label(st, text="", foreground="#b00",
                                     justify="left", anchor="w")
        self.restart_lbl.pack(fill="x", padx=8, pady=1)
        self.msg_lbl = ttk.Label(st, text="", justify="left", anchor="w",
                                 wraplength=470)
        self.msg_lbl.pack(fill="x", padx=8, pady=(4, 8))
        # The messages are whole sentences from the server ("server refused:
        # ..."), so this one has to wrap, and at a narrow window it has to
        # wrap narrower rather than clip.
        panel_layout.follow_width(st, self.msg_lbl, self.restart_lbl, floor=260)

        self.capture._load_local()
        self.fit_to_screen()
        self._drain()
        self._poll()

    # ------------------------------------------------------------ geometry

    def fit_to_screen(self):
        """Open as tall as the content wants, but never taller than the screen.

        Tk's default is the requested height, and the Settings column requests
        about 900px. On a 768px display that puts the bottom of the window -
        the State frame included - past the edge of the desktop, where no
        amount of scrolling inside the tab helps and the window cannot be
        dragged up far enough to see it. Capping the height here is what makes
        the scrollbar the thing that reaches the rest.
        """
        root = self.root
        root.update_idletasks()
        min_w, min_h = (int(v) for v in root.minsize())
        w = min(max(min_w, root.winfo_reqwidth()),
                max(min_w, root.winfo_screenwidth() - SCREEN_MARGIN))
        h = min(max(min_h, root.winfo_reqheight()),
                max(min_h, root.winfo_screenheight() - SCREEN_MARGIN))
        root.geometry(f"{w}x{h}")

    # ---------------------------------------------------------------- poll

    def _poll(self):
        self._bg(self._poll_worker)
        self.root.after(settings.POLL_MS, self._poll)

    def _poll_worker(self):
        try:
            doc = panel_http.server_get("/config")
        except Exception as e:
            doc, err = None, e
        else:
            err = None
        self._ui(lambda: self._apply_remote(doc, err))

    def _apply_remote(self, doc, err):
        self.remote = doc
        if doc is None:
            self.state_lbl.config(
                text=f"server unreachable at {settings.HTTP_URL}  "
                     f"({type(err).__name__})")
            self.geom_lbl.config(text="camera settings still save to "
                                      "config/camera.json")
            self.capture.apply_remote(None)
            return

        cap = doc.get("capture") or {}
        mode = doc["source"]["mode"] or "idle"
        rec = "yes" if doc.get("recording") else "no"
        self.state_lbl.config(
            text=f"capture: {cap.get('state', '?')}   {mode}"
                 + (f"   -   {cap['detail']}" if cap.get("detail") else "")
                 + f"\nrecording: {rec}")

        g = doc.get("geometry") or {}
        a, r = g.get("actual") or {}, g.get("requested") or {}
        if a.get("width"):
            self.geom_lbl.config(
                text=f"{a['width']}x{a['height']} @ {a.get('fps')} fps"
                     f"   (asked {r.get('width')}x{r.get('height')} @ "
                     f"{r.get('fps')} - edit CAM_* in .env, needs a restart)")
        else:
            self.geom_lbl.config(text="")
        self.capture.apply_remote(doc)

    # ------------------------------------------------------------- helpers

    def require_server_restart(self):
        """Keep the startup-change reminder separate from temporary messages.

        GET /config has no reliable restart acknowledgement for these fields,
        so polling, reconnects and Reload must not dismiss this reminder.
        """
        self.restart_lbl.config(text="To take effect - restart server!")

    def _say(self, text, bad=False, keep=False):
        self.msg_lbl.config(text=text, foreground="#b00" if bad else "#060")
        if not keep and text:
            self.root.after(8000, lambda: self.msg_lbl.config(text=""))

    def _bg(self, fn, *args):
        threading.Thread(target=fn, args=args, daemon=True).start()

    def _ui(self, fn):
        """Run `fn` on the main thread. Safe to call from a worker."""
        self._ui_q.put(fn)

    def _drain(self):
        """Main-thread pump for whatever the workers queued up."""
        while True:
            try:
                fn = self._ui_q.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:      # a callback must not stop the pump
                print(f"[panel] ui callback failed: {e!r}", flush=True)
        self.root.after(50, self._drain)


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    Panel(root)
    root.mainloop()


if __name__ == "__main__":
    main()
