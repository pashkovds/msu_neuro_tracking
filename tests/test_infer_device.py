"""Requested vs actually in use, for the GPU line in the metrics panel.

    python tests/test_infer_device.py

The bug this exists to prevent: `/metrics` used to report `infer_device: "auto"`
whenever INFER_DEVICE was unset, which is the default. "auto" meant "I did not
say" - it never meant "a GPU was found" - so a rig silently running pose
inference on the CPU was indistinguishable from one on a GPU, at ~10-30x the
cost per frame.
"""

import ast
import glob
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "server"), REPO]

import infer_device as D                                   # noqa: E402

FAILURES = []


def check(label, got, want):
    ok = got == want
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        print(f"         got  {got!r}\n         want {want!r}")
        FAILURES.append(label)


def check_true(label, got):
    check(label, bool(got), True)


# ------------------------------------------------------------ 1. the request
print("1. what the configuration asked for")
# Unset means auto, and auto means "use the accelerator if there is one" - so
# it is a yes. Only an explicit cpu is a no.
check("1a unset is a GPU request", D.requested(""), True)
check("1b so is None", D.requested(None), True)
check("1c an explicit cpu is not", D.requested("cpu"), False)
check("1d ...whatever the case", D.requested("  CPU "), False)
check("1e a cuda index is", D.requested("0"), True)
check("1f so is cuda:1", D.requested("cuda:1"), True)
check("1g and mps", D.requested("mps"), True)

# -------------------------------------------------------- 2. what is running
print("\n2. what is actually running")
check("2a nothing observed yet is not a 'no'", D.is_gpu(None), None)
check("2b ...nor is an empty string", D.is_gpu(""), None)
check("2c cpu is False", D.is_gpu("cpu"), False)
check("2d cuda:0 is True", D.is_gpu("cuda:0"), True)
check("2e mps:0 is True", D.is_gpu("mps:0"), True)
check("2f case does not matter", D.is_gpu("CUDA:0"), True)


# ------------------------------------------------------------- 3. the probe
print("\n3. reading it off a model")


class Attr:
    device = "cuda:0"


class Param:
    def __init__(self, dev):
        self.device = dev


class Inner:
    def __init__(self, dev):
        self._dev = dev

    def parameters(self):
        yield Param(self._dev)


class ViaParams:
    device = None

    def __init__(self, dev="cpu"):
        self.model = Inner(dev)


class Hostile:
    """Everything that can go wrong, going wrong."""
    @property
    def device(self):
        raise RuntimeError("torch is not importable here")
    model = None


check("3a model.device is used when present", D.observe(Attr()), "cuda:0")
check("3b ...otherwise the weights' own device", D.observe(ViaParams("cpu")), "cpu")
check("3c ...which is the truth when they disagree",
      D.observe(ViaParams("cuda:1")), "cuda:1")

# A probe that raises must never take a capture down with it - this runs on
# the frame path, once, and a broken torch is exactly the case that matters.
check("3d a model that raises gives None, not an exception",
      D.observe(Hostile()), None)
check("3e so does None", D.observe(None), None)
check("3f so does something unrelated", D.observe(object()), None)


# ------------------------------------------------------- 4. what /metrics says
print("\n4. the block the panel reads")
check("4a on a GPU, under auto",
      D.block("", "cuda:0"),
      {"requested": True, "active": True, "device": "cuda:0",
       "requested_device": "auto"})
check("4b the case worth catching: asked for cuda, running on cpu",
      D.block("cuda:0", "cpu"),
      {"requested": True, "active": False, "device": "cpu",
       "requested_device": "cuda:0"})
check("4c cpu on purpose is not a fault",
      D.block("cpu", "cpu"),
      {"requested": False, "active": False, "device": "cpu",
       "requested_device": "cpu"})
check("4d before the first frame, active is unknown rather than False",
      D.block("", None),
      {"requested": True, "active": None, "device": None,
       "requested_device": "auto"})


# --------------------------------------------- 5. wired into the real server
print("\n5. wired in")
_routes = os.path.join(REPO, "server", "routes_http.py")
_src = open(_routes, encoding="utf-8").read()
_metrics = [n for n in ast.walk(ast.parse(_src))
            if isinstance(n, ast.FunctionDef) and n.name == "metrics_endpoint"]
check("5a /metrics exists", len(_metrics), 1)
_body = ast.get_source_segment(_src, _metrics[0]) or ""
check_true("5b ...and reports the gpu block", "infer_device.block(" in _body)
check_true("5c ...from the OBSERVED device, not the configured one",
           'state.provenance.get("infer_device")' in _body)

_loop = open(os.path.join(REPO, "server", "capture_loop.py"),
             encoding="utf-8").read()
check_true("5d the capture loop observes it after a predict",
           "infer_device.observe(model)" in _loop)
# Observing walks the model's parameters; doing it per frame would show up in
# infer_ms, which is the number this whole feature exists to make readable.
check_true("5e ...only until it is known, not every frame",
           'state.provenance.get("infer_device") is None' in _loop)

_man = open(os.path.join(REPO, "recorder", "manifest.py"), encoding="utf-8").read()
check_true("5f the manifest records which device inferred the keypoints",
           '"infer_device": meta.get("infer_device")' in _man)

# ------------------------------------------------- 6. the image contains it

# This module was imported by the server and NOT named in server/Dockerfile's
# COPY, so every container died at import while every host run was fine. The
# panel reported it as "server unreachable", which points at the network.
#
# Generalised over every Dockerfile here, because the mistake is structural:
# a COPY list is a second, hand-maintained copy of the import graph.
print("\n6. every image ships the modules its code imports")

CONT = chr(92) + chr(10)                     # backslash-newline continuation
CRLF = chr(13) + chr(10)


def _copied(dockerfile):
    """(.py basenames, directory names) a Dockerfile COPYs."""
    txt = open(dockerfile, encoding="utf-8").read().replace(CRLF, chr(10))
    txt = txt.replace(CONT, " ")             # join continuations first
    files, dirs = set(), set()
    for line in txt.splitlines():
        if not line.strip().upper().startswith("COPY"):
            continue
        # the last token is the destination
        for tok in line.split()[1:-1]:
            if tok.endswith(".py"):
                files.add(os.path.basename(tok))
            else:
                # a directory, with or without its trailing slash
                dirs.add(tok.strip("./").split("/")[-1])
    return files, dirs


def _imports(path):
    out = set()
    for n in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
        if isinstance(n, ast.Import):
            out |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            out.add(n.module.split(".")[0])
    return out


_SRC = ("server", "shared", "clients", "data_retrieval_api/app")
_PKGS = {"recorder", "s3_routines"}

_local = {}
for _d in _SRC:
    for _p in glob.glob(os.path.join(REPO, _d, "*.py")):
        _local.setdefault(os.path.basename(_p)[:-3], []).append(_p)

for _df, _dirs_src in (("server/Dockerfile", ["server", "shared"]),
                       ("clients/Dockerfile", ["clients", "shared"]),
                       ("clients/Dockerfile.panel", ["clients", "shared"]),
                       ("data_retrieval_api/Dockerfile",
                        ["data_retrieval_api/app", "shared"])):
    _files, _dirs = _copied(os.path.join(REPO, _df))
    _shipped = [p for d in _dirs_src
                for p in glob.glob(os.path.join(REPO, d, "*.py"))
                if os.path.basename(p) in _files or d.split("/")[-1] in _dirs]
    # Check shipped files, including directories copied wholesale.
    _have = {os.path.basename(p) for p in _shipped}
    _missing = set()
    for _p in _shipped:
        for _mod in _imports(_p):
            if _mod in _PKGS:
                if _mod not in _dirs:
                    _missing.add(_mod + "/")
            elif _mod in _local and (_mod + ".py") not in _have:
                _missing.add(_mod + ".py")
    check(f"6a {_df} ships everything it imports", sorted(_missing), [])
    check_true(f"6b ...and copies something at all", _shipped or _dirs)

# The one that started it, named outright: a generic sweep that silently
# shipped nothing would pass.
_server_files, _ = _copied(os.path.join(REPO, "server", "Dockerfile"))
check_true("6c server/Dockerfile names infer_device.py",
           "infer_device.py" in _server_files)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
