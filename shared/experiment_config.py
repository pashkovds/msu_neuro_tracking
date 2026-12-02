"""Versioned experiment configuration contract. No service-specific imports.

The protocol is authored; zones are its instances with measured geometry.
Normalized centers use x/width and y/height; circle radii use width alone.
This module is copied into independently built service images.
"""
import copy
import hashlib
import ipaddress
import json
import math
import re


def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def instances(declaration):
    count = declaration.get("quantity", 1)
    if type(count) is not int or not 1 <= count <= 10000:
        raise ValueError("zone quantity must be an integer in 1..10000")
    zid = declaration.get("id")
    if not isinstance(zid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", zid):
        raise ValueError("invalid zone id")
    return [zid] if count == 1 else [f"{zid}_{n}" for n in range(1, count + 1)]


def protocol_device_faults(protocol):
    """Device IDs are separate from geometry; rewards reference zone instances.

    Legacy *_params are still accepted by readers of historical recordings.
    A stimulus device need not have a corresponding spatial zone.
    """
    env = protocol.get("environment_params", {})
    if not isinstance(env, dict):
        return ["environment_params must be an object"]
    reward_ids = set()
    try:
        for zone in env.get("zones", []):
            if zone.get("entity") == "reward":
                reward_ids.update(instances(zone))
    except (AttributeError, TypeError, ValueError):
        return ["invalid zone declarations for device references"]
    faults = []
    for block in ("reward_devices", "stimulus_devices"):
        if block not in env:
            continue
        entries = env[block]
        if not isinstance(entries, list):
            faults.append(f"{block} must be a list")
            continue
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict):
                faults.append(f"{block} entries must be objects")
                continue
            did = entry.get("id")
            if not isinstance(did, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", did):
                faults.append(f"{block} entry has an invalid id")
                continue
            if did in seen:
                faults.append(f"duplicate {block} id {did}")
            seen.add(did)
            if block == "reward_devices" and did not in reward_ids:
                faults.append(f"reward_devices {did} is not a declared reward zone instance")
            if "hardware_ip" in entry:
                try:
                    if not isinstance(entry["hardware_ip"], str):
                        raise ValueError()
                    ipaddress.ip_address(entry["hardware_ip"])
                except ValueError:
                    faults.append(f"{block} {did}: hardware_ip must be an IP address")
    return faults


def realize_zones(protocol, scene):
    points = {p["name"]: p for p in scene.get("points", [])}
    result = []
    for declaration in protocol.get("environment_params", {}).get("zones", []):
        for zid in instances(declaration):
            zone = copy.deepcopy(declaration)
            zone.pop("quantity", None)
            zone.update(id=zid, declaration_id=declaration["id"],
                        coordinate_space="normalized_image")
            shape = zone.get("shape")
            if shape == "point" and zid in points:
                zone["center"] = {a: points[zid][a] for a in ("x", "y")}
            elif shape == "circle" and zid == "arena" and scene.get("circle"):
                circle = scene["circle"]
                zone["center"] = {a: circle[a] for a in ("x", "y")}
                zone.update(radius=circle["r"], radius_unit="frame_width")
            elif shape != "external":
                # Keep unplaced declarations visible; preparation rejects them.
                zone.pop("center", None)
                zone.pop("radius", None)
            result.append(zone)
    return result


def build(protocol, identity, scene, session_params=None):
    envelope = {"v": 1, "identity": copy.deepcopy(identity),
                "protocol": copy.deepcopy(protocol), "protocol_hash": digest(protocol),
                "thresholds": copy.deepcopy(protocol.get("thresholds", {})),
                "session_params": copy.deepcopy(session_params if session_params is not None else
                                                {"smart_target_selection": False}),
                "zones": realize_zones(protocol, scene),
                "source_context": {key: copy.deepcopy(scene.get(key)) for key in
                                   ("source_key", "source_size", "pixels_per_cm")}}
    envelope["config_revision"] = digest(envelope)
    return validate(envelope)


def validate(envelope, require_geometry=False):
    if not isinstance(envelope, dict):
        raise ValueError("configuration must be an object")
    doc = copy.deepcopy(envelope)
    revision = doc.pop("config_revision", None)
    if type(doc.get("v")) is not int or doc["v"] != 1 or revision != digest(doc):
        raise ValueError("configuration revision/content mismatch")
    protocol = doc.get("protocol")
    params = doc.get("session_params", {})
    if (not isinstance(params, dict) or set(params) - {"smart_target_selection"}
            or type(params.get("smart_target_selection", False)) is not bool):
        raise ValueError("session_params.smart_target_selection must be a boolean")
    if not isinstance(protocol, dict) or doc.get("protocol_hash") != digest(protocol):
        raise ValueError("protocol hash mismatch")
    if not isinstance(doc.get("thresholds"), dict):
        raise ValueError("thresholds must be an object")
    if not isinstance(protocol.get("environment_params", {}), dict) or not isinstance(protocol.get("services_params", {}), dict):
        raise ValueError("environment_params and services_params must be objects")
    if doc.get("thresholds") != protocol.get("thresholds", {}):
        raise ValueError("thresholds must equal the authored protocol thresholds")
    ids = doc.get("identity", {})
    if not isinstance(ids, dict) or set(ids) != {"arena_id", "protocol_id", "rat_id", "operator_id"}:
        raise ValueError("configuration requires all four identity fields")
    if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value) or ".." in value for value in ids.values()):
        raise ValueError("invalid identity value")
    if not isinstance(doc.get("source_context"), dict):
        raise ValueError("source_context must be an object")
    for key in ("arena_id", "protocol_id"):
        if not ids.get(key) or protocol.get(key) != ids[key]:
            raise ValueError(f"protocol {key} does not match the selection")
    declarations = protocol.get("environment_params", {}).get("zones", [])
    if not isinstance(declarations, list) or any(not isinstance(z, dict) for z in declarations):
        raise ValueError("protocol zones must be a list of declarations")
    expected = {zid: decl for decl in declarations for zid in instances(decl)}
    if len(expected) != sum(len(instances(decl)) for decl in declarations):
        raise ValueError("protocol declares duplicate zone instance ids")
    zones = doc.get("zones")
    if not isinstance(zones, list) or any(not isinstance(z, dict) for z in zones) or len({z.get("id") for z in zones}) != len(zones):
        raise ValueError("zones must contain unique instance ids")
    if {z.get("id") for z in zones} != set(expected):
        raise ValueError("zones do not match protocol declarations")
    device_faults = protocol_device_faults(protocol)
    if device_faults:
        raise ValueError("; ".join(device_faults))
    for zone in zones:
        declaration = expected[zone["id"]]
        for key, value in declaration.items():
            if key not in ("id", "quantity") and zone.get(key) != value:
                raise ValueError(f"zone {zone['id']}: declaration differs at {key}")
        if zone.get("coordinate_space") != "normalized_image":
            raise ValueError("configuration geometry must use normalized_image")
        if zone.get("shape") not in ("point", "circle", "external"):
            raise ValueError(f"unsupported zone shape: {zone.get('shape')}")
        if zone["shape"] != "external" and (require_geometry or "center" in zone):
            center = zone.get("center", {})
            if any(type(center.get(a)) not in (int, float) or not math.isfinite(center[a])
                   for a in ("x", "y")):
                raise ValueError(f"zone {zone['id']} has no measured center")
        if zone["shape"] == "circle" and (require_geometry or "radius" in zone):
            radius = zone.get("radius")
            if type(radius) not in (int, float) or not math.isfinite(radius) or radius <= 0 or zone.get("radius_unit") != "frame_width":
                raise ValueError(f"zone {zone['id']} has no measured radius")
        reference = zone.get("margin_param")
        if reference is not None:
            value = doc["thresholds"].get(reference)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"zone {zone['id']}: invalid margin reference {reference}")
    doc["config_revision"] = revision
    return doc


def pixel_zones(zones, size):
    result = copy.deepcopy(zones)
    w, h = size or (1, 1)
    for zone in result:
        if zone.get("coordinate_space") == "normalized_image":
            if zone.get("center"):
                zone["center"]["x"] *= w
                zone["center"]["y"] *= h
            if zone.get("radius") is not None:
                zone["radius"] *= w
                zone["radius_unit"] = "px"
            zone["coordinate_space"] = "source_pixels"
    return result


def legacy_geometry(message):
    """Internal adapter for the existing navigation judge/draw routines.

    Unknown zone instances remain in the wire document. This adapter does not
    pretend the navigation experiment knows how to judge a pedal task.
    """
    doc = dict(message)
    thresholds = message.get("thresholds", {})
    for old, authored in (("feeder_radius_px", "feeder_radius_approach_px"),
                          ("delta_angle", "delta_correct_angle_deg"),
                          ("wall_margin_px", "wall_margin_px")):
        doc[old] = thresholds.get(authored)
    points, feeders, circle = [], {}, None
    for zone in message.get("zones", []):
        center = zone.get("center")
        if not center:
            continue
        if zone.get("shape") == "point":
            points.append({"name": zone["id"], **center})
            if zone.get("declaration_id") == "feeder":
                feeders[zone["id"]] = dict(center)
        elif zone.get("id") == "arena" and zone.get("shape") == "circle":
            circle = {**center, "r": zone["radius"]}
    doc.update(static_keypoints=points, feeders=feeders, arena_circle=circle)
    return doc
