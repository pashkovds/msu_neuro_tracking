"""The panel has to fit on a small screen, and nothing may fall off the edge.

    python tests/test_panel_layout.py

Measured from Tk's own geometry rather than a screenshot, for the reason
test_panel_labels.py gives: screen captures on a scaled Windows display
misplace widgets and have misled this check before.

Four properties, in the order they would bite:

  1. every control is on the tab it is supposed to be on - Detection and
     Camera moved to Settings, and a frame that silently stayed behind would
     still work, which is how it would go unnoticed
  2. the State frame is never the part that gets squeezed off. It is the
     answer to "is the server even there", so it has to survive the smallest
     window the panel allows
  3. what does not fit is REACHABLE: the scrollbar appears exactly when
     there is something below, and scrolling brings the last row into view
  4. nothing is clipped horizontally on a narrow window - children still
     span the viewport, and hint text re-wraps instead of running off
"""

import os
import shutil
import sys
import tempfile
import tkinter as tk
from tkinter import ttk

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="panellay-")
os.environ["PANEL_ENV_FILE"] = os.path.join(TMP, ".env")
os.environ["PANEL_ENV_TEMPLATE"] = os.path.join(REPO, ".env.example")
os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(TMP, "camera.json")
os.environ["SERVER_URL"] = "ws://127.0.0.1:8899"        # nothing listening
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "shared"), REPO]
shutil.copyfile(os.path.join(REPO, ".env.example"), os.environ["PANEL_ENV_FILE"])

import panel_layout                                     # noqa: E402
import panel as P                                       # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


try:
    root = tk.Tk()
except tk.TclError as e:                                # no display
    print(f"(no display: {e}) - nothing to measure")
    sys.exit(0)

p = P.Panel(root)
p.require_server_restart()
root.update()

MIN_W, MIN_H = (int(v) for v in root.minsize())


def tab_of(widget):
    """Which notebook page `widget` is inside."""
    while widget is not None:
        if widget is p.capture_tab:
            return "Capture"
        if widget is p.settings_tab:
            return "Settings"
        widget = widget.master
    return "outside the tabs"


def show(tab):
    p.tabs.select(tab)
    root.update_idletasks()
    root.update()


# ------------------------------------------------------- 1. which tab, which
print("\n1. every block is on its tab")

check("Source is the Capture tab", tab_of(p.capture.src_frame) == "Capture",
      tab_of(p.capture.src_frame))
check("Detection moved to Settings", tab_of(p.capture.det_frame) == "Settings",
      tab_of(p.capture.det_frame))
check("Camera moved to Settings", tab_of(p.capture.cam_frame) == "Settings",
      tab_of(p.capture.cam_frame))
check("the .env fields are there too", tab_of(p.settings.frame) == "Settings",
      tab_of(p.settings.frame))
# The State frame is outside BOTH, deliberately - see panel.py.
check("State is outside the tabs", tab_of(p.state_frame) == "outside the tabs",
      tab_of(p.state_frame))

# Order within the column is the order things take effect: live, then the file
# the server re-reads, then what is only read at startup.
show(p.settings_tab)
ys = [("Detection", p.capture.det_frame.winfo_y()),
      ("Camera", p.capture.cam_frame.winfo_y()),
      (".env", p.settings.frame.winfo_y())]
check("sooner-is-higher: Detection, Camera, then .env",
      [n for n, _ in sorted(ys, key=lambda kv: kv[1])]
      == ["Detection", "Camera", ".env"], str(ys))

# Every frame still belongs to the one object that talks to the server: the
# poll fills all three in, so splitting them across tabs must not have split
# that. If apply_remote stopped reaching one, it would freeze silently.
p.capture.apply_remote(None)
check("the poll still reaches all of them",
      p.capture.focus_actual.cget("text") == ""
      and all(t["readout"].cget("text") == "" for t in p.capture.tune.values()))


# ------------------------------------------------ 2. the smallest window Tk
# will give us. The State frame is packed first, from the bottom, exactly so
# that the notebook is what loses the space here.
print("\n2. at the minimum size, State is still whole")

root.geometry(f"{MIN_W}x{MIN_H}")
root.update_idletasks()
root.update()
st = p.state_frame
bottom = st.winfo_y() + st.winfo_height()
check("State fits inside the window", bottom <= MIN_H,
      f"its bottom edge is {bottom}px into a {MIN_H}px window")
check("...and has its full height", st.winfo_height() >= st.winfo_reqheight(),
      f"{st.winfo_height()}px of {st.winfo_reqheight()}px")
check("the restart notice is visible in State at minimum size",
      p.restart_lbl.winfo_ismapped()
      and p.restart_lbl.winfo_y() + p.restart_lbl.winfo_height() <= st.winfo_height()
      and p.restart_lbl.winfo_width() >= p.restart_lbl.winfo_reqwidth())
check("the archive button came with it",
      st.winfo_height() > 80 and bottom <= MIN_H)


# ----------------------------------------------------- 3. reaching the rest
print("\n3. what does not fit can be scrolled to")

show(p.settings_tab)
sc = p.settings_scroll
check("the Settings column overflows a small window", sc.overflow() > 0,
      f"{sc.overflow()}px past the bottom")
check("...so its scrollbar is showing", sc._bar_shown)
check("...and it is the full height of the viewport",
      sc.bar.winfo_height() >= sc.canvas.winfo_height() - 4,
      f"{sc.bar.winfo_height()}px vs {sc.canvas.winfo_height()}px")

last = p.settings.rows[-1]["widget"]            # the S3 bucket box
sc.canvas.yview_moveto(0.0)
root.update()
before = last.winfo_rooty() - sc.canvas.winfo_rooty()
check("the last field starts out below the fold",
      before > sc.canvas.winfo_height(), f"{before}px down")

sc.canvas.yview_moveto(1.0)
root.update()
after = last.winfo_rooty() - sc.canvas.winfo_rooty()
check("scrolling to the bottom brings it into view",
      0 <= after < sc.canvas.winfo_height(), f"{after}px down")
check("...and that is the bottom - nothing is left underneath",
      sc.canvas.canvasy(sc.canvas.winfo_height())
      >= sc.body.winfo_reqheight() - panel_layout.LINE_PX)

# The wheel. It is bound on the TOPLEVEL, not on the canvas, because a wheel
# event over a Label never reaches the Label's parent - so this is checked
# through the real binding, from a point over the canvas.
sc.canvas.yview_moveto(0.0)
root.update()
top_before = sc.canvas.canvasy(0)
root.update_idletasks()
sc.canvas.event_generate("<MouseWheel>", delta=-120, x=20, y=40)
root.update()
check("a wheel notch over the column scrolls it down",
      sc.canvas.canvasy(0) > top_before,
      f"{top_before} -> {sc.canvas.canvasy(0)}")

sc.canvas.event_generate("<MouseWheel>", delta=120, x=20, y=40)
root.update()
check("...and back up", sc.canvas.canvasy(0) == top_before)

# X11 sends Button-4/5 instead, and the panel's normal home is a container
# with X11 passthrough - so that path has to work too.
sc.canvas.event_generate("<Button-5>", x=20, y=40)
root.update()
check("Button-5 scrolls down as well (X11)", sc.canvas.canvasy(0) > top_before,
      f"{top_before} -> {sc.canvas.canvasy(0)}")
sc.canvas.yview_moveto(0.0)

# The hidden tab must not move: two Scrollables share one toplevel binding,
# and without the mapped check a wheel notch would scroll both.
cap = p.capture_scroll
check("the short tab needs no scrollbar", not cap._bar_shown,
      f"overflow {cap.overflow()}px")
show(p.capture_tab)
pos_hidden = sc.canvas.canvasy(0)
cap.canvas.event_generate("<MouseWheel>", delta=-120, x=20, y=40)
root.update()
check("a wheel over the Capture tab leaves the Settings column alone",
      sc.canvas.canvasy(0) == pos_hidden)


# -------------------------------------------------- 4. the narrow direction
print("\n4. nothing runs off the side")

show(p.settings_tab)
box = p.settings.frame
room = sc.canvas.winfo_width()
check("the column spans the viewport, not its own natural width",
      abs(box.winfo_width() - (room - 16)) <= 2,
      f"box {box.winfo_width()}px in {room}px of viewport")

hints = [w for w in p.settings._wrapped]
check("every field's hint re-wraps with the window", len(hints) >= 8,
      f"{len(hints)} wrapped labels")
check("...and none of them is wrapped wider than the box it sits in",
      all(int(h.cget("wraplength")) <= box.winfo_width() for h in hints),
      str(sorted({int(h.cget("wraplength")) for h in hints})))

# Widen it: the hints have to follow, or a wide window reads as a narrow
# column with a lot of empty space to the right of it.
root.geometry(f"{MIN_W + 260}x{MIN_H + 200}")
root.update_idletasks()
root.update()
wide = max(int(h.cget("wraplength")) for h in hints)
check("a wider window wraps later", wide > MIN_W - 24, f"{wide}px")
check("...and the column still spans it",
      abs(box.winfo_width() - (sc.canvas.winfo_width() - 16)) <= 2,
      f"box {box.winfo_width()}px in {sc.canvas.winfo_width()}px")


# ------------------------------------------------- 5. fit_to_screen's cap
print("\n5. the window never opens taller than the screen")

# The cap, forced. The panel as it stands does not need it - the viewport
# asks for panel_layout.NATURAL rather than for the height of its contents,
# so the window it requests is modest on any display. That is precisely why
# the cap has to be tested deliberately: nothing in normal use exercises it,
# and the day NATURAL grows or someone opens this on an 800x600 remote X
# display is the day a window taller than the desktop becomes unusable -
# State frame off the bottom edge, no way to drag it back.
screen = root.winfo_screenheight()
sc.canvas.configure(height=screen + 400)
root.update_idletasks()
check("with a viewport that big, the window would ask for too much",
      root.winfo_reqheight() > screen, f"{root.winfo_reqheight()}px")

root.geometry("")                                  # back to "ask the content"
p.fit_to_screen()
root.update_idletasks()
height = int(root.geometry().split("x")[1].split("+")[0])
check("fit_to_screen caps it at the display",
      height <= screen - P.SCREEN_MARGIN + 1,
      f"{height}px on a {screen}px screen")
check("...and never below the minimum", height >= MIN_H, f"{height}px")
sc.canvas.configure(height=panel_layout.NATURAL[1])


# ------------------------------------------- 6. the scrollbar comes and goes
# In its own window, because the property is about content height and this
# display is not tall enough to give the real Settings tab room to spare.
print("\n6. the scrollbar appears only when it has somewhere to go")

win = tk.Toplevel(root)
win.geometry("320x240")
s = panel_layout.Scrollable(win, size=(320, 240))
ttk.Label(s.body, text="one short line").pack(anchor="w")
win.update_idletasks()
win.update()
check("content that fits needs no scrollbar", not s._bar_shown,
      f"overflow {s.overflow()}px")

tall = ttk.Frame(s.body, height=600)
tall.pack(fill="x")
win.update_idletasks()
win.update()
check("content taller than the viewport gets one", s._bar_shown,
      f"overflow {s.overflow()}px")

s.canvas.yview_moveto(1.0)
win.update()
check("...and it can be scrolled away from the top", s.canvas.canvasy(0) > 0,
      str(s.canvas.canvasy(0)))

tall.destroy()
win.update_idletasks()
win.update()
check("content that shrinks back loses the scrollbar", not s._bar_shown,
      f"overflow {s.overflow()}px")
check("...and the view is returned to the top, not left scrolled past the end",
      s.canvas.canvasy(0) == 0, str(s.canvas.canvasy(0)))
win.destroy()

root.destroy()
shutil.rmtree(TMP, ignore_errors=True)

print()
if FAILED:
    print(f"{len(FAILED)} FAILED: " + ", ".join(FAILED))
    sys.exit(1)
print("ALL PASS")
