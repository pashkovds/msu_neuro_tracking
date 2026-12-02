# Controller behaviour

## Reward-site protocol

Reward locations are explicit zone IDs such as `feeder_2`, not numeric slots.
Controller heading/BAS state use `target_reward_site` and `at_reward_site`;
heading counts use `at_target_reward_frames` and `at_target_reward_site_ratio`.
`at_reward_site` can identify any visited reward site; the count and ratio refer
to the selected target. The controller/BAS arrival value is `AT_REWARD_SITE`.

Set targets with `{"type":"set_target","reward_site":"feeder_2"}` (or null
to clear). Acknowledgements carry `target_reward_site`. BAS commands/configuration
use `reward_pool` with string IDs. `BAS_REWARD_POOL` is preferred; numeric entries
in the legacy `BAS_FEEDER_POOL` setting are converted to `feeder_N` IDs.

Hub intents use `selector.reward_site`, and `reward.dispense` bindings are keyed
by zone ID. BAS reward recommendations retain `feed_now` and `feeder` (whose value
is now a string ID); forwarded `params.bas_trigger` uses `provide_reward`,
`feeder`, and `reward_reason: "at_target_reward_site"`. Bridge status reports
`last_reward_site`. Resource registration reports `meta.reward_site_env` from
`REWARD_SITE=feeder_2`; `FEEDER_SLOT=2` remains a compatibility fallback.

Deploy the updated controller, BAS, hub, resource adapters, and GUI together;
the renamed wire keys and arrival values replace the previous contract.


> **Three of the numbers below are now per-arena.** `DELTA_ANGLE`,
> `FEEDER_RADIUS_PX` and `WALL_MARGIN_PX` can be set for the running source in
> the gui's **arena** panel ("Target angle Delta, deg.", "Feeder zone, px",
> "Wall margin, px"), where they are stored beside the feeders, published in
> every frame header, applied by the controller in place of its own `.env`,
> and recorded in the manifest. The variables remain the default for a source
> that has not set one. Two of the three are distances in camera pixels, so
> they describe this camera in this position - the same reason the feeders and
> the scale are stored per source.

What the `controller` judges, which keypoints it trusts, and how the feeders
it aims the rat at are placed.

## Feeders (static keypoints)

Feeders are fixed points in the arena that the operator marks on the live
picture. The server keeps them and sends them with every frame, so the
controller, the gui and any other `/control` client all see the same set.

**Placing them, in the `gui` window:**

| Key / mouse | Effect |
|---|---|
| `K` | edit mode on / off. A hint bar appears, and the feeders are drawn larger |
| `1` … `9` | choose `feeder_1` … `feeder_9`; a crosshair follows the cursor |
| left click | put the chosen feeder there. **Saved immediately**; clicking again moves it |
| `C` | draw the **arena circle**: click its centre, then any point on its edge. The circle follows the cursor in between, and is saved on the second click |
| `Delete` / `Backspace` | remove the chosen feeder, or the arena circle after `C` |
| `Esc` | un-choose (a half-drawn circle is dropped); a second `Esc` leaves edit mode |

The arena circle is the boundary of the arena: it is drawn on the gui picture
in white, on the controller's map in grey, and travels in every frame and every
heading message so other programs can draw it too. **Nothing is judged by it** —
it is the room, not a rule. It is stored per source beside that source's
feeders, and a `PUT` that only moves feeders leaves it alone.

The live picture keeps running, so the camera must not move while you place
them. The server's answer shows at the bottom of the window: `saved feeder_2`,
or the reason it refused.

- **One set per source.** The camera and each replayed video file have their
  own feeders, because they are different pictures. Placing is only possible
  while a source is running.
- **Not while recording.** A recording's manifest stores the feeders in force
  at its start (`arena` section), so moving one mid-run is refused. Stop,
  move, start again.
- **A different picture shape hides them.** If the camera now delivers another
  aspect ratio than the one the feeders were placed on, the server stops
  sending them and says `re-place them`. A camera that was *moved* cannot be
  detected: glance at the feeders on the gui picture before each session.
- **Stored in `config/arena/static_keypoints.json`** (git-ignored). The server
  runs as root but hands the file, and a root-owned `config/arena/`, to the
  owner of `config/` (or `RECORD_UID`/`RECORD_GID`), so it stays editable
  without `sudo`. If no such owner exists, it saves anyway and warns.

Without the gui (on Windows the gui is not started by Compose), set them from a
script — coordinates are 0..1 of the picture:

```bash
curl -X PUT localhost:8000/static_keypoints -H 'Content-Type: application/json' \
     -d '{"points": [{"name": "feeder_1", "x": 0.15, "y": 0.2},
                     {"name": "feeder_2", "x": 0.85, "y": 0.25}]}'
```

The **at-feeder zone** uses the protocol's `feeder_radius_approach_px`, in pixels
of the camera frame. The server sends it with the feeders as `feeder_radius_px`.
The GUI and controller draw it as a circle around the feeder center. The rat
is at a feeder when its **nose** is strictly inside the circle. If the nose is
unavailable at `VIS_MIN`, the controller uses the **neck**. The reach test works
without a usable heading. If both points are unavailable, there is no reach.
A radius of `0` disables the zone.

## Target and verdict (CORRECT / INCORRECT)

The controller answers one question per frame: **is the rat facing its
target feeder?**

The target feeder is chosen by `TARGET_FEEDER` at startup, or at any time by a
program sending `set_target` (below). The **target direction** runs from the
rat's **nose** to that feeder, recalculated every frame as the rat moves: is
the feeder in front of its snout? **With no target feeder there is
nothing to face**, so every frame is `NO TARGET` and nothing is judged.

The rat's **heading** is the **neck → nose** direction. When the nose is not
detected or is below `VIS_MIN`, the heading uses **back → neck** and the target
direction uses **neck → feeder**, marked `(neck)`. The neck must be visible
in both cases; the back is required only for the fallback. The tail does not
affect orientation. A visible nose with a missing neck does not trigger a
fallback. The selected vector must be at least one source pixel long. The frame is
**CORRECT** when the heading is within `DELTA_ANGLE` of the target direction,
**INCORRECT** otherwise.

| Variable | Meaning | Default |
|---|---|---|
| `TARGET_FEEDER` | the target feeder at startup, `1`..`9`; blank = none until `set_target` | blank |
| `DELTA_ANGLE` | **half**-width of the accepted sector, degrees | `20` |
| `HEADING_NECK_FALLBACK` | `0` disables the back → neck fallback when the nose is unavailable | `1` |
| `WALL_MARGIN_PX` | how close to the arena circle counts as `near_wall`, in pixels of the camera frame | `40` |

**Bearings are compass-style:** `0` = up on the image, increasing clockwise, so
`90` is right, `180` down, `270` left. Headings and target directions are
measured in pixels, so a 16:9 frame does not skew them.

**States.** Each frame gets exactly one; the first that applies wins:

| State | When | Judged |
|---|---|---|
| `NO HEADING` | no rat detected | no |
| `NO TARGET` | no feeder is targeted, or its position is unknown (never placed, or not sent) | no |
| `AT_REWARD_SITE` | the nose, or neck if the nose is unavailable, is closer than `feeder_radius_approach_px` to the **target** feeder | no |
| `NO HEADING` | neck unavailable; or nose unavailable and back unavailable/fallback disabled; or the selected vector is shorter than one pixel | no |
| `CORRECT` / `INCORRECT` | otherwise | yes |

**Unjudged is not wrong.** `NO HEADING`, `NO TARGET` and `AT_REWARD_SITE` are never
counted as `INCORRECT`. "The rat faced the wrong way" and "we could not see
the rat" are different facts. `AT_REWARD_SITE` in particular is never `CORRECT` either:
the rat is at the feeder, not orienting towards it, and so close to the feeder
the direction to it means nothing. A rat at another feeder is still judged on
whether it faces the target.

Printed per frame:

```
[controller] CORRECT   feeder_2  target 68 deg  heading 76 deg  off by +9 deg
[controller] INCORRECT feeder_2  target 64 deg  heading 138 deg  off by +73 deg  (neck)
[controller] AT_REWARD_SITE
```

Edge cases: the boundary is inclusive, `DELTA_ANGLE=0` accepts only the exact
bearing, and `DELTA_ANGLE=180` accepts everything — a deliberate "always
correct" control condition.

**What the fallbacks cost:**
- **back → neck** is the body axis, not where the head points. A rat whose body
  points past the feeder but whose head is turned to it is CORRECT with the nose
  and can be INCORRECT with the fallback. Set
  `HEADING_NECK_FALLBACK=0` if that misleads.
- **the neck as origin** starts the target line a head-length further back.
  When the rat points past a close feeder, the miss looks smaller from there
  (by up to about 11° for a 4 cm head 20 cm from the feeder), so a `(neck)` frame
  near the feeder is judged a little more leniently. In a judged frame the
  selected nose or neck point is at least `feeder_radius_approach_px` from the
  target feeder.

All of these are read **once, at startup**, and only by the `controller`
service. They are not in the control panel, so after editing `.env`:

```bash
docker compose up -d controller
```

## The window: an arena map

The window is a top-down map of the camera frame, drawn to scale, showing
exactly what was judged:

| Drawn | Meaning |
|---|---|
| small **blue** dot + name | a feeder |
| larger **orange** dot + name, with a thin circle | the **target** feeder and its `AT_REWARD_SITE` zone; the circle is drawn thicker while the rat is inside it |
| grey box | the rat's detection box |
| grey schematic rat | fitted to the box and turned to the heading; dim when there is no heading |
| white dot | the origin of the vectors: the nose; hollow when it fell back to the neck |
| dashed green line + shaded wedge | the target direction to the feeder and the accepted sector `± DELTA_ANGLE` |
| thick **green** / **red** arrow | the heading, inside / outside the sector; grey when not judged |

Green and red mean the verdict and nothing else: the rat is grey, the feeders
blue, and the target feeder orange rather than red. A red arrow pointing at a
red circle would read as "it points at the red thing, so it is right".

Above the map: the state and `feeder_2  target 68°  heading 76°  off by +9°`.
Below it: the heading API's last message (`decision` - green, red, orange for
`AT_REWARD_SITE`, grey for null - `angle_consistency`, `target_changed`), then `delta`, `vis_min` and the zone radius, then the frame
status. `CONTROLLER_MAP_WIDTH` (default `640`) sets the map's width.

## Heading API (averaged verdicts, target commands)

The controller publishes what it judges, for programs rather than people. A
WebSocket on **`ws://localhost:8002`** pushes one `heading` message every
`CONTROLLER_PUBLISH_MS` (default `100`), summarising exactly the frames
received since the previous message, plus a `recording` message whenever a
recording starts or stops. Tell them apart by `type`.

- **`decision`** — `CORRECT` / `INCORRECT` from the **mean of each judged
  frame's own difference** (heading − target). Not mean heading minus mean
  target: with a moving target those differ, and only the first is "how far
  off it faced, on average".
- **`decision` is `AT_REWARD_SITE`** when no frame in the window was judged and
  at least one was `AT_REWARD_SITE`. Frames with no rat or no heading around them
  (the head hidden in the feeder) do not change that; a single judged frame
  does - a window mixing the two is decided by the judged frames.
- **`decision` is `null`** when the target feeder changed during the window
  (always), when nothing was judged and nothing was at the feeder (no rat,
  `NO TARGET`), or when the differences cancelled out exactly.
- Frames off by +60° and −60° in one window average to about 0° and decide
  `CORRECT`. `diff_consistency` (about 0.5 there, 1.0 when every frame agrees)
  says the window disagreed with itself; filter on it if that matters.
- Counts say what went in: `frames`, `detected_frames`, `judged_frames`,
  `at_target_reward_frames`, `neck_heading_frames` (no nose: heading and target
  both measured from the neck).
- **`target_distance_px`** is the distance from the window's mean head position
  to the target feeder center. Each frame contributes the nose, or the neck
  when the nose is unavailable. The field is `null` without a usable head
  position or a placed target.
- **`near_wall`** says the rat is hugging the arena's edge:
  `dist_to_wall_px = arena_circle.r − |mean back − arena centre|`, and
  `near_wall = dist_to_wall_px ≤ WALL_MARGIN_PX` (`.env`, default `40` px,
  echoed as `wall_margin_px`). Both are `null` — not `false` — without a
  position or without an arena circle drawn; a negative distance is a rat
  detected outside the circle and still counts as near the wall.
- **`at_reward_site`** is the feeder the rat is standing at — **any** feeder, not
  only the target — or `null`. The controller applies the same nose or neck
  distance test to every feeder. The nearest wins if zones overlap. The window
  reports the feeder with the most qualifying frames. The
  `decision == "AT_REWARD_SITE"` field is specific to the target:
  a rat at feeder 1 while feeder 3 is the target reports `at_reward_site: "feeder_1"` and is
  still judged on whether it faces feeder 3.
- **Ratios** for the window: `detected_ratio`, `judged_ratio` and
  `at_target_reward_site_ratio` over `frames`; `nose_fallback_ratio` and
  `target_from_neck_ratio` over `judged_frames`, because they say what share of
  the *measurements* leaned on the neck rather than what share of the window
  did. The two fallback ratios are equal today — since the target vector starts
  at the nose, both fall back together.
- **`arena_circle`** is that boundary, in the same pixels as `back`:
  `{x, y, r}`, or `null` until one is drawn. It comes from the last frame of
  the window, not averaged - it changes only when somebody redraws it - and a
  window with no frames at all still reports the arena it last knew.
- **`feeders`** is where they are, in those same pixels:
  `{"feeder_1": {"x", "y"}, ...}` keyed by name, so
  `feeders[target_reward_site]` is the target's place and
  `at_reward_site`'s too. `{}` — never `null` — when the source has no feeders
  placed. Same terms as the circle: the last frame's copy, kept across empty
  windows, cleared when a frame stops carrying them. The capture server
  publishes the same points normalized, as `static_keypoints`; the name
  differs here because these are in pixels. Nothing in the verdict is read
  from this copy — it is relayed so a client can draw the feeders a decision
  was about without subscribing to the capture server as well. Added in
  **v10**.
- **`averaged_keypoints` is where the rat was** — one entry per keypoint the
  window saw above `vis_min`, `{x, y, frames}` in **pixels** of `source_size`
  (sent with them, so `x / source_size[0]` normalizes). Ordinary means of the
  positions, not circular ones. A keypoint no frame showed is absent, and
  `frames` says how many frames each mean rests on. None of them are read by
  any rule; they do not depend on the verdict, so a window that judged nothing,
  or has no target feeder at all, still reports where the animal was. For a
  single position, `averaged_keypoints["back"]` is the usual choice: the back is
  the one body point the head and the tail cannot swing away from the trunk.

**The recording a window belongs to** rides every message as `recording`
— `{active, experiment_id, recording_id, rel_ns}`, enough to attribute the
window. Each start and stop also gets a message of its own, carrying the
things that cannot change while a recording runs:

```json
{"type": "recording", "v": 1, "active": true,
 "experiment_id": "2026_10_01_session_2",
 "recording_id": "recording_00007_2026.10.01_14.22",
 "archive_prefix": "experiment_data/arena_1/openfield/KK3/2026_10_01_session_2",
 "identity": {"arena_id": "arena_1", "protocol_id": "openfield",
              "rat_id": "KK3", "operator_id": "ab"},
 "started_utc_ns": "1789900000000000000", "rel_ns": "41200300000"}
```

This is what lets another service record alongside an experiment without
talking to the capture server or the gui at all. `archive_prefix` is the
session folder — relative, `/`-separated, and the same string as the S3 key
prefix — so a subscriber joins it onto its own mount and writes beside
`video_tracking/`.

- A message arrives on each **edge**, and once to every client **on connect**,
  so one attaching mid-recording is not left waiting for the stop.
- **Key on `recording_id`.** Recordings of one session share an
  `experiment_id` and an `archive_prefix`; watching `active` alone makes two
  consecutive runs look like one.
- **`rel_ns` is the recording's own clock** — nanoseconds since it
  started, on the rig's monotonic clock, the same one the video and keypoints
  use. Anything recorded alongside an experiment should be stamped with it;
  `sent_utc_ns` is this machine's wall clock and drifts against the rig.
- `recording` is `null` only when nothing is being recorded. A window that saw
  no frames still reports the run — before v9 it did not, and a one-interval
  camera stall read as a stop.
- `archive_prefix` is `""` if the controller could not reach the capture
  server for it; the start is still announced, because silence looks exactly
  like "no recording started".

### Health and schema (HTTP, same port)

The controller answers two HTTP requests on the port its WebSocket listens on:

```bash
curl -s http://localhost:8002/healthz | python -m json.tool
curl -s http://localhost:8002/schema  | python -m json.tool
```

`/healthz` reports liveness **as the controller sees it**: `status` is `ok` or
`degraded`, with `detail` saying why in words — not connected to the capture
server, connected but no frame yet, or frames stopped for over 2 s. It also
carries `upstream.last_frame_age_s`, how many clients are attached, how many
messages have gone out, the target feeder, and the recording in force.

Three outcomes, and they mean different things:

| What you get | What it means |
|---|---|
| no answer / timeout | the process is gone, or its loop is wedged |
| `200` with `"status": "degraded"` | the controller is fine; its source is not |
| `200` with `"status": "ok"` | judging and publishing |

It is **always** HTTP 200, so a reader can tell the second case from the
first — a 503 would make the fetch itself fail and merge them.

Whether a recording is running is **not** health: a controller judging an
unrecorded session is `ok`.

`/schema` is the JSON Schema of every message in this section, split into
`sends` and `accepts`. Point a new subscriber at it rather than transcribing
field lists — it carries the version numbers too.

Note for a `docker compose healthcheck`: check that the endpoint **answers**,
not that it says `ok`. Keyed on `ok`, the controller would be restarted every
time the capture server restarts, which is precisely the case it is reporting
correctly.

**Choosing the target feeder** is a command on the same socket:

```json
{"type": "set_target", "reward_site": "feeder_2"}        // judge against feeder_2
{"type": "set_target", "reward_site": null}     // no target: nothing is judged
```

The reply goes to the sender only:
`{"type": "set_target_result", "ok": true, "target_reward_site": "feeder_2", "known": true}`.
`known: false` means the feeder is not placed (or no frame has arrived yet):
the command is kept, and frames are `NO TARGET` until it appears. After
`"feeder": null` it is always `false`: there is no target. A bad command
gets `ok: false` with a `detail`; the connection stays open.

The window in which the target changes gets `target_changed: true` and
`decision: null`. The next one is judged against the new feeder. **Which
feeder was the target when is not written into the recording** — log the
heading messages (they carry `target_reward_site`, frame ids and capture times) if
the analysis needs it.

Full message and a client example: [API reference §2.7](../tech_summary.md#27-controller-websocket-port-8002--verdicts-recording-lifecycle-target-feeder).

| Variable | Meaning | Default |
|---|---|---|
| `CONTROLLER_PUBLISH_MS` | interval between messages, ms (10–10000) | `100` |
| `CONTROLLER_API_BIND` | host address the port is published on | `127.0.0.1` |
| `CONTROLLER_API_PORT` | host port | `8002` |

The socket has no login and can change the experiment's target: keep it on
`127.0.0.1`, or a trusted network or VPN.

Quick look from the rig:

```bash
python - <<'PY'
import asyncio, json, websockets
async def main():
    async with websockets.connect("ws://localhost:8002/") as ws:
        await ws.send(json.dumps({"type": "set_target", "reward_site": "feeder_1"}))
        for _ in range(10): print(await ws.recv())
        # the first message is the recording state, then one verdict per
        # CONTROLLER_PUBLISH_MS
asyncio.run(main())
PY
```

---

## Keypoint confidence (`VIS_MIN`)

Every keypoint arrives with its own confidence — the third number in each
`[x, y, v]` triple, straight from the model. `VIS_MIN` is the floor below
which a joint is treated as **not found**:

| Window | What the floor decides |
|---|---|
| `controller` | needs **neck and nose**, or **back and neck** when the nose is unavailable and fallback is enabled; the nose (or fallback neck) is also the origin of the target direction |
| `gui` | draws only joints above it, and only connects a skeleton line when **both** of its ends are above it |

```bash
VIS_MIN=0.25        # the default
```

**The bounding box is not affected.** It comes from the *detection* score
(already filtered by `YOLO_CONF`), which says nothing about whether any
individual joint was localized. A confident box around a rat whose neck the
model could not find is exactly the case this floor is about — and it is why
the gui can look right while the controller says `NO HEADING`.

**One number, two windows.** The server publishes the live value in every
payload, so the two can never disagree about what counts as a found keypoint.
It does **not** apply the floor itself: low-confidence keypoints are still
sent and still recorded. A display threshold must never decide what the
archive keeps — the Parquet chunks store every point, with `confidence` and a
`valid` flag, so you can re-ask the question later with a different floor.

**Tunable live from the control panel** (Detection frame, *visibility*),
exactly like `YOLO_CONF` — with one difference: a running recording does **not**
lock it. `YOLO_CONF` is frozen mid-run because the manifest records the
threshold the run was made with; `VIS_MIN` changes nothing that is captured
or archived, so there is no reason to stop an experiment to adjust what your
own windows draw.

**To see the actual numbers,** press **V** in the gui window. It prints the
floor in force and every keypoint's confidence for the last frame, marking
each `ok` or `LOW`:

```
[gui] ---- keypoint confidence (frame 8412) ----
  floor (vis_min) 0.25
  track 0  score 0.88  <- the controller judges this one
    nose      0.913  ok
    tail      0.104  LOW
```
