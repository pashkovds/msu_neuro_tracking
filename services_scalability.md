# Making the services independent of particular experiment protocols

Revised proposal based on the local `videoserver_mwe` and sibling
`msu-neuro-experiment-server` implementations inspected on 2026-10-14.
The interfaces below are proposals, not implemented APIs.

## 1. The intended boundary

Keep the existing **abstract protocol JSON on S3** as the authoritative
experiment description. All services may read and apply the parts relevant to
their responsibility, including `zones`, `camera_params`, geometry, margins,
and declared service parameters. Protocol independence means that changing the
JSON does not require rewriting these services for a particular experiment.

The processing split should be:

- **Tracker server:** acquire frames, infer poses, publish observations, record
  evidence, and apply declared camera/perception settings.
- **Controller:** analyze each frame using generic geometric operations: subject
  position, heading, distances, zone membership/contact, approach, and relations
  to selected entities or zones.
- **Behavior analysis (BAS):** aggregate controller results into windows, compute
  temporal statistics, classify behavior, maintain targets/trials, and decide
  experimental actions.
- **Control hub:** discover resources, resolve bindings, route explicit commands,
  report execution outcomes, and coordinate lifecycle.
- **Panel:** render the abstract configuration, geometry, live results, readiness,
  and controls without hard-coded lists of devices or protocol states.

BAS remains the only service whose implementation contains **particular
experimental logic**. A controller can understand what a zone is and compute
whether a subject approaches it. It should not assume that the zone is a feeder,
that approaching it deserves a reward, or that a small heading error means a
successful trial. A resource adapter necessarily understands its own hardware;
it should not decide when that hardware is appropriate for the experiment.

Existing JSON IDs such as `feeder` may remain as data values for compatibility.
The problem is making them reserved field names, numeric ranges, or branches in
service code. Prefer generic wire fields such as `entity_id`, `zone_id`,
`relations`, and `context_revision` over `target_reward_site` or `at_reward_site`.

| Change | Expected work after refactoring |
|---|---|
| Change camera settings or arena layout | Edit JSON and measured rig geometry/calibration; existing services apply the new values. |
| Change geometric margins or configure another supported frame feature | Edit the declarative controller configuration; keep controller code unchanged. |
| Change aggregation windows, dwell rules, trial sequencing, target selection, or reward policy | Edit the JSON's BAS configuration; change a BAS strategy only when the rule cannot be expressed by the existing implementation. |
| Replace a device with another supporting the same capability | Change resource deployment, calibration, and bindings. |
| Add a new hardware capability or geometric primitive | Implement the reusable adapter/primitive and its contract. This is a capability extension, not a separate implementation for each protocol. |

The acceptance criterion is that different protocols can use the **same tracker,
controller, panel, and hub builds**, with changes carried by JSON, rig
configuration, and, where necessary, a BAS strategy.

## 2. What should change in the current implementation

Paths without a service prefix refer to `videoserver_mwe`. BAS and hub paths
refer to `services/state_server_behavior_analyzer` and `services/control_hub`
in the sibling `msu-neuro-experiment-server` repository.

| Current implementation | Coupling to remove | Proposed change |
|---|---|---|
| [`server/protocol_state.py`](server/protocol_state.py), [`server/static_points.py`](server/static_points.py) | Fixed mapping from three authored threshold names to `delta_angle`, `feeder_radius_px`, and `wall_margin_px`, published in pose headers. | Keep protocol adoption and snapshot pinning, but distribute generic configuration/references. Controller resolves declared frame-feature parameters; BAS resolves statistical/behavioral parameters. |
| [`recorder/protocols.py`](recorder/protocols.py) | Loader already has useful abstract zone and threshold-reference handling, mixed with service-specific consumers elsewhere. | Extract/reuse loading, schema validation, reference resolution, catalog access, and immutable snapshots. These generic functions need not move exclusively to BAS. |
| [`clients/judge.py`](clients/judge.py), [`clients/controller.py`](clients/controller.py) | Frame analysis assumes numbered feeders, rat-specific heading conventions, a circular arena, and task verdicts. | Keep frame analysis in controller. Replace feeder-specific functions with generic subject, geometry, zone, and relation functions configured by JSON. |
| [`clients/controller_api.py`](clients/controller_api.py) | `HeadingWindow` averages frame results and makes a window verdict. `set_target` accepts explicit reward zone IDs such as feeder_2. | Move window accumulation/statistics to BAS. Publish frame features; replace feeder targeting with generic, revisioned analysis context. |
| [`shared/arena.py`](shared/arena.py), [`shared/skeleton.py`](shared/skeleton.py), [`server/detection.py`](server/detection.py) | Geometry accepts only `feeder_1`–`feeder_9` and a circle; skeleton is fixed; live data may filter to a primary candidate. Ranked archive `track_id` is not persistent identity. | Use generic entity/zone IDs, reusable shapes, and perception descriptors. Preserve all relevant candidates for analysis and declare identity limitations. |
| [`gui_web/static/js/arena.js`](../msu-neuro-experiment-server/services/gui_web/static/js/arena.js), [`gui_web/static/js/heading.js`](../msu-neuro-experiment-server/services/gui_web/static/js/heading.js), [`gui_web/app/gui_app/services.py`](../msu-neuro-experiment-server/services/gui_web/app/gui_app/services.py) | UI has named threshold rows, feeder-specific editing/rendering, and sound/numbered-feeder health rows. | Read abstract zone/configuration schemas and discovered resources. Render controller geometry and BAS statistics/state with generic widgets. |
| BAS `app/controller_link/models.py`, `app/analysis/{classifier,motion,recommender}.py`, `app/environment.py` | Input is a controller-produced `heading` window with task verdicts. BAS adds its own classification and reward policy. | Input becomes per-frame analysis. BAS owns all windows, temporal motion statistics, behavioral classification, and experimental decisions. |
| BAS `app/session/target_manager.py`, `app/config.json` | Temporary target restriction to feeders `{2,3,4}` and scattered behavioral thresholds. | Express allowed target entities and policy in JSON; make target state BAS-owned and communicate it through generic entity/zone references. |
| Hub `app/bas_bridge.py`, `app/registry.py` | Bridge recognizes sound/reward snapshot fields, injects `volume_ul: 50`, and keeps action edge caches. Registry branches on two capability names and can fall back to the first capability match. | Forward explicit BAS intents; use capability-independent binding resolution and correlated execution results. |
| Resource `resource_syringe_feeder/app/main.py` | Driver uses `down_ms`/`up_ms`; bridge-supplied `volume_ul` does not set the delivered volume. | Advertise the actual supported command parameters and units. Add volume support only with a calibration-backed implementation. |
| Hub `app/archive/assembler.py` | Archive assembly contains a sound/dispensing-specific summary. | Keep generic journal joining and capability/action/result summaries in hub; BAS owns experimental outcome summaries. |

Keep the existing separation of video/control streams, capture timestamps,
recording lifecycle messages, immutable snapshots, capability registration,
bindings, and journals. The main work is to generalize interfaces and move
window logic to BAS, not to rebuild the whole stack.

## 3. Shared JSON with explicit ownership

Keep the S3 protocol document as the shared configuration rather than making it
opaque outside BAS or requiring separately authored replacement documents.
Extend its existing structure incrementally where the current schema cannot
describe a needed operation. Rig-specific deployment/calibration can remain
separate and be referenced by the protocol.

| JSON/configuration area | Primary consumer | Meaning |
|---|---|---|
| `camera_params` | Tracker; panel displays it | Capture requirements/settings, with validation against camera capabilities. |
| `environment_params.zones` | Controller; tracker stores geometry; panel edits/displays it | Zone declarations, supported shapes, instance counts, margins, coordinate conventions. |
| Controller feature configuration under `services_params` or an additive section | Controller | Position/heading definitions, spatial relations, geometric predicates, analysis confidence limits. |
| BAS configuration under `services_params` or an additive section | BAS | Windows, aggregation, temporal conditions, classification, target/trial policy. |
| `thresholds` | Services resolving references in their owned configuration | Values addressed by symbolic parameter IDs, with declared units. Consumers must not hard-code a fixed list of names. |
| `stimulus_params`, `reward_params`, and action policy | BAS; hub/adapters validate requested capabilities and limits | Experimental action choices and parameters; execution uses generic resource IDs and capabilities. |
| Rig bindings, endpoints, device calibration | Hub and resource adapters | Logical resource to physical instance mapping. |

A threshold name like `feeder_radius_approach_px` can be preserved in an older
JSON file if a generic zone references it via `margin_param`. The controller
resolves that reference as a number with units; it does not branch on the
parameter's name. New documents can choose neutral names for clarity.

In particular, migrate today's `services_params.controller_window_ms` to a
BAS-owned window setting. Accept the old key as a documented compatibility
alias during rollout, but apply it only in BAS after the processing split.
Controller publication follows analyzed frames; its transport batch size or
display refresh interval is a separate technical setting.

Use a shared schema/contract module for JSON loading, typed validation, reference
resolution, supported shape/operation definitions, and example fixtures. Keep
experimental classifiers and device drivers out of it. Each service validates
its own section and reports readiness; BAS validates experimental relationships
and policy. Unsupported required operations must cause a clear preparation
failure, rather than being silently ignored.

Describe frame features using a bounded vocabulary of reusable operations and
references: for example, a heading operation references landmark IDs, a contact
operation references a zone and footprint definition, and a predicate references
a measured feature and a threshold ID. Keep reference expansion and units
validation generic. Add definitions only where the existing JSON cannot already
express them; do not require every authored protocol to be rewritten. Controllers
execute supported operations, rather than arbitrary protocol scripts or a
separate Python strategy for each task.

### Declared zones and measured instances

Distinguish the protocol's declaration of a zone type/quantity from its realized
geometry on a rig. A declaration of four point zones is not a measurement of
four camera coordinates, nor proof that four hardware instances are available.

Resolve declarations into stable instances with generic fields:

- `entity_id` identifies a scene object or logical resource.
- `zone_id` identifies a spatial region, which may reference an entity.
- Geometry declares its shape, coordinates, frame, and units.
- A resource binding is optional: a virtual zone needs no device, and an external
  stimulus need not have spatial geometry.

Support point, line, circle, polygon, and external/nonspatial entities as needed.
Define margins/offset operations precisely for each supported shape. Existing
`concentric_inner`/`concentric_outer` operations can remain; adding polygon
support also requires a defined distance/offset operation, not just a new label.

Keep normalized image coordinates and source pixels explicit. A single
`pixels_per_cm` works only where a uniform scale is justified; a camera with
perspective may need a homography or another calibrated transform. Record
calibration revisions and never mix pixels and physical distances implicitly.
Only features requiring physical units should require physical calibration.

### Load once, pin one effective configuration

Keep S3 as the source of truth and current catalog paths during migration.
On experiment selection/preparation, load the JSON once, validate it, resolve
references against scene/perception/rig configuration, and assign a content hash
and configuration revision. Include S3 VersionId when available; a URI or ETag
alone should not substitute for a content hash.

Distribute the same immutable snapshot, or revisioned sections derived from it,
to participating services. Each reports the adopted revision. Services may fetch
an exact version themselves, but independent polling of a mutable S3 object
must not change part of a running experiment. Preserve the current rule that
mid-run changes take effect only on the next adoption. Cache the pinned snapshot
for recovery without silently substituting another protocol when S3 is unavailable.

## 4. Keep controller frame analysis; put all windows in BAS

```mermaid
flowchart LR
    Config[S3 protocol JSON + pinned rig context] --> Tracker[Tracker: capture + pose + recording]
    Config --> Controller[Controller: generic frame analysis]
    Config --> BAS[BAS: windows + behavior + trial logic]
    Config --> Panel[Panel: abstract configuration + status]
    Tracker -- per-frame pose --> Controller
    Controller -- per-frame features --> BAS
    BAS -- revisioned analysis context --> Controller
    Controller -- frame geometry --> Panel
    BAS -- statistics + experimental state --> Panel
    BAS -- explicit intents --> Hub[Control hub: bindings + routing + journal]
    Resources[Hardware adapters] -- sensor events + results --> Hub
    Hub -- commands --> Resources
    Hub -- sensor events + execution results --> BAS
```

### Controller responsibilities

Keep reusable frame analysis in controller, including:

- Subject anchor position and pose quality.
- Heading from configured ordered landmark vectors, with an explicit fallback
  list. The current neck-to-nose/back-to-neck rule becomes configuration, not a
  fixed meaning attached to every pose model.
- Distances to entities, zone boundaries, and walls represented as geometry.
- Point-in-zone, footprint intersection, boundary contact, and nearest-zone
  relations using configured geometric definitions.
- Bearing to a referenced entity/zone anchor, signed heading error, and optional
  generic predicates such as `abs(error) <= configured_tolerance`.
- Local approach direction/rate where requested, using the previous valid frame
  and actual capture interval. Mark the result unknown across gaps/identity
  changes rather than assuming continuous motion.

These calculations produce facts and named geometric predicates. They do not
produce `CORRECT`, `INCORRECT`, `AT_REWARD_SITE`, or a reward recommendation. A predicate
ID is a data key; its experimental meaning belongs to BAS. Unknown geometry or
heading yields null plus a reason, not a false behavioral judgment.

Define what “approach” means in configuration: distance to an entity anchor,
distance to a zone boundary, or overlap with a margin zone are different facts.
Likewise, specify whether a zone test uses a landmark, subject centroid, or
bounding-box/footprint intersection. Do not replace today's box-based contact
with a point test inadvertently during renaming.

A frame derivative may require a small amount of previous-frame state. This is
still local frame analysis. Dwell duration, stall detection over an interval,
majority membership, smoothing, averaged angles, and transient timing belong to
BAS. Network batching is permitted if it preserves individual frame records;
it must not become hidden controller-side window aggregation.

### BAS responsibilities

Move `HeadingWindow`, circular accumulation, averaged keypoints, contact counts,
ratios, and window verdict logic from `clients/controller_api.py` into BAS.
BAS can maintain several windows, such as a short orientation window and a
longer movement/stall window, without changing controller publication.

For every window, BAS records its capture-time boundaries, contributing frame
IDs, valid/unknown counts, gaps, configuration and context revisions, and quality.
Define frame-weighted versus time-weighted statistics explicitly. Compute
circular means for angles; preserve the distinction between averaging each
frame's heading error and subtracting two separately averaged directions.
Compute contact ratios from per-frame zone tests, rather than inferring them
from averaged positions.

BAS then interprets statistics: for example, a heading-error statistic can mean
orientation success, a zone occupancy statistic can mean trial completion, and
a duration can mean stalled behavior. Target selection, trial transitions,
stimulus policy, reward policy, and action-result handling stay entirely in BAS.

## 5. Replace feeder-specific controller/BAS messages

Keep tracker pose data as evidence and introduce a versioned `frame_analysis`
stream alongside the legacy `heading` stream. Include IDs, capture timing,
coordinate/angle conventions, confidence, missingness, and adopted revisions.
A proposed controller-to-BAS record is:

```json
{
  "type": "frame_analysis",
  "v": 2,
  "run_id": "run-17",
  "stream_epoch": "controller-start-3",
  "seq": 219,
  "camera_id": "cam0",
  "frame_id": 1042,
  "capture_mono_ns": "81234000000",
  "capture_utc_ns": "1791972000000000000",
  "config_revision": "cfg-7",
  "context_revision": 12,
  "coordinate_frame": "camera:cam0:source_pixels",
  "units": "px",
  "angle_convention": "zero_up_clockwise_degrees",
  "subjects": [
    {
      "subject_id": "subject-A",
      "position": {"x": 412.0, "y": 286.0, "anchor": "back"},
      "heading": {"degrees": 45.0, "method_id": "pose_heading", "valid": true},
      "zone_relations": [
        {
          "zone_id": "zone-west",
          "test_id": "footprint_contact",
          "inside": false,
          "intersects": false,
          "boundary_distance": 23.0
        }
      ],
      "reference_relations": [
        {
          "reference_id": "goal",
          "entity_id": "entity-west",
          "anchor_distance": 65.0,
          "bearing_deg": 52.0,
          "heading_error_deg": -7.0,
          "approach_rate": {"value": 18.0, "units": "px/s"}
        }
      ],
      "quality": {"position_valid": true, "identity_status": "confirmed"}
    }
  ]
}
```

The schema must define distance/sign conventions, contact-test semantics, and
unknown states. `subject_id` should assert persistent identity only when the
perception/selection mechanism actually supplies it; current per-frame candidate
ranking cannot justify the example's `confirmed` identity. Carry candidate IDs
and identity uncertainty when that is all the tracker provides. Keep all relevant
candidates available to analysis independently of display-only primary filtering.

Use lists/maps keyed by generic IDs, not `at_reward_site`, `feeders`, `feeder_px`,
`feeder_radius_px`, or `target_reward_site`. If zones overlap, report all requested
relations or a declared geometric nearest relation. BAS decides which overlap
matters experimentally; it must not depend on an implicit single winning feeder.

### Generic analysis context from BAS

BAS owns the current experimental target. Controller needs only the references
required to compute requested frame relations. Replace `set_target {feeder: 2}`
with a generic, correlated context update, for example:

```json
{
  "type": "set_analysis_context",
  "v": 2,
  "command_id": "context-command-12",
  "run_id": "run-17",
  "config_revision": "cfg-7",
  "context_revision": 12,
  "references": {
    "goal": {"entity_id": "entity-west", "zone_id": "zone-west"}
  }
}
```

Here `goal` is an arbitrary reference label resolved by configured relation
operations. It is not a required feeder field or a hard-coded behavioral role.
Support multiple references and explicit clearing by replacing the complete
reference set. Define anchors for zone bearings/distances; do not assume every
polygon's center is its experimental destination.

Controller validates IDs and geometric requirements, adopts the context
atomically at a frame boundary, and returns a correlated result with its revision
and first effective frame ID. Subsequent frame records echo that revision. Reject
stale/out-of-order updates and make duplicate command IDs idempotent. A missing
spatial anchor for an external entity produces a clear unsupported relation,
not invented coordinates.

BAS confirms adoption from the result/stream. Split or invalidate a window at a
context/configuration boundary; never mix frames for different targets into one
verdict. Controller does not impose a post-target transient period: BAS owns
that policy and timer. For target-independent tasks, the reference set can be
empty while zone features continue to flow.

## 6. Keep hub and hardware interfaces generic

Retain capability registration and intent routing, but stop using BAS analysis
snapshots as instructions for hardware. BAS should emit explicit intents with
`intent_id`, `run_id`, optional `trial_id`, `capability`, capability version,
`action`, `resource_id`, typed parameters, expiry, and decision causation ID.

Map the selected scene entity/zone to a logical resource using pinned bindings.
Geometry does not determine the device address. Hub resolves the resource and
verifies its advertised capability/action/parameter contract without interpreting
zone occupancy or a BAS state name.

For example, a BAS policy can send `reward.dispense` to `resource-west` with
`volume_ul: 50` only if its adapter supports calibrated volume. Today's syringe
adapter should advertise its actual timed movement parameters until that support
exists. Hub must not insert dose values or convert arbitrary behavior labels
into sound/reward commands.

Replace `ServiceRegistry.find_recipient` capability-specific branches with one
generic lookup through explicit bindings. Missing, ambiguous, incompatible, or
unavailable bindings should fail visibly. Remove the fallback to the first
registered service with a matching capability; it can operate the wrong device.

Return correlated execution states such as `accepted`, `started`, `completed`,
`failed`, `expired`, and `unknown_outcome`, with timestamps and resource/instance
IDs. State what completion proves: driver movement and sensor-confirmed delivery
are different guarantees. BAS consumes results and applies the JSON's trial
policy. For the initial navigation implementation, awaiting the configured reward
success evidence before selecting the next target is preferable to today's
immediate target scheduling on recommendation.

Sensor resources should publish generic event envelopes with resource ID,
event type/schema, timestamp, payload, and quality. BAS can combine these events
with controller frame features without adding lever/door/feeder branches in hub.

## 7. Coordinate readiness and recovery without duplicating logic

The hub can coordinate prepare/start/stop while each participant validates its
owned abstract configuration. Distinguish `run_id`, BAS-owned `trial_id`, and
artifact `recording_id`; map today's session IDs explicitly.

A proposed start sequence is:

1. Panel selects the protocol/arena/rig/subject and displays the pinned JSON.
2. Resolve scene instances, calibration, perception descriptors, and bindings.
   Tracker validates camera/model settings; controller validates geometry and
   feature requests; BAS validates windows/policy and dependencies; hub/adapters
   validate execution capabilities.
3. Hub collects readiness, allocates run context, and prepares recording and
   journals. All participants acknowledge the same configuration revision.
4. Commit the run and explicitly arm hardware execution. A partial failure stops
   prepared participants, disarms resources, and records the failure.
5. On stop, disarm/cancel pending work, apply configured resource safe states,
   drain artifacts/journals, and report finalization separately from run completion.

Generic checks such as unresolved margin references, incompatible camera
settings, missing coordinates, or invalid units belong to the consuming
service/shared schema. Experimental checks such as an empty allowed target set
or an impossible dwell/reward policy belong to BAS. Keep recording locks and
adopted protocol snapshots; generalize existing start gates rather than removing
them prematurely. A declared tracking-only mode may record evidence without
claiming an armed, validated experiment.

Reliability changes should include:

- Persistent intent IDs and dispatch/result state, with adapter deduplication.
  Reconnecting to a status snapshot must not repeat physical actions.
- Explicit unknown outcomes after lost replies; reconcile before retrying
  non-idempotent delivery. Exactly-once physical effects cannot be guaranteed by
  hub deduplication alone when device execution state is unrecoverable.
- Desired-state revisions/leases for sustained stimuli, reconciling actual state
  on reconnect and applying configured safe states on expiry.
- Run/context generations and expiry checks so late commands cannot act in a new
  trial/run. Recover explicitly into a disarmed state before resuming execution.
- Bounded queues with sequence gaps/drop counts in frame analysis. BAS uses these
  to evaluate window quality instead of treating missing frames as negative facts.
- Capture-time windows and declared clock provenance. Local monotonic timestamps
  are useful within a source, but not directly comparable across machines.
- Freshness-aware service registration/readiness, including controller input
  health and BAS window health. Bridge connectivity alone is not readiness.

Retain the existing distinction between an unreachable hub and unknown downstream
health. Device operating limits/safe states remain adapter concerns; experimental
responses to capability loss remain BAS concerns.

## 8. Generic panels and reproducible archives

Allow panel code to read `camera_params`, `environment_params.zones`, shape
schemas, quantities, margin references, and declared parameters directly. It can
instantiate/edit measured zone geometry and show unresolved references. It
should not have special forms for a fixed trio of threshold names or infer all
service IDs from numbered feeder labels.

Populate service rows from discovery/bindings and mark required/optional resources
using declared requirements and readiness. Render controller frame geometry with
standard primitives such as points, lines, polygons, arrows, circles, and sectors.
Render BAS windows, statistics, state names, and action outcomes generically,
using supplied labels/units. Native clients and `gui_web` should follow the same
contracts. Manual target requests go to BAS; generic geometry/context diagnostics
can remain controller controls where they do not override active trial ownership.

Store the exact S3 JSON/hash, resolved geometry, calibration, perception schema,
bindings, participant versions, BAS strategy/seed, and execution mode with the run.
Retain existing archive paths and historical readers during migration.

Record/link four evidence layers: tracker poses, controller frame features,
BAS windows/decisions, and hardware intents/results. If storage cost prevents
persisting all frame features, guarantee deterministic reconstruction from saved
poses plus pinned controller configuration/implementation, and verify that path.
Archive merging should join IDs and preserve arbitrary payloads. Hub owns generic
capability/result counts; BAS owns scientific outcome statistics.

Replay should support both layers: poses through controller to verify frame
analysis, and frame features/resource outcomes through BAS to verify windows and
trial decisions. Offline replay never dispatches hardware commands. Historical
rendering uses saved geometry/model/configuration, not current settings.
Record hardware-armed preview/manual actions even when video recording is off;
make analysis preview and armed preview explicit execution modes.

## 9. Migration steps and exit criteria

| Stage | Changes | Exit criterion |
|---|---|---|
| 1. Freeze baseline and shared abstract schema | Capture current pose/judge/window/BAS/hub fixtures. Document S3 JSON ownership, units, zone/contact conventions, revision adoption, and generic IDs. Preserve existing JSON compatibility. | Existing documents remain loadable; consumers validate their sections and acknowledge the same snapshot. |
| 2. Generalize controller frame analysis | Refactor `judge.py` into reusable heading/position/zone/relation operations. Replace numbered targets with generic context, and add `frame_analysis` while retaining legacy output for comparison. | Configured generic geometry reproduces current frame measurements/contact tests, handles nulls, and supports another zone shape/ID without protocol branches. |
| 3. Move windows and interpretation to BAS | Port `HeadingWindow`, circular means, keypoint averages, counts/ratios, and window verdict logic into BAS. Consume frame features, own target state, and split windows at context changes. | With matching parameters and capture boundaries, BAS reproduces baseline statistics; a second window size requires only BAS JSON changes. |
| 4. Generalize execution | Add explicit BAS intents/results; replace bridge translation and special-case binding lookup; implement deduplication, capability validation, and honest outcomes. | Unknown/unbound resources fail; reward completion/failure produces the configured BAS transition; reconnect does not repeat actions. |
| 5. Generalize rig geometry and operator interfaces | Replace feeder-only validation, fixed skeleton assumptions, and fixed service/threshold rows with JSON/schema/descriptors and discovery. | More than nine entities, a polygon arena, and a new supported model descriptor work with the same panel/controller builds. |
| 6. Coordinate lifecycle, snapshots, and replay | Collect participant readiness against one pinned JSON; preserve recording locks; add linked frame/window/action evidence and offline replay. | Partial starts disarm cleanly; mid-run edits cannot alter one participant alone; historical archives remain readable. |
| 7. Prove a different protocol and retire legacy execution | Run an occupancy/dwell task alongside navigation using the same frame-analysis contract. Remove feeder-specific wire fields, controller window decisions, and legacy hub bridge execution after cutover. | Non-BAS service builds are unchanged across tasks; all windows/policy live in BAS; current and old recordings remain usable. |

During migration, run comparison/shadow analysis with hardware output disabled.
Keep legacy consumers working through explicit adapters until cutover; translation
of legacy experimental verdicts can live in the BAS legacy input adapter. Enable
only one execution path per run: legacy bridge and new explicit intents must not
both actuate hardware.

The controller remains responsible for frame analysis. Shared protocol loading,
zone validation, and camera settings remain available to their consumers. The
migration removes particular experiment assumptions while retaining these
shared abstract concepts.

## 10. Verification scenarios

Reuse `tests/test_judge.py`, `tests/test_controller_api.py`,
`tests/test_protocols.py`, `tests/test_protocol_snapshot.py`, and
the migrated GUI service-health tests in `msu-neuro-experiment-server`, plus the BAS controller/reward integration tests
and hub registry/router/bridge tests. Keep frame geometry tests with controller;
move window/decision tests to BAS; keep snapshot/schema tests with shared
configuration and recording components.

Add acceptance checks for:

1. **Frame parity:** configured heading fallback, box-to-margin contact, signed
   distances, missing pose/geometry, overlapping zones, and non-square frames.
2. **Window parity and flexibility:** equivalent circular means/contact ratios,
   different window lengths, frame/time weighting, dropped frames, and empty
   windows. Averaged positions must not stand in for per-frame contact evidence.
3. **Generic targeting:** arbitrary entity IDs, multiple/empty references,
   correlated retries, stale revisions, and a target change in mid-window.
   Controller reports the effective context; BAS controls split/transient policy.
4. **JSON-only changes:** change camera parameters, margin values, zone quantity,
   supported shapes, and window length. Reuse service builds and confirm each
   participant adopts the same pinned revision with the intended result.
5. **Different experimental logic:** navigation uses heading relations; dwell
   uses occupancy duration. Neither protocol requires feeder fields in the
   controller/BAS contract or changes to tracker/controller/hub/panel code.
6. **Resource substitution and failure:** replace a bound adapter, lose an
   execution reply, duplicate an intent, restart services, or stop during a
   sustained stimulus. Verify correlated results, no unintended action replay,
   and the BAS policy's response.
7. **Historical reproducibility:** replay saved poses into frame features and
   features into BAS windows/decisions, then open a pre-migration archive.

Measure capture-to-frame-analysis latency separately from BAS window closure and
hardware completion. Record queue drops, invalid feature counts, window coverage,
stale context, and unknown execution outcomes. Window size is a BAS choice;
controller must not introduce an unadvertised 100 ms aggregation delay.

The final boundary is: **shared abstract JSON configures all services; controller
measures frames in generic spatial terms; BAS interprets their statistics and
controls the experiment.**
