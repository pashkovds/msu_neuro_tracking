"""GET /healthz and GET /schema, on the heading socket's own port.

    python tests/test_controller_health.py

The controller had no HTTP surface at all, so "is the controller up" could
only be answered by opening a WebSocket and waiting to see whether traffic
appeared. These two endpoints are what lets the gui ask every service the same
question - and they share port 8002, because compose publishes that and
nothing else.
"""

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(REPO, "clients"), os.path.join(REPO, "shared"), REPO]

import websockets                                           # noqa: E402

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


class FakeWindow:
    class target:
        feeder = 2

    def take(self):
        return {"type": "heading", "v": A.HEADING_MSG_VERSION, "recording": None}


def fetch(url):
    """Blocking, so every caller sends it to a thread.

    Not a detail of the test: the endpoint is served ON the controller's event
    loop, so a caller that blocks that loop waiting for the answer waits for
    ever. It is also why a wedged frame loop shows up as a timeout rather than
    as `degraded` - see the note on `_http`.
    """
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status, r.headers.get("Content-Type"), json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type"), None


async def main():
    api = A.HeadingAPI(FakeWindow(), 0.05, log=lambda m: None)
    port = await api.start("127.0.0.1", 0)
    base = f"http://127.0.0.1:{port}"

    async def get(path):
        return await asyncio.to_thread(fetch, base + path)

    # ------------------------------------------------------------ 1. healthz
    print("1. GET /healthz")
    status, ctype, h = await get("/healthz")
    check("1a answers 200", status, 200)
    check("1b as json", ctype, "application/json; charset=utf-8")
    check("1c naming itself", h["service"], "controller")
    check_true("1d and the port it is listening on", h["api"]["port"] == port)

    # Up but useless: it is answering, and it is not producing verdicts.
    check("1e cold: degraded, not ok", h["status"], "degraded")
    check_true("1f ...and says why in words",
               "not connected to the capture server" in h["detail"])

    api.note_upstream(url="ws://rig:8000/control", connected=True, error="")
    api.note_frame()
    _, _, h = await get("/healthz")
    check("1g connected with a fresh frame: ok", h["status"], "ok")
    check("1h ...no complaint to make", h["detail"], "")
    check("1i ...counting frames", h["upstream"]["frames"], 1)
    check_true("1j ...and how long ago the last one was",
               0 <= h["upstream"]["last_frame_age_s"] < 2.0)

    # Whether a recording runs is NOT health: a controller judging an
    # unrecorded session is working exactly as intended.
    check("1k a controller with no recording is still ok", h["status"], "ok")
    check("1l ...and reports the recording separately",
          h["recording"]["active"], False)

    # The capture server going away must read as "the controller is fine, its
    # source is not" - that distinction is the whole point of the endpoint.
    api.note_upstream(connected=False, error="ConnectionRefusedError()")
    status, _, h = await get("/healthz")
    check("1m source away: degraded", h["status"], "degraded")
    check_true("1n ...quoting the error", "ConnectionRefusedError()" in h["detail"])
    # THE DESIGN DECISION. A 503 would make the gui's fetch fail, merging "it
    # says it is unwell" back together with "it did not answer" - which is the
    # one distinction this endpoint exists to draw.
    check("1o ...still HTTP 200, so the gui can read the reason", status, 200)

    # Connected, but the frames stopped: a camera unplugged mid-session.
    api.note_upstream(connected=True, error="")
    api.upstream["last_frame"] = time.monotonic() - (A.HEALTH_STALE_S + 1.0)
    _, _, h = await get("/healthz")
    check("1p connected but frames stopped: degraded", h["status"], "degraded")
    check_true("1q ...saying how long for", "no frame for" in h["detail"])

    api.note_frame()
    _, _, h = await get("/healthz")
    check("1r a frame arriving clears it", h["status"], "ok")

    check_true("1s the versions are reported, not guessed",
               h["versions"] == {"heading": A.HEADING_MSG_VERSION,
                                 "recording": A.RECORDING_MSG_VERSION})
    check("1t the target feeder is visible to an operator",
          h["target_reward_site"], "feeder_2")

    # ------------------------------------------------------------- 2. schema
    print("\n2. GET /schema")
    status, ctype, sc = await get("/schema")
    check("2a answers 200", status, 200)
    check("2b it says which direction each way is",
          sorted(k for k in sc if not k.startswith("$")),
          ["accepts", "sends", "title", "transport", "versions"])
    check("2c everything this socket sends",
          [m["properties"]["type"].get("const") for m in sc["sends"]["oneOf"]],
          ["heading", "recording", "set_target_result", "configure_experiment_result"])
    check("2d ...and both commands it accepts",
          [m["properties"]["type"]["const"] for m in sc["accepts"]["oneOf"]],
          ["set_target", "configure_experiment"])
    check("2e the versions match the code",
          sc["versions"], {"heading": A.HEADING_MSG_VERSION,
                           "recording": A.RECORDING_MSG_VERSION})

    _h = sc["sends"]["oneOf"][0]["properties"]
    # The three things a schema generator gets wrong, and the reason this one
    # is written by hand.
    check("2f near_wall is nullable, because null is not false",
          _h["near_wall"]["type"], ["boolean", "null"])
    # NO PROTOCOL is a verdict about the RIG - the capture server published
    # no delta_angle, so no protocol is in force and there is no rule to
    # judge against. Distinct from null, which means "no frame could be
    # judged": that is a normal thing that happens whenever the rat is not
    # visible, and conflating the two would hide a misconfigured rig behind
    # an ordinary quiet window.
    check("2g decision is an enum WITH null in it",
          _h["decision"]["enum"],
          ["CORRECT", "INCORRECT", "AT_REWARD_SITE", "NO PROTOCOL", None])
    check("2h averaged_keypoints keys are open, and absent when unseen",
          sorted(_h["averaged_keypoints"]["additionalProperties"]["required"]),
          ["frames", "x", "y"])
    check("2i recording is a nullable object, not a bool",
          _h["recording"]["type"], ["object", "null"])
    check("2j ...and carries rel_ns, nullable",
          _h["recording"]["properties"]["rel_ns"]["type"], ["string", "null"])
    check("2k the heading version is pinned as a const",
          _h["v"]["const"], A.HEADING_MSG_VERSION)

    # -------------------------------------------- 3. the socket is untouched
    print("\n3. the WebSocket still owns the port")
    async with websockets.connect(f"ws://127.0.0.1:{port}/") as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
        second = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
    check("3a a new client is still greeted with the recording state",
          first["type"], "recording")
    check("3b ...then the verdicts", second["type"], "heading")

    # Any other path must fall through to the handshake, or adding an endpoint
    # would quietly break clients that connect to a path.
    async with websockets.connect(f"ws://127.0.0.1:{port}/anything") as ws:
        m = json.loads(await asyncio.wait_for(ws.recv(), 2.0))
    check("3c an unrelated path still upgrades to a WebSocket",
          m["type"], "recording")

    # A GET of neither endpoint is the library's business, not ours: it is a
    # WebSocket port, and 426 is the honest answer.
    status, _, _ = await get("/")
    check("3d a plain GET / is Upgrade Required, not a 404", status, 426)

    print("\n4. the paths are forgiving")
    for path, label in (("/healthz/", "a trailing slash"),
                        ("/healthz?from=gui", "a query string")):
        status, _, doc = await get(path)
        check(f"4 {label} still answers",
              [status, doc["service"]], [200, "controller"])

    # GUI integration belongs to msu-neuro-experiment-server/services/gui_web.
    # This suite checks the controller's HTTP/WebSocket surface independently.
    await api.close()


asyncio.run(main())

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("ALL PASS")
