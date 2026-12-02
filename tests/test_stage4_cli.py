"""Stage 4's two operator surfaces: the CLI, and the server's archive routes.

test_stage4.py proves the publication machinery. This proves the things a
person actually types and calls reach it - argument parsing, exit codes, the
local-only path through every command, and the HTTP status codes that tell an
operator whether their data is safe.

    python tests/test_stage4_cli.py
"""

import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout, redirect_stderr

sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
from stage4_fixture import FakeS3, REPO, make_recording      # noqa: E402

sys.path[:0] = [REPO, os.path.join(REPO, "shared"), os.path.join(REPO, "server")]

FAILED = []
SECTION = [""]


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(f"{SECTION[0]}: {label}")


def section(title):
    SECTION[0] = title
    print("\n" + title)


TMP = tempfile.mkdtemp(prefix="stage4cli-")
os.environ.update(RECORD_DIR=TMP, RECORD_SINK="null", SOURCE_MODE="",
                  LOAD_RECORDS_TO_S3="0", RECORDER_ID="rig-a",
                  S3_BUCKET="test-bucket", EXPERIMENT_NAME="openfield-7")
os.environ.pop("CATALOG_DB", None)
os.environ.pop("CATALOG_URL", None)

from recorder import catalog as cat            # noqa: E402
from recorder import cli                       # noqa: E402
from s3_routines import publish as pub            # noqa: E402


def run(*argv):
    """Invoke the CLI exactly as a shell would. Returns (rc, stdout)."""
    buf = io.StringIO()
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = cli.main(list(argv))
    except SystemExit as e:
        rc = e.code
    return rc, buf.getvalue()


# ==========================================================================
section("1. catalog is empty before anything is synced")
root = os.path.join(TMP, "a")
os.makedirs(root, exist_ok=True)
rc, out = run("catalog", "--dir", root)
check("exit 0", rc == 0, str(rc))
check("it says so plainly", "empty" in out, out.strip()[:70])
check("and says what to do about it", "sync" in out)

# ==========================================================================
section("2. sync with uploads off: local-only, and it says so")
make_recording(root, recording="recording_00001_2026.09.15_10.00")
make_recording(root, recording="recording_00002_2026.09.15_11.00")
rc, out = run("sync", "--dir", root)
check("exit 0", rc == 0, out[-200:])
check("it warns that nothing will be uploaded",
      "LOAD_RECORDS_TO_S3 is off" in out, out.strip()[:80])
check("both recordings published", out.count("published") == 2, out)
check("as LOCAL_ONLY", out.count("LOCAL_ONLY") == 2, out)

rc, out = run("catalog", "--dir", root)
check("catalog lists them", out.count("recording_") == 2, out)
check("the rig is named", "rig-a" in out)
check("origin local", out.count("local") >= 2)

rc, out = run("sync", "--dir", root)
check("a second sync has nothing to do", "nothing to publish" in out, out[:90])

# ==========================================================================
section("3. --local overrides the flag, in the safe direction")
os.environ["LOAD_RECORDS_TO_S3"] = "1"
root2 = os.path.join(TMP, "b")
os.makedirs(root2, exist_ok=True)
make_recording(root2)
rc, out = run("sync", "--dir", root2, "--local")
check("exit 0 with no bucket configured", rc == 0, out[-200:])
check("it says uploads were skipped for this run", "--local" in out, out[:140])
check("published locally", "LOCAL_ONLY" in out, out[:200])
check("no credentials were needed", "credentials" not in out, out[:200])
os.environ["LOAD_RECORDS_TO_S3"] = "0"

# ==========================================================================
section("4. sync-catalog without a bucket is refused, not silently skipped")
rc, out = run("sync-catalog", "--dir", root)
check("exit 2", rc == 2, str(rc))
check("it explains why", "LOAD_RECORDS_TO_S3=0" in out, out.strip()[:90])
check("and points at the local catalog", "local catalog" in out)

# ==========================================================================
section("5. rebuild-catalog from a directory and from a manifest file")
root3 = os.path.join(TMP, "c")
os.makedirs(root3, exist_ok=True)
rec_dir, doc = make_recording(root3)
rc, out = run("rebuild-catalog", "--dir", root3, "--manifest", rec_dir)
check("exit 0", rc == 0, out[-200:])
check("it reports the recording", "recording_pk" in out, out[:100])
rc, out2 = run("rebuild-catalog", "--dir", root3,
               "--manifest", os.path.join(rec_dir, "manifest.json"))
check("the manifest file works too", rc == 0)
def as_json(text):
    """The CLI logs a line before its JSON; take the document, not the noise."""
    return json.loads(text[text.index("{"):])

check("same identity both ways",
      as_json(out)["recording_pk"] == as_json(out2)["recording_pk"],
      "the id is derived from the manifest, not from how you pointed at it")

rc, out = run("rebuild-catalog", "--dir", root3, "--manifest",
              os.path.join(root3, "nope.json"))
check("a missing manifest is an error, not a silent success", rc != 0, str(rc))

# ==========================================================================
section("6. gc keeps everything by default and dry-runs by default")
rc, out = run("gc", "--dir", root)
check("exit 0", rc == 0)
check("nothing is eligible", "nothing is eligible" in out, out[:90])
check("the default is explained", "forever" in out, out[:200])

rc, out = run("gc", "--dir", root, "--older-than", "0.00001")
check("a LOCAL_ONLY recording is NEVER collectable", "nothing is eligible" in out,
      out[:90])
check("and the reason is spelled out", "no second copy" in out, out[:300])
man = os.path.join(root, "experiments", "experiment_test", "recordings",
                   "recording_00001_2026.09.15_10.00", "manifest.json")
check("files are all still there", os.path.exists(man))

# a recording that IS in S3 can be collected, once it is old enough
root6 = os.path.join(TMP, "f")
os.makedirs(root6, exist_ok=True)
rev6, doc6 = make_recording(root6)
from s3_routines.s3_store import ObjectStore                      # noqa: E402
pub.publish_recording(rev6, store=ObjectStore("test-bucket", client=FakeS3(),
                                             log=lambda m: None),
                     recorder_id="rig-a", log=lambda m: None)
import time as _t                                              # noqa: E402
_t.sleep(0.4)
rc, out = run("gc", "--dir", root6, "--older-than", "0.00001")
check("a published recording is listed", "would be freed" in out, out[-200:])
check("but nothing is deleted without --apply", "re-run with --apply" in out)
video = os.path.join(rev6, doc6["objects"][0]["local_path"].replace("/", os.sep))
check("the file is untouched by the dry run", os.path.exists(video))
rc, out = run("gc", "--dir", root6, "--older-than", "0.00001", "--apply")
check("--apply frees it", "freed" in out and "would be" not in out, out[-120:])
check("the video is gone", not os.path.exists(video))
check("the manifest is kept", os.path.exists(os.path.join(rev6, "manifest.json")),
      "it is what verify and rebuild-catalog read")

# ==========================================================================
section("7. archive: one recording by hand")
root4 = os.path.join(TMP, "d")
os.makedirs(root4, exist_ok=True)
rec_dir, doc = make_recording(root4)
rc, out = run("archive", rec_dir, "--dir", root4, "--local")
check("exit 0", rc == 0, out[-300:])
check("it reports what happened", '"published": true' in out.lower(), out[:150])
rc, out = run("catalog", "--dir", root4, "--all")
check("and the catalog knows", "recording_00001" in out, out[:150])

# ==========================================================================
section("8. every new subcommand is reachable from the parser")
for name in ("sync", "sync-catalog", "catalog", "rebuild-catalog", "archive",
             "gc", "list", "recover", "inspect", "verify", "preflight",
             "fix-permissions"):
    rc, out = run(name, "--help")
    check(f"`{name} --help` works", rc == 0, out[:60])

# ==========================================================================
section("9. the server's archive routes")
os.environ["LOAD_RECORDS_TO_S3"] = "0"
import config                                     # noqa: E402
import state                                      # noqa: E402
import server as S                                # noqa: E402
from fastapi.testclient import TestClient         # noqa: E402

client = TestClient(S.app, raise_server_exceptions=False)

r = client.get("/archive/status")
check("GET /archive/status is 200", r.status_code == 200, r.text[:100])
d = r.json()
check("it reports uploads off", d["uploads_enabled"] is False, str(d)[:90])
check("it names the rig", d["recorder_id"] == "rig-a")
check("no publisher yet (startup has not run)", d["publisher"] is None)
check("and it says why", "detail" in d, str(d.get("detail"))[:70])

r = client.post("/archive/sync")
check("POST /archive/sync without a publisher is 503", r.status_code == 503,
      r.text[:90])
check("with an actionable reason", "publisher" in r.text)

# Now with a publisher attached, as lifecycle.startup would. Built on
# RECORD_DIR itself so the route and the publisher open the SAME catalog -
# which is the arrangement in production, where both derive it from RECORD_DIR.
make_recording(TMP, recording="recording_00009_2026.09.15_19.00")
state.publisher = pub.BackgroundPublisher(root=TMP, catalog=None, store=None,
                                          log=lambda m: None).start()
r = client.post("/archive/sync")
check("POST /archive/sync is 200 with one running", r.status_code == 200,
      r.text[:120])
check("it queued the backlog", r.json()["queued"] >= 1, r.text[:120])

import time                                       # noqa: E402
for _ in range(100):
    if state.publisher.status()["queued"] == 0 and state.publisher.last:
        break
    time.sleep(0.05)
check("the worker published it", state.publisher.last
      and state.publisher.last.get("published"), str(state.publisher.last)[:120])

r = client.get("/archive/status")
d = r.json()
check("status now carries the publisher", d["publisher"]["running"] is True)
check("and the backlog figure", d["backlog"]["recordings_pending"] == 0,
      str(d.get("backlog")))
check("and recent recordings", len(d["recent"]) == 1, str(len(d.get("recent", []))))

r = client.get("/metrics")
check("/metrics carries an archive block", "archive" in r.json(),
      str(list(r.json().keys())))
check("with the publisher in it",
      r.json()["archive"]["publisher"]["running"] is True)

# a fatal publisher refuses new work rather than pretending
state.publisher.fatal = "InvalidAccessKeyId: nope"
r = client.post("/archive/sync")
check("a stopped publisher answers 409, not 200", r.status_code == 409,
      r.text[:90])
check("and repeats the reason", "InvalidAccessKeyId" in r.text)
state.publisher.stop()
state.publisher = None

# ==========================================================================
section("10. recording/stop hands the directory to the publisher")
import inspect                                    # noqa: E402
import routes_http                                # noqa: E402
src = inspect.getsource(routes_http.recording_stop)
check("stop submits to the publisher", "publisher.submit" in src)
check("gated on ARCHIVE_ON_STOP", "ARCHIVE_ON_STOP" in src)
check("only when a manifest was actually written", "manifest_info" in src,
      "nothing to publish if the recording never produced one")
check("the response says the archive was queued", "archive_queued" in src)
code = [ln.split("#")[0] for ln in src.splitlines()]
check("stop does NOT wait for the upload",
      not any("publish_recording" in ln for ln in code),
      "local completion and remote publication are different facts (S11)")

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILED else 0)
