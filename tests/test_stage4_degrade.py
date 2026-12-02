"""Stage 4 must not become a load-bearing dependency of Stages 1-3.

SQLAlchemy is new in this stage. If it is missing - an older image, a native
run, a partial install - recording, recovery and every Stage 1-3 command must
keep working, and the archive must degrade to a clear message rather than an
import error at startup.

    python tests/test_stage4_degrade.py
"""

import builtins
import io
import os
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [REPO, os.path.join(REPO, "shared"), os.path.join(REPO, "server")]

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


TMP = tempfile.mkdtemp(prefix="stage4deg-")
os.environ.update(RECORD_DIR=TMP, RECORD_SINK="null", SOURCE_MODE="",
                  LOAD_RECORDS_TO_S3="0", EXPERIMENT_NAME="openfield-7")

print("\n1. the Stage 1-3 surface does not import the Stage 4 modules")
import recorder                                        # noqa: E402
import recorder.cli                                    # noqa: E402
import recorder.recover                                # noqa: E402
loaded = set(sys.modules)
check("importing the package does not pull in catalog",
      "recorder.catalog" not in loaded)
check("nor publish", "s3_routines.publish" not in loaded)
check("nor s3_store", "s3_routines.s3_store" not in loaded,
      "a recording must not depend on an uploader existing")
check("sqlalchemy is not imported either", "sqlalchemy" not in loaded)

print("\n2. with sqlalchemy unavailable, Stage 1-3 commands still run")
real_import = builtins.__import__


def blocked(name, *a, **kw):
    if name == "sqlalchemy" or name.startswith("sqlalchemy."):
        raise ImportError("No module named 'sqlalchemy' (simulated)")
    return real_import(name, *a, **kw)


for mod in [m for m in list(sys.modules)
            if m.startswith(("sqlalchemy", "recorder.catalog",
                             "s3_routines.publish"))]:
    del sys.modules[mod]

builtins.__import__ = blocked
try:
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        rc = recorder.cli.main(["list", "--dir", TMP])
    check("`recorder list` works", rc == 0, buf.getvalue()[:80])

    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        rc = recorder.cli.main(["recover", "--dir", TMP, "--all"])
    check("`recorder recover` works", rc == 0, buf.getvalue()[:80])

    buf = io.StringIO()
    raised = None
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = recorder.cli.main(["catalog", "--dir", TMP])
    except Exception as e:
        raised = e
    text = buf.getvalue()
    check("`recorder catalog` exits 2 rather than raising",
          raised is None and rc == 2, repr(raised) or str(rc))
    check("it names the missing package", "SQLAlchemy" in text, text[:80])
    check("it gives the install command", "pip install" in text, text[:120])
    check("and says what still works without it",
          "recover" in text and "do not need it" in text, text[:200])

    print("\n3. the server starts its publisher defensively")
    import lifecycle                                   # noqa: E402
    import state                                       # noqa: E402
    state.publisher = None
    out = io.StringIO()
    with redirect_stdout(out):
        lifecycle._start_publisher()
    check("no exception escaped", True)
    check("the publisher is simply absent", state.publisher is None)
    check("and the log says why", "publisher unavailable" in out.getvalue(),
          out.getvalue().strip()[:90])
finally:
    builtins.__import__ = real_import

print("\n4. with sqlalchemy present, the publisher comes up")
import lifecycle                                       # noqa: E402
import state                                           # noqa: E402
state.publisher = None
out = io.StringIO()
with redirect_stdout(out):
    lifecycle._start_publisher()
check("it started", state.publisher is not None)
check("it knows uploads are off", state.publisher is not None
      and state.publisher.enabled is False)
check("and says so", "local only" in out.getvalue(), out.getvalue().strip()[:90])
if state.publisher:
    state.publisher.stop()
    state.publisher = None

print("\n5. a bucket with no RECORDER_ID: a warning, never a refusal to record")
# The gate is the BUCKET, not LOAD_RECORDS_TO_S3. The S3 client is built
# whenever this machine is CONFIGURED for uploads - bucket, credentials,
# recorder id - while whether uploads are WANTED is the operator's runtime
# switch (state.runtime["upload_to_s3"]), set from the gui and off by
# default. A bucket with no recorder id is the one case that is a
# misconfiguration rather than a choice: three rigs share one bucket, so an
# uploaded experiment has to say which machine made it.
os.environ["S3_BUCKET"] = "test-bucket"
os.environ["RECORDER_ID"] = ""
os.environ["LOAD_RECORDS_TO_S3"] = "1"
import importlib                                       # noqa: E402
import config                                          # noqa: E402
importlib.reload(config)
importlib.reload(lifecycle)
state.publisher = None
out = io.StringIO()
with redirect_stdout(out):
    lifecycle._start_publisher()
text = out.getvalue()
check("it warns loudly", "UPLOADS DISABLED" in text, text.strip()[:90])
check("it names the variable", "RECORDER_ID" in text)
check("it promises recording continues", "Recording continues" in text,
      text.strip()[:200])
check("the publisher still runs, holding the backlog",
      state.publisher is not None and state.publisher.status()["running"])
check("with no store attached", state.publisher is not None
      and state.publisher._store is None,
      "so it catalogs locally and the recordings publish once the id is set")
if state.publisher:
    state.publisher.stop()
    state.publisher = None
os.environ["LOAD_RECORDS_TO_S3"] = "0"
os.environ["S3_BUCKET"] = ""

import shutil                                          # noqa: E402
shutil.rmtree(TMP, ignore_errors=True)
print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
