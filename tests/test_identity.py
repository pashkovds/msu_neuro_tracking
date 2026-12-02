"""Archive identity and the session metadata documents (s3_layout.md).

    python tests/test_identity.py

Covers the four registry ids, the session counter, the object keys they
produce, the three metadata documents, and the HTTP surface the registry
service talks to. Needs `fastapi` + `httpx` for section 4; the rest is stdlib.
"""

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "server"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "shared"))

os.environ.setdefault("ARENA_ID", "open_field")
os.environ.setdefault("PROTOCOL_ID", "angle_navigation")
os.environ.setdefault("RAT_ID", "KK3")
os.environ.setdefault("OPERATOR_ID", "grishenko")

FAILURES = []


def check(label, got, want):
    ok = got == want
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        print(f"         got  {got!r}\n         want {want!r}")
        FAILURES.append(label)


def check_true(label, got):
    check(label, bool(got), True)


def raises(label, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except ValueError:
        print(f"[PASS] {label}")
        return
    except Exception as e:                                  # noqa: BLE001
        print(f"[FAIL] {label} - raised {e!r}, wanted ValueError")
        FAILURES.append(label)
        return
    print(f"[FAIL] {label} - no error")
    FAILURES.append(label)


from recorder import identity, layout, metadata            # noqa: E402

CAM = {"width": 1280, "height": 720, "fps": 30}
TRK = {"model_name": "best.pt", "yolo_conf": 0.3, "vis_min": 0.25}
# What arena.manifest_section actually hands the recorder: pixel coordinates
# for every feeder, and the circle in pixels. zone_positions is built from
# these, so a fixture without them would test the empty case by accident.
ARENA4 = {"feeder_radius_px": 40,
          "pixels_per_cm": 9.6,
          "circle_px": {"x": 640.0, "y": 360.0, "r": 330.0},
          "static_keypoints": [{"name": f"feeder_{i}",
                                "x_px": 500.0 + 60 * i,
                                "y_px": 300.0 - 20 * i} for i in (1, 2, 3, 4)]}


# --------------------------------------------------------------- 1. the ids
print("\n1. registry ids")
ids = identity.current()
check("1a env seeds the four ids", ids,
      {"arena_id": "open_field", "protocol_id": "angle_navigation",
       "rat_id": "KK3", "operator_id": "grishenko"})
check("1b prefix", identity.archive_prefix(ids),
      "experiment_data/open_field/angle_navigation/KK3")
check("1c prefix with session", identity.archive_prefix(ids, "2026_10_15_session_1"),
      "experiment_data/open_field/angle_navigation/KK3/2026_10_15_session_1")

# An id becomes a directory name and an object key, so these must never pass.
for bad in ("../etc", "a/b", "a\\b", ".hidden", "", "with space", "x" * 65):
    raises(f"1d refuses {bad!r}", identity.validate, bad, "rat_id")
check("1e accepts the usual shapes",
      [identity.validate(v, "x") for v in ("KK3", "open_field", "rat-1", "v1.2")],
      ["KK3", "open_field", "rat-1", "v1.2"])


# ---------------------------------------------------- 2. the session counter
print("\n2. session counter")
root = tempfile.mkdtemp(prefix="identity_")
try:
    first = identity.resolve(root)
    check("2a first session is _session_1",
          identity.session_number(first["experiment_id"]), 1)
    check("2b it carries the four ids and the prefix",
          (first["rat_id"], first["archive_prefix"].endswith("_session_1")),
          ("KK3", True))
    # A session SPANS recordings: resolving again under the SAME ids reopens
    # the one that is already open rather than claiming another.
    nums = [identity.session_number(identity.resolve(root)["experiment_id"])
            for _ in range(3)]
    check("2c the same ids reopen the same session", nums, [1, 1, 1])

    # The claim is the mkdir, so the directory exists and cannot be handed out
    # twice - the guarantee the counter rests on.
    claimed = identity.local_dir(root, ids, first["experiment_id"])
    check_true("2d the session directory is claimed", os.path.isdir(claimed))

    # Changing any id ends the open session. The cache holds exactly one, so
    # moving to another rat and back claims session_2 rather than reopening 1.
    other = {**ids, "rat_id": "KK9"}
    check("2e a different rat starts at 1",
          identity.session_number(
              identity.resolve(root, other)["experiment_id"]), 1)
    check("2f coming back does NOT reopen the first session",
          identity.session_number(identity.resolve(root, ids)["experiment_id"]), 2)
    check("2g ...and staying there reopens that one",
          identity.session_number(identity.resolve(root, ids)["experiment_id"]), 2)

    check("2h next_session_number does not claim",
          (identity.next_session_number(root, ids),
           identity.next_session_number(root, ids)), (3, 3))
    check("2i claim=False creates nothing and caches nothing",
          identity.session_number(
              identity.resolve(root, ids, claim=False)["experiment_id"]), 3)
    check("2j ...so the open session is still the one that was claimed",
          identity.session_number(identity.resolve(root, ids)["experiment_id"]), 2)

    identity.end_session()
    check("2k end_session makes the next recording claim a new one",
          identity.session_number(identity.resolve(root, ids)["experiment_id"]), 3)

    # ------------------------------------------------------- 3. object keys
    print("\n3. object keys")
    # The recording id IS the directory name and IS the key segment. There is
    # nothing left to translate - `recording_name` existed only to map
    # revision_<n> onto it, and the recording scheme is gone.
    rec = "recording_00007_2026.09.14_12.05"
    check("3a five-digit padding sorts correctly",
          layout.format_recording_id(10, "s") > layout.format_recording_id(2, "s"),
          True)
    check("3b the translation step is gone",
          hasattr(layout, "recording_name"), False)
    key = layout.archive_key(first, rec, "cameras", "cam0", "video",
                                    "vid_00007.mp4")
    check("3c object key follows s3_layout.md", key,
          f"experiment_data/open_field/angle_navigation/KK3/"
          f"{first['experiment_id']}/video_tracking/"
          f"recording_00007_2026.09.14_12.05/cameras/cam0/video/vid_00007.mp4")
    # There is ONE key scheme. The pre-s3_layout.md fallback
    # (`experiments/<eid>/recordings/<rid>/...`) is gone, along with the
    # `key_for` branch that chose between them: a recording cannot start
    # without an identity any more, so arriving here without one is a bug and
    # is raised rather than silently keyed somewhere else.
    _raised = None
    try:
        layout.archive_key(None, rec, "manifest.json")
    except ValueError as e:
        _raised = str(e)
    check("3d no identity is refused, not keyed under an older scheme",
          bool(_raised), True)
    check("3e ...and the message says what is missing",
          _raised and "identity" in _raised, True)
    # Names spelled out rather than built, because a rename sweep must not be
    # able to "fix" this check into asserting that the NEW names are absent.
    check("3f the old scheme is gone entirely",
          [n for n in ("object_key", "key_for", "allocate_" + "revision_id",
                       "format_" + "revision_id", "recording_name",
                       "experiment_id_for", "" + "revision_dir")
           if hasattr(layout, n)], [])
    check("3g the local path is the key, separators aside",
          layout.local_path(root, first, rec, "manifest.json"),
          os.path.join(root, *layout.archive_key(
              first, rec, "manifest.json").split("/")))

    # ---------------------------------------------- 4. metadata documents
    print("\n4. metadata documents")
    mroot = tempfile.mkdtemp(prefix="identity_meta_")
    try:
        mids = identity.resolve(mroot)
        ppath = os.path.join(os.path.dirname(identity.local_dir(mroot, mids)),
                             metadata.PROTOCOL_NAME)
        metadata.write_all(mroot, mids, CAM, TRK,
                           "recording_00001_2026.09.29_10.00", ARENA4)
        check("4a0 recording does not create a protocol file",
              os.path.exists(ppath), False)
        # Simulate a protocol authored by hand before recording.
        with open(ppath, "w", encoding="utf-8") as f:
            json.dump(metadata.protocol_document(mids, CAM, ARENA4), f)
        r1 = metadata.write_all(mroot, mids, CAM, TRK,
                                "recording_00001_2026.09.29_10.00", ARENA4)
        prot = json.load(open(r1["paths"]["protocol"], encoding="utf-8"))
        rat = json.load(open(r1["paths"]["rat"], encoding="utf-8"))
        exp = json.load(open(r1["paths"]["experiment"], encoding="utf-8"))

        check("4a protocol keys", sorted(prot),
              ["arena_id", "camera_params", "description", "environment_params",
               "protocol_id", "services_params", "thresholds"])
        zones = {z["id"]: z for z in prot["environment_params"]["zones"]}
        check("4b a zone per kind of thing, not per thing", sorted(zones),
              ["arena", "feeder", "sound"])
        check("4c the feeder zone is sized by the feeders placed",
              zones["feeder"]["quantity"], 4)
        check("4c2 a point zone for the feeders, a circle for the arena",
              (zones["feeder"]["shape"], zones["arena"]["shape"],
               zones["sound"]["shape"]), ("point", "circle", "external"))
        check("4c3 what each zone is FOR, which is what an analysis groups by",
              (zones["arena"]["entity"], zones["feeder"]["entity"],
               zones["sound"]["entity"]), ("static", "reward", "stimulus"))
        # The two margins point opposite ways and are not interchangeable: the
        # approach disc is outside the feeder, the near-wall band is inside the
        # arena circle (radius MINUS wall_margin_px, as the controller does).
        check("4c4 the arena's margin is inward, the feeder's outward",
              (zones["arena"]["margin_type"], zones["feeder"]["margin_type"]),
              ("concentric_inner", "concentric_outer"))
        check("4c5 every margin_param names a real threshold",
              [z["margin_param"] for z in (zones["arena"], zones["feeder"])
               if z["margin_param"] not in prot["thresholds"]], [])
        check("4c6 and nothing in the authored shape dangles",
              metadata.zone_faults(prot), [])
        check("4c7 the approach zone is the one the server applied",
              prot["thresholds"]["feeder_radius_approach_px"], 40)
        check("4d reward_params is a list, keyed to the zone CLASS",
              [(e["id"], e["reward_type"])
               for e in prot["environment_params"]["reward_params"]],
              [("feeder", None)])
        check("4d2 stimulus_params likewise",
              [e["id"] for e in prot["environment_params"]["stimulus_params"]],
              ["sound"])
        check("4e camera params", prot["camera_params"]["width"], 1280)
        # The scale is measured per session on the picture as it stands, so it
        # is no longer one of the things the protocol fixes.
        check("4e2 pixels_per_cm is NOT in the protocol",
              "pixels_per_cm" in prot["camera_params"], False)

        check("4f rat keys", sorted(rat), ["date_of_birth", "id"])
        check("4g rat id", rat["id"], "KK3")

        check("4h experiment keys", sorted(exp),
              ["arena_id", "experiment_id", "operator", "protocol_id",
               "rat_id", "recordings", "smart_target_selection", "tracking_params", "zone_positions"])
        check("4i operator is the operator id", exp["operator"], "grishenko")
        check("4j the zone TABLE is not duplicated into the session document",
              "zones" in exp or "environment_params" in exp, False)
        # One entry per instance, against the protocol's declared set. The
        # external zone has no place on the picture and so is absent.
        check("4j2 one position per placed instance",
              [e["id"] for e in exp["zone_positions"]],
              ["arena", "feeder_1", "feeder_2", "feeder_3", "feeder_4"])
        check("4j3 a circle carries centre and radius",
              exp["zone_positions"][0],
              {"id": "arena", "center": [640.0, 360.0], "radius": 330.0})
        check("4j4 a point carries centre alone - its extent is the protocol's",
              exp["zone_positions"][1],
              {"id": "feeder_1", "center": [560.0, 280.0]})
        check("4j5 the scale lives with the session that measured it",
              exp["tracking_params"]["pixels_per_cm"], 9.6)
        check("4k the first recording is listed", exp["recordings"],
              ["recording_00001_2026.09.29_10.00"])

        # A session accumulates recordings; the document is rewritten, not
        # replaced, so the earlier ones survive.
        r2 = metadata.write_all(mroot, mids, CAM, TRK,
                                "recording_00002_2026.09.29_10.30", ARENA4)
        check("4l a second recording is appended", r2["recordings"],
              ["recording_00001_2026.09.29_10.00",
               "recording_00002_2026.09.29_10.30"])
        r3 = metadata.write_all(mroot, mids, CAM, TRK,
                                "recording_00002_2026.09.29_10.30", ARENA4)
        check("4m the same recording is not listed twice", r3["recordings"],
              r2["recordings"])
        check("4n nothing drifted while doing that", r3["protocol_mismatch"], [])

        # Nothing on screen declares no furniture rather than an empty one: a
        # `feeder` zone of quantity 0 would claim the protocol has feeders
        # nobody placed, which is the opposite of what happened.
        empty = metadata.protocol_document(mids, CAM, arena=None)
        check("4o nothing placed -> no arena or feeder zone at all",
              sorted(z["id"] for z in empty["environment_params"]["zones"]),
              ["sound"])
        check("4o2 and no positions to report",
              metadata.zone_positions(empty["environment_params"]["zones"],
                                      None), [])

        # ------------------------------------------- the zone helpers, alone
        print("\n4p the zone table's own arithmetic")
        check("4p quantity 1 keeps the bare id - there is no arena_1",
              metadata.zone_instances({"id": "arena", "quantity": 1}),
              ["arena"])
        check("4p2 above 1 the instances are numbered from 1",
              metadata.zone_instances({"id": "feeder", "quantity": 3}),
              ["feeder_1", "feeder_2", "feeder_3"])
        check("4p3 a missing or unusable quantity means one",
              [metadata.zone_instances({"id": "x", "quantity": q})
               for q in (None, 0, -2, "4", True)],
              [["x"]] * 5)
        check("4p4 external zones are not expected to have a place",
              metadata.expected_positions(
                  [{"id": "feeder", "shape": "point", "quantity": 2},
                   {"id": "sound", "shape": "external", "quantity": 1}]),
              ["feeder_1", "feeder_2"])

        # Faults in an AUTHORED file. Reported, never repaired - repairing one
        # means guessing which half the author meant.
        bad = {"thresholds": {"wall_margin_px": 40},
               "environment_params": {
                   "zones": [{"id": "arena", "entity": "static",
                              "shape": "circle",
                              "margin_param": "nobody_set_this",
                              "margin_type": "concentric_inner",
                              "quantity": 1},
                             {"id": "arena", "entity": "mystery",
                              "shape": "blob", "quantity": 1}],
                   "reward_params": [{"id": "lever", "reward_type": "water"}]}}
        faults = metadata.zone_faults(bad)
        check("4q a margin that names no threshold is a fault",
              any("nobody_set_this" in f and "thresholds" in f
                  for f in faults), True)
        check("4q2 so is a zone declared twice",
              any("declared twice" in f for f in faults), True)
        check("4q3 so are an unknown entity and an unknown shape",
              (any("'mystery'" in f for f in faults),
               any("'blob'" in f for f in faults)), (True, True))
        check("4q4 so is a reward keyed to a zone that does not exist",
              any("'lever'" in f and "not a declared zone" in f
                  for f in faults), True)
        check("4q5 a margin_param with no margin_type cannot be guessed",
              any("margin_type" in f for f in metadata.zone_faults(
                  {"thresholds": {"wall_margin_px": 1},
                   "environment_params": {"zones": [
                       {"id": "a", "entity": "static", "shape": "circle",
                        "margin_param": "wall_margin_px", "quantity": 1}]}})),
              True)
        # A zone with no margin at all is fine - a speaker has no boundary.
        check("4q6 no margin_param, no complaint",
              metadata.zone_faults(
                  {"environment_params": {"zones": [
                      {"id": "sound", "entity": "stimulus",
                       "shape": "external", "quantity": 1}]}}), [])

        # ------------------------------------------- 5. the protocol is fixed
        print("\n5. a protocol is fixed once it is written")
        arena3 = {"feeder_radius_px": 90,
                  "pixels_per_cm": 9.6,
                  "circle_px": {"x": 640.0, "y": 360.0, "r": 330.0},
                  "static_keypoints": [{"name": f"feeder_{i}",
                                        "x_px": 500.0 + 60 * i,
                                        "y_px": 300.0 - 20 * i}
                                       for i in (1, 2, 3)]}
        drift = metadata.write_all(mroot, mids, CAM, TRK,
                                   "recording_00003_2026.09.29_11.00", arena3,
                                   log=lambda *_: None)
        # The ZONE TABLE is deliberately not re-derived for this comparison.
        # The stored file is the authority, so `fresh` is built against its
        # zones: otherwise an authored protocol that declares a lever - which
        # this rig has no way to infer - would report a mismatch on every
        # recording forever, and the report would stop being read.
        #
        # What catches the operator placing too few is the shortfall sentence
        # below, which is the precise instrument for it.
        check("5a the disagreement is reported",
              sorted(d.split(":")[0] for d in drift["protocol_mismatch"]
                     if d.startswith(("thresholds.", "camera_params.",
                                      "services_params.", "environment_"))),
              ["thresholds.feeder_radius_approach_px"])
        check("5a2 and placing fewer feeders than the protocol declares "
              "is said in words",
              [d for d in drift["protocol_mismatch"]
               if "nothing was placed for feeder_4" in d
               and "declares 5 placed zones and this session has 4" in d] != [],
              True)
        stored = json.load(open(drift["paths"]["protocol"], encoding="utf-8"))
        check("5b the stored protocol is NOT rewritten",
              (stored["thresholds"]["feeder_radius_approach_px"],
               {z["id"]: z["quantity"]
                for z in stored["environment_params"]["zones"]}["feeder"]),
              (40, 4))

        # An authored protocol is an INPUT: its zones, not the rig's guess at
        # them, are what the session's positions are built against.
        print("\n5e an authored protocol drives the session's positions")
        aroot = tempfile.mkdtemp(prefix="identity_authored_")
        try:
            aids = identity.resolve(aroot)
            apdir = os.path.join(aroot, "experiment_data", "open_field",
                                 "angle_navigation")
            os.makedirs(apdir)
            authored = {
                "protocol_id": "angle_navigation", "arena_id": "open_field",
                "description": "authored by hand, uploaded before the session",
                "camera_params": {"width": 1280, "height": 720, "fps": 30},
                "services_params": {"controller_window_ms": 100},
                "environment_params": {
                    "zones": [
                        {"id": "feeder", "entity": "reward", "shape": "point",
                         "margin_param": "feeder_radius_approach_px",
                         "margin_type": "concentric_outer", "quantity": 2},
                        # Furniture this rig cannot infer. It must not read as
                        # a mismatch, and it must not demand a position.
                        {"id": "houselight", "entity": "stimulus",
                         "shape": "external", "quantity": 1}],
                    "stimulus_params": [{"id": "houselight", "duration": "5s"}],
                    "reward_params": [{"id": "feeder",
                                       "reward_type": "sucrose"}]},
                "thresholds": {"feeder_radius_approach_px": 40,
                               "delta_correct_angle_deg": 20,
                               "wall_margin_px": 40}}
            with open(os.path.join(apdir, "protocol_metadata.json"), "w",
                      encoding="utf-8") as f:
                json.dump(authored, f)
            ar = metadata.write_all(aroot, aids, CAM, TRK,
                                    "recording_00001_2026.09.29_12.00",
                                    ARENA4, log=lambda *_: None)
            kept = json.load(open(ar["paths"]["protocol"], encoding="utf-8"))
            check("5e the authored file is left exactly as it was",
                  kept, authored)
            check("5e2 its zones are what the positions are built against",
                  [e["id"] for e in json.load(open(
                      ar["paths"]["experiment"], encoding="utf-8"))
                      ["zone_positions"]],
                  ["feeder_1", "feeder_2"])
            check("5e3 furniture the rig cannot infer is not a mismatch",
                  [d for d in ar["protocol_mismatch"]
                   if "houselight" in d or "zones" in d], [])
            check("5e4 nor a fault", ar["protocol_faults"], [])
            # The arena circle is on screen, but this protocol never declared
            # an arena zone - so it is not recorded. The protocol decides what
            # exists; the session only says where.
            check("5e5 an undeclared zone is not recorded just because it "
                  "is drawn",
                  "arena" in [e["id"] for e in json.load(open(
                      ar["paths"]["experiment"], encoding="utf-8"))
                      ["zone_positions"]], False)
        finally:
            shutil.rmtree(aroot, ignore_errors=True)

        keys = metadata.object_keys(mids)
        check("5c the protocol document sits above the rat", keys["protocol"],
              "experiment_data/open_field/angle_navigation/protocol_metadata.json")
        check("5d the session document sits inside its session",
              keys["experiment"],
              f"experiment_data/open_field/angle_navigation/KK3/"
              f"{mids['experiment_id']}/{mids['experiment_id']}_metadata.json")
    finally:
        shutil.rmtree(mroot, ignore_errors=True)
finally:
    shutil.rmtree(root, ignore_errors=True)


# -------------------------------------------------------------- 6. the API
print("\n6. PUT /identity")
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError:
    print("[SKIP] fastapi/httpx not installed")
else:
    api_root = tempfile.mkdtemp(prefix="identity_api_")
    os.environ.update(RECORD_DIR=api_root, EXPERIMENT_NAME="openfield-7",
                      RECORD_SINK="null")
    try:
        import routes_http
        app = FastAPI()
        app.include_router(routes_http.router)
        c = TestClient(app)

        doc = c.get("/identity").json()
        check("6a GET reports the ids and where they came from",
              (doc["ids"]["rat_id"], doc["source"]["rat_id"]), ("KK3", "env"))
        check_true("6b GET previews the next session id",
                   doc["next_experiment_id"].endswith("_session_1"))

        r = c.put("/identity", json={"rat_id": "KK7"})
        check("6c a one-field PUT changes only that field",
              (r.status_code, r.json()["ids"]["rat_id"],
               r.json()["ids"]["arena_id"], r.json()["changed"]),
              (200, "KK7", "open_field", ["rat_id"]))
        check("6d and it is marked as coming from http",
              r.json()["source"]["rat_id"], "http")

        check("6e all four at once", c.put("/identity", json={
            "arena_id": "a1", "protocol_id": "p1", "rat_id": "r1",
            "operator_id": "o1"}).json()["ids"],
            {"arena_id": "a1", "protocol_id": "p1", "rat_id": "r1",
             "operator_id": "o1"})

        check("6f an unusable value is 422",
              c.put("/identity", json={"rat_id": "K K"}).status_code, 422)
        check("6g an unknown field is 422",
              c.put("/identity", json={"rat": "KK3"}).status_code, 422)
        check("6h a body that changes nothing is 422",
              c.put("/identity", json={}).status_code, 422)
        check("6i path traversal is 422",
              c.put("/identity", json={"arena_id": "../../etc"}).status_code, 422)

        # All or nothing: half an identity would file the next session under a
        # rat that was never in the arena.
        before = c.get("/identity").json()["ids"]
        c.put("/identity", json={"protocol_id": "fine", "rat_id": "bad/slash"})
        check("6j a refused PUT changes nothing at all",
              c.get("/identity").json()["ids"], before)

        # --------------------------------- which pairs there are to pick from
        #
        # The arena and the protocol are a registry: the prefix exists before
        # anyone chooses it, because the protocol file is authored and
        # uploaded first. This is what the gui's two dropdowns read, so that
        # a pair that does not exist is not something to type and be refused
        # for afterwards.
        import state as server_state                        # noqa: PLC0415

        class Listing:
            def __init__(self, tree):
                self.tree, self.asked = tree, []

            def list_names(self, prefix):
                self.asked.append(prefix)
                return sorted(self.tree.get(prefix, []))

        class Pub:
            def __init__(self, store):
                self._store = store

        tree = Listing({"experiment_data/": ["open_field", "t_maze"],
                        "experiment_data/open_field/": ["angle_navigation"]})
        was_pub, was_src = server_state.publisher, os.environ.get(
            "PROTOCOL_SOURCE")
        server_state.publisher = Pub(tree)
        os.environ["PROTOCOL_SOURCE"] = "s3"
        try:
            routes_http._catalog.clear()
            doc = c.get("/protocol/catalog").json()
            check("6k the arenas come from the archive itself",
                  doc["arenas"], ["open_field", "t_maze"])
            check("6l ...and the protocols of no arena is not a question",
                  doc["protocols"], [])
            doc = c.get("/protocol/catalog",
                        params={"arena_id": "open_field"}).json()
            check("6m one arena, its protocols, one answer",
                  (doc["arena_id"], doc["protocols"]),
                  ("open_field", ["angle_navigation"]))

            # Cached: the page asks again whenever a dropdown opens, and that
            # must not be a bucket listing each time.
            asked = len(tree.asked)
            c.get("/protocol/catalog", params={"arena_id": "open_field"})
            check("6n asking again inside the TTL does not list the bucket",
                  len(tree.asked), asked)
            c.get("/protocol/catalog", params={"arena_id": "open_field",
                                               "refresh": 1})
            check("6o ...and refresh=1 goes and looks",
                  len(tree.asked) > asked, True)

            # An empty prefix and an unreachable bucket are different answers,
            # and a dropdown that showed both as no options is how a
            # credentials problem is mistaken for an empty archive.
            routes_http._catalog.clear()
            server_state.publisher = None
            doc = c.get("/protocol/catalog").json()
            check("6p no store: empty, and the reason says why",
                  (doc["arenas"], "no object store" in doc["reason"]),
                  ([], True))

            routes_http._catalog.clear()
            server_state.publisher = Pub(Listing({"experiment_data/": []}))
            doc = c.get("/protocol/catalog").json()
            check("6q an archive with nothing in it gives no reason",
                  (doc["arenas"], doc["reason"]), ([], ""))

            # The local route, which is what a debug launch and these suites
            # see. It reads demo_protocols/ and says which source it used.
            routes_http._catalog.clear()
            os.environ["PROTOCOL_SOURCE"] = "local"
            doc = c.get("/protocol/catalog",
                        params={"arena_id": "open_field"}).json()
            check("6r local mode lists the repository's demo protocols",
                  (doc["source"], doc["arenas"], doc["protocols"]),
                  ("local", ["open_field"], ["angle_navigation"]))
        finally:
            server_state.publisher = was_pub
            os.environ.pop("PROTOCOL_SOURCE", None)
            if was_src is not None:
                os.environ["PROTOCOL_SOURCE"] = was_src
            routes_http._catalog.clear()
    finally:
        shutil.rmtree(api_root, ignore_errors=True)


# ------------------------------------------------- 7. what reaches the bucket
print("\n7. publication")
try:
    import boto3            # noqa: F401
    import sqlalchemy       # noqa: F401
except ImportError:
    print("[SKIP] boto3/sqlalchemy not installed")
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from stage4_fixture import FakeS3, make_recording

    from recorder import catalog as cat
    from s3_routines import publish
    from s3_routines.s3_store import ObjectStore

    proot = tempfile.mkdtemp(prefix="identity_pub_")
    try:
        # Spelled out rather than taken from the module: section 6 changed the
        # live identity through the API, which is exactly what it is for.
        pids = identity.resolve(proot, ids={
            "arena_id": "open_field", "protocol_id": "angle_navigation",
            "rat_id": "KK3", "operator_id": "grishenko"})
        rec_dir, doc = make_recording(proot, n_parts=1, identity=pids)
        # the documents publication will find beside the recording
        metadata.write_all(proot, pids, CAM, TRK,
                           "recording_00001_2026.09.15_10.00",
                           ARENA4, log=lambda *_: None)

        fake = FakeS3()
        store = ObjectStore("rnd-behavioral-experiments", client=fake)
        catalog = cat.Catalog(f"sqlite:///{os.path.join(proot, 'catalog.sqlite')}")
        report = publish.publish_recording(
            rec_dir, store=store, catalog=catalog, recorder_id="rig-a",
            log=lambda *_: None)
        catalog.dispose()

        keys = set(fake.keys())
        session = pids["experiment_id"]
        base = f"experiment_data/open_field/angle_navigation/KK3"
        rec = f"{base}/{session}/video_tracking/recording_00001_2026.09.15_10.00"

        check("7a published", report["published"], True)
        check_true("7b the video went to the s3_layout.md tree",
                   f"{rec}/cameras/cam0/video/vid_00000.mp4" in keys)
        check_true("7c so did the manifest", f"{rec}/manifest.json" in keys)
        check("7d publishing does not create a protocol document",
              f"{base.rsplit('/', 1)[0]}/protocol_metadata.json" in keys, False)
        check_true("7e the rat document is in the rat's folder",
                   f"{base}/KK3_metadata.json" in keys)
        check_true("7f the session document is in the session's folder",
                   f"{base}/{session}/{session}_metadata.json" in keys)
        check("7g nothing was written under the old tree",
              [k for k in keys if k.startswith("experiments/")], [])
        check("7h no errors", report["errors"], [])

        # There is one key scheme now, and every manifest records its own key
        # at finalization. A manifest without that field was written by a
        # version from before s3_layout.md, and this one refuses it rather than
        # guessing where it should go - a guessed key is how an object gets
        # written to a second place with nothing pointing at the first.
        oroot = tempfile.mkdtemp(prefix="identity_old_")
        try:
            old_dir, _ = make_recording(oroot, n_parts=1)
            mpath = os.path.join(old_dir, "manifest.json")
            with open(mpath, encoding="utf-8") as fh:
                doc = json.load(fh)
            doc.pop("manifest_object_key", None)
            with open(mpath, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)

            raised = None
            ocat = cat.Catalog(f"sqlite:///{os.path.join(oroot, 'c.sqlite')}")
            try:
                publish.publish_recording(
                    old_dir, store=ObjectStore("rnd-behavioral-experiments",
                                               client=FakeS3()),
                    catalog=ocat, recorder_id="rig-a", log=lambda *_: None)
            except Exception as e:                      # noqa: BLE001
                raised = str(e)
            ocat.dispose()
            check("7i a manifest with no recorded key is refused",
                  bool(raised), True)
            check("7j ...and the message names the missing field",
                  bool(raised) and "manifest_object_key" in raised, True)
        finally:
            shutil.rmtree(oroot, ignore_errors=True)
    finally:
        shutil.rmtree(proot, ignore_errors=True)


# ------------------------------------------------- 8. a real recording
print("\n8. a real recording carries it through")
try:
    import av            # noqa: F401
    import numpy as np
    import pyarrow       # noqa: F401
except ImportError:
    print("[SKIP] av/pyarrow/numpy not installed")
else:
    import time

    eroot = tempfile.mkdtemp(prefix="identity_e2e_")
    keep = {k: os.environ.get(k) for k in
            ("RECORD_DIR", "RECORD_SINK", "RECORD_PART_SECONDS",
             "RECORD_RESULT_GRACE_S")}
    os.environ.update(RECORD_DIR=eroot, RECORD_SINK="disk",
                      RECORD_PART_SECONDS="3", RECORD_RESULT_GRACE_S="1")
    try:
        from recorder.packets import DETECTED, FramePacket, ResultPacket
        from recorder.recorder import Recorder

        W, H, FPS = 160, 120, 15.0
        names = ["nose", "neck", "back", "tail"]
        start = time.monotonic_ns()
        eids = identity.resolve(eroot, ids={
            "arena_id": "open_field", "protocol_id": "angle_navigation",
            "rat_id": "KK3", "operator_id": "grishenko"})
        eid = eids["experiment_id"]
        rid = layout.allocate_recording_id(
            layout.recordings_dir(eroot, eids))
        ses = {"experiment_id": eid, "recording_id": rid, "camera_id": "cam0",
               "name": "identity e2e", "subject_id": "rat-7", "notes": None,
               "started_utc_ns": str(time.time_ns()),
               "started_utc": "2026-09-15T00:00:00Z",
               "started_mono_ns": str(start),
               "timestamp_source": "host_receive", "source_mode": "camera"}
        arena3 = {"feeder_radius_px": 40, "source_size": [W, H],
                  "static_keypoints": [{"name": f"feeder_{i}", "x": 0.2 * i,
                                        "y": 0.5} for i in (1, 2, 3)]}

        # sink and record_dir explicitly: recorder.py reads RECORD_SINK and
        # RECORD_DIR once, at import, and section 6 imported it through the
        # server's state module with the null sink set. The real server settles
        # both before anything imports; only this test can see the difference.
        rec = Recorder(frame_max_bytes=32 << 20, result_max_bytes=4 << 20,
                       sink="disk", record_dir=eroot)
        rec.start(ses, source_width=W, source_height=H, nominal_fps=FPS,
                  model_name="best.pt", model_hash="ab" * 32,
                  keypoint_names=names, conf_threshold=0.3,
                  camera_settings={"focus": 42}, source_mode="camera",
                  arena=arena3, identity=eids, vis_min=0.25)
        for i in range(1, int(4 * FPS) + 1):
            img = np.zeros((H, W, 3), np.uint8)
            img[:, :, 1] = (i * 3) % 255
            mono = start + int(i * 1e9 / FPS)
            rec.submit_frame(FramePacket(eid, rid, "cam0", i, mono,
                                         1_700_000_000_000_000_000 + i,
                                         "host_receive", img))
            rec.submit_result(ResultPacket(eid, rid, "cam0", i, mono, DETECTED, [{
                "track_id": 0, "primary": True, "score": 0.9, "cls": 0,
                "bbox_px": [10.0, 10.0, 50.0, 50.0],
                "keypoints_px": [[20.0, 20.0, 0.9]] * len(names)}], 5.0))
        out = rec.stop()

        doc = json.load(open(os.path.join(out["dir"], "manifest.json"),
                             encoding="utf-8"))
        check("8a the recording is complete", doc["recording"]["complete"], True)
        check("8b the manifest carries the identity",
              (doc["identity"]["rat_id"], doc["identity"]["experiment_id"]),
              ("KK3", eids["experiment_id"]))
        rec_name = rid          # the id IS the directory and the key segment
        want = (f"experiment_data/open_field/angle_navigation/KK3/"
                f"{eids['experiment_id']}/video_tracking/{rec_name}")
        check("8c every object key is in the new tree",
              all(o["object_key"].startswith(want + "/") for o in doc["objects"]),
              True)
        check("8d the manifest records its own key",
              doc["manifest_object_key"], want + "/manifest.json")
        check("8e video, frames and analysis are all there",
              sorted({o["kind"] for o in doc["objects"]}),
              ["frames", "keypoints", "video"])

        # Rat/session documents are outputs; the protocol is a manual input.
        proot_dir = os.path.join(eroot, "experiment_data", "open_field",
                                 "angle_navigation")
        check("8f0 a real recording does not create protocol metadata",
              os.path.exists(os.path.join(proot_dir, "protocol_metadata.json")),
              False)
        prot = metadata.protocol_document(eids, {"width": W, "height": H,
                                                "fps": FPS}, arena3)
        check("8f the feeder zone was sized by the feeders in force",
              {z["id"]: z.get("quantity")
               for z in prot["environment_params"]["zones"]}["feeder"], 3)
        check("8g and the approach zone from the same block",
              prot["thresholds"]["feeder_radius_approach_px"], 40)
        check("8h camera params are the recording's own",
              (prot["camera_params"]["width"], prot["camera_params"]["height"]),
              (W, H))
        sess = json.load(open(os.path.join(
            proot_dir, "KK3", eids["experiment_id"],
            eids["experiment_id"] + "_metadata.json"), encoding="utf-8"))
        check("8i the session lists the recording", sess["recordings"], [rec_name])
        check("8j vis_min is the value in force, not .env's",
              sess["tracking_params"]["yolo_vis_min"], 0.25)
        check("8k the stop summary reports the session",
              out["manifest"]["session"]["experiment_id"], eids["experiment_id"])
    finally:
        for k, v in keep.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(eroot, ignore_errors=True)


# ------------------------------- 9. claiming happens after every refusal
# The one invariant the single layout added: a session and a recording are both
# mkdir claims, so they must happen INSIDE the session lock and only once every
# refusal is behind us. A start refused for being the second one must leave no
# directory and must not advance either counter.
print("\n9. a refused start claims nothing")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                os.pardir, "server"))
from session import SessionManager, SessionError          # noqa: E402

sroot = tempfile.mkdtemp(prefix="identity_claim_")
try:
    identity.end_session()
    sids = {"arena_id": "open_field", "protocol_id": "angle_navigation",
            "rat_id": "KK3", "operator_id": "ab"}
    calls = []

    def claim():
        calls.append(1)
        ident = identity.resolve(sroot, sids)
        return ident, layout.allocate_recording_id(
            layout.recordings_dir(sroot, ident))

    mgr = SessionManager()
    first = mgr.start(claim, name="one", camera_id="cam0")
    check("9a the first start claims", layout.recording_number(
        first["recording_id"]), 1)
    check("9b and carries the identity", first["identity"]["rat_id"], "KK3")

    refused = None
    try:
        mgr.start(claim, name="two", camera_id="cam0")
    except SessionError as e:
        refused = str(e)
    check_true("9c a second start is refused", refused)
    check("9d ...and the claim was never called", len(calls), 1)

    rec_dir = layout.recordings_dir(sroot, first["identity"])
    check("9e nothing extra on disk",
          layout.existing_recording_numbers(rec_dir), [1])

    # file mode without the override is refused the same way, and equally
    # before anything is claimed
    mgr.stop()
    refused2 = None
    try:
        mgr.start(claim, name="three", camera_id="cam0", source_mode="file")
    except SessionError as e:
        refused2 = str(e)
    check_true("9f replaying a file is refused", refused2)
    check("9g ...also without claiming", len(calls), 1)
    check("9h ...so the counter did not move",
          layout.existing_recording_numbers(rec_dir), [1])

    # and the next real start joins the SAME session
    second = mgr.start(claim, name="four", camera_id="cam0")
    check("9i the next recording joins the open session",
          (second["experiment_id"] == first["experiment_id"],
           layout.recording_number(second["recording_id"])),
          (True, 2))
finally:
    shutil.rmtree(sroot, ignore_errors=True)


print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
