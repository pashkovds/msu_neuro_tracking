"""A two-rig world for the Stage 5 suites.

    machine A (rig-a) uploads to an in-memory bucket:
        experiment_openfield / recording_00001_2026.09.15_10.00   COMPLETE, 3 parts
        experiment_social    / recording_00001_2026.09.17_09.00   COMPLETE, 2 parts
    machine B (rig-b), whose catalog the tests read, has:
        both of the above, learned by sync-catalog (bucket only, no local bytes)
        experiment_openfield / recording_00001_2026.09.15_10.00   LOCAL_ONLY  <- same id as rig-a's
        experiment_mazes     / recording_00001_2026.09.16_08.00   LOCAL_ONLY, folder deleted
        experiment_mazes     / recording_00002_2026.09.16_09.00   UPLOADING
        experiment_mazes     / recording_00003_2026.09.16_10.00   FAILED

Every recording carries the archive identity (s3_layout.md), because a recording
cannot be started without one. The variety the browse cascade has to get right
is therefore across the ids rather than between two eras of them: two arenas,
two protocols, two rats, one rat with two sessions, and one session recorded by
two different rigs at once.
"""

import os
import shutil
import tempfile
from datetime import datetime, timezone

from stage5_fixture import FakeS3, make_real_recording

# Two sessions of one rat under one protocol, two days apart - so the cascade
# is exercised on a rat that has more than one session, not just on a tree
# where every level happens to have exactly one child.
IDENTITY_A = {"arena_id": "open_field", "protocol_id": "angle_navigation",
              "rat_id": "KK3", "operator_id": "grishenko",
              "experiment_id": "2026_09_15_session_1"}
IDENTITY_A2 = {**IDENTITY_A, "experiment_id": "2026_09_17_session_2"}

# rig-b's mazes: a second arena, protocol and rat, so narrowing the cascade on
# any one level actually excludes something.
IDENTITY_B = {"arena_id": "t_maze", "protocol_id": "maze_learning",
              "rat_id": "KK9", "operator_id": "grishenko",
              "experiment_id": "2026_09_16_session_1"}


def build(tmp=None):
    os.environ.update(LOAD_RECORDS_TO_S3="1", RECORDER_ID="rig-b",
                      S3_BUCKET="test-bucket", S3_VERIFY_DOWNLOAD="1")
    os.environ.pop("S3_PREFIX", None)
    from recorder import catalog as cat
    from s3_routines import publish as pub
    from s3_routines.s3_store import ObjectStore

    tmp = tmp or tempfile.mkdtemp(prefix="stage5-")
    root_a, root_b = os.path.join(tmp, "A"), os.path.join(tmp, "B")
    fake = FakeS3()
    quiet = lambda m: None                                   # noqa: E731
    store = ObjectStore("test-bucket", client=fake, max_attempts=1, log=quiet)

    cat_a = cat.Catalog(record_dir=root_a)
    a1, _ = make_real_recording(root_a, "experiment_openfield", n_parts=3,
                               recorder_id="rig-a", subject="rat-7",
                               identity=dict(IDENTITY_A))
    a2, _ = make_real_recording(root_a, "experiment_social", n_parts=2,
                               recorder_id="rig-a", subject="rat-7",
                               started=datetime(2026, 9, 17, 9, 0, tzinfo=timezone.utc),
                               identity=dict(IDENTITY_A2))
    for d in (a1, a2):
        rep = pub.publish_recording(d, catalog=cat_a, store=store, recorder_id="rig-a",
                                   log=quiet)
        assert rep["archive_status"] == "COMPLETE", rep
    cat_a.dispose()

    cat_b = cat.Catalog(record_dir=root_b)
    # Same session as rig-a's a1, and the same recording id: the catalog keeps
    # them apart by recorder_id, and the browse cascade has to list both under
    # the one session rather than letting the second hide the first.
    b1, _ = make_real_recording(root_b, "experiment_openfield", n_parts=2,
                               recorder_id="rig-b", subject="rat-7",
                               identity=dict(IDENTITY_A))
    pub.publish_recording(b1, catalog=cat_b, store=None, recorder_id="rig-b", log=quiet)
    gone, _ = make_real_recording(
        root_b, "experiment_mazes", recording="recording_00001_2026.09.16_08.00",
        n_parts=1, recorder_id="rig-b", subject="rat-9",
        identity=dict(IDENTITY_B),
        started=datetime(2026, 9, 16, 8, 0, tzinfo=timezone.utc))
    pub.publish_recording(gone, catalog=cat_b, store=None, recorder_id="rig-b",
                         log=quiet)
    shutil.rmtree(gone)
    up, up_doc = make_real_recording(
        root_b, "experiment_mazes", recording="recording_00002_2026.09.16_09.00",
        n_parts=1, recorder_id="rig-b", subject="rat-9",
        identity=dict(IDENTITY_B),
        started=datetime(2026, 9, 16, 9, 0, tzinfo=timezone.utc))
    r = cat.ingest_manifest(cat_b, up_doc, recorder_id="rig-b", local_dir=up,
                            bucket="test-bucket")
    cat.set_recording_status(cat_b, r["recording_pk"], archive_status="UPLOADING")
    bad, bad_doc = make_real_recording(
        root_b, "experiment_mazes", recording="recording_00003_2026.09.16_10.00",
        n_parts=1, recorder_id="rig-b", subject="rat-9",
        identity=dict(IDENTITY_B),
        started=datetime(2026, 9, 16, 10, 0, tzinfo=timezone.utc))
    r = cat.ingest_manifest(cat_b, bad_doc, recorder_id="rig-b", local_dir=bad,
                            bucket="test-bucket")
    cat.set_recording_status(cat_b, r["recording_pk"], archive_status="FAILED",
                            error="InvalidAccessKeyId: the key is wrong")
    summary = pub.sync_catalog(catalog=cat_b, store=store, root=root_b, log=quiet)
    assert summary["ingested"] == 2, summary
    return {"tmp": tmp, "root_a": root_a, "root_b": root_b, "fake": fake,
            "store": store, "catalog": cat_b, "a1": a1, "b1": b1,
            "catalog_path": os.path.join(root_b, "catalog.sqlite")}
