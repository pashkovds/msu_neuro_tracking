"""The Detection headers ('bbox confidence', 'keypoint confidence') must show
in full, at the panel's minimum window size, with the sliders still aligned.

The row has less width to work with than it looks: Detection sits on the
Settings tab, inside a scrolling column, so a scrollbar is taking ~17px off
the right of it and the label, the slider, the value and the drift note have
to share what is left of a 600px window.

Measured from Tk's own geometry rather than a screenshot - screen captures on
a scaled Windows display misplace widgets and have misled this check before.

    python tests/test_panel_labels.py
"""
import os
import shutil
import sys
import tempfile
import tkinter as tk
import tkinter.font as tkfont

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="panellbl-")
os.environ["PANEL_ENV_FILE"] = os.path.join(TMP, ".env")
os.environ["PANEL_CAMERA_CONFIG"] = os.path.join(TMP, "camera.json")
os.environ["SERVER_URL"] = "ws://127.0.0.1:8899"        # nothing listening
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "shared"), REPO]
shutil.copyfile(os.path.join(REPO, ".env.example"), os.environ["PANEL_ENV_FILE"])

import panel as P                                        # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


root = tk.Tk()
p = P.Panel(root)
w, h = (int(x) for x in root.minsize())
root.geometry(f"{w}x{h}")
# Detection lives on the Settings tab now, and a tab that is not showing is
# not laid out: its widgets answer winfo_width with whatever they last had,
# or with 1. Select it first, or this measures nothing and passes.
p.tabs.select(p.settings_tab)
root.update_idletasks()
root.update()
check("the tab holding Detection is on screen",
      p.capture.det_frame.winfo_ismapped())

labels = {}
for key, t in p.capture.tune.items():
    row = t["scale"].master
    lbl = [c for c in row.winfo_children()
           if isinstance(c, tk.Widget) and c.winfo_class() == "TLabel"
           and str(c.cget("text")) == t["label"]][0]
    labels[key] = (t, lbl)

print(f"\nwindow {w}x{h}"
      f"  viewport {p.settings_scroll.canvas.winfo_width()}px, "
      f"scrollbar {'shown' if p.settings_scroll._bar_shown else 'hidden'}")
for key, (t, lbl) in labels.items():
    font = tkfont.nametofont(str(lbl.cget("font")) or "TkDefaultFont") \
        if lbl.cget("font") else tkfont.nametofont("TkDefaultFont")
    need = font.measure(t["label"])
    have = lbl.winfo_width()
    check(f"'{t['label']}' fits", have >= need, f"{have}px for {need}px of text")

xs = {key: t["scale"].winfo_x() for key, (t, _) in labels.items()}
check("both sliders start at the same x", len(set(xs.values())) == 1, str(xs))
check("sliders still have room",
      all(t["scale"].winfo_width() > 150 for t, _ in labels.values()),
      str({k: t["scale"].winfo_width() for k, (t, _) in labels.items()}))
check("the typo is gone",
      all("confience" not in t["label"] for t, _ in labels.values()))

root.destroy()
shutil.rmtree(TMP, ignore_errors=True)
print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
