"""Read-only view of the protocol snapshot adopted from control_hub.

The tracker does not load authored protocol files. At startup it is unconfigured;
PUT /experiment/configuration supplies the hub's immutable snapshot. Internal
navigation/legacy archive helpers still use FROM_PROTOCOL; wire fields preserve
the protocol's original threshold names and generic zone instances.
"""

import threading
import time

import config
import state
from recorder import protocols

# Which threshold in the authored file each of this server's judging numbers
# comes from. The two vocabularies differ and the mapping has to be written
# down rather than guessed: two of the three names are not alike at all.
FROM_PROTOCOL = {
    "delta_angle": "delta_correct_angle_deg",
    "feeder_radius_px": "feeder_radius_approach_px",
    "wall_margin_px": "wall_margin_px",
}

_lock = threading.Lock()

# Protocol adopted through the hub configuration endpoint; reset at startup.
_adopted = {"key": None, "doc": None}

# A separate, short-lived cache for asking ABOUT a pair that is not the one in
# force - which only happens if the gui is showing ids the server has not
# adopted yet. Deliberately not the same slot: a lookup must never be able to
# change what is being judged with.
_LOOKUP_TTL_S = 10.0
_lookup = {"key": None, "at": 0.0, "doc": None}


def _store():
    """The object store, or None on a machine with no credentials."""
    return getattr(state.publisher, "_store", None) \
        if getattr(state, "publisher", None) is not None else None


def _load(arena_id, protocol_id):
    return {"found": False, "protocol": None, "reason": "select the protocol through control_hub",
            "faults": [], "where": "control_hub"}


def adopted():
    """The protocol in force, or None before anything has been adopted."""
    with _lock:
        return _adopted["doc"]


def adopted_key():
    with _lock:
        return _adopted["key"]


def result(arena_id, protocol_id):
    """What to SHOW for one pair - the panel's question, not the rig's.

    The adopted document when the pair asked about is the one in force, so the
    panel shows the numbers the verdicts are actually being made with rather
    than whatever is in the bucket this second. Those are different claims and
    the panel makes the first one.
    """
    key = (arena_id or "", protocol_id or "")
    with _lock:
        if _adopted["key"] == key and _adopted["doc"] is not None:
            return _adopted["doc"]
        fresh = (_lookup["key"] == key and _lookup["doc"] is not None
                 and time.monotonic() - _lookup["at"] < _LOOKUP_TTL_S)
        if fresh:
            return _lookup["doc"]
    # Unknown selections return an unconfigured document; no storage read.
    doc = _load(*key)
    with _lock:
        _lookup.update(key=key, at=time.monotonic(), doc=doc)
    return doc


def threshold(name):
    """What the adopted protocol fixes `name` at, or None if it does not.

    None means "fall through", and is deliberately not 0: a feeder zone of
    0 px is the rule "nothing is ever at a feeder", which a protocol is
    entitled to state and which must not be read as silence.
    """
    authored = FROM_PROTOCOL.get(name)
    if authored is None:
        return None
    doc = adopted()
    if not doc or not doc.get("found"):
        return None
    value = protocols.thresholds(doc.get("protocol")).get(authored)
    return None if not isinstance(value, (int, float)) \
        or isinstance(value, bool) else value


def adopt(doc, key=("test", "test")):
    """Install the hub-provided protocol without reading storage."""
    with _lock:
        _adopted.update(key=tuple(key), doc=doc)
        _lookup.update(key=None, at=0.0, doc=None)
    return doc


def adopt_thresholds(feeder_radius_approach_px=90, delta_correct_angle_deg=20,
                     wall_margin_px=40, **key):
    """adopt(), for the common case of "any protocol, these numbers"."""
    return adopt({"found": True, "where": "adopted directly", "reason": "",
                  "faults": [], "protocol": {"thresholds": {
                      "feeder_radius_approach_px": feeder_radius_approach_px,
                      "delta_correct_angle_deg": delta_correct_angle_deg,
                      "wall_margin_px": wall_margin_px}}},
                 **key)


def refresh(log=None):
    """Reset startup state to await an explicit hub configuration."""
    # Imported here rather than at module scope: identity reads the registry
    # file, and this module is imported by static_points, which is imported
    # while the server is still coming up.
    from recorder import identity
    try:
        ids = identity.current()
        key = (ids.get("arena_id", ""), ids.get("protocol_id", ""))
    except Exception:                                   # noqa: BLE001
        key = ("", "")
    # Protocol adoption is coordinated by the hub; startup/identity never fetch S3.
    doc = {"found": False, "protocol": None, "reason": "awaiting control hub configuration",
           "faults": [], "where": "control_hub"}
    with _lock:
        _adopted.update(key=key, doc=doc)
        # The lookup slot can only be staler than what was just adopted.
        _lookup.update(key=None, at=0.0, doc=None)
    if log:
        if doc.get("found"):
            fixed = protocols.thresholds(doc.get("protocol"))
            picked = {k: fixed[v] for k, v in FROM_PROTOCOL.items()
                      if v in fixed}
            log(f"[server] judging with the protocol at {doc.get('where')}: "
                + ", ".join(f"{k}={v}" for k, v in sorted(picked.items()))
                + (f" - WITH {len(doc['faults'])} unresolved reference(s)"
                   if doc.get("faults") else ""))
        else:
            log(f"[server] NO PROTOCOL IN FORCE ({doc.get('reason')}) - the "
                f"judging thresholds come from the authored file and there is "
                f"no fallback, so nothing is published to the controller, "
                f"nothing is judged, and recording is refused until one loads")
    return doc
