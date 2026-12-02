# Hub-owned experiment configuration (wire change)

Deploy tracker, controller, control_hub, behavior analyzer and the canonical
experiment GUI together. Heading messages are v12. Older clients expecting
flat threshold fields, feeders, or arena_circle need migration.

The GUI sends identity selection to PUT /v1/experiment/identity on the hub.
The hub reads protocol_metadata.json once from S3 (or explicit local development
storage), builds an immutable snapshot with measured scene geometry, persists
it, and sends it directly to tracker, controller and behavior analyzer.
No protocol-store credentials are needed by the controller or analyzer.
The tracker retains S3 access for its recording archive.

Configuration contains v, identity, protocol, protocol_hash, thresholds, zones,
source_context and config_revision. Hashes use SHA-256 of canonical JSON.
Protocol provenance retains S3 VersionId where available. The configuration
revision includes geometry, source context and identity as well as the protocol.
A recording manifest stores the complete configuration under
arena.experiment_configuration, alongside historical archive geometry fields.

Example frame fields:

```json
{
  "thresholds": {
    "feeder_radius_approach_px": 40,
    "delta_correct_angle_deg": 20,
    "wall_margin_px": 40,
    "pedal_margin_px": 12
  },
  "zones": [
    {"id":"feeder_1","declaration_id":"feeder","entity":"reward","shape":"point","margin_param":"feeder_radius_approach_px","margin_type":"concentric_outer","coordinate_space":"normalized_image","center":{"x":0.2,"y":0.4}},
    {"id":"arena","declaration_id":"arena","entity":"static","shape":"circle","margin_param":"wall_margin_px","margin_type":"concentric_inner","coordinate_space":"normalized_image","center":{"x":0.5,"y":0.5},"radius":0.4,"radius_unit":"frame_width"},
    {"id":"pedal_1","declaration_id":"pedal","entity":"static","shape":"point","margin_param":"pedal_margin_px","margin_type":"concentric_outer","coordinate_space":"normalized_image","center":{"x":0.7,"y":0.6}}
  ],
  "config_revision":"sha256-of-effective-configuration"
}
```

Point instances are expanded from declarations; quantity=1 uses the bare ID,
quantity>1 uses numbered IDs. External/nonspatial instances have no center.
Unplaced declarations can be selected and displayed, but cannot be prepared.
Tracker frame geometry uses normalized_image. Controller heading zones use
source_pixels; radii use px. Threshold values retain their authored names and
units; coordinate conversion does not rescale thresholds.
Unknown point IDs and threshold names survive configuration and messages.
The existing navigation judge still interprets feeders/heading/walls; adding
pedal-specific behavior remains analyzer/experiment logic. This change does not
move window aggregation from controller to BAS or add new geometry primitives.

## Preparation and recording

The controller accepts {"type":"configure_experiment","configuration":...}
and returns configure_experiment_result with ok and config_revision. Both
tracker and analyzer expose PUT/GET /experiment/configuration. The hub sends
configuration directly to each, then calls tracker POST /experiment/activate
only after matching acknowledgements. Tracker validates source/geometry and
camera dimensions. A failed preparation leaves recording disarmed; retrying
preparation uses the same pinned protocol, never a newer mutable S3 object.

GUI recording start goes through hub POST /v1/experiment/recording/start. The
hub refreshes measured geometry, prepares services and starts the tracker with
the acknowledged revision. Old direct starts with an empty body are refused.
PUT /identity on the tracker is retired; use the hub selection endpoint.
The protocol catalog is now hub GET /v1/protocol/catalog. Tracker GET /protocol
reports only the adopted snapshot; it no longer looks up other protocols.

Zone edits invalidate readiness; the GUI requests preparation after each edit.
The start path always prepares again. Source changes require preparation too.
Configuration changes during recording are refused. Controller ignores frames
with a different revision, and BAS ignores heading messages with a different
revision. Trial target changes still travel directly from BAS to controller.

The hub persists its snapshot at HUB_EXPERIMENT_SNAPSHOT. Keep that path on a
persistent volume. The recovery task restores the same snapshot to restarted
controller/analyzer services while the tracker still holds that revision.
A tracker restart requires preparation before another recording. Protocol edits
in S3 take effect only when the operator sets the experiment again.

## Wall-heading correctness

Wall-heading correctness uses the existing `wall_margin_px` and
`delta_correct_angle_deg` thresholds. Near the circular wall, head orientation
within ±Delta Angle of a local tangent selects clockwise/counterclockwise.
The target must be the first feeder in that angular direction; all feeder
centers count, regardless of distance from the wall. Pedals do not block.
There is no motion or speed requirement. Direct-target correctness takes
precedence. Otherwise, a strict majority of judged frames passing the wall
rule makes the published window `CORRECT`, with `correct_reason: "wall_heading"`
and a yellow GUI heading arrow. `wall_correct_frames` reports the count;
`angle_diff` retains the direct-target measurement. Other correct windows use
`correct_reason: "direct_heading"`; non-correct windows use `null`.

## Hub settings

- HUB_TRACKER_HTTP_URL: tracker HTTP base (default http://host.docker.internal:8000).
- HUB_CONTROLLER_WS_URL: controller socket (default ws://host.docker.internal:8002/).
- HUB_BAS_HTTP_URL: analyzer HTTP base (default http://host.docker.internal:8994).
- HUB_EXPERIMENT_SNAPSHOT: persistent effective configuration file.
- PROTOCOL_SOURCE: s3 by default; local only for explicit development.
- HUB_PROTOCOL_ROOT: local authored protocol root when source=local.
- S3_BUCKET, S3_ENDPOINT_URL, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY: hub protocol access.

The provided hub Compose sets the analyzer's in-network address and persists
the snapshot in /app/ui-data. Configure the tracker/controller addresses for
the experiment site, rather than the operator GUI host. No live deployment or
physical-device acceptance is implied by local tests.


### Session-specific target-selection option

The configuration envelope includes `session_params: {"smart_target_selection": false}`.
This is an operator-selected session option, separate from the authored protocol;
it participates in `config_revision` and leaves `protocol_hash` unchanged.
Old envelopes without this block mean false. The option must be a JSON boolean.
The hub distributes it before start to BAS and the tracker; changes during a
recording are rejected. `/recording/status` exposes the actual selected boolean.
Changing the option between recordings ends the open experiment session before
the next recording claims its session, preserving the old session's metadata.
