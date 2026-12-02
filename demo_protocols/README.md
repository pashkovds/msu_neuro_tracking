# demo_protocols/

Protocols for **debugging and the test suites**. Not for running animals.

A protocol is an input: it is authored before the experiment and the rig obeys
it — how many feeders exist, what each zone is for, which threshold gives a
zone its margin. In real work that file lives in the bucket, at
`experiment_data/<arena>/<protocol>/protocol_metadata.json`, beside the
sessions recorded under it, so the record of what a protocol *was* travels with
the data collected under it.

This folder is the same thing on local disk, for the cases where there is no
bucket to read from: a laptop, a test suite, a rig being brought up.

```
demo_protocols/<arena_id>/<protocol_id>/protocol_metadata.json
```

Same layout as the bucket, deliberately — a file can be copied either way
without being rewritten, and there is one shape to remember instead of two.

## It has to be asked for

```
PROTOCOL_SOURCE=s3      # the default, and what every container sets
PROTOCOL_SOURCE=local   # read this folder instead
```

Every compose file sets `PROTOCOL_SOURCE=s3` explicitly rather than relying on
the default, so reaching a demo protocol during real work takes going out of
one's way. That is on purpose. The failure being guarded against is a quiet
one: a session recorded against a demo protocol looks exactly like a real one
afterwards, and the thing that would have caught it — a mismatch against the
bucket's authored file — is the very thing that got bypassed.

So the rule is the boring one. If an animal is involved, the protocol comes
from the bucket.

## Writing one

The fields are described in [s3_layout.md](../s3_layout.md) under
`protocol_metadata.json`. Two of them are easy to get wrong:

- `margin_param` names a key in this file's own `thresholds` block. It is a
  reference rather than a number, so the threshold is stated once.
- `margin_type` says which side of the boundary the margin sits on, and the two
  directions are not interchangeable. A feeder's approach disc is
  `concentric_outer` — a ring outside the point. The near-wall band is
  `concentric_inner` — the arena circle's radius *minus* `wall_margin_px`.

Dangling references are reported rather than repaired, because which half the
author meant is not something the code can guess. To check a file before
relying on it:

```bash
python -c "import json,sys; sys.path.insert(0,'.'); from recorder import metadata; print(metadata.zone_faults(json.load(open(sys.argv[1]))) or 'no faults')" demo_protocols/open_field/angle_navigation/protocol_metadata.json
```
