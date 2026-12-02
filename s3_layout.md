## Target layout

**/rnd-behavioral-experiments/experiment_data** - root folder for all results

We have several detalization levels:

1. Arena
2. Protocol
3. Animal
4. Experiment

Output path example:

/rnd-behavioral-experiments/experiment_data/open_field/angle_navigation/KK3/2026_10_15_session_1/behavior_analysis/Grishenko_rat_angle_navigation_KK3_2026_10_15_session_1.json

— arena_id (‘open_field’)

— — protocol_id (‘angle_navigation’)

— — — protocol_metadata.json

— — — rat_id (‘KK3’)

— — — — <rat_id>\_metadata.json

— — — —  yyyy_mm_dd_experiment_id (‘2026_10_15_session_1’)

— — — — — <experiment_id>\_metadata.json

— — — — — video_tracking

— — — — — — recording_xxxxx_yyyy.mm.dd_hh.mm (recording_00001)

— — — — — — — manifest.json

— — — — — — — cameras

— — — — — — — — camera_id (‘cam0’)

— — — — — — — — — video

— — — — — — — — — — vid_xxxxx.mp4

— — — — — — — — — — vid_xxxxy.mp4

— — — — — — — — — — ……………..

— — — — — — — — — frames

— — — — — — — — — — frames_xxxxx.parquet

— — — — — — — — — — frames_xxxxy.parquet

— — — — — — — — — — ……………..

— — — — — — — — — analysis

— — — — — — — — — — keypoints_xxxxx.parquet

— — — — — — — — — — keypoints_xxxxy.parquet

— — — — — — — — — — ……………..

— — — — — behavior_analysis

— — — — — — <operator_surname><protocol_id>\_rat<rat_id>\_<experiment_id>.json

### Identifiers

`arena_id`, `protocol_id`, `rat_id` and `operator_id` are not invented by the rig.
They are issued by a separate registry service and fetched over HTTP, so that the
same rat or the same protocol carries one id across every machine in the lab.

Until that service exists they are read from `.env` as fixed placeholders, which
is enough to exercise the whole layout end to end:

```
ARENA_ID=test_arena
PROTOCOL_ID=test_protocol
RAT_ID=test_rat
OPERATOR_ID=test_operator
```

`experiment_id` is the exception: it is derived locally rather than fetched, from
today's date and the session counter - `<yyyy_mm_dd>_session_<n>`, where `n` is one
more than the highest `session_<n>` already present for that rat. The counter runs
over the rat's whole history rather than restarting each day, so a session number
is never reused for one animal and the dates stay in the name for reading:

Session dates and the minute in recording folder names use the capture server's
`RECORDING_TIMEZONE` setting, defaulting to Moscow local time (`+03:00`). This
does not change UTC metadata timestamps or monotonic video timing. Existing
session and recording names are never renamed automatically.

```
2026_10_15_session_1
2026_10_16_session_2
```

One rat is run on one machine at a time, so the counter has no second writer to
race against: the highest `session_<n>` already stored is the whole truth about
what has been used.

###   
protocol_metadata.json

Parameters the protocol fixes rigidly. Changing any of them makes it impossible to analyse experiments run under this protocol together. For example, the approach zone around the feeder must not be changed, or the rats would not be in equal conditions.

This document is **authored before the experiment and uploaded to the protocol
prefix**, not inferred by the rig. It is the input to a session rather than a
by-product of one: the operator picks a protocol in the gui's Identity panel,
this file is read, and the arena layout follows from it - how many feeders
exist, what each zone is for, which threshold defines its margin. The operator
maintains this file by hand. Recording and archive publishing never create or
overwrite `protocol_metadata.json`, either locally or in S3. The operator
may correct where those zones sit; they cannot add a zone the protocol does not
declare, and a protocol that has never been authored cannot be recorded against
at all.

That is the whole point of the layering. If the rig could write this file from
whatever happened to be on screen, then "the protocol" would mean "whatever the
last operator did", and two sessions could claim the same protocol_id while
testing different tasks. Reading it instead makes the comparison the directory
structure promises actually hold.

Every distance here is in SOURCE pixels - the camera's own grid, never the
viewer's canvas or the resized JPEG. The scale that converts them to
centimetres is `pixels_per_cm`, and it lives in each session's
`experiment_metadata.json` rather than here, because it is measured per session
on the picture as it stands that day. The consequence is deliberate and worth
being explicit about: the same 40 px approach zone is a different number of
centimetres after the camera is moved, and nothing in this file will say so.
What the protocol fixes is the geometry in pixels; what a session records is
the scale that was true while it ran.

```
{
  "protocol_id": "angle_navigation",
  "arena_id": "open_field",
  "description": "The rat navigates to a target feeder. Every frame is scored on whether its heading points at that feeder.",
  "camera_params": {
    "width": 1280,
    "height": 720,
    "fps": 30
  },
  "services_params": {
    "controller_window_ms": 100
  },
  "environment_params": {
    "zones": [
      {
        "id": "arena",
        "entity": "static",
        "shape": "circle",
        "margin_param": "wall_margin_px",
        "margin_type": "concentric_inner",
        "quantity": 1
      },
      {
        "id": "feeder",
        "entity": "reward",
        "shape": "point",
        "margin_param": "feeder_radius_approach_px",
        "margin_type": "concentric_outer",
        "quantity": 4
      },
      {
        "id": "sound",
        "entity": "stimulus",
        "shape": "external",
        "quantity": 1
      }
    ],
    "stimulus_params": [
      {
        "id": "sound",
        "duration": "adaptable",
        "power_db": 60
      }
    ],
    "reward_params": [
      {
        "id": "feeder",
        "reward_type": "water"
      }
    ]
  },
  "thresholds": {
    "feeder_radius_approach_px": 40,
    "delta_correct_angle_deg": 20,
    "wall_margin_px": 40
  }
}
```

`zones` is the arena's furniture, one entry per *kind* of thing rather than one
per thing. It replaces the older `num_feeders` / `feeder_ids` pair, which could
only ever describe feeders: a protocol that adds a lever, a nose-poke or a
second sound source now says so in the same table instead of needing a new
field.

| field | meaning |
| --- | --- |
| `id` | the zone's name. With `quantity` 1 it is used as it stands; above 1 the instances are `<id>_1`, `<id>_2` ... and the bare `id` names the class. |
| `entity` | `static`, `reward` or `stimulus` - what the zone is *for*, which is what an analysis groups by. |
| `shape` | `circle`, `point` or `external`. It sets how the gui draws the zone; `external` is a zone with no place on the picture (a speaker, a houselight) and so is drawn not at all. |
| `margin_param` | the key in `thresholds` that gives this zone its margin. A reference rather than a number, so the threshold is stated once and cannot drift between the two blocks. Omitted when the zone has no margin. |
| `margin_type` | which side of the boundary the margin occupies. `concentric_outer` is a ring outside the zone - the approach disc around a feeder. `concentric_inner` is a band inside it - the near-wall zone, which is the arena circle's radius *minus* `wall_margin_px`, not plus. |
| `quantity` | how many of this zone exist. The operator cannot change it; placing one fewer feeder than the protocol declares is a mismatch to report, not a layout to accept. |

`thresholds` is **obeyed, not merely recorded**. The capture server resolves each
judging number as

```
the authored protocol  ->  this arena's own  ->  this server's .env
```

and publishes the answer in every frame header, so the controller's verdicts are
made with the protocol's numbers without the controller knowing a protocol
exists. The gui displays them and refuses to edit them, and so does the server:
`PUT /static_keypoints` answers 409 for any of the three. The lower two layers
are what is left when no protocol could be read — a rig being brought up, a
bucket that will not answer — which the gui shows in amber, because it means
the session is pinned to nothing.

This is why `margin_param` is a reference rather than a number. The zone says
which threshold gives it its margin; the threshold is stated once; and the
number the rig applies, the number in the frame header and the number in the
manifest are the same number by construction.

`stimulus_params` and `reward_params` carry the settings of a zone that delivers
something, keyed by `id`. They name the *class* - `feeder`, not `feeder_1` -
because the reward is a property of what all the feeders are, while where each
one sits is a property of the session and belongs in `zone_positions`. Every
`id` here must match a zone above, and every `margin_param` must match a key in
`thresholds`; either dangling is a fault in the authored protocol and is
reported rather than written past.

### rat_metadata.json

The animal's own properties - the ones that do not change from session to session.
Its age at any given session is `date_of_birth` against that session's date, so it
is derived rather than stored and can never go stale.

Anything that *does* change between sessions - the deprivation period, the weight
on the day - belongs in that session's `experiment_metadata.json`. Kept here it
would be overwritten by the next session, and the record of what the animal's state
actually was during an earlier experiment would be gone.

```
{
  "id": "KK3",
  "date_of_birth": "2025-04-12"
}
```

### experiment_metadata.json

Parameters that may change between sessions of the experiment without losing compatibility within the protocol (for example, an update of the tracking model).

The four ids restate where the file sits in the tree. That is deliberate redundancy:
a metadata file that has been copied out of its directory still says which rat, which
protocol and which arena it describes, and a file that disagrees with its own path is
a fault that can be detected rather than a silent mix-up.

`zone_positions` is where every zone the protocol declares actually sat during
this session, in SOURCE pixels. One entry per *instance*, so a protocol with
`"id": "feeder", "quantity": 4` wants `feeder_1` .. `feeder_4` here, and the
`arena` zone wants the single `arena`. A `point` zone carries `center` only -
its extent comes from the protocol's `margin_param` - while a `circle` zone
carries `center` and `radius`. Zones of shape `external` have no position and
do not appear.

At recording start, the server passes its adopted protocol to the recorder.
The recorder saves that snapshot in `journal.sqlite` and uses it together with
the recorded arena geometry to generate `zone_positions`, both at normal stop
and during crash recovery. Finalization does not reread the protocol from S3
or let a stale local `protocol_metadata.json` replace the adopted definition.
Historical journals without a snapshot retain the local-file fallback.
Authored protocol files remain manually maintained inputs and are never written
by recording, recovery or publishing.

This is the half the operator is allowed to change. The protocol says four
feeders exist and what the approach zone around one means; this file says where
those four were on the day, because the furniture gets moved between sessions
and a position recorded in the protocol would be a position silently rewritten.

`pixels_per_cm` sits in `tracking_params` for the same reason: it is measured in
the gui ("set meterage": draw a segment across something of known length and
type that length in centimetres) on the picture as it stands this session. It is
in SOURCE pixels. There is no environment fallback: metadata without a measured
scale carries null, and starting a new recording requires a measured scale.

`recordings` lists the recording directories under `video_tracking/` that this session
produced, so the session can be read without walking the tree. Each of those carries
its own `manifest.json`, which remains the authoritative, hashed record of what was
actually captured. Where `zone_positions` says where things were for the session,
a manifest says where they were for one recording - so a mid-session nudge of a
feeder is visible in the manifests even though this file holds a single answer.

```
{
  "experiment_id": "2026_10_15_session_1",
  "rat_id": "KK3",
  "protocol_id": "angle_navigation",
  "arena_id": "open_field",
  "operator": "test_operator",
  "tracking_params": {
    "yolo_model_path": "path-to-best.pt",
    "yolo_conf": 0.3,
    "yolo_vis_min": 0.25,
    "primary_conf_margin": 0.1,
    "pixels_per_cm": 9.6
  },
  "zone_positions": [
    {
      "id": "arena",
      "center": [640, 360],
      "radius": 330
    },
    {
      "id": "feeder_1",
      "center": [500, 300]
    },
    {
      "id": "feeder_2",
      "center": [700, 200]
    },
    {
      "id": "feeder_3",
      "center": [420, 480]
    },
    {
      "id": "feeder_4",
      "center": [800, 500]
    }
  ],
  "recordings": [
    "recording_00001_2026.10.15_11.20",
    "recording_00002_2026.10.15_11.48"
  ]
}
```


### Authored device mappings (current format)

`environment_params.reward_devices` lists individual reward zone instances, e.g.
`{"id":"feeder_1","reward_type":"water","hardware_ip":"192.168.2.251"}`.
The physical feeder services resolve these mappings through the hub at startup;
service API ports are deployment configuration. `feeder_0` is a separate mock
reserve, not a protocol zone or a reward device. Physical angle-navigation zones
are `feeder_1` through `feeder_4`.

`environment_params.stimulus_devices` describes nonspatial devices, e.g.
`{"id":"sound","type":"sound_device","duration":"adaptable","power_db":60}`.
These do not require entries in `zones`. Reward device IDs must reference declared
reward zone instances. Historical `stimulus_params` and `reward_params` remain
readable; they are not rewritten when old experiments are loaded.

A corrected copy of the current `openfield/angle_navigation` metadata is in
`output/protocol_metadata.corrected.json`. It fixes only the two JSON punctuation
errors from the S3 object and is provided for review; it does not change S3 or
the local demo catalog.


### Smart target selection in session metadata

`<session>_metadata.json` has a top-level boolean `smart_target_selection`,
false by default. This records the operator's choice in the web UI before
recording. The recorder freezes it in its journal at start and uses that same
value during normal finalization and crash recovery. It is not a protocol
metadata field. Switching this mode between recordings starts a new session
so a session JSON never describes recordings made with different modes.
