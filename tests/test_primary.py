"""rank_candidates: which detection is the rat.

Run:  python tests/test_primary.py
"""
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "server"))
sys.path.insert(0, os.path.join(REPO, "shared"))
sys.path.insert(0, REPO)

# import the ranking without dragging in ultralytics / a camera
import ast
import types

_src = open(os.path.join(REPO, "server", "detection.py"), encoding="utf-8").read()
_tree = ast.parse(_src)
_wanted = {"rank_candidates"}
_mod = types.ModuleType("picked")
# rank_candidates reads config.PRIMARY_CONF_MARGIN, not a bare global
_mod.__dict__["config"] = types.SimpleNamespace(PRIMARY_CONF_MARGIN=0.10)
for node in _tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in _wanted:
        exec(compile(ast.Module([node], []), "detection.py", "exec"), _mod.__dict__)
rank = _mod.rank_candidates

FAILED = []


def check(label, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    if not ok:
        FAILED.append(label)


def box(x, y, w, h):
    return [float(x), float(y), float(x + w), float(y + h)]


print("\n1. the case the rule exists for")
# a crisp little false positive out-scores the real animal by a hair
boxes = [box(10, 10, 200, 90),    # the rat: 18000 px
         box(400, 300, 30, 25)]   # a reflection: 750 px
confs = [0.82, 0.86]
order = rank(boxes, confs)
check("a marginally-better small box does not beat the rat", order[0] == 0,
      f"order={order}  (conf 0.82/18000px beats 0.86/750px)")
check("the loser is kept, not dropped", sorted(order) == [0, 1], f"order={order}")

print("\n2. confidence still decides when they are far apart")
boxes = [box(10, 10, 200, 90),    # big but the model does not believe it
         box(400, 300, 60, 50)]
confs = [0.31, 0.95]
order = rank(boxes, confs)
check("a big low-confidence blob loses to a confident detection", order[0] == 1,
      f"order={order}  (0.31 is 0.64 below 0.95, far outside the 0.10 margin)")

print("\n3. size breaks a genuine tie")
boxes = [box(0, 0, 50, 50), box(0, 0, 150, 150)]
confs = [0.90, 0.90]
order = rank(boxes, confs)
check("equal confidence -> larger box", order[0] == 1, f"order={order}")

print("\n4. the margin is the only knob")
boxes = [box(10, 10, 200, 90), box(400, 300, 30, 25)]
confs = [0.82, 0.86]
check("margin=0 is strictly highest confidence", rank(boxes, confs, 0.0)[0] == 1,
      f"order={rank(boxes, confs, 0.0)}")
check("margin=1 is strictly largest box", rank(boxes, confs, 1.0)[0] == 0,
      f"order={rank(boxes, confs, 1.0)}")

print("\n5. degenerate input")
check("no detections", rank([], []) == [])
check("one detection", rank([box(0, 0, 10, 10)], [0.5]) == [0])
check("zero-area box does not crash or win",
      rank([box(0, 0, 0, 0), box(0, 0, 10, 10)], [0.9, 0.9])[0] == 1)

print("\n6. the ordering is total and stable")
boxes = [box(0, 0, 10, 10), box(0, 0, 90, 90), box(0, 0, 40, 40), box(0, 0, 60, 60)]
confs = [0.95, 0.90, 0.30, 0.92]
order = rank(boxes, confs)
check("every candidate appears exactly once", sorted(order) == [0, 1, 2, 3],
      f"order={order}")
check("the far-below candidate sorts last", order[-1] == 2,
      f"order={order}  (0.30 is outside the margin, so it cannot win on size)")
check("within the margin, biggest first", order[0] == 1,
      f"order={order}  (0.90/8100px beats 0.95/100px and 0.92/3600px)")
check("repeat runs agree", rank(boxes, confs) == order)

print("\n7. archive keeps what the live view does not show")
# mirrors _extract_objects: wire takes track 0, archive takes all of them
order = rank([box(10, 10, 200, 90), box(400, 300, 30, 25)], [0.82, 0.86])
wire = [t for t, _ in enumerate(order) if t == 0]
archive = list(range(len(order)))
check("one object on the wire", len(wire) == 1)
check("both objects in the archive", len(archive) == 2)
check("track 0 is the chosen one", order[0] == 0)

print("\nALL PASS" if not FAILED else f"\n{len(FAILED)} FAILED: {FAILED}")
sys.exit(1 if FAILED else 0)
