"""The controller as the recording-lifecycle broker.

    python tests/test_recording_relay.py

Two bugs this exists to prevent, both of which look like success:

1. A window in which no frame arrived used to report `recording: null`,
   which a subscriber reads as "the recording stopped". The controller
   publishes every interval whether or not frames came - so one stalled
   camera interval was enough to make a downstream service close its file
   and open a new one mid-run.

2. Two recordings back to back inside one session share an experiment_id and
   an archive_prefix. Keyed on `active` rather than on recording_id, they are
   one continuous run, and the second one's analysis lands on the first's.
"""

import asyncio
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "shared"), REPO]

import controller_api as A                                  # noqa: E402

FAILURES = []


def check(label, got, want):
    ok = got == want
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        print(f"         got  {got!r}\n         want {want!r}")
        FAILURES.append(label)


def check_true(label, got):
    check(label, bool(got), True)


IDENT = {"arena_id": "arena_1", "protocol_id": "openfield",
         "rat_id": "KK3", "operator_id": "ab",
         "archive_prefix": "experiment_data/arena_1/openfield/KK3/"
                           "2026_10_01_session_2"}
STATUS = {"recording": True,
          "current": {"experiment_id": "2026_10_01_session_2",
                      "recording_id": "recording_00007_2026.10.01_14.22",
                      "identity": IDENT,
                      "started_utc_ns": "1789900000000000000"}}


def frame(rid, exp="2026_10_01_session_2", rel="41200300000"):
    """One /control payload, as the capture server sends it."""
    if rid is None:
        return {"type": "pose", "frame_id": 7, "recording": None}
    return {"type": "pose", "frame_id": 7,
            "recording": {"active": True, "experiment_id": exp,
                          "recording_id": rid, "rel_ns": rel}}


# ------------------------------------------------------ 1. the empty message
print("1. what 'nothing is recording' looks like")
_none = A.no_recording()
check("1a it is a recording message", _none["type"], "recording")
check("1b and says so", _none["active"], False)
# Every key present, so a subscriber reads the same shape whichever message
# it got - including the one it receives before it has ever seen a start.
check("1c every field is present, empty rather than absent",
      sorted(k for k in _none if k not in ("type", "v", "sent_utc_ns")),
      ["active", "archive_prefix", "experiment_id", "identity",
       "recording_id", "rel_ns", "started_utc_ns"])
check("1d it carries its own version", _none["v"], A.RECORDING_MSG_VERSION)


# --------------------------------------------------- 2. the heading stamp
print("\n2. the `recording` field of a heading message")


class FakeWindow:
    def __init__(self, msg):
        self.msg = msg

    def take(self):
        return dict(self.msg)


api = A.HeadingAPI(FakeWindow({}), 0.1, log=lambda m: None)

check("2a idle: null, not a half-filled dict", api.stamp(), None)
check("2b ...and a heading message says null too",
      api.stamp_into({"recording": None})["recording"], None)

api.announce({"type": "recording", "v": 1, "sent_utc_ns": "1",
              "active": True, "experiment_id": "2026_10_01_session_2",
              "recording_id": "recording_00007_2026.10.01_14.22",
              "archive_prefix": IDENT["archive_prefix"],
              "identity": {k: IDENT[k] for k in
                           ("arena_id", "protocol_id", "rat_id", "operator_id")},
              "started_utc_ns": "1789900000000000000", "rel_ns": "1"})

_s = api.stamp_into({"recording": {"rel_ns": "41200300000"}})["recording"]
check("2c recording: four fields, and only four",
      sorted(_s), ["active", "experiment_id", "recording_id", "rel_ns"])
check("2d ...naming the run the window belongs to",
      _s["recording_id"], "recording_00007_2026.10.01_14.22")
check("2e ...and rel_ns stays the frame's, not the announce's",
      _s["rel_ns"], "41200300000")
# The folder, the four registry ids and t-zero cannot change while a recording
# runs - PUT /identity is refused - so they ride the `recording` message and
# the greeting, and sending them ten times a second would say the same thing
# twice. Narrowed after v9 first widened it.
check("2f ...not what cannot change mid-run",
      [k for k in ("archive_prefix", "identity", "started_utc_ns") if k in _s],
      [])

# THE BUG. The window saw no frame, so its own `recording` is None. Before v9
# that null went out verbatim and meant "stopped".
_stalled = api.stamp_into({"frames": 0, "recording": None})["recording"]
check_true("2g a window with NO frames still reports the recording",
           _stalled is not None and _stalled["active"] is True)
check("2h ...naming the same run",
      _stalled["recording_id"], "recording_00007_2026.10.01_14.22")
# null rel_ns here is honest: no frame in this window to measure against t-zero
check("2i ...and a null rel_ns, because no frame was there to time",
      _stalled["rel_ns"], None)


# -------------------------------------------------------- 3. the edge watch
print("\n3. the edge detector")

import controller as C                                      # noqa: E402


class FakeHTTP:
    """Stands in for urllib.request.urlopen."""

    def __init__(self, doc=STATUS, boom=None):
        self.doc, self.boom, self.calls = doc, boom, 0

    def __call__(self, url, timeout=None):
        self.calls += 1
        if self.boom:
            raise self.boom
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self.doc).encode()


def watch_with(http):
    sent = []
    C.urllib.request.urlopen = http
    return C.RecordingWatch("http://rig:8000", sent.append,
                            log=lambda m: None), sent


RID = "recording_00007_2026.10.01_14.22"
RID2 = "recording_00008_2026.10.01_14.31"

http = FakeHTTP()
w, sent = watch_with(http)

asyncio.run(w.observe(frame(None)))
check("3a idle frames announce nothing", sent, [])

asyncio.run(w.observe(frame(RID)))
check("3b a start announces once", len(sent), 1)
check("3c ...as active", sent[0]["active"], True)
check("3d ...with the folder to write in",
      sent[0]["archive_prefix"], IDENT["archive_prefix"])
check("3e ...and t-zero", sent[0]["started_utc_ns"], "1789900000000000000")
check("3f ...having asked the capture server exactly once", http.calls, 1)

for _ in range(50):
    asyncio.run(w.observe(frame(RID)))
check("3g the next 50 frames of the same run announce nothing", len(sent), 1)
check("3h ...and ask nothing", http.calls, 1)

# THE OTHER BUG: same session, same prefix, next recording. Keyed on `active`
# this is one unbroken run.
asyncio.run(w.observe(frame(RID2)))
check("3i a second recording closes the first", len(sent), 3)
check("3j ...stop first", [sent[1]["active"], sent[1]["recording_id"]],
      [False, RID])
check("3k ...then start, with the new id", [sent[2]["active"], sent[2]["recording_id"]],
      [True, RID2])

asyncio.run(w.observe(frame(None)))
check("3l the stop announces once", len(sent), 4)
check("3m ...as inactive", sent[3]["active"], False)
# So a subscriber can close out work keyed on the prefix without having kept
# its own copy of the start message.
check("3n ...repeating the ids and the prefix it started with",
      [sent[3]["recording_id"], sent[3]["archive_prefix"]],
      [RID2, IDENT["archive_prefix"]])
check("3o ...and no rel_ns, the run being over", sent[3]["rel_ns"], None)

asyncio.run(w.observe(frame(None)))
check("3p idle stays quiet afterwards", len(sent), 4)

# A capture server that will not answer must not cost the announce: silence is
# indistinguishable from "no recording started", which is the failure this
# whole path exists to rule out.
w2, sent2 = watch_with(FakeHTTP(boom=OSError("connection refused")))
asyncio.run(w2.observe(frame(RID)))
check("3q an unreachable capture server still announces the start", len(sent2), 1)
check("3r ...active, so a subscriber starts", sent2[0]["active"], True)
check("3s ...with the id it did get", sent2[0]["recording_id"], RID)
check("3t ...and an empty prefix rather than a wrong one",
      sent2[0]["archive_prefix"], "")


# ------------------------------------------------------------ 4. wired in
print("\n4. wired into the controller")
_src = open(os.path.join(REPO, "clients", "controller.py"), encoding="utf-8").read()
check_true("4a the frame loop observes every payload",
           "await watch.observe(data)" in _src)
check_true("4b ...before anything else judges it",
           _src.index("await watch.observe(data)") < _src.index("TARGET.observe(data)"))
# 11: `decision` gained NO PROTOCOL, so a consumer written against 10 would
# meet a value its enum does not contain.
check("4c the heading message version was bumped", A.HEADING_MSG_VERSION, 11)

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
