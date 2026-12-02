"""Stage 4: upload, verification, catalog, publication.

Runs against an in-memory S3 double rather than a bucket, because every
interesting case here is a failure the real provider will not produce on
demand: a key already taken, an object that comes back truncated, a crash
between upload and catalog commit, a clock a day behind.

    python tests/test_stage4.py
"""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [REPO, os.path.join(REPO, "shared"),
                os.path.dirname(os.path.abspath(__file__))]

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


from stage4_fixture import (FakeS3, client_error, make_recording,
                            sha256_bytes)


def env(**kw):
    for k, v in kw.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = str(v)


TMP = tempfile.mkdtemp(prefix="stage4-")
os.environ["RECORD_DIR"] = TMP
env(LOAD_RECORDS_TO_S3="0", RECORDER_ID="rig-a", S3_BUCKET="test-bucket",
    S3_PREFIX=None, S3_VERIFY_DOWNLOAD="1", RECORD_RETENTION_HOURS="0")

from recorder import catalog as cat                                # noqa: E402
from s3_routines import publish as pub                                # noqa: E402
from s3_routines import s3_store                                      # noqa: E402
from s3_routines.s3_store import KeyCollision, ObjectStore, S3ConfigError  # noqa: E402


def fresh(name):
    """A private record root + catalog per scenario."""
    root = os.path.join(TMP, name)
    os.makedirs(root, exist_ok=True)
    return root, cat.Catalog(url="sqlite:///" + os.path.join(root, "cat.sqlite"))


def store_for(fake, prefix=""):
    return ObjectStore("test-bucket", client=fake, prefix=prefix,
                       log=lambda m: None)


# ==========================================================================
section("1. local only: LOAD_RECORDS_TO_S3=0 is a destination, not a failure")
root, catalog = fresh("local")
rec_dir, doc = make_recording(root)
report = pub.publish_recording(rec_dir, catalog=catalog, store=None,
                              log=lambda m: None)
check("published", report["published"], str(report["errors"]))
check("archive_status is LOCAL_ONLY", report["archive_status"] == cat.LOCAL_ONLY,
      report["archive_status"])
check("nothing was uploaded", report["uploaded"] == 0)
rows = cat.list_recordings(catalog, limit=10)
check("one recording in the catalog", len(rows) == 1, str(len(rows)))
check("origin is local", rows[0]["origin"] == "local")
check("LOCAL_ONLY is not PENDING", rows[0]["archive_status"] != cat.PENDING,
      "'pending' would claim an upload is on its way")
detail = cat.recording_detail(catalog, report and rows[0]["recording_pk"])
check("objects are indexed, manifest included",
      len(detail["objects"]) == 7, str(len(detail["objects"])))
check("parts are indexed", len(detail["parts"]) == 2)
check("a local-only object has no bucket",
      all(o["bucket"] is None for o in detail["objects"]))

again = pub.publish_recording(rec_dir, catalog=catalog, store=None, log=lambda m: None)
check("re-publishing is a no-op", again["published"])
check("still one recording", len(cat.list_recordings(catalog, limit=10)) == 1)
catalog.dispose()

# ==========================================================================
section("2. upload: every object, verified by download, manifest last")
root, catalog = fresh("upload")
rec_dir, doc = make_recording(root)
fake = FakeS3()
store = store_for(fake)
report = pub.publish_recording(rec_dir, catalog=catalog, store=store,
                              recorder_id="rig-a", log=lambda m: None)
check("published", report["published"], str(report["errors"]))
check("archive_status COMPLETE", report["archive_status"] == cat.COMPLETE,
      report["archive_status"])
check("7 objects uploaded (6 + manifest)", report["uploaded"] == 7,
      str(report["uploaded"]))
mkey = pub.manifest_key(doc)
check("manifest is in the bucket", mkey in fake.objects)
others = [o["object_key"] for o in doc["objects"]]
check("the manifest was uploaded LAST",
      fake.order_of(mkey) > max(fake.order_of(k) for k in others),
      "it names the other objects; uploading it first promises what is not yet true")
ptr = [k for k in fake.keys() if k.startswith(pub.POINTER_PREFIX)]
check("exactly one publication pointer", len(ptr) == 1, str(ptr))
check("the pointer was written after the manifest",
      fake.order_of(ptr[0]) > fake.order_of(mkey),
      "its presence is what makes the recording visible to other machines")
pdoc = json.loads(fake.objects[ptr[0]]["body"].decode())
check("the pointer names the manifest", pdoc["manifest"]["key"] == mkey)
check("the pointer names the rig", pdoc["recorder_id"] == "rig-a")
check("the pointer carries the terminal status",
      pdoc["archive_status"] == cat.COMPLETE and pdoc["complete"] is True)

check("video content type is video/mp4",
      all(fake.objects[k]["content_type"] == "video/mp4"
          for k in fake.keys() if k.endswith(".mp4")))
check("the manifest is application/json",
      fake.objects[mkey]["content_type"] == "application/json")
check("every object was streamed back and hashed",
      all(("get", k) in fake.calls for k in others),
      "this provider has no native checksum - a download IS the verification")
detail = cat.recording_detail(catalog, cat.find_recording(catalog, doc["experiment"]["experiment_id"]))
check("objects are CATALOGED", all(o["state"] == cat.CATALOGED
                                   for o in detail["objects"]), str(detail["objects"][0]))
check("the sha256 recorded is the one in the bucket",
      all(fake.objects[o["key"]]["meta"]["sha256"] == o["sha256"]
          for o in detail["objects"]))
catalog.dispose()

# ==========================================================================
section("3. idempotency: re-running publishes nothing twice")
before_calls = len([c for c in fake.calls if c[0] == "upload"])
report2 = pub.publish_recording(rec_dir, store=store, recorder_id="rig-a",
                               log=lambda m: None)
after_calls = len([c for c in fake.calls if c[0] == "upload"])
check("no object was uploaded a second time", after_calls == before_calls,
      f"{before_calls} -> {after_calls}")
check("still published", report2["published"])
check("one pointer, not two",
      len([k for k in fake.keys() if k.startswith(pub.POINTER_PREFIX)]) == 1)

# ==========================================================================
section("4. crash between upload and catalog commit")
root, catalog = fresh("crash")
rec_dir, doc = make_recording(root)
fake = FakeS3()
store = store_for(fake)

# die partway through, after some objects are already in the bucket
state = {"n": 0}
def die_after_two():
    state["n"] += 1
    return RuntimeError("process died") if state["n"] > 2 else None
fake.fail_on[("upload", None)] = die_after_two
r = pub.publish_recording(rec_dir, catalog=catalog, store=store,
                         recorder_id="rig-a", log=lambda m: None)
check("publication did not claim success", not r["published"])
check("it left the recording PENDING, not FAILED",
      cat.list_recordings(catalog, limit=5, published_only=False)[0]["archive_status"]
      == cat.PENDING, "a transient failure must be retryable")
uploaded_before = set(fake.objects)
check("some objects did reach the bucket", len(uploaded_before) >= 2,
      str(len(uploaded_before)))
check("no pointer was written",
      not [k for k in fake.keys() if k.startswith(pub.POINTER_PREFIX)],
      "a half-uploaded recording must stay invisible to the other machines")

fake.fail_on.clear()
r2 = pub.publish_recording(rec_dir, catalog=catalog, store=store,
                          recorder_id="rig-a", log=lambda m: None)
check("the retry completed it", r2["published"], str(r2["errors"]))
check("it recognised its own earlier work", r2["already_present"] >= 1,
      f"{r2['already_present']} already present, {r2['uploaded']} uploaded")
check("exactly one recording identity", len(cat.list_recordings(catalog, limit=9)) == 1)
ids = [o["key"] for o in cat.recording_detail(
    catalog, cat.find_recording(catalog, doc["experiment"]["experiment_id"]))["objects"]]
check("no duplicate object rows", len(ids) == len(set(ids)) == 7, str(len(ids)))
catalog.dispose()

# ==========================================================================
section("5. a corrupted remote object fails publication visibly")
root, catalog = fresh("corrupt")
rec_dir, doc = make_recording(root)
fake = FakeS3()
store = store_for(fake)

real_upload = fake.upload_file
def truncating_upload(Filename, Bucket, Key, ExtraArgs=None, Config=None):
    real_upload(Filename, Bucket, Key, ExtraArgs=ExtraArgs, Config=Config)
    if Key.endswith(".mp4"):
        fake.objects[Key]["body"] = fake.objects[Key]["body"][:-10]   # truncate
fake.upload_file = truncating_upload
r = pub.publish_recording(rec_dir, catalog=catalog, store=store,
                         recorder_id="rig-a", log=lambda m: None)
check("publication refused", not r["published"])
check("the failure names the object", any(".mp4" in e for e in r["errors"]),
      str(r["errors"][:1]))
check("it is reported as a length mismatch, not as success",
      any("bytes" in e for e in r["errors"]), str(r["errors"][:1]))
check("no pointer", not [k for k in fake.keys() if k.startswith(pub.POINTER_PREFIX)])
check("not published", not cat.list_recordings(catalog, limit=5,
                                              published_only=True))
catalog.dispose()

# ==========================================================================
section("6. a key that already holds different bytes is never overwritten")
root, catalog = fresh("collide")
rec_dir, doc = make_recording(root, recording="recording_00001_2026.09.15_10.00")
fake = FakeS3()
store = store_for(fake)
# rig-b got there first with the same name and different content
victim = [o for o in doc["objects"] if o["kind"] == "frames"][0]
fake.objects[victim["object_key"]] = {
    "body": b"someone else's experiment", "content_type": "application/x-parquet",
    "meta": {"sha256": sha256_bytes(b"someone else's experiment")}}
raised = None
try:
    pub.publish_recording(rec_dir, catalog=catalog, store=store,
                         recorder_id="rig-a", log=lambda m: None)
except KeyCollision as e:
    raised = e
check("KeyCollision was raised", raised is not None)
check("the existing object is untouched",
      fake.objects[victim["object_key"]]["body"] == b"someone else's experiment",
      "an archive where publishing can silently replace bytes is not provenance")
check("the message says what to do",
      raised and "RECORDER_ID" in str(raised) and "S3_PREFIX" in str(raised),
      str(raised)[:90])
check("the recording is parked FAILED",
      cat.list_recordings(catalog, limit=5, published_only=False)[0]["archive_status"]
      == cat.FAILED)

# the same bytes at the same key is NOT a collision - that is a retry
root2, catalog2 = fresh("collide-ok")
rev_dir2, doc2 = make_recording(root2)
fake2 = FakeS3()
store2 = store_for(fake2)
same = [o for o in doc2["objects"] if o["kind"] == "frames"][0]
with open(os.path.join(rev_dir2, same["local_path"].replace("/", os.sep)), "rb") as f:
    body = f.read()
fake2.objects[same["object_key"]] = {"body": body, "content_type": "x",
                                     "meta": {"sha256": same["sha256"]}}
r = pub.publish_recording(rev_dir2, catalog=catalog2, store=store2,
                         recorder_id="rig-a", log=lambda m: None)
check("our own bytes at the key are adopted, not refused", r["published"],
      str(r["errors"]))
check("and counted as already present", r["already_present"] == 1,
      str(r["already_present"]))
catalog.dispose()
catalog2.dispose()

# ==========================================================================
section("7. an object with no hash metadata is settled by its bytes")
root, catalog = fresh("nometa")
rec_dir, doc = make_recording(root)
fake = FakeS3()
store = store_for(fake)
obj = [o for o in doc["objects"] if o["kind"] == "keypoints"][0]
with open(os.path.join(rec_dir, obj["local_path"].replace("/", os.sep)), "rb") as f:
    good = f.read()
fake.objects[obj["object_key"]] = {"body": good, "content_type": "x", "meta": {}}
r = pub.publish_recording(rec_dir, catalog=catalog, store=store,
                         recorder_id="rig-a", log=lambda m: None)
check("identical bytes with no metadata are adopted", r["published"], str(r["errors"]))

root, catalog3 = fresh("nometa-bad")
rec_dir, doc = make_recording(root)
fake = FakeS3()
store = store_for(fake)
obj = [o for o in doc["objects"] if o["kind"] == "keypoints"][0]
fake.objects[obj["object_key"]] = {"body": b"x" * obj["size_bytes"],
                                   "content_type": "x", "meta": {}}
raised = None
try:
    pub.publish_recording(rec_dir, catalog=catalog3, store=store,
                         recorder_id="rig-a", log=lambda m: None)
except KeyCollision as e:
    raised = e
check("same length, different bytes is still a collision", raised is not None,
      "a length match is an identity check, never integrity")
catalog.dispose()
catalog3.dispose()

# ==========================================================================
section("8. auth errors are prominent, not a hot retry loop")
root, catalog = fresh("auth")
rec_dir, doc = make_recording(root)
fake = FakeS3()
store = ObjectStore("test-bucket", client=fake, log=lambda m: None, max_attempts=5)
fake.fail_on[("head", None)] = lambda: client_error("InvalidAccessKeyId", 403,
                                                    "HeadObject")
t0 = time.monotonic()
raised = None
try:
    pub.publish_recording(rec_dir, catalog=catalog, store=store,
                         recorder_id="rig-a", log=lambda m: None)
except S3ConfigError as e:
    raised = e
elapsed = time.monotonic() - t0
check("S3ConfigError was raised", raised is not None, str(raised)[:60])
check("it was NOT retried with backoff", elapsed < 1.0, f"{elapsed:.2f}s")
heads = len([c for c in fake.calls if c[0] == "head"])
check("at most one failed request per in-flight worker", heads <= 2, str(heads))
check("NOT one per object in the recording", heads < 6, str(heads))
check("the recording is FAILED with the reason",
      cat.list_recordings(catalog, limit=3, published_only=False)[0]["last_error"],
      "so the operator sees it instead of watching a retry storm")

# a transient error IS retried
fake2 = FakeS3()
store2 = ObjectStore("test-bucket", client=fake2, log=lambda m: None, max_attempts=3)
tries = {"n": 0}
def flaky():
    tries["n"] += 1
    return client_error("InternalError", 500, "HeadObject") if tries["n"] < 3 else None
fake2.fail_on[("head", None)] = flaky
head = store2.head("some/key")
check("a 500 is retried and then succeeds", tries["n"] == 3 and head is None,
      f"{tries['n']} attempts")
catalog.dispose()

# ==========================================================================
section("9. RECORDER_ID is required to publish, not to record")
root, catalog = fresh("norid")
rec_dir, doc = make_recording(root, recorder_id=None)
fake = FakeS3()
raised = None
saved = os.environ.pop("RECORDER_ID", None)
try:
    pub.publish_recording(rec_dir, catalog=catalog, store=store_for(fake),
                         log=lambda m: None)
except pub.PublishError as e:
    raised = e
check("publishing without a rig id is refused", raised is not None)
check("the message says what to set", raised and "RECORDER_ID" in str(raised))
local = pub.publish_recording(rec_dir, catalog=catalog, store=None,
                             log=lambda m: None)
check("but recording locally does not need one", local["published"],
      "three rigs share a bucket; one rig shares nothing")
if saved:
    os.environ["RECORDER_ID"] = saved
catalog.dispose()

# ==========================================================================
section("10. publication validates coverage, not just upload success")
root, catalog = fresh("validate")
# a hole in the part sequence that the manifest never declared
rec_dir, doc = make_recording(root, n_parts=3)
doc["parts"] = [p for p in doc["parts"] if p["part_index"] != 1]
doc["chunks"] = [c for c in doc["chunks"] if c["part_index"] != 1]
res = cat.ingest_manifest(catalog, doc, recorder_id="rig-a", origin=cat.LOCAL)
raised = None
try:
    cat.validate_for_publication(catalog, res["recording_pk"], doc,
                                 require_remote=False)
except cat.PublicationError as e:
    raised = e
check("an undeclared missing part refuses publication", raised is not None,
      str(raised)[:80])
check("the message names the index", raised and "[1]" in str(raised), str(raised)[:80])

# the same hole, declared as a gap, is publishable as INCOMPLETE
doc["gaps"]["parts_failed"] = [1]
status = cat.validate_for_publication(catalog, res["recording_pk"], doc,
                                      require_remote=False)
check("a declared gap is accepted", status in (cat.COMPLETE, cat.INCOMPLETE),
      status)

# too few keypoint rows
root, catalog2 = fresh("validate2")
rec_dir, doc = make_recording(root, n_parts=1, keypoint_rows={0: 100})
res = cat.ingest_manifest(catalog2, doc, recorder_id="rig-a", origin=cat.LOCAL)
raised = None
try:
    cat.validate_for_publication(catalog2, res["recording_pk"], doc,
                                 require_remote=False)
except cat.PublicationError as e:
    raised = e
check("fewer keypoint rows than frames is refused", raised is not None,
      str(raised)[:100])
check("the reason is stated in full",
      raised and "every frame gets a row" in str(raised), str(raised)[:110])

# an interrupted recording is publishable, and never COMPLETE
root, catalog3 = fresh("validate3")
rec_dir, doc = make_recording(root, n_parts=1, complete=False,
                             capture_status="INTERRUPTED")
res = cat.ingest_manifest(catalog3, doc, recorder_id="rig-a", origin=cat.LOCAL)
status = cat.validate_for_publication(catalog3, res["recording_pk"], doc,
                                      require_remote=False)
check("an interrupted recording publishes as INCOMPLETE", status == cat.INCOMPLETE,
      status)
for c in (catalog, catalog2, catalog3):
    c.dispose()

# ==========================================================================
section("11. multi-machine: B learns about A's experiment, twice is free")
bucket = FakeS3()
root_a, cat_a = fresh("rig-a")
rec_a, doc_a = make_recording(root_a, experiment="experiment_shared",
                             recording="recording_00001_2026.09.15_11.00",
                             recorder_id="rig-a")
pub.publish_recording(rec_a, catalog=cat_a, store=store_for(bucket),
                     recorder_id="rig-a", log=lambda m: None)

root_b, cat_b = fresh("rig-b")
env(RECORDER_ID="rig-b", LOAD_RECORDS_TO_S3="1")
summary = pub.sync_catalog(catalog=cat_b, store=store_for(bucket),
                           log=lambda m: None)
check("B ingested A's recording", summary["ingested"] == 1, str(summary))
rows = cat.list_recordings(cat_b, limit=5)
# experiment_id is the SESSION now - rig-a's session, learned from its manifest
check("B lists it", len(rows) == 1
      and rows[0]["experiment_id"] == doc_a["identity"]["experiment_id"],
      str(rows[0].get("experiment_id")))
check("origin is synced", rows[0]["origin"] == "synced",
      "B never had the bytes; it learned this from a manifest")
check("recorded by rig-a", rows[0]["recorder_id"] == "rig-a")
check("and it is published/viewable", rows[0]["published"]
      and rows[0]["archive_status"] == cat.COMPLETE)
detail = cat.recording_detail(cat_b, rows[0]["recording_pk"])
check("B can find the objects in the bucket",
      all(o["bucket"] == "test-bucket" for o in detail["objects"]),
      "so it can fetch them without asking A")

summary2 = pub.sync_catalog(catalog=cat_b, store=store_for(bucket), log=lambda m: None)
check("running sync-catalog again changes nothing",
      summary2["ingested"] == 0 and summary2["known"] == 1, str(summary2))
check("still one recording", len(cat.list_recordings(cat_b, limit=9)) == 1)

# a recording that is still uploading must NOT appear on B
rev_a2, doc_a2 = make_recording(root_a, experiment="experiment_shared",
                               recording="recording_00002_2026.09.15_12.00",
                               recorder_id="rig-a")
bucket.fail_on[("upload", None)] = lambda: RuntimeError("link down")
pub.publish_recording(rev_a2, catalog=cat_a, store=store_for(bucket),
                     recorder_id="rig-a", log=lambda m: None)
bucket.fail_on.clear()
summary3 = pub.sync_catalog(catalog=cat_b, store=store_for(bucket), log=lambda m: None)
check("an unpublished recording is invisible to B", summary3["ingested"] == 0,
      "no pointer, no visibility - that is the whole contract")
check("B still sees exactly one", len(cat.list_recordings(cat_b, limit=9)) == 1)

# ==========================================================================
section("12. clock skew: a rig a day behind is still picked up")
env(RECORDER_ID="rig-c")
root_c, cat_c = fresh("rig-c")
# a day behind the recording B already ingested (the fixture's fixed start),
# not behind today: measured from now, it stops being "before" once the
# calendar passes the fixture date
yesterday = datetime(2026, 9, 15, 10, 0, 0, tzinfo=timezone.utc) - timedelta(days=1)
rec_c, doc_c = make_recording(root_c, experiment="experiment_shared",
                             recording="recording_00001_2026.09.15_09.00",
                             recorder_id="rig-c", started=yesterday)
pub.publish_recording(rec_c, catalog=cat_c, store=store_for(bucket),
                     recorder_id="rig-c", log=lambda m: None)
pointers = sorted(k for k in bucket.keys() if k.startswith(pub.POINTER_PREFIX))
check("rig-c's pointer sorts BEFORE the one B already ingested",
      pointers[0].startswith(pub.POINTER_PREFIX + yesterday.strftime("%Y%m%d")),
      pointers[0][len(pub.POINTER_PREFIX):][:20])
env(RECORDER_ID="rig-b")
summary4 = pub.sync_catalog(catalog=cat_b, store=store_for(bucket), log=lambda m: None)
check("a full prefix listing still finds it", summary4["ingested"] == 1,
      "StartAfter would have skipped it permanently, and silently")
check("B now has both", len(cat.list_recordings(cat_b, limit=9)) == 2)
check("two rigs, one experiment, two recordings",
      len({r["recorder_id"] for r in cat.list_recordings(cat_b, limit=9)}) == 2)

# ==========================================================================
section("13. a broken pointer is skipped, never fatal")
bucket.objects[pub.POINTER_PREFIX + "20260101T000000Z-rig-x-bad.json"] = {
    "body": b"{not json", "content_type": "application/json", "meta": {}}
bucket.objects[pub.POINTER_PREFIX + "20260101T000001Z-rig-x-missing.json"] = {
    "body": json.dumps({"recorder_id": "rig-x", "experiment_id": "experiment_x",
                        "recording_id": "recording_00001_2026.01.01_00.00",
                        "manifest": {"key": "nowhere.json"}}).encode(),
    "content_type": "application/json", "meta": {}}
summary5 = pub.sync_catalog(catalog=cat_b, store=store_for(bucket), log=lambda m: None)
check("the sync completed", isinstance(summary5, dict))
check("both bad pointers were reported", len(summary5["errors"]) == 2,
      str(summary5["errors"]))
check("the good ones were still counted", summary5["known"] == 2,
      str(summary5["known"]))
for c in (cat_a, cat_b, cat_c):
    c.dispose()

# ==========================================================================
section("14. rebuild-catalog recovers a recording from its manifest alone")
root, catalog = fresh("rebuild")
rec_dir, doc = make_recording(root)
res = pub.rebuild_catalog(rec_dir, catalog=catalog, log=lambda m: None)
check("ingested from the directory", res["objects"] == 6, str(res["objects"]))
rows = cat.list_recordings(catalog, limit=5, published_only=False)
check("the recording is there", len(rows) == 1)
check("it knows which rig", rows[0]["recorder_id"] == "rig-a",
      "read out of the manifest, not guessed from the environment")
res2 = pub.rebuild_catalog(os.path.join(rec_dir, "manifest.json"),
                           catalog=catalog, log=lambda m: None)
check("re-running produces the same identity",
      res2["recording_pk"] == res["recording_pk"])
check("and no duplicate", len(cat.list_recordings(catalog, limit=5,
                                                 published_only=False)) == 1)
catalog.dispose()

# ==========================================================================
section("15. sync drains the backlog after an outage")
root, catalog = fresh("backlog")
fake = FakeS3()
# Distinct start times, because the publication pointer is named by the second
# a recording started and three recordings in ONE session would otherwise all
# want the same pointer - which write_pointer refuses rather than overwrites.
for i in (1, 2, 3):
    make_recording(root, recording=f"recording_{i:05d}_2026.09.15_1{i}.00",
                   started=datetime(2026, 9, 15, 10 + i, 0, 0, tzinfo=timezone.utc))
pending = pub.pending_recordings(root, catalog)
check("three recordings are owed", len(pending) == 3, str(len(pending)))
reports = pub.sync(root, catalog=catalog, store=store_for(fake),
                   log=lambda m: None)
check("all three published", sum(1 for r in reports if r["published"]) == 3,
      str([r.get("archive_status") for r in reports]))
check("nothing is owed now", len(pub.pending_recordings(root, catalog)) == 0)
reports2 = pub.sync(root, catalog=catalog, store=store_for(fake), log=lambda m: None)
check("a second sync does nothing", reports2 == [], str(reports2))
check("three pointers, one per recording",
      len([k for k in fake.keys() if k.startswith(pub.POINTER_PREFIX)]) == 3)
catalog.dispose()

# ==========================================================================
section("16. the local files are checked before they are uploaded")
root, catalog = fresh("tamper")
rec_dir, doc = make_recording(root)
victim = [o for o in doc["objects"] if o["kind"] == "video"][0]
path = os.path.join(rec_dir, victim["local_path"].replace("/", os.sep))
with open(path, "ab") as f:
    f.write(b"extra")
fake = FakeS3()
r = pub.publish_recording(rec_dir, catalog=catalog, store=store_for(fake),
                         recorder_id="rig-a", log=lambda m: None)
check("publication did not go ahead", not r["published"])
check("the length mismatch is named",
      any("bytes on disk" in e for e in r["errors"]), str(r["errors"][:1]))
check("the tampered object never reached the bucket",
      victim["object_key"] not in fake.objects,
      "the manifest is immutable; bytes it does not describe are not archivable")
catalog.dispose()

# ==========================================================================
section("17. retention: local bytes are kept until asked for twice")
root, catalog = fresh("gc")
rec_dir, doc = make_recording(root)
fake = FakeS3()
pub.publish_recording(rec_dir, catalog=catalog, store=store_for(fake),
                     recorder_id="rig-a", log=lambda m: None)
check("nothing is eligible by default", pub.gc_candidates(catalog) == [],
      "RECORD_RETENTION_HOURS=0 means keep it forever")
time.sleep(0.5)
cands = pub.gc_candidates(catalog, retention_hours=0.0001)
check("a published recording past its grace is eligible", len(cands) == 1,
      str(cands))
dry = pub.gc(catalog, retention_hours=0.0001, apply=False, log=lambda m: None)
check("a dry run frees nothing", dry["bytes"] > 0 and not dry["applied"])
still = os.path.join(rec_dir, doc["objects"][0]["local_path"].replace("/", os.sep))
check("the file is still there after a dry run", os.path.exists(still))
done = pub.gc(catalog, retention_hours=0.0001, apply=True, log=lambda m: None)
check("apply deletes", done["applied"] and not os.path.exists(still))
check("the manifest survives", os.path.exists(os.path.join(rec_dir, "manifest.json")),
      "it is what verify and rebuild-catalog read")
check("the journal path is untouched by gc",
      "journal" not in json.dumps(done, default=str))
catalog.dispose()

# ==========================================================================
section("18. the publisher thread: queued work, and a fatal that stops it")
root, catalog = fresh("worker")
fake = FakeS3()
rec_dir, doc = make_recording(root)
p = pub.BackgroundPublisher(root=root, catalog=catalog, store=store_for(fake),
                            log=lambda m: None).start()
p.submit(rec_dir)
for _ in range(100):
    if p.status()["queued"] == 0 and p.last is not None:
        break
    time.sleep(0.05)
check("the worker published it", p.last and p.last.get("published"), str(p.last))
p.stop()

root, catalog2 = fresh("worker-fatal")
fake = FakeS3()
fake.fail_on[("head", None)] = lambda: client_error("SignatureDoesNotMatch", 403)
rec_dir, doc = make_recording(root)
p = pub.BackgroundPublisher(root=root, catalog=catalog2, store=store_for(fake),
                            log=lambda m: None).start()
p.submit(rec_dir)
for _ in range(100):
    if p.status()["fatal"]:
        break
    time.sleep(0.05)
check("a credentials failure stops the publisher", p.status()["fatal"],
      "retrying a wrong key faster does not make it righter")
check("and says so", "SignatureDoesNotMatch" in str(p.status()["fatal"]))
p.stop()
catalog.dispose()
catalog2.dispose()

# ==========================================================================
section("19. locking: one claimant per recording")
root, catalog = fresh("lock")
rec_dir, doc = make_recording(root)
held = None
with pub.RecordingLock(rec_dir):
    r = pub.publish_recording(rec_dir, catalog=catalog, store=None,
                             log=lambda m: None)
    held = r
check("a second publisher backs off", not held["published"], str(held))
check("it says why", any("another publisher" in e for e in held["errors"]),
      str(held["errors"]))
check("the lock file is gone afterwards",
      not os.path.exists(os.path.join(rec_dir, pub.LOCK_NAME)))
r = pub.publish_recording(rec_dir, catalog=catalog, store=None, log=lambda m: None)
check("and the recording publishes once the lock is free", r["published"])
catalog.dispose()

# ==========================================================================
section("20. keys, prefixes and multipart")
fake = FakeS3()
store = store_for(fake, prefix="rigs/lab1")
check("the prefix is applied", store.key_for("experiments/x/y") ==
      "rigs/lab1/experiments/x/y")
root, catalog = fresh("prefix")
rec_dir, doc = make_recording(root)
pub.publish_recording(rec_dir, catalog=catalog, store=store, recorder_id="rig-a",
                     log=lambda m: None)
check("every key landed under the prefix",
      all(k.startswith("rigs/lab1/") for k in fake.keys()), str(fake.keys()[:1]))
check("the manifest key in the catalog stays relative",
      all(not o["key"].startswith("rigs/") for o in cat.recording_detail(
          catalog, cat.find_recording(catalog, doc["experiment"]["experiment_id"])
      )["objects"]),
      "so the same manifest can be read from a bucket parked anywhere")

# list_names: one level of folder names, which is the whole of how the gui
# learns which arenas and protocols exist. The delimiter is the point - the
# undelimited list_keys over experiment_data/ would return every object the
# archive holds to answer a question about a dropdown.
named = FakeS3()
for key in ("experiment_data/open_field/angle_navigation/KK3/s1/manifest.json",
            "experiment_data/open_field/angle_navigation/"
            "protocol_metadata.json",
            "experiment_data/open_field/foraging/protocol_metadata.json",
            "experiment_data/t_maze/alternation/protocol_metadata.json",
            "experiment_data/stray.txt"):
    named.put_object(Bucket="b", Key=key, Body=b"{}")
level = ObjectStore("b", client=named, log=lambda m: None)
check("list_names gives the arenas, one level down",
      level.list_names("experiment_data/") == ["open_field", "t_maze"],
      str(level.list_names("experiment_data/")))
check("...and the protocols under one of them",
      level.list_names("experiment_data/open_field")
      == ["angle_navigation", "foraging"],
      "a missing trailing slash is added, not asked about")
check("...names, not prefixes - the caller asked about one level",
      all("/" not in n for n in level.list_names("experiment_data/")))
check("...and a loose object at that level is not a folder",
      "stray.txt" not in level.list_names("experiment_data/"))
_lists = [c[1] for c in named.calls if c[0] == "list"]
check("...and every request it made carried the delimiter",
      bool(_lists) and all(p.endswith(" /") for p in _lists), str(_lists[:2]))
prefixed = FakeS3()
prefixed.put_object(Bucket="b",
                    Key="rigs/lab1/experiment_data/open_field/p/x.json",
                    Body=b"{}")
check("a bucket parked under a prefix answers in relative names",
      ObjectStore("b", client=prefixed, prefix="rigs/lab1",
                  log=lambda m: None).list_names("experiment_data/")
      == ["open_field"])

small = ObjectStore("b", client=FakeS3(), multipart_threshold=1024,
                    log=lambda m: None)
big = ObjectStore("b", client=FakeS3(), multipart_threshold=10 ** 9,
                  log=lambda m: None)
root, c2 = fresh("mp")
rec_dir, doc = make_recording(root, n_parts=1, video_bytes=4096)
pub.publish_recording(rec_dir, catalog=c2, store=small, recorder_id="rig-a",
                     log=lambda m: None)
check("a 4 kB object above a 1 kB threshold goes multipart",
      any(k.endswith(".mp4") for k in small._client.multipart_keys),
      str(small._client.multipart_keys))
root, c3 = fresh("mp2")
rec_dir, doc = make_recording(root, n_parts=1, video_bytes=4096)
pub.publish_recording(rec_dir, catalog=c3, store=big, recorder_id="rig-a",
                     log=lambda m: None)
check("below the threshold it does not", not big._client.multipart_keys,
      "multipart only above a configurable threshold (S5)")
for c in (catalog, c2, c3):
    c.dispose()

# ==========================================================================
section("21. the catalog is a derived index: delete it and rebuild")
root, catalog = fresh("derive")
rec_dir, doc = make_recording(root)
fake = FakeS3()
pub.publish_recording(rec_dir, catalog=catalog, store=store_for(fake),
                     recorder_id="rig-a", log=lambda m: None)
before = cat.recording_detail(catalog, cat.find_recording(
    catalog, doc["experiment"]["experiment_id"]))
catalog.dispose()
os.unlink(os.path.join(root, "cat.sqlite"))
for suffix in ("-wal", "-shm"):
    if os.path.exists(os.path.join(root, "cat.sqlite" + suffix)):
        os.unlink(os.path.join(root, "cat.sqlite" + suffix))
catalog = cat.Catalog(url="sqlite:///" + os.path.join(root, "cat.sqlite"))
pub.rebuild_catalog(rec_dir, catalog=catalog, log=lambda m: None)
after = cat.recording_detail(catalog, cat.find_recording(
    catalog, doc["experiment"]["experiment_id"]))
check("the same recording id comes back",
      cat.find_recording(catalog, doc["experiment"]["experiment_id"]) is not None)
check("with the same objects",
      sorted(o["key"] for o in after["objects"]) ==
      sorted(o["key"] for o in before["objects"]))
check("identity is derived from the manifest, not generated",
      after["recording_id"] == before["recording_id"])
catalog.dispose()

# ==========================================================================
section("22. capture status and archive status stay on separate axes")
root, catalog = fresh("axes")
rec_dir, doc = make_recording(root, complete=False, capture_status="INTERRUPTED")
fake = FakeS3()
r = pub.publish_recording(rec_dir, catalog=catalog, store=store_for(fake),
                         recorder_id="rig-a", log=lambda m: None)
row = cat.list_recordings(catalog, limit=3)[0]
check("capture says INTERRUPTED", row["capture_status"] == "INTERRUPTED")
check("archive says INCOMPLETE", row["archive_status"] == cat.INCOMPLETE)
check("published, and honestly labelled", row["published"] and not row["complete"],
      "an interrupted run with real data is worth publishing, never as COMPLETE")
check("it is still viewable", row["archive_status"] in cat.VIEWABLE)
catalog.dispose()

# ==========================================================================
section("23. nullable-unique trap: local-only objects still cannot duplicate")
root, catalog = fresh("nullable")
rec_dir, doc = make_recording(root)
pub.publish_recording(rec_dir, catalog=catalog, store=None, log=lambda m: None)
pub.publish_recording(rec_dir, catalog=catalog, store=None, log=lambda m: None)
detail = cat.recording_detail(catalog, cat.find_recording(
    catalog, doc["experiment"]["experiment_id"]))
paths = [o["key"] for o in detail["objects"]]
check("seven objects, not fourteen", len(paths) == 7, str(len(paths)))
check("every bucket is NULL", all(o["bucket"] is None for o in detail["objects"]),
      "which is exactly when UNIQUE(bucket, key) stops protecting anything")
catalog.dispose()


# ==========================================================================
section("24. the upload switch: the operator decides, per run")
# The S3 client is built at startup from the credentials in .env; whether to
# USE it is state.runtime["upload_to_s3"], which the gui turns on and off while
# the server runs. The publisher asks a `gate` callable immediately before each
# recording, so the two questions stay in the two places that can answer them -
# and a backlog queued while the switch was on stays local if it has since
# gone off.
root, catalog_gate = fresh("gate")
fake = FakeS3()
gate_store = store_for(fake)

switch = {"on": False}
p = pub.BackgroundPublisher(root=root, catalog=catalog_gate, store=gate_store,
                            gate=lambda: switch["on"], log=lambda m: None)
check("a store with the switch off is not uploading", p.uploading is False,
      "the box is unticked; the credentials are beside the point")
switch["on"] = True
check("...and is, the moment it goes on", p.uploading is True,
      "asked fresh each time, not cached at construction")


# Fail closed. A switch that cannot be read is not permission to upload into a
# bucket three rigs share.
def _boom():
    raise RuntimeError("state unreadable")


bad = pub.BackgroundPublisher(root=root, catalog=catalog_gate,
                              store=gate_store, gate=_boom, log=lambda m: None)
check("a gate that raises keeps the recording local", bad.uploading is False)

# No gate at all is the old behaviour: a store means uploading. That is what
# `python -m recorder sync` and every section above rely on.
plain = pub.BackgroundPublisher(root=root, catalog=catalog_gate,
                                store=gate_store, log=lambda m: None)
check("no gate means a store is enough", plain.uploading is True)
check("and no store is never uploading",
      pub.BackgroundPublisher(root=root, catalog=catalog_gate, store=None,
                              gate=lambda: True,
                              log=lambda m: None).uploading is False,
      "there is nothing to upload WITH")

# The switch reaches the real work, not only the status.
switch["on"] = False
before = len(fake.objects)
rec_dir, _doc = make_recording(root)
p.start()
p.submit(rec_dir)
for _ in range(100):
    if p.status()["queued"] == 0 and p.last is not None:
        break
    time.sleep(0.05)
# `published` stays True: the LOCAL_ONLY branch IS a completed publication -
# catalogued, validated, retained - which is the whole point of local-only
# being a destination rather than a failure. What the switch changes is where
# the bytes went.
check("with the switch off the recording is catalogued LOCAL_ONLY",
      bool(p.last) and p.last.get("archive_status") == "LOCAL_ONLY", str(p.last))
check("...with no pointer and nothing uploaded",
      bool(p.last) and p.last.get("pointer") is None
      and p.last.get("uploaded") == 0)
check("...and nothing reached the bucket", len(fake.objects) == before)
p.stop()
catalog_gate.dispose()

print("\nALL PASS" if not FAILED else "\n%d FAILED: %s" % (len(FAILED), FAILED))
try:
    shutil.rmtree(TMP, ignore_errors=True)
except Exception:
    pass
sys.exit(1 if FAILED else 0)
