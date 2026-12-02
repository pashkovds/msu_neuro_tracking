# Refactoring — service communication and protocol scalability

The web GUI has moved to
`msu-neuro-experiment-server/services/gui_web`; references to `gui_web/` below
refer to that service. There is no GUI source or deployment in this repository.


Where the four services stand today, what will not survive a second
experimental protocol, and the planned work in the order it should happen.

Scope: `server/` (capture), `gui_web/`, `clients/controller*.py`, and BAS. The
goal is a system where a new protocol — different feeders, no circular arena,
different hardware, a different BAS — costs configuration rather than edits to
shared code, and where the gui can show results from every service and health-
check all of them from one place.

---

## 1. What is good, and must be protected

**The single layout.** `archive_prefix` is one relative, `/`-separated string
that is simultaneously the local directory and the S3 object key, and
`video_tracking/` sits at a level explicitly built to have siblings
([recorder/layout.py](recorder/layout.py)). A new modality needs no API, no
schema negotiation and no registration — it needs that string. This is the
single most valuable scalability property in the system. Every option below is
constrained by "does not weaken this".

**One writer for the recording lifecycle.** The capture server claims the
session and the recording (`mkdir` as the claim, never count-plus-one) and
publishes the result in every `/control` and `/stream` header. There is no
distributed agreement about whether a recording is running, and no counter
service to scale.

**Refusals pass through verbatim.** `gui_web._forward` re-raises the capture
server's status and detail text unchanged, so the rules about when a recording
may start live in exactly one place. Three protocols from now that is the
difference between one rulebook and four.

**An allowlist, not a proxy.** `gui_web.READABLE` names the capture-server
endpoints a browser may read, and each mutating endpoint has its own narrow
body with `extra="forbid"`. The right instinct for a service reachable from the
lab network in front of one that is not.

**State on connect.** Both `gui_web`'s `/ws` and the controller's port 8002
greet a new subscriber with current state rather than only sending deltas, so a
late joiner is correct immediately. Keep this in anything new.

---

## 2. What will not scale

### 2.1 The chain, and the evidence it hurts

`server -> controller -> BAS` puts the controller on BAS's critical path for a
fact the controller does not own. The proof is in `BAS`'s own specification: a
15-second inactivity timeout and a `_broken` output file exist **because** the
recording boundary reaches BAS through a service that can die independently of
the capture server. With a direct subscription, a dead controller costs
verdicts — not the boundary of a data file.

### 2.2 "The controller remains in any experiment" is not true of this controller

`HEADING_MSG_VERSION = 10` is roughly thirty fields of openfield geometry:
`arena_circle`, `feeders`, `wall_margin_px`, `near_wall`, `at_reward_site`,
`target_reward_site`, `target_angle`, heading-to-feeder judging, `set_target`. On a T-maze or a linear
track most of it is meaningless, and BAS is coupled to the whole schema.

What genuinely survives across protocols is *subscribe to frames, window them,
know which recording they belong to, publish*. The judging does not.

### 2.3 The protocol is hardcoded in shared code

[shared/arena.py](shared/arena.py) enforces `^feeder_[1-9]$`, at most nine
points, and an optional circle with radius bounds. A two-port linear track
cannot express its geometry, and the capture server validates against those
rules — so "other feeders, no circular arena" currently means editing a module
every service imports.

### 2.4 No uniform health contract, and one service has none at all

| Service | Health surface |
|---|---|
| capture server | `GET /healthz` |
| data_retrieval_api | `GET /health/live`, `GET /health/ready` |
| gui_web | `GET /state`, `GET /stats` |
| **controller** | **none — no HTTP surface whatsoever** |

"Launch healthchecks of all services and hardware from the gui" is
unimplementable for the controller as it stands, except by opening a WebSocket
and waiting to see whether traffic appears.

### 2.5 gui_web's path to the controller is hand-built, and BAS has none

It has since grown one: `CONTROLLER_URL`, a `/healthz` probe and the heading
overlay. That is the point rather than the counter-example - the controller
got its own client, its own health shape and its own panel, none of it reusable
for the next service. BAS still needs an edge that does not exist, and today's
design implies another hand-built one for every service added.

### 2.6 Four conventions for one job

| Service | Convention |
|---|---|
| capture server | REST + two raw WebSockets |
| gui_web | the sibling template: `/state`, `/schema`, `/notify`, `/ws` |
| controller | bespoke WebSocket, `type` discrimination, no schema, no HTTP |
| the other ~25 services in `msu-neuro-experiment-server` | the template |

Someone writing service #5 has four precedents and no rule.

### 2.7 Four hand-maintained message versions

`HEADING_MSG_VERSION`, `RECORDING_MSG_VERSION`, `/control`'s `v: 1`, the stream
header's `v: 1` — none machine-checked. `gui_web` is the only service that
publishes a machine-readable schema at all.

### 2.8 Wiring is per-consumer environment variables

`SERVER_URL`, `CONTROLLER_URL`, `CONTROLLER_API_BIND` / `CONTROLLER_API_HOST`.
Workable at four services; this is what bites at ten.

---

## 3. Options

### Option 1 — Formalise the chain  **[done]**

Add `/healthz` and `/schema` to the controller; move the recording-lifecycle
message definition into `shared/` so producer and consumer import one copy.
Topology unchanged.

*Small. Fixes nothing structural, but it is strictly on the way to Option 3.*

**Status: done**, minus the `shared/` part, which was dropped on purpose —
BAS lives in another repository and cannot import it, so for BAS the single
source of truth is the published `/schema`, not a shared module. The
controller now serves `GET /healthz` and `GET /schema` on **port 8002
itself**, beside the WebSocket, so nothing new is published or firewalled.
Covered by `tests/test_controller_health.py`.

What it deliberately did **not** fix: BAS still receives the recording
boundary only through the controller, so its 15-second truncation path remains
necessary. W1 is what removes that.

### Option 2 — A lifecycle channel on the capture server

A low-rate `/events` WebSocket on the capture server carrying recording
start/stop, identity change, config change, and capture/encoder state.
[server/routes_ws.py](server/routes_ws.py) already has the shape: a
wait-on-change loop, not a poll, so an idle subscriber costs nothing.

Consequences:

- BAS takes the recording boundary from the authority and the controller only
  for verdicts.
- `gui_web` stops polling `recording/status`.
- BAS's 15-second `_broken` flush becomes a genuine anomaly rather than an
  expected mode of operation.
- Any future service that needs only start/stop no longer has to subscribe to
  a 30 Hz frame stream to get it.

*Highest value per line of code in this document.*

### Option 3 — One contract: every service is a state server

`/state`, `/schema`, `/notify`, `/ws` and `/healthz` on the capture server, the
controller, BAS and future hardware services. `gui_web` becomes a subscriber to
all of them.

This delivers both gui requirements directly:

- **Uniform healthchecks** of every service from one place, because every
  service answers the same question the same way.
- **BAS and controller results in the gui** with no per-service integration:
  each service publishes its own `/schema`, and the gui renders what it is
  told. Protocol-specific detail becomes data rather than code.

It is also the convention the other ~25 services already follow, which is what
makes a new hardware service recognisable to whoever maintains them.

*Real effort. The controller and BAS need the Environment/StateManager shell;
the capture server gains a state projection **alongside** its REST API, not
instead of it.*

### Comparison

| | 1 Formalise | 2 `/events` | 3 State-server |
|---|---|---|---|
| Effort | S | S | M–L |
| Breaks the server→controller→BAS chain | no | yes (lifecycle) | yes |
| Uniform healthchecks from the gui | partial | no | yes |
| Gui shows BAS / controller results | no | no | yes |
| New protocol without editing shared code | no | no | yes (schema-driven) |
| New service without touching others | no | no | partial |
| Extra infrastructure | none | none | none |
| Matches the existing ~25 services | no | n/a | yes |

### Considered and rejected for now: a message broker

NATS / MQTT / Redis Streams, with topics such as `experiment.recording`,
`experiment.verdict`, `svc.<name>.health`. Genuine decoupling and free fan-out.

Rejected at this size: four to six services on one rig do not repay the
operational cost, and the 30 Hz JPEG path must stay off a broker regardless —
so it would run *in addition to* the direct relay, not instead of it. Revisit
at roughly ten services, or when several rigs feed one analysis pipeline.

---

## 4. Planned work

In this order. W1 and W2 are transport; W3 and W4 are what actually makes a
second protocol cheap, and they do not depend on W2 finishing.

### W1 — `/events` on the capture server  *(Option 2)*

A low-rate WebSocket beside `/control` and `/stream`, built on the same
wait-on-change pattern. Payloads: recording started/stopped (the ids,
`archive_prefix`, `started_utc_ns`), identity changed, config changed,
capture/encoder state changed.

- BAS switches its recording boundary to this socket; the controller relay
  stays as the fallback, and the two must agree.
- `gui_web` replaces its `recording/status` polling with a subscription.
- Done when: a service subscribed only to `/events` records correct boundaries
  with the controller stopped.

### W2 — The state-server contract, one service at a time  *(Option 3)*

Convert in this order, because each step unlocks the next:

1. **controller** — it has no HTTP surface and the most protocol-bound schema,
   so it gains the most and is the prerequisite for the gui dashboard.
2. **BAS** — so its results are displayable without bespoke integration.
3. **capture server** — a state projection beside the existing REST API.
   Frames stay where they are (see §5).

Then `gui_web` grows a subscriber list rather than an allowlist per service,
and the health dashboard is one view over uniform `/healthz` plus `/state`.

- Done when: adding a hardware service makes it appear in the gui's health
  view with no change to `gui_web`.

### W3 — Split the controller: agnostic core + protocol judge

Do not keep the controller general by growing its message; v9 is already
~30 fields. Split it:

- **Core** (survives every protocol): subscribe to `/control`, window the
  frames, track the recording, publish, serve commands.
- **Judge** (per protocol) behind a stable interface: given a window of frames
  and the protocol's geometry, return a verdict document.

The core's message carries the window, the counts and the recording; the
judge's output is nested under one key with its own schema and version. BAS
then depends on the core's envelope, not on openfield geometry.

- Done when: a second judge can be dropped in without touching the core, and
  BAS keeps working against a protocol it has never seen (ignoring the verdict
  block it does not understand).

### W4 — Arena geometry as a per-protocol document

Replace [shared/arena.py](shared/arena.py)'s hardcoded `feeder_[1-9]` and
optional circle with a per-protocol schema the protocol supplies. The capture
server validates the geometry document against that schema without knowing what
a T-maze is; the gui reads the same schema to decide what to draw and which
settings to offer — which is also how "protocol-specific gui settings" stops
being code.

Keep two properties the current validator gets right: the ids must stay safe as
path segments (`safe_id`), and a bad optional element must cost only itself, as
a bad circle currently costs the circle and not the feeders.

- Done when: a linear-track protocol runs with no edits to `shared/`,
  `server/` or `gui_web/`.

---

## 5. The invariant across all of it

**The frame path does not move.** 30 Hz JPEG with ack credit stays a direct
WebSocket relay from the capture server's `LatestStore` to the viewer. No state
manager, no event channel, no broker ever carries frames. The moment they do,
the property that an idle socket costs nothing is gone — and that property is
why one `/control` and one `/stream` client can share a rig without starving
the capture thread.

Low-rate facts go through the mechanisms above. Pictures do not.
