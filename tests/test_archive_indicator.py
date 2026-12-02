"""The gui's `s3 loading status: <archive_status>` line, end to end.

Server half: GET /archive/latest reports the newest recording's status,
including the gap before the publisher has catalogued it. Gui half: the
poller feeds ui["archive_status"] and draw_hud renders the line.

Mounts only routes_http on a bare FastAPI app, so it runs without importing
the full server (and therefore without torch).

    python tests/test_archive_indicator.py
"""

import os
import sys
import tempfile
import time
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, REPO, os.path.join(REPO, "shared"),
                os.path.join(REPO, "server"), os.path.join(REPO, "clients")]

TMP = tempfile.mkdtemp(prefix="indicator-")
os.environ.update(RECORD_DIR=TMP, RECORD_SINK="null", SOURCE_MODE="",
                  LOAD_RECORDS_TO_S3="0", RECORDER_ID="rig-a",
                  S3_BUCKET="test-bucket")

import numpy as np                                        # noqa: E402
from fastapi import FastAPI                               # noqa: E402
from fastapi.testclient import TestClient                 # noqa: E402

import routes_http                                        # noqa: E402
import state                                              # noqa: E402
from s3_routines import publish as pub                       # noqa: E402
from s3_routines.s3_store import ObjectStore                 # noqa: E402
from stage4_fixture import FakeS3, make_recording          # noqa: E402

FAILED = []


def check(label, ok, detail=""):
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label,
                           "  " + detail if detail else ""))
    if not ok:
        FAILED.append(label)


app = FastAPI()
app.include_router(routes_http.router)
client = TestClient(app)


def latest():
    return client.get("/archive/latest").json()


def wait_idle(p):
    for _ in range(200):
        if p.status()["queued"] == 0 and p.last is not None:
            return
        time.sleep(0.05)


print("\n1. no publisher -> no status, so the gui hides the line")
state.publisher = None
check("archive_status is None", latest()["archive_status"] is None, str(latest()))

print("\n2. uploads off: a finished recording reads LOCAL_ONLY")
state.publisher = pub.BackgroundPublisher(root=TMP, store=None,
                                          log=lambda m: None)   # not started
check("nothing recorded yet -> None", latest()["archive_status"] is None,
      str(latest()))
rev1, _ = make_recording(TMP, recording="recording_00001_2026.09.16_10.00",
                         started=datetime(2026, 9, 16, 10, 0, 0,
                                          tzinfo=timezone.utc))
state.publisher.submit(rev1)
d = latest()
check("queued but not catalogued -> LOCAL_ONLY straight away",
      d["archive_status"] == "LOCAL_ONLY", str(d))
state.publisher.start()
wait_idle(state.publisher)
d = latest()
check("after the worker ran -> LOCAL_ONLY from the catalog",
      d["archive_status"] == "LOCAL_ONLY" and d["recording_id"].startswith("recording_00001"),
      str(d))
state.publisher.stop()

print("\n3. uploads on: PENDING -> COMPLETE, never the previous run's status")
fake = FakeS3()
store = ObjectStore("test-bucket", client=fake, log=lambda m: None)
state.publisher = pub.BackgroundPublisher(root=TMP, store=store,
                                          log=lambda m: None)
rev2, _ = make_recording(TMP, recording="recording_00002_2026.09.16_11.00",
                         started=datetime(2026, 9, 16, 11, 0, 0,
                                          tzinfo=timezone.utc))
state.publisher.submit(rev2)
d = latest()
check("the new recording shows PENDING before upload starts",
      d["archive_status"] == "PENDING" and d["recording_id"].startswith("recording_00002"),
      str(d))
state.publisher.start()
wait_idle(state.publisher)
d = latest()
check("and COMPLETE once published", d["archive_status"] == "COMPLETE", str(d))

print("\n4. an upload in flight reads UPLOADING")
started = {}
real_put = store.put_verified


def slow_put(*a, **kw):
    started["yes"] = True
    time.sleep(0.6)
    return real_put(*a, **kw)


store.put_verified = slow_put
rev3, _ = make_recording(TMP, recording="recording_00003_2026.09.16_12.00",
                         started=datetime(2026, 9, 16, 12, 0, 0,
                                          tzinfo=timezone.utc))
state.publisher.submit(rev3)
for _ in range(100):
    if started:
        break
    time.sleep(0.02)
d = latest()
check("mid-upload -> UPLOADING", d["archive_status"] == "UPLOADING", str(d))
state.publisher.last = None
wait_idle(state.publisher)
check("then COMPLETE", latest()["archive_status"] == "COMPLETE", str(latest()))
store.put_verified = real_put

print("\n5. a credentials failure reads FAILED")
fake.fail_on[("head", None)] = lambda: __import__(
    "stage4_fixture").client_error("InvalidAccessKeyId", 403)
rev4, _ = make_recording(TMP, recording="recording_00004_2026.09.16_13.00",
                         started=datetime(2026, 9, 16, 13, 0, 0,
                                          tzinfo=timezone.utc))
state.publisher.submit(rev4)
for _ in range(100):
    if state.publisher.status()["fatal"]:
        break
    time.sleep(0.05)
d = latest()
check("-> FAILED", d["archive_status"] == "FAILED", str(d))
check("with the reason available", "InvalidAccessKeyId" in str(d.get("last_error")),
      str(d.get("last_error"))[:60])
state.publisher.stop()

print("\n6. the gui draws it")
os.environ["SERVER_URL"] = "ws://localhost:1"
import gui                                                # noqa: E402

header = {"frame_id": 1, "objects": []}


def lit(status):
    gui.ui["archive_status"] = status
    gui.ui["recording"] = False
    img = np.zeros((540, 960, 3), np.uint8)
    gui.draw_hud(img, header)
    return img[36:60, 10:400]            # the band the line is drawn in


check("no status -> nothing drawn in that band", not lit(None).any())
band = lit("COMPLETE")
check("COMPLETE is drawn", band.any())
check("COMPLETE is green", (band[..., 1] > band[..., 2] + 60).any())
check("FAILED is red", (lit("FAILED")[..., 2] > 150).any()
      and not (lit("FAILED")[..., 1] > 150).any())
check("UPLOADING is amber", (lit("UPLOADING")[..., 1] > 150).any()
      and (lit("UPLOADING")[..., 2] > 150).any())

import inspect                                            # noqa: E402
src = inspect.getsource(gui.draw_hud)
check("the text is 's3 loading status: <archive_status>'",
      '"s3 loading status: " + status' in src)
check("the poller hits /archive/latest",
      "/archive/latest" in inspect.getsource(gui._poll_archive))
check("and is started in main", "_bg(_poll_archive)" in inspect.getsource(gui.main))
check("a failed poll hides the line rather than keeping a stale status",
      'ui["archive_status"] = None' in inspect.getsource(gui._poll_archive))

gui.ui["archive_status"] = None


# --------------------------------------------- GET /archive/known (the pair)
#
# "Has anybody ever archived under this arena and protocol?" - the question a
# typo cannot answer for itself. `openfiled` is a usable identifier: the
# server takes it, the recording succeeds, and the data lands where nobody
# looks. The page refuses it unless the operator says the pair is new.
print("\n--- GET /archive/known ---")


def known(arena, protocol):
    return client.get("/archive/known",
                      params={"arena_id": arena, "protocol_id": protocol}).json()


# No store at all: the question could not be put. CHECKED is false, and that
# is not a synonym for "does not exist" - a rig with no credentials must stay
# able to start experiments.
_saved = state.publisher
state.publisher = None
doc = known("arena_1", "openfield")
check("no publisher: not checked, and says why",
      doc["checked"] is False and "object store" in doc["reason"], str(doc))
check("...and exists is not asserted either", doc["exists"] is False)

fake2 = FakeS3()
store2 = ObjectStore("test-bucket", client=fake2, log=lambda m: None)
state.publisher = pub.BackgroundPublisher(root=TMP, store=store2,
                                          log=lambda m: None)

doc = known("arena_1", "openfield")
check("an empty bucket: checked, and the pair is unknown",
      doc["checked"] is True and doc["exists"] is False, str(doc))
check("...and it names the prefix it asked about",
      doc["prefix"] == "experiment_data/arena_1/openfield/", doc["prefix"])

fake2.objects["experiment_data/arena_1/openfield/KK3/s1/manifest.json"] = {
    "body": b"{}", "meta": {}, "content_type": "application/json"}
check("one object under the pair is enough",
      known("arena_1", "openfield")["exists"] is True)
check("a different arena is still unknown",
      known("arena_2", "openfield")["exists"] is False)

# The trailing slash earns its keep here: without it `openfield` would match
# `openfield_v2` and a typo that drops the tail would look like a real pair.
fake2.objects["experiment_data/arena_1/openfield_v2/KK3/s1/manifest.json"] = {
    "body": b"{}", "meta": {}, "content_type": "application/json"}
check("a longer protocol name does not answer for a shorter one",
      known("arena_1", "openfiel")["exists"] is False)
check("...and the longer one answers for itself",
      known("arena_1", "openfield_v2")["exists"] is True)

# An id that cannot be a key: not this route's refusal to make. PUT /identity
# says it better, so the caller is let through to be refused properly there.
doc = known("arena_1", "../etc")
check("an unusable id is not checked, with the reason",
      doc["checked"] is False and doc["reason"], str(doc))
doc = known("", "openfield")
check("a blank id likewise", doc["checked"] is False, str(doc))

# S3 itself refusing. Fails open, for the same reason as the missing store.
fake2.fail_on[("list", None)] = RuntimeError("AccessDenied")
doc = known("arena_1", "openfield")
check("an S3 error is reported, not raised",
      doc["checked"] is False and "AccessDenied" in doc["reason"], str(doc))
fake2.fail_on.clear()

state.publisher = _saved

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
sys.exit(1 if FAILED else 0)
