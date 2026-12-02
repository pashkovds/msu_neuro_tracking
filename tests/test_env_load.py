"""Loading .env into the environment for a native run (shared/envfile.py:
load, autoload). Compose keeps reading the same file itself; these checks are
about the case where nothing else does.

Run:  python tests/test_env_load.py
"""
import os
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "shared"))

import envfile                       # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label, "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


def write(dirpath, text, name=".env"):
    path = os.path.join(dirpath, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


SAMPLE = """\
# a comment line
SOURCE_MODE=file
VIDEO_PATH=C:\\clips\\rat mp4\\r.mp4
VIDEO_DIR=./media          # host folder mounted at /media
QUOTED="ws://localhost:8000"
export EXPORTED=1
#DISABLED=yes
EMPTY=
"""

tmp = tempfile.mkdtemp(prefix="envload_")
env_path = write(tmp, SAMPLE)
for key in ("SOURCE_MODE", "VIDEO_PATH", "VIDEO_DIR", "QUOTED", "EXPORTED",
            "DISABLED", "EMPTY", "ENV_FILE"):
    os.environ.pop(key, None)

print("\n1. load puts the file's assignments into os.environ")
os.environ["SOURCE_MODE"] = "camera"          # already set: the file must lose
keys = envfile.load(env_path)
check("a key that was unset is loaded", os.environ.get("VIDEO_PATH")
      == "C:\\clips\\rat mp4\\r.mp4", os.environ.get("VIDEO_PATH", ""))
check("an already-set variable wins over the file",
      os.environ["SOURCE_MODE"] == "camera")
check("...and is not reported as loaded", "SOURCE_MODE" not in keys)
check("a trailing ' #' comment is not part of the value",
      os.environ.get("VIDEO_DIR") == "./media", os.environ.get("VIDEO_DIR", ""))
check("quotes are stripped", os.environ.get("QUOTED") == "ws://localhost:8000")
check("`export KEY=` is loaded", os.environ.get("EXPORTED") == "1")
check("a commented-out assignment is not", "DISABLED" not in os.environ)
check("an empty value is loaded as empty", os.environ.get("EMPTY") == "")
check("the loaded keys are returned",
      set(keys) == {"VIDEO_PATH", "VIDEO_DIR", "QUOTED", "EXPORTED", "EMPTY"},
      str(sorted(keys)))

print("\n2. override=True is the other way round (tests only)")
envfile.load(env_path, override=True)
check("the file wins", os.environ["SOURCE_MODE"] == "file")

print("\n3. autoload finds the .env above the script")
pkg = os.path.join(tmp, "server")
os.makedirs(pkg, exist_ok=True)
script = os.path.join(pkg, "server.py")
os.environ.pop("VIDEO_PATH", None)
logs = []
check("returns the path it loaded",
      envfile.autoload(script, log=logs.append) == env_path)
check("and loaded it", os.environ.get("VIDEO_PATH") == "C:\\clips\\rat mp4\\r.mp4")
check("the log names the file and counts", logs and ".env:" in logs[0], str(logs))

print("\n4. a container: no .env beside the script, so nothing happens")
flat = tempfile.mkdtemp(prefix="envflat_")         # /app, with no repo above it
os.makedirs(os.path.join(flat, "app"), exist_ok=True)
os.environ["SOURCE_MODE"] = "camera"
check("returns None", envfile.autoload(os.path.join(flat, "app", "server.py")) is None)
check("the environment compose passed in is untouched",
      os.environ["SOURCE_MODE"] == "camera")

print("\n5. ENV_FILE points somewhere else")
other = write(tmp, "SOURCE_MODE=maintenance\nOTHER_KEY=x\n", name="other.env")
os.environ["ENV_FILE"] = other
os.environ.pop("OTHER_KEY", None)
check("that file is loaded instead", envfile.autoload(script) == other)
check("its values arrive", os.environ.get("OTHER_KEY") == "x")
check("ENV_FILE does not defeat an already-set variable",
      os.environ["SOURCE_MODE"] == "camera")
os.environ["ENV_FILE"] = os.path.join(tmp, "nope.env")
check("a missing ENV_FILE is not an error", envfile.autoload(script) is None)
os.environ.pop("ENV_FILE")

print("\n6. the real .env in this repo, if there is one, parses")
real = os.path.join(REPO, ".env")
if os.path.isfile(real):
    values = envfile.read(real)
    check("it has assignments", len(values) > 0, f"{len(values)} keys")
    check("no key carries a stray comment",
          not any("#" in v for v in values.values()))
else:
    print("  [skip] no .env in the repo")

print()
if FAILED:
    print("%d FAILED: %s" % (len(FAILED), FAILED))
    sys.exit(1)
print("ALL PASS")
