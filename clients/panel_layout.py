"""Layout helpers for a window that has to fit on a small screen.

    Scrollable      a vertically scrolling column to pack frames into
    follow_width    labels that re-wrap to the width they were actually given

Both exist because the panel outgrew the display. Detection and Camera moved
onto the Settings tab beside seven .env fields, each of which carries a label,
a widget and a wrapped hint line - about 900px of content on a tab that may
have 500px of screen. tkinter will cheerfully give you a window taller than
the monitor, and the rows past the bottom edge are then unreachable: there is
no scrolling in a plain Frame and no indication that anything is missing.

`Scrollable` is the usual canvas sandwich, with the three details that are
easy to get wrong:

  * the inner frame is a canvas ITEM, so it keeps its requested width and
    every `fill="x"` child inside it collapses - unless the item's width is
    pushed to match the viewport on every resize. That is `_viewport`.
  * the scroll region has to be recomputed whenever the content's height
    changes, which includes a hint line re-wrapping, not just a widget being
    added. That is `_content`.
  * a wheel event goes to the widget under the pointer, and Tk does not pass
    it up to that widget's parent - a Label's bindtags are the label, its
    class, the TOPLEVEL and "all". So the binding goes on the toplevel and
    asks which canvas the pointer is over. Binding the canvas alone gives you
    a page that scrolls over its own background and nowhere else.

X11 is not optional here: the panel's normal home is a container with X11
passthrough, where a wheel arrives as Button-4/Button-5 rather than as
<MouseWheel>, so both are bound.
"""

import tkinter as tk
from tkinter import ttk

# One wheel notch, in pixels: three 18px lines, which is what everything else
# on the desktop does. yscrollincrement has to be set for "units" to mean
# anything predictable - left at 0 a canvas scrolls by a tenth of its own
# height per unit, so the step would change with the window size.
LINE_PX = 18
WHEEL_LINES = 3

# Hysteresis for showing the scrollbar. Hiding it widens the viewport, which
# shortens wrapped text, which can make the content fit - and showing it does
# the reverse. Both directions are self-reinforcing, so this cannot oscillate,
# but a few pixels of slack keeps a borderline layout from flickering as the
# window is dragged across the threshold.
SLACK_PX = 4


# The viewport's natural size, which is what the window opens at when the
# screen has room (`Panel.fit_to_screen`). A canvas asks for 378x252 by
# default, and a window sized from that is needlessly cramped on a display
# that could show twice as much.
NATURAL = (560, 400)


class Scrollable:
    """A scrolling column. Pack into `.body`, not into the Scrollable."""

    def __init__(self, parent, size=NATURAL):
        self.outer = ttk.Frame(parent)
        self.outer.pack(fill="both", expand=True)

        # A ttk.Frame has no background of its own to inherit, and a raw
        # canvas is white on Windows - which would show as a white band under
        # the content whenever the content is shorter than the viewport.
        try:
            bg = ttk.Style().lookup("TFrame", "background")
        except tk.TclError:
            bg = ""
        self.canvas = tk.Canvas(self.outer, highlightthickness=0, borderwidth=0,
                                yscrollincrement=LINE_PX,
                                width=size[0], height=size[1],
                                background=bg or parent.winfo_toplevel()["background"])
        self.bar = ttk.Scrollbar(self.outer, orient="vertical",
                                 command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self._bar_shown = False

        self.body = ttk.Frame(self.canvas)
        self._item = self.canvas.create_window((0, 0), window=self.body,
                                               anchor="nw")
        self._queued = False
        self._settling = False
        self.body.bind("<Configure>", self._content)
        # <Unmap> as well, because content can shrink so far that the canvas
        # takes the whole body off screen - see _clamp. An unmapped widget
        # sends no <Configure>, so without this there is no event left to
        # notice with, and the page stays blank and scrolled past its end.
        self.body.bind("<Unmap>", self._content)
        self.canvas.bind("<Configure>", self._viewport)

        top = self.canvas.winfo_toplevel()
        # add="+": two tabs means two Scrollables on one toplevel, and the
        # second must not replace the first one's binding.
        top.bind("<MouseWheel>", self._wheel, add="+")
        top.bind("<Button-4>", lambda e: self._scroll(e, -WHEEL_LINES), add="+")
        top.bind("<Button-5>", lambda e: self._scroll(e, WHEEL_LINES), add="+")

    # ------------------------------------------------------------- geometry

    def _viewport(self, event):
        """The visible area changed: make the content exactly that wide."""
        # Immediately, not deferred: this one is visible as a jump.
        self.canvas.itemconfigure(self._item, width=event.width)
        self._settle_later()

    def _content(self, _event):
        """The content's own size changed: re-measure what can be reached."""
        self._settle_later()

    def _settle_later(self):
        """Re-measure once the geometry has actually finished moving.

        Measuring inside the <Configure> that announced the change does not
        work, and fails in the direction that leaves a scrollbar for content
        that is no longer there: destroy a child and the event arrives with
        the frame's OLD height still in winfo_reqheight, with no further
        Configure afterwards to correct it. Tk does its geometry work in idle
        callbacks, so the honest moment to look is after those have run.
        """
        if self._queued or self._settling:
            return
        self._queued = True
        try:
            self.canvas.after_idle(self._settle)
        except tk.TclError:                  # being destroyed
            self._queued = False

    def _settle(self):
        self._queued = False
        self._settling = True                # ...and do not re-enter from here
        try:
            self.canvas.update_idletasks()   # let the pending geometry finish
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
            self._clamp()
            self._sync_bar()
        except tk.TclError:
            pass                             # the window went away meanwhile
        finally:
            self._settling = False

    def overflow(self):
        """How many pixels of content are past the bottom edge."""
        return self.body.winfo_reqheight() - self.canvas.winfo_height()

    def _clamp(self):
        """Pull the view back when the content shrank out from under it.

        A canvas clamps a scroll COMMAND against its scroll region, but it
        does not re-check an existing position when the region shrinks. So
        anything that makes the column shorter while it is scrolled down -
        widening the window, which re-wraps the hints; the note under Save
        turning from three lines into one - leaves the view below the last
        row, showing empty space, or in the extreme nothing at all.
        """
        height = self.body.winfo_reqheight()
        most = max(0, height - self.canvas.winfo_height())
        if self.canvas.canvasy(0) > most:
            self.canvas.yview_moveto(0 if most <= 0 else most / float(height))

    def _sync_bar(self):
        """Show the scrollbar only when there is something it can reach.

        A permanent one is clutter on the short tab, and a full thumb says
        "nothing below" less clearly than no scrollbar at all.
        """
        over = self.overflow()
        if over > SLACK_PX and not self._bar_shown:
            self.bar.pack(side="right", fill="y")
            self._bar_shown = True
        elif over <= 0 and self._bar_shown:
            self.bar.pack_forget()
            self._bar_shown = False
            self.canvas.yview_moveto(0)       # nothing above to go back to

    # ---------------------------------------------------------------- wheel

    def _wheel(self, event):
        # Windows sends +-120 per notch, macOS +-1: only the sign is portable.
        lines = -WHEEL_LINES if getattr(event, "delta", 0) > 0 else WHEEL_LINES
        return self._scroll(event, lines)

    def _scroll(self, event, lines):
        if not self._bar_shown or not self._over(event):
            return None
        self.canvas.yview_scroll(lines, "units")
        return "break"

    def _over(self, event):
        """Is the pointer inside this canvas, and is this canvas on screen?

        The mapped check is what keeps the hidden tab's Scrollable out of it:
        an unmapped canvas still answers winfo_rootx with wherever it last
        was, so without this the wheel would scroll both tabs at once.
        """
        c = self.canvas
        if not c.winfo_ismapped():
            return False
        x, y = c.winfo_rootx(), c.winfo_rooty()
        return (x <= event.x_root < x + c.winfo_width()
                and y <= event.y_root < y + c.winfo_height())


def follow_width(container, *labels, **kw):
    """Re-wrap `labels` whenever `container`'s width changes.

    A fixed `wraplength` is a minimum window width in disguise: set to 560 it
    reads correctly at 640px and runs off the edge of a 480px one. Tying it to
    the width actually granted is what lets the window be narrow.

    `floor` keeps the text legible when the window is dragged narrower than
    anything sensible - below that the hint clips instead of becoming a column
    one word wide.
    """
    slack = kw.pop("slack", 24)
    floor = kw.pop("floor", 220)
    assert not kw, kw
    last = [None]

    def resize(event):
        # Only on a real width change. Re-wrapping alters each label's
        # requested HEIGHT, and doing that unconditionally from a <Configure>
        # handler is the standard way to build a layout loop.
        if event.width == last[0]:
            return
        last[0] = event.width
        for lbl in labels:
            lbl.configure(wraplength=max(floor, event.width - slack))

    container.bind("<Configure>", resize, add="+")
    return resize
