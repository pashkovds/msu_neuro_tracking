# -*- coding: utf-8 -*-
"""Where an authored protocol is read from, and what it is allowed to say.

A protocol is an INPUT: written before the experiment, read by the rig, never
authored by it. Two sources, and they are not equals - s3 is the real one and
the default, demo_protocols/ is for debugging and for these suites.

Run: python tests/test_protocols.py
"""
import io
import json
import os
import shutil
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

FAILED = []


def check(label, got, want=None):
    ok = got is True if want is None else got == want
    print("  [%s] %s" % ("PASS" if ok else "FAIL", label)
          + ("" if ok else "\n         got  %r\n         want %r" % (got, want)))
    if not ok:
        FAILED.append(label)


from recorder import protocols                               # noqa: E402

GOOD = {
    "protocol_id": "angle_navigation", "arena_id": "open_field",
    "camera_params": {"width": 1280, "height": 720, "fps": 30},
    "environment_params": {
        "zones": [
            {"id": "arena", "entity": "static", "shape": "circle",
             "margin_param": "wall_margin_px",
             "margin_type": "concentric_inner", "quantity": 1},
            {"id": "feeder", "entity": "reward", "shape": "point",
             "margin_param": "feeder_radius_approach_px",
             "margin_type": "concentric_outer", "quantity": 4}],
        "stimulus_params": [], "reward_params": [{"id": "feeder",
                                                  "reward_type": "water"}]},
    "thresholds": {"feeder_radius_approach_px": 40,
                   "delta_correct_angle_deg": 20, "wall_margin_px": 40},
}


# ------------------------------------------------- 1. which source is in force
print("\n1. s3 unless asked otherwise, in so many words")
for raw, want in [(None, "s3"), ("", "s3"), ("s3", "s3"), ("local", "local"),
                  ("LOCAL", "local"), ("  local  ", "local"),
                  # Anything else is s3. The dangerous direction is a typo
                  # landing on the demo route, so only the exact word opens it.
                  ("locall", "s3"), ("demo", "s3"), ("1", "s3"),
                  ("true", "s3"), ("yes", "s3"), ("l0cal", "s3")]:
    os.environ.pop("PROTOCOL_SOURCE", None)
    if raw is not None:
        os.environ["PROTOCOL_SOURCE"] = raw
    check("  %-10r -> %s" % (raw, want), protocols.source(), want)
os.environ.pop("PROTOCOL_SOURCE", None)


# --------------------------------------------------------- 2. the demo folder
print("\n2. demo_protocols/ mirrors the bucket's own layout")
root = tempfile.mkdtemp(prefix="protocols_")
try:
    want = os.path.join(root, "demo_protocols", "open_field",
                        "angle_navigation", "protocol_metadata.json")
    check("the same <arena>/<protocol>/protocol_metadata.json shape",
          protocols.demo_path(root, "open_field", "angle_navigation"), want)
    check("...which is the bucket's key, separators aside",
          protocols.object_key("open_field", "angle_navigation"),
          "experiment_data/open_field/angle_navigation/"
          "protocol_metadata.json")

    # The one route here that touches local disk by a name somebody else
    # chose. A protocol id of `../..` would otherwise read whatever it liked.
    print("\n2b. ids are path segments, so they go through safe_id")
    for bad in ("..", "../../etc", "a/b", "", "  ", ".", "/abs"):
        got = protocols.load_local(root, "open_field", bad)
        check("  refused: %-12r" % bad,
              got["found"] is False and "protocol_id" in got["reason"],
              True)
        check("  ...and it did not reach the disk %-12r" % bad,
              "no demo protocol" not in got["reason"], True)
    check("the same for the arena half",
          protocols.load_local(root, "..", "p")["found"], False)

    # --------------------------------------------------- 3. reading one
    print("\n3. reading a demo protocol")
    os.environ["PROTOCOL_SOURCE"] = "local"
    missing = protocols.load("open_field", "angle_navigation", repo_root=root)
    check("absent -> not found", missing["found"], False)
    check("...and says where it looked", "demo_protocols" in missing["reason"]
          and "angle_navigation" in missing["reason"], True)
    check("...and never with an empty reason", bool(missing["reason"]), True)

    os.makedirs(os.path.dirname(want))
    with io.open(want, "w", encoding="utf-8") as f:
        json.dump(GOOD, f)
    got = protocols.load("open_field", "angle_navigation", repo_root=root)
    check("present -> found", got["found"], True)
    check("...verbatim", got["protocol"], GOOD)
    check("...with nothing dangling", got["faults"], [])
    check("...and no reason, because there is nothing to explain",
          got["reason"], "")
    check("the thresholds come out flat", protocols.thresholds(got["protocol"]),
          GOOD["thresholds"])

    print("\n3b. a file that is there but unusable")
    with io.open(want, "w", encoding="utf-8") as f:
        f.write("{not json")
    bad = protocols.load("open_field", "angle_navigation", repo_root=root)
    check("broken json -> not found", bad["found"], False)
    check("...and the parser's complaint is carried through, not swallowed",
          "not readable json" in bad["reason"], True)
    with io.open(want, "w", encoding="utf-8") as f:
        json.dump([1, 2, 3], f)
    arr = protocols.load("open_field", "angle_navigation", repo_root=root)
    check("a list is not a protocol", arr["found"], False)
    check("...and the message says what it got instead",
          "list" in arr["reason"], True)

    # Faults do NOT make it unfound. The protocol is still in force; which
    # half the author meant is not ours to guess, so both travel together.
    print("\n3c. a protocol that parses but does not resolve")
    broken = json.loads(json.dumps(GOOD))
    broken["environment_params"]["zones"][0]["margin_param"] = "nobody_set_this"
    broken["environment_params"]["reward_params"] = [{"id": "lever"}]
    with io.open(want, "w", encoding="utf-8") as f:
        json.dump(broken, f)
    sick = protocols.load("open_field", "angle_navigation", repo_root=root)
    check("still found - it is still the protocol in force", sick["found"],
          True)
    check("...and the dangling margin is named",
          any("nobody_set_this" in f for f in sick["faults"]), True)
    check("...and so is the reward keyed to nothing",
          any("'lever'" in f for f in sick["faults"]), True)
    check("...and nothing was repaired",
          sick["protocol"]["environment_params"]["zones"][0]["margin_param"],
          "nobody_set_this")

    # ------------------------------------------------------ 4. the s3 route
    print("\n4. the bucket is the default, and says so when it cannot answer")
    os.environ.pop("PROTOCOL_SOURCE", None)

    # In s3 mode the demo file on disk is NOT read. That is the whole point of
    # the default: a demo protocol must not be reachable by accident.
    unreachable = protocols.load("open_field", "angle_navigation",
                                 store=None, repo_root=root)
    check("no store -> not found, even with a demo file right there",
          unreachable["found"], False)
    check("...and the reason is the store, not the file",
          "no object store" in unreachable["reason"], True)

    class FakeStore:
        def __init__(self, blobs, raises=None):
            self.blobs, self.raises, self.asked = blobs, raises, []

        def get_bytes(self, key, missing_ok=False):
            self.asked.append(key)
            if self.raises:
                raise self.raises
            if key not in self.blobs:
                if missing_ok:
                    return None
                raise KeyError(key)
            return self.blobs[key]

    key = protocols.object_key("open_field", "angle_navigation")
    store = FakeStore({key: json.dumps(GOOD).encode()})
    s3 = protocols.load("open_field", "angle_navigation", store=store,
                        repo_root=root)
    check("read from the bucket", s3["protocol"], GOOD)
    check("...at the key beside the sessions it describes", store.asked, [key])
    check("...and `where` is that key", s3["where"], key)

    empty = FakeStore({})
    none = protocols.load("open_field", "angle_navigation", store=empty,
                          repo_root=root)
    check("nothing authored -> not found", none["found"], False)
    check("...said as 'nobody has authored one', not as an error",
          "no protocol has been authored" in none["reason"], True)

    # An unreachable bucket is NOT the same as an unauthored protocol, and a
    # caller gating on this has to tell them apart.
    angry = FakeStore({}, raises=OSError("connection reset"))
    err = protocols.load("open_field", "angle_navigation", store=angry,
                         repo_root=root)
    check("a bucket that throws does not propagate", err["found"], False)
    check("...it comes back as a sentence with the type in it",
          "OSError" in err["reason"] and "connection reset" in err["reason"],
          True)

    print("\n5. half a pair is not a question")
    for a, p in (("", "x"), ("x", ""), ("", "")):
        got = protocols.load(a, p, store=store, repo_root=root)
        check("  (%r, %r) refused" % (a, p),
              got["found"] is False and "both needed" in got["reason"], True)

    print("\n6. thresholds() is safe to call on anything")
    for doc in (None, {}, {"thresholds": None}, {"thresholds": []},
                {"thresholds": "forty"}):
        check("  %-24r -> {}" % (doc,), protocols.thresholds(doc), {})
finally:
    os.environ.pop("PROTOCOL_SOURCE", None)
    shutil.rmtree(root, ignore_errors=True)


# ----------------------------------------- 7. the file that ships in the repo
print("\n7. the demo protocol in this repository is a usable one")
shipped = protocols.demo_path(REPO, "open_field", "angle_navigation")
check("it is there", os.path.isfile(shipped), True)
with io.open(shipped, encoding="utf-8") as f:
    doc = json.load(f)
from recorder import metadata                                # noqa: E402
check("it has no dangling references", metadata.zone_faults(doc), [])
check("its zones place four feeders and one arena",
      metadata.expected_positions(doc["environment_params"]["zones"]),
      ["arena", "feeder_1", "feeder_2", "feeder_3", "feeder_4"])
check("and it is marked a demo, so nobody mistakes it for a real one",
      "DEMO" in doc.get("description", ""), True)


# ------------------------------------------------ 8. which pairs there are
#
# The other question: not "what does this protocol say" but "which arenas and
# protocols are there to pick from". It is what fills the two dropdowns, and
# it reads the same tree the loader above reads.
print("\n8. the catalogue lists the arenas and the protocols under one")


class ListStore:
    """A bucket, as list_names sees it: folder names, one level at a time."""

    def __init__(self, tree, raises=None):
        self.tree, self.raises, self.asked = tree, raises, []

    def list_names(self, prefix):
        self.asked.append(prefix)
        if self.raises:
            raise self.raises
        return sorted(self.tree.get(prefix.rstrip("/") + "/", []))


TREE = {"experiment_data/": ["open_field", "t_maze"],
        "experiment_data/open_field/": ["angle_navigation", "foraging"],
        "experiment_data/t_maze/": []}

os.environ.pop("PROTOCOL_SOURCE", None)             # s3, the default
store = ListStore(TREE)
cat = protocols.catalog("", store=store)
check("the arenas come from one level of experiment_data/",
      cat["arenas"], ["open_field", "t_maze"])
check("...from a DELIMITED listing, not a walk of the bucket",
      store.asked, ["experiment_data/"])
check("...and no arena means no protocols, because there are none",
      cat["protocols"], [])

store = ListStore(TREE)
cat = protocols.catalog("open_field", store=store)
check("an arena brings its protocols with it",
      cat["protocols"], ["angle_navigation", "foraging"])
check("...and the arenas too, in the same answer - one round trip",
      cat["arenas"], ["open_field", "t_maze"])
check("...each from its own level",
      store.asked, ["experiment_data/", "experiment_data/open_field/"])

# An empty prefix and an unreachable bucket are DIFFERENT answers. A dropdown
# that rendered both as no options is how a credentials problem gets mistaken
# for an archive nobody has put anything in yet.
cat = protocols.catalog("t_maze", store=ListStore(TREE))
check("an arena with nothing under it: empty, and no reason given",
      (cat["protocols"], cat["protocols_reason"]), ([], ""))

angry = protocols.catalog("open_field",
                          store=ListStore(TREE, raises=OSError("no creds")))
check("a bucket that throws does not propagate", angry["arenas"], [])
check("...it comes back as a sentence with the type in it",
      "OSError" in angry["reason"] and "no creds" in angry["reason"], True)
check("...and the protocol level says so too, not silently nothing",
      "OSError" in angry["protocols_reason"], True)

none = protocols.catalog("open_field", store=None)
check("no store -> no list, and the reason is the store",
      (none["arenas"], "no object store" in none["reason"]), ([], True))

# A folder in the bucket is whatever created it called it. One that cannot be
# an id is left out: offering it would be offering a choice that the identity
# PUT answers with 422.
odd = protocols.catalog("", store=ListStore(
    {"experiment_data/": ["open_field", "..", "with space", ".hidden",
                          "x" * 70, "t_maze"]}))
check("a folder name that cannot be an id is not offered",
      odd["arenas"], ["open_field", "t_maze"])

# An arena id that is not a usable path segment has no listing to be had.
# Not refused here - PUT /identity says it better - but said.
walk = protocols.catalog("../../etc", store=ListStore(TREE))
check("an unusable arena id gets no protocol listing",
      (walk["protocols"], "unsafe arena_id" in walk["protocols_reason"]),
      ([], True))

print("\n8b. ...and the same question answered locally")
root = tempfile.mkdtemp(prefix="catalog_")
try:
    os.environ["PROTOCOL_SOURCE"] = "local"
    empty = protocols.catalog("", repo_root=root)
    check("no demo_protocols/ at all: empty, with the reason",
          (empty["arenas"], "no demo_protocols directory" in empty["reason"]),
          ([], True))

    for arena, protos in (("open_field", ["angle_navigation", "foraging"]),
                          ("t_maze", [])):
        for proto in protos or []:
            os.makedirs(os.path.join(root, "demo_protocols", arena, proto))
        os.makedirs(os.path.join(root, "demo_protocols", arena),
                    exist_ok=True)
    # A loose file beside the arenas is not an arena.
    io.open(os.path.join(root, "demo_protocols", "README.md"), "w").write("x")

    cat = protocols.catalog("open_field", repo_root=root)
    check("the demo folder answers in the same shape",
          (cat["arenas"], cat["protocols"]),
          (["open_field", "t_maze"], ["angle_navigation", "foraging"]))
    check("...and says which source it read", cat["source"], "local")
    check("a file is not an arena", "README.md" in cat["arenas"], False)

    # The source decides, exactly as it does for loading one. A demo tree on
    # disk is not reachable from s3 mode even when it is right there.
    os.environ["PROTOCOL_SOURCE"] = "s3"
    check("s3 mode does not fall back to the demo folder",
          protocols.catalog("open_field", store=None,
                            repo_root=root)["arenas"], [])
finally:
    os.environ.pop("PROTOCOL_SOURCE", None)
    shutil.rmtree(root, ignore_errors=True)

# The shipped tree, which is what the suites and a local launch actually see.
os.environ["PROTOCOL_SOURCE"] = "local"
shipped = protocols.catalog("open_field", repo_root=REPO)
check("this repository's demo_protocols/ lists its one pair",
      (shipped["arenas"], shipped["protocols"]),
      (["open_field"], ["angle_navigation"]))
os.environ.pop("PROTOCOL_SOURCE", None)


print()
if FAILED:
    print("%d FAILED: %s" % (len(FAILED), FAILED))
    sys.exit(1)
print("ALL PASS")
