"""The .env fields: values edited as fields instead of in a text editor.

This is the lower half of the Settings tab. Above it, packed into the same
scrolling column by `capture_controls`, are Detection and Camera - so the tab
holds three blocks that write to three different places, and each block's
header is what says which. This file owns only the .env fields.

What belongs here, and what does not: these are the settings Compose and the
server read at STARTUP. Nothing in this box is applied to a running server -
there is no Apply button and no POST, because there is nothing on the other
end that would take them. That is the whole reason the frames above it keep
their own buttons: Detection applies as you drag and saves on request, and
mixing the two into one list of controls would leave "does this happen now?"
to be remembered per widget.

Nothing polls these widgets. The frames above are rewritten by the 2-second
poll from GET /config, which is why they need a `_syncing` guard; here the
file is the only source, it is read when the tab is built or Reload is
pressed, and an operator's half-typed value is never overwritten underneath
them.

The rows come from panel_fields.FIELDS. Adding a setting is an entry there.
"""

import tkinter as tk
from tkinter import ttk

import panel_fields
import panel_layout
import panel_store

TITLE = "Startup settings  -  .env, read when the container is created"


class SettingsControls:
    """`app` is the Panel: it owns the worker queue (`_bg` / `_ui`) and the
    message line (`_say`). Same contract as CaptureControls."""

    def __init__(self, app, parent):
        self.app = app
        self.rows = []
        self._busy = False
        self._loading = False
        # Every label that has to re-wrap when the window is resized: the
        # hints and the note. Collected rather than wrapped at a fixed width,
        # because a fixed wraplength is a minimum window width in disguise.
        self._wrapped = []

        # fill="x", not "both": this box is one block in a scrolling column
        # now, and a child that expands inside a canvas item would claim
        # slack the column does not have to give.
        box = ttk.LabelFrame(parent, text=TITLE)
        box.pack(fill="x", padx=8, pady=3)
        self.frame = box

        for field in panel_fields.FIELDS:
            self.rows.append(self._build_row(box, field))

        btns = ttk.Frame(box)
        btns.pack(fill="x", padx=8, pady=(8, 6))
        self.save_btn = ttk.Button(btns, text="Save to .env", command=self._save)
        self.save_btn.pack(side="left")
        ttk.Button(btns, text="Reload", command=self.load).pack(side="left", padx=6)

        self.note = ttk.Label(box, text="", justify="left", anchor="w",
                              wraplength=560, foreground="#444")
        self.note.pack(fill="x", padx=8, pady=(0, 8))
        self._wrapped.append(self.note)

        panel_layout.follow_width(box, *self._wrapped)

        self.load()
        for row in self.rows:
            row["var"].trace_add("write", lambda *_args, row=row: self._edited(row))

    # ------------------------------------------------------------- building

    def _build_row(self, parent, field):
        kind = field["kind"]
        row = {"field": field, "var": tk.StringVar(), "loaded": None}

        ttk.Label(parent, text=field["label"]).pack(
            anchor="w", padx=8, pady=(8, 0))

        if kind == "choice":
            # Editable by default: a list is what this machine can SEE, and
            # the right answer may be a device that is unplugged right now, or
            # an index on a native Windows run. A closed list would make those
            # unreachable. `strict` is for the fields where the values really
            # are the only ones - a yes/no.
            widget = ttk.Combobox(parent, textvariable=row["var"],
                                  state="readonly" if field.get("strict") else "normal")
        else:
            widget = ttk.Entry(parent, textvariable=row["var"])
        widget.pack(fill="x", padx=8, pady=(2, 0))
        row["widget"] = widget

        hint = ttk.Label(parent, text=field["hint"], foreground="#444",
                         wraplength=560, justify="left")
        hint.pack(anchor="w", padx=8, pady=(1, 2))
        self._wrapped.append(hint)
        return row

    # -------------------------------------------------------------- loading

    def load(self):
        """Read .env into the fields. Cheap and synchronous: it is one small
        file, and the alternative is a tab that is briefly blank on open."""
        self._loading = True
        env = panel_store.read_env()
        filled = []
        for row in self.rows:
            field = row["field"]
            # None when the key is ABSENT, "" when it is there and empty -
            # panel_fields needs the difference.
            raw = env.get(field["key"])
            shown = panel_fields.show(field, raw)
            # What the FILE says, so Save can tell an edit from an untouched
            # field without re-reading it.
            row["loaded"] = shown
            default = panel_fields.default_for(field, raw)
            if default is not None and default != shown:
                # A field with a default is never left empty. It now differs
                # from the file, so the next Save writes it - which is the
                # whole point of having one.
                shown = default
                filled.append(field["key"])
            row["var"].set(shown)
            if field["kind"] == "choice":
                row["widget"]["values"] = field["choices"](current=shown)
        self.note.config(
            text="loaded from .env" if not filled
            else "loaded from .env  -  filled in a default for "
                 + ", ".join(filled) + "; Save to keep it")
        self._loading = False

    def _edited(self, row):
        # Show the requirement as soon as an operator changes a startup field,
        # before Save. Loading the file is not an operator edit.
        if (not self._loading and row["field"]["key"] in panel_fields.RESTART_KEYS
                and row["var"].get() != row["loaded"]):
            self.app.require_server_restart()

    # --------------------------------------------------------------- saving

    def _save(self):
        if self._busy:
            return
        # Only what differs from the file. A tab that wrote every key on
        # every Save would reformat lines nobody touched, in a file that also
        # holds the S3 credentials and 170 lines of commented settings.
        changes = {}
        for row in self.rows:
            field = row["field"]
            value = row["var"].get()
            if value != row["loaded"]:
                changes[field["key"]] = panel_fields.store(field, value)
        if not changes:
            self.note.config(text="nothing changed - nothing written")
            self.app._say(".env already matched")
            return
        self._busy = True
        self.save_btn.config(state="disabled")
        self.app._bg(self._save_worker, changes)

    def _save_worker(self, changes):
        try:
            changed = panel_store.update_env(changes)
            err = None
        except Exception as e:                       # noqa: BLE001 - reported
            changed, err = [], e
        self.app._ui(lambda: self._saved(changed, err))

    def _saved(self, changed, err):
        self._busy = False
        self.save_btn.config(state="normal")
        if err is not None:
            self.note.config(text=f".env write failed: {err}")
            self.app._say(f".env write failed: {err}", bad=True)
            return
        if not changed:
            self.note.config(text=".env already matched - nothing written")
            self.app._say(".env already matched")
            return
        # Only the ones that moved, and only their own consequence: a list of
        # everything this tab can do would be read once and then ignored.
        needs = []
        for row in self.rows:
            if row["field"]["key"] in changed:
                row["loaded"] = row["var"].get()
                note = row["field"].get("needs")
                if note and note not in needs:
                    needs.append(note)
        text = "saved: " + ", ".join(changed)
        if needs:
            text += "\n" + "\n".join(needs)
        self.note.config(text=text)
        if panel_fields.RESTART_KEYS.intersection(changed):
            self.app.require_server_restart()
        self.app._say("saved to .env: " + ", ".join(changed))

    # The value a test (or a later feature) wants to assert on, without
    # reaching through two widget layers.
    def value(self, key):
        for row in self.rows:
            if row["field"]["key"] == key:
                return row["var"].get()
        raise KeyError(key)

    def set_value(self, key, value):
        for row in self.rows:
            if row["field"]["key"] == key:
                row["var"].set(value)
                return
        raise KeyError(key)
