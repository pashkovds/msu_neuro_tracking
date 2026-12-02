"""Controller heading API, version 12.

The hub sends configure_experiment directly over this WebSocket. The controller
acknowledges the immutable configuration revision and analyzes matching tracker
frames. BAS separately uses set_target for changing navigation trial context.

Heading output carries `thresholds` with authored names and `zones` as generic
instances in source pixels. No top-level feeder/arena/threshold aliases are sent.
Navigation judging and window averaging remain internal to this service.
"""

import asyncio
import re
import json
import math
import os
import time

import sys
_shared = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)
from experiment_config import validate as validate_configuration, pixel_zones
from websockets.asyncio.server import broadcast, serve
from websockets.datastructures import Headers
from websockets.http11 import Response

import judge
from judge import signed_diff  # noqa: F401  (re-exported for callers)

HEADING_MSG_VERSION = 12

# What a window reports when the capture server published no delta_angle: the
# rig has no protocol in force, so there is no rule to judge against. Distinct
# from a null decision, which means "no frame could be judged" - a normal
# thing that happens whenever the rat is not visible.
NO_PROTOCOL = "NO PROTOCOL"

# The shape a recording message and the heading messages' `recording` field
# share. Its own version: a subscriber may well care about one and not the
# other, and they will not change together.
RECORDING_MSG_VERSION = 1


def no_recording():
    """The message that says nothing is being recorded.

    Every field present and empty rather than a bare {"active": false}: a
    subscriber reads the same keys whichever message it got, and the one that
    arrives on connect is the one most likely to be read by code that has not
    seen a start yet.
    """
    return {"type": "recording", "v": RECORDING_MSG_VERSION,
            "sent_utc_ns": str(time.time_ns()),
            "active": False, "experiment_id": "", "recording_id": "",
            "archive_prefix": "", "identity": {}, "started_utc_ns": "",
            "rel_ns": None}


# No frame for this long, while connected, and the controller says "degraded":
# it is up and answering but not producing verdicts. Three publish intervals
# at the default, and well clear of a 30 fps source's jitter.
HEALTH_STALE_S = 2.0


def _f(desc, null=False, kind="number"):
    return {"type": [kind, "null"] if null else kind, "description": desc}


def schema_document():
    """Everything this socket sends and accepts, as JSON Schema.

    Not itself a schema - it carries two, under `sends` and `accepts`, because
    the direction matters and one schema cannot say it.

    Hand-written. The image has opencv, numpy and websockets and nothing else,
    and the awkward parts here are exactly the ones a generator gets wrong: a
    null that does not mean false, an enum with null in it, and an object whose
    keys are absent rather than null.
    """
    stamp = {
        "type": ["object", "null"],
        "description": "The run these frames belong to; null when none is "
                       "running. Not derived from the window's frames - a "
                       "window that saw none still names the recording.",
        "required": ["active", "experiment_id", "recording_id", "rel_ns"],
        "properties": {
            "active": {"type": "boolean", "const": True},
            "experiment_id": {"type": "string"},
            "recording_id": {"type": "string"},
            "rel_ns": _f("ns from the recording's t-zero to the window's last "
                         "frame, as a string. null when no frame arrived in "
                         "this window - nothing to measure, NOT a stop.",
                         null=True, kind="string"),
        },
    }
    recording = {
        "type": "object",
        "description": "Sent on every recording start and stop, and once to "
                       "each client on connect.",
        "required": ["type", "v", "active", "experiment_id", "recording_id",
                     "archive_prefix", "identity", "started_utc_ns"],
        "properties": {
            "type": {"const": "recording"},
            "v": {"const": RECORDING_MSG_VERSION},
            "sent_utc_ns": _f("the CONTROLLER's wall clock. Diagnose delivery "
                              "with it; never timestamp data with it.",
                              kind="string"),
            "active": {"type": "boolean"},
            "experiment_id": {"type": "string"},
            "recording_id": {"type": "string",
                             "description": "Key on this, not on `active`: "
                                            "recordings of one session share "
                                            "experiment_id and "
                                            "archive_prefix."},
            "archive_prefix": {
                "type": "string",
                "description": "Session folder: relative, '/'-separated, and "
                               "identical to the S3 key prefix. Empty if the "
                               "controller could not reach the capture server "
                               "- the start is still announced."},
            "identity": {
                "type": "object",
                "properties": {k: {"type": "string"} for k in
                               ("arena_id", "protocol_id", "rat_id",
                                "operator_id")}},
            "started_utc_ns": _f("t-zero, wall clock. Every rel_ns is counted "
                                 "from here.", kind="string"),
            "rel_ns": _f("of the frame that triggered this; null on a stop.",
                         null=True, kind="string"),
        },
    }
    heading = {
        "type": "object",
        "description": "One per CONTROLLER_PUBLISH_MS, whether or not frames "
                       "arrived - so silence means the controller is gone.",
        "required": ["type", "v", "seq", "frames", "decision", "recording"],
        "properties": {
            "type": {"const": "heading"},
            "v": {"const": HEADING_MSG_VERSION},
            "seq": _f("+1 per message; a hole is a message you missed",
                      kind="integer"),
            "sent_utc_ns": _f("the controller's wall clock", kind="string"),
            "window_ms": _f("since the previous message"),
            "frames": _f("/control frames in the window", kind="integer"),
            "detected_frames": _f("...with a heading", kind="integer"),
            "judged_frames": _f("...CORRECT or INCORRECT", kind="integer"),
            "at_target_reward_frames": _f("...AT_REWARD_SITE", kind="integer"),
            "neck_heading_frames": _f("judged without a nose", kind="integer"),
            "detected_ratio": _f("over frames"),
            "judged_ratio": _f("over frames"),
            "at_target_reward_site_ratio": _f("over frames"),
            "nose_fallback_ratio": _f("over judged_frames, not frames"),
            "target_from_neck_ratio": _f("over judged_frames"),
            "first_frame_id": _f("", null=True, kind="integer"),
            "last_frame_id": _f("", null=True, kind="integer"),
            "capture_utc_ns_first": _f("", null=True, kind="string"),
            "capture_utc_ns_last": _f("", null=True, kind="string"),
            "recording": stamp,
            "averaged_keypoints": {
                "type": "object",
                "description": "One entry per keypoint the window saw above "
                               "vis_min, in pixels of source_size. A keypoint "
                               "no frame showed is ABSENT, not null, and "
                               "`frames` differs between keypoints.",
                "additionalProperties": {
                    "type": "object",
                    "required": ["x", "y", "frames"],
                    "properties": {"x": _f(""), "y": _f(""),
                                   "frames": _f("", kind="integer")}}},
            "at_reward_site": _f("the feeder the rat is AT - ANY feeder, not only "
                            "the target - or null. NOT the same as "
                            "decision == 'AT_REWARD_SITE'.",
                            null=True, kind="string"),
            "target_distance_px": _f("mean nose or fallback neck position -> target feeder", null=True),
            "dist_to_wall_px": _f("arena_circle.r - |mean back - centre|",
                                  null=True),
            "near_wall": {
                "type": ["boolean", "null"],
                "description": "dist_to_wall_px <= wall_margin_px. **null, "
                               "never false**, without a position or an arena "
                               "circle: 'we do not know' is not 'out in the "
                               "open'."},
            "wall_margin_px": _f("WALL_MARGIN_PX in force"),
            "source_size": {
                "type": ["array", "null"], "minItems": 2, "maxItems": 2,
                "items": {"type": "integer"},
                "description": "[w, h] to normalize the keypoints by"},
            "arena_circle": {
                "type": ["object", "null"],
                "description": "null until one is drawn. Protocol-specific: a "
                               "set with no circular boundary never has one.",
                "properties": {"x": _f(""), "y": _f(""), "r": _f("")}},
            "feeders": {
                "type": "object",
                "description": "Where the feeders are, in pixels of "
                               "source_size, keyed by the capture server's "
                               "name - so feeders["
                               "target_reward_site] is the target's place. "
                               "{} when the running source has no feeders. "
                               "The server's own copy is normalized and "
                               "called static_keypoints.",
                "additionalProperties": {
                    "type": "object",
                    "required": ["x", "y"],
                    "properties": {"x": _f(""), "y": _f("")}}},
            "angle": _f("mean heading [0, 360)", null=True),
            "angle_consistency": _f("mean vector length 0..1", null=True),
            "target_reward_site": _f("Explicit reward zone ID; null = no target",
                                null=True, kind="string"),
            "target_changed": {"type": "boolean"},
            "target_angle": _f("mean target direction of judged frames",
                               null=True),
            "angle_diff": _f("circular mean of per-frame diffs", null=True),
            "diff_consistency": _f("mean vector length 0..1", null=True),
            "delta_angle": _f("CORRECT when |angle_diff| <= this"),
            "decision": {
                "enum": ["CORRECT", "INCORRECT", "AT_REWARD_SITE", "NO PROTOCOL",
                         None],
                "description": "null when the target changed in this window, "
                               "when nothing was judged and nothing was at "
                               "the feeder, or when the diffs cancelled "
                               "without a wall-heading majority. CORRECT uses "
                               "the direct mean first, then a strict majority "
                               "of wall-correct judged frames. Tell nulls apart with "
                               "target_changed / frames / target_reward_site / "
                               "detected_frames."},
            "correct_reason": {"enum": ["direct_heading", "wall_heading", None],
                               "description": "Why CORRECT was accepted; wall_heading is drawn yellow."},
            "wall_correct_frames": _f("judged frames accepted by the wall-heading rule", kind="integer"),
        },
    }
    result = {
        "type": "object",
        "description": "Reply to a command, to that client only.",
        "required": ["type", "ok"],
        "properties": {
            "type": {"const": "set_target_result"},
            "ok": {"type": "boolean"},
            "target_reward_site": _f("Explicit reward zone ID", null=True, kind="string"),
            "known": _f("false: accepted, but that feeder is not placed yet "
                        "(or feeder was null)", null=True, kind="boolean"),
            "detail": _f("why, when ok is false", null=True, kind="string"),
        },
    }
    set_target = {
        "type": "object",
        "description": "Choose the target feeder. The only command.",
        "required": ["type", "reward_site"],
        "properties": {
            "type": {"const": "set_target"},
            "reward_site": _f("Explicit reward zone ID, e.g. feeder_2; null for no target", null=True,
                         kind="string"),
        },
    }
    for obsolete in ("delta_angle", "wall_margin_px", "arena_circle", "feeders"):
        heading["properties"].pop(obsolete, None)
    heading["properties"].update(
        thresholds={"type": "object", "additionalProperties": True},
        zones={"type": "array", "items": {"type": "object", "required": ["id", "shape", "coordinate_space"]}},
        config_revision={"type": ["string", "null"]})
    configure = {"type": "object", "required": ["type", "configuration"],
                 "properties": {"type": {"const": "configure_experiment"}, "configuration": {"type": "object"}}}
    configured = {"type": "object", "required": ["type", "ok"],
                  "properties": {"type": {"const": "configure_experiment_result"}, "ok": {"type": "boolean"},
                                 "config_revision": {"type": "string"}, "detail": {"type": "string"}}}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "controller heading API",
        "versions": {"heading": HEADING_MSG_VERSION,
                     "recording": RECORDING_MSG_VERSION},
        "transport": "one JSON text frame per message, both directions, on "
                     "the same port this document was served from",
        "sends": {"oneOf": [heading, recording, result, configured]},
        "accepts": {"oneOf": [set_target, configure]},
    }


# below this mean-vector length the angles cancelled out and have no
# direction worth reporting
MIN_CONSISTENCY = 1e-6


def wall_margin_px(log=print):
    """How close to the arena's edge counts as `near_wall`, in pixels.

    Pixels rather than a fraction of the radius, because it is a fact about the
    animal: a rat is thigmotaxic within a body length or so of the wall, and
    that distance does not change when the camera is moved further away. Read
    once at import, like DELTA_ANGLE - it is a property of the experiment.
    """
    raw = os.environ.get("WALL_MARGIN_PX", "").strip()
    if not raw:
        return 40.0
    try:
        val = float(raw)
    except ValueError:
        log(f"[controller] WALL_MARGIN_PX={raw!r} is not a number - using 40")
        return 40.0
    if val < 0:
        log(f"[controller] WALL_MARGIN_PX={val} is negative - using 40")
        return 40.0
    return val


WALL_MARGIN_PX = wall_margin_px()


class _Circ:
    """Running circular mean of angles in degrees."""

    __slots__ = ("s", "c", "n")

    def __init__(self):
        self.s = self.c = 0.0
        self.n = 0

    def add(self, deg):
        r = math.radians(deg)
        self.s += math.sin(r)
        self.c += math.cos(r)
        self.n += 1

    def mean(self):
        """(mean in degrees [0, 360), consistency) - (None, None) if empty,
        (None, consistency) when the angles cancelled out."""
        if not self.n:
            return None, None
        cons = math.hypot(self.s, self.c) / self.n
        if cons <= MIN_CONSISTENCY:
            return None, cons
        return math.degrees(math.atan2(self.s, self.c)) % 360.0, cons


class _Mean2:
    """Running arithmetic mean of a pixel position.

    Not circular, unlike the angles: a position is a point, and averaging two
    points is the point between them. Frames whose back keypoint was below
    vis_min contribute nothing at all rather than a zero, which would drag the
    mean towards the top-left corner of the frame.
    """

    __slots__ = ("x", "y", "n")

    def __init__(self):
        self.x = self.y = 0.0
        self.n = 0

    def add(self, p):
        self.x += p[0]
        self.y += p[1]
        self.n += 1

    def mean(self):
        if not self.n:
            return None
        return self.x / self.n, self.y / self.n


class HeadingWindow:
    """Accumulates per-frame results (judge.judge) between two publications."""

    def __init__(self, target, delta_angle, clock=time.perf_counter,
                 wall_margin=None):
        self.target = target
        # Both of these are STARTUP values that every frame may overrule: the
        # capture server publishes the arena's own numbers when it has them
        # (see `add`), and a window that went on judging by .env after the
        # operator changed one in the gui would be reporting a rule nobody
        # chose. Kept as attributes rather than read per frame because the
        # published verdict names them.
        # None until the capture server publishes them, and NOT seeded from
        # this process's .env. These two say what the experiment counts as
        # correct, and they belong to the authored protocol: a controller that
        # filled them in locally would produce verdicts pinned to nothing
        # while looking exactly like verdicts pinned to a protocol - which is
        # invisible in the data afterwards, and so is the one failure worth
        # refusing to judge over.
        self.delta_angle = None if delta_angle is None else float(delta_angle)
        self.clock = clock
        self.wall_margin = None if wall_margin is None else float(wall_margin)
        self.seq = 0
        # the arena as last seen, kept ACROSS windows: it changes only when
        # somebody redraws it in the gui, and a window with no frames in it
        # should still say which arena this is
        self.arena_circle = None
        # and the feeders in it, on the same terms. {} rather than None: a
        # source with no feeders placed is an empty set, not an unknown one.
        self.feeders = {}
        self.wire_configuration = {"thresholds": {}, "zones": [], "config_revision": None}
        if self.delta_angle is not None:
            self.wire_configuration["thresholds"]["delta_correct_angle_deg"] = self.delta_angle
        if self.wall_margin is not None:
            self.wire_configuration["thresholds"]["wall_margin_px"] = self.wall_margin
        self.last_sent = None      # the latest take(), for the window to show
        self._reset(clock())

    def _reset(self, now):
        self.started = now
        self.frames = self.detected = self.judged = 0
        self.at_reward_site = self.neck_heading = 0
        self.wall_correct_frames = 0
        self.h, self.t, self.d = _Circ(), _Circ(), _Circ()
        # one running mean per keypoint name, created as keypoints are seen
        self.kps = {}
        self.target_origin = _Mean2()
        self.target_neck = 0
        # how many frames put the rat at each feeder, target or not
        self.near_feeders = {}
        self.near_last = None
        # the target feeder in pixels, as the last frame that knew it saw it
        self.target_px = None
        self.target_changed = False
        self.first = None          # payload of the first frame in the window
        self.last = None

    def mark_target_changed(self):
        """A different target was selected: this window gets no decision."""
        self.target_changed = True
        self.target_px = None

    def add(self, data, res):
        """One frame: its /control payload and its judge.judge() result."""
        if "thresholds" in data or "zones" in data:
            self.wire_configuration = {key: data.get(key) for key in
                                       ("thresholds", "zones", "config_revision", "source_size")}
        self.frames += 1
        # The settings in force, which the capture server resolves from the
        # ADOPTED PROTOCOL and from nothing else. A payload that omits one is
        # a rig with no protocol in force, or an older capture server; either
        # way this controller has no number of its own to put there, and the
        # window reports NO PROTOCOL rather than judging. Kept once adopted,
        # so a single malformed payload does not unpin a window.
        for field, attr in (("delta_angle", "delta_angle"),
                            ("wall_margin_px", "wall_margin")):
            value = data.get(field)
            if value is not None:
                try:
                    setattr(self, attr, float(value))
                except (TypeError, ValueError):
                    pass
        if self.first is None:
            self.first = data
        self.last = data
        if res["heading"] is not None:
            self.detected += 1
            self.h.add(res["heading"])
        circle = data.get("arena_circle")
        if circle:
            w, h = res["size"]
            self.arena_circle = {"x": round(circle["x"] * w, 1),
                                 "y": round(circle["y"] * h, 1),
                                 # normalized by the width alone (shared/arena.py)
                                 "r": round(circle["r"] * w, 1)}
        else:
            # the frame carries the circle whenever there is one, so a frame
            # without it means there is none: drawn over, or never drawn
            self.arena_circle = None
        # The feeders, on the same terms and converted once here - a client
        # should not have to know that x was normalized by the width and y by
        # the height, which is the kind of thing that goes wrong silently on a
        # 16:9 frame. A stray entry is skipped rather than taken as a reason
        # to stop judging: this copy is for somebody else's drawing, and the
        # verdict is computed from the payload, not from it.
        points = data.get("static_keypoints")
        if points:
            w, h = res["size"]
            self.feeders = {p["name"]: {"x": round(p["x"] * w, 1),
                                        "y": round(p["y"] * h, 1)}
                            for p in points
                            if isinstance(p, dict) and {"name", "x", "y"} <= set(p)}
        else:
            self.feeders = {}
        # independent of the verdict: where the rat is, is worth reporting in a
        # window where nothing could be judged
        for name, p in (res.get("keypoints_px") or {}).items():
            self.kps.setdefault(name, _Mean2()).add(p)
        if res["origin"] is not None:
            self.target_origin.add(res["origin"])
        if res.get("feeder_px") is not None:
            self.target_px = res["feeder_px"]
        near = res.get("near_feeder")
        if near is not None:
            self.near_feeders[near] = self.near_feeders.get(near, 0) + 1
            self.near_last = near
        if res["state"] == judge.AT_FEEDER:
            self.at_reward_site += 1
        if res["state"] in judge.JUDGED:
            self.judged += 1
            if res.get("correct_reason") == "wall_heading":
                self.wall_correct_frames += 1
            self.t.add(res["target"])
            self.d.add(res["diff"])
            if res["heading_from"] == "neck":
                self.neck_heading += 1
            # counted from the origin rather than read off the heading: the two
            # fall back together today (judge.py), and counting them apart is
            # what would show it if that ever stopped being true
            if res["origin_from"] == "neck":
                self.target_neck += 1

    def _averaged_keypoints(self):
        """{name: {x, y, frames}} in pixels, for every keypoint seen.

        One entry per keypoint the window actually saw above vis_min, with the
        number of frames behind it: a mean of two frames and a mean of twelve
        are not the same claim, and a keypoint that was never visible is absent
        rather than null-with-zero.
        """
        out = {}
        for name, m in self.kps.items():
            p = m.mean()
            if p is not None:
                out[name] = {"x": _round(p[0], 1), "y": _round(p[1], 1),
                             "frames": m.n}
        return out

    def _back(self):
        """The window's mean back keypoint, or None - the rat's position."""
        m = self.kps.get("back")
        return None if m is None else m.mean()

    def _target_distance(self):
        """Distance from the window's mean nose or fallback neck position."""
        origin = self.target_origin.mean()
        if origin is None or self.target_px is None:
            return None
        return math.dist(origin, self.target_px)

    def _wall(self, back):
        """(distance to the arena's edge, is that within the margin).

        (None, None) without a position or without an arena drawn - "we do not
        know" is not "not near the wall", and a False here would read as the
        rat being out in the open when nobody has drawn the arena yet.
        Negative means the rat is outside the circle, which is still near_wall:
        a detection past the boundary is a rat at the wall (or a bad box), not
        a rat in the middle.
        """
        if back is None or not self.arena_circle:
            return None, None
        c = self.arena_circle
        d_centre = math.hypot(back[0] - c["x"], back[1] - c["y"])
        to_wall = c["r"] - d_centre
        # The distance is measurable without a protocol; whether it counts as
        # AT THE WALL is not, because that is the protocol's threshold. Null
        # rather than a guess, on the same terms as the paragraph above.
        if self.wall_margin is None:
            return to_wall, None
        return to_wall, to_wall <= self.wall_margin

    def _near_feeder(self):
        """Which feeder the rat was at during the window, or None.

        The feeder that the most frames put it at - not the last frame's, which
        would flicker on a single stray detection at a boundary. A tie goes to
        the one seen last, so a rat leaving one feeder for another reports the
        one it is arriving at.
        """
        if not self.near_feeders:
            return None
        best = max(self.near_feeders.values())
        tied = [n for n, c in self.near_feeders.items() if c == best]
        if len(tied) == 1:
            return tied[0]
        return self.near_last if self.near_last in tied else min(tied)

    def take(self):
        """The message for everything since the last take, and start afresh."""
        now = self.clock()
        self.seq += 1
        angle, angle_cons = self.h.mean()
        target_angle, _ = self.t.mean()
        diff, diff_cons = self.d.mean()
        if diff is not None:
            diff = signed_diff(diff, 0.0)
        decision = None
        correct_reason = None
        if self.delta_angle is None:
            # Nothing to judge against. Said out loud rather than left null:
            # a null decision already means "no frame could be judged", and a
            # rig running without a protocol is a different fact entirely -
            # one somebody has to go and fix.
            decision = NO_PROTOCOL
        elif not self.target_changed:
            if diff is not None:
                decision = "CORRECT" if abs(diff) <= self.delta_angle else "INCORRECT"
                if decision == judge.CORRECT:
                    correct_reason = "direct_heading"
                elif self.wall_correct_frames > self.judged / 2:
                    decision = judge.CORRECT
                    correct_reason = "wall_heading"
            elif self.wall_correct_frames > self.judged / 2:
                decision = judge.CORRECT
                correct_reason = "wall_heading"
            elif self.judged == 0 and self.at_reward_site:
                # no frame could be judged and at least one was at the target
                # feeder: the rest had no rat, or no heading on the way in
                decision = judge.AT_FEEDER
        first, last = self.first or {}, self.last or {}
        # Ratios over the window. The denominator is `frames` for the first
        # three (what share of the window was it) and `judged_frames` for the
        # fallbacks (what share of the MEASUREMENTS leaned on a fallback -
        # against `frames` they would shrink whenever the rat was simply not
        # visible, which is a different thing). max(..., 1) keeps an empty
        # window at 0.0 rather than dividing by zero.
        frames = max(self.frames, 1)
        judged = max(self.judged, 1)
        back = self._back()
        to_wall, near_wall = self._wall(back)
        msg = {
            "type": "heading", "v": HEADING_MSG_VERSION, "seq": self.seq,
            "sent_utc_ns": str(time.time_ns()),
            "window_ms": round((now - self.started) * 1000.0, 1),
            "frames": self.frames, "detected_frames": self.detected,
            "judged_frames": self.judged, "at_target_reward_frames": self.at_reward_site,
            "neck_heading_frames": self.neck_heading,
            "first_frame_id": first.get("frame_id"),
            "last_frame_id": last.get("frame_id"),
            "capture_utc_ns_first": first.get("capture_utc_ns"),
            "capture_utc_ns_last": last.get("capture_utc_ns"),
            # placeholder: HeadingAPI._publish replaces this with the
            # recording the capture server actually has open. Kept here
            # so the key order of the message does not depend on it.
            "recording": last.get("recording"),
            "detected_ratio": round(self.detected / frames, 4),
            "judged_ratio": round(self.judged / frames, 4),
            "at_target_reward_site_ratio": round(self.at_reward_site / frames, 4),
            "nose_fallback_ratio": round(self.neck_heading / judged, 4),
            "target_from_neck_ratio": round(self.target_neck / judged, 4),
            "averaged_keypoints": self._averaged_keypoints(),
            "at_reward_site": reward_site_id(self._near_feeder()),
            "target_distance_px": _round(self._target_distance(), 1),
            "dist_to_wall_px": _round(to_wall, 1),
            "near_wall": near_wall,
            "thresholds": dict(self.wire_configuration.get("thresholds") or {}),
            "zones": pixel_zones(self.wire_configuration.get("zones") or [], self.wire_configuration.get("source_size")),
            "config_revision": self.wire_configuration.get("config_revision"),
            "source_size": self.wire_configuration.get("source_size") or last.get("source_size"),
            "angle": _round(angle), "angle_consistency": _round(angle_cons, 4),
            "target_reward_site": reward_site_id(self.target.feeder),
            "target_changed": self.target_changed,
            "target_angle": _round(target_angle),
            "angle_diff": _round(diff), "diff_consistency": _round(diff_cons, 4),
            "decision": decision,
            "correct_reason": correct_reason,
            "wall_correct_frames": self.wall_correct_frames,
        }
        self._reset(now)
        self.last_sent = msg
        return msg


def _round(x, nd=2):
    return None if x is None else round(x, nd)


def env_config(log=print):
    """(host, port, interval_s) from the environment; port None = disabled."""
    host = os.environ.get("CONTROLLER_API_HOST", "").strip() or "127.0.0.1"
    raw = os.environ.get("CONTROLLER_API_PORT", "").strip() or "8002"
    try:
        port = int(raw)
    except ValueError:
        log(f"[controller] CONTROLLER_API_PORT={raw!r} is not a port - API disabled")
        port = 0
    raw = os.environ.get("CONTROLLER_PUBLISH_MS", "").strip() or "100"
    try:
        ms = float(raw)
    except ValueError:
        log(f"[controller] CONTROLLER_PUBLISH_MS={raw!r} is not a number - using 100")
        ms = 100.0
    if not 10.0 <= ms <= 10000.0:
        clamped = min(10000.0, max(10.0, ms))
        log(f"[controller] CONTROLLER_PUBLISH_MS={ms} is outside [10, 10000] - using {clamped}")
        ms = clamped
    return host, (port if port > 0 else None), ms / 1000.0


def reward_site_id(number):
    """Return the explicit zone ID used on the wire."""
    return None if number is None else f"feeder_{number}"


def parse_feeder(raw):
    """A feeder number from a command or .env: 1..9 or None. ValueError else."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) \
            or not 1 <= raw <= judge.MAX_FEEDER:
        raise ValueError(f"feeder must be an integer 1..{judge.MAX_FEEDER} or null, "
                         f"got {raw!r}")
    return raw


def handle_command(text, window, log=print):
    """One client message -> the reply dict. Changes the target on success."""
    def fail(detail):
        return {"type": "set_target_result", "ok": False, "detail": detail}
    try:
        cmd = json.loads(text)
    except (TypeError, ValueError):
        return fail("not JSON")
    if not isinstance(cmd, dict):
        return fail("a command is a JSON object")
    if cmd.get("type") != "set_target":
        return fail(f"unknown command type {cmd.get('type')!r} - "
                    f"the only one is 'set_target'")
    extra = set(cmd) - {"type", "reward_site"}
    if extra:
        return fail(f"unknown field(s) {sorted(extra)} - set_target takes 'reward_site'")
    if "reward_site" not in cmd:
        return fail("set_target needs 'reward_site' (e.g. feeder_2, or null for no target)")
    try:
        raw_site = cmd["reward_site"]
        if raw_site is not None:
            if not isinstance(raw_site, str) or not re.fullmatch(r"feeder_[1-9]", raw_site):
                raise ValueError("reward site must be an explicit zone ID such as feeder_2, or null")
            raw_site = int(raw_site.removeprefix("feeder_"))
        n = parse_feeder(raw_site)
    except ValueError as e:
        return fail(str(e))
    target = window.target
    if target.set_feeder(n):
        window.mark_target_changed()
        log(f"[controller] target -> "
            + (f"feeder_{n}" if n is not None else "none (nothing is judged)"))
    return {"type": "set_target_result", "ok": True, "target_reward_site": reward_site_id(n),
            "known": target.known()}


class HeadingAPI:
    """The WebSocket server plus the publishing tick."""

    def __init__(self, window, interval_s, log=print):
        self.window = window
        self.configuration = None
        self.last_input_revision = None
        self.interval_s = interval_s
        self.deployment_interval_s = interval_s
        self.log = log
        self.clients = set()
        self.server = None
        self._task = None
        # The recording in force, as the controller last learned it. Replayed
        # to every new subscriber and stamped into every heading message, so
        # a client never has to have been listening at the right moment.
        self.recording = no_recording()
        # for GET /healthz - fed by the frame loop, never measured on demand
        self.started = time.monotonic()
        self.port = None
        self.published = 0
        self.last_publish = None
        self.upstream = {"url": "", "connected": False, "frames": 0,
                         "last_frame": None, "last_error": ""}

    async def _handler(self, ws):
        self.clients.add(ws)
        self.log(f"[controller] API client connected ({len(self.clients)})")
        try:
            # State on connect, not only edges. A subscriber that attaches
            # mid-recording would otherwise wait for the stop to learn that
            # anything was running at all.
            await ws.send(json.dumps(self.recording))
            # Commands run on the event loop that also processes frames and
            # publishes, so a target change and the window it lands in need
            # no lock. A bad command gets ok: false; the connection stays.
            async for msg in ws:
                try:
                    command = json.loads(msg)
                    if isinstance(command, dict) and command.get("type") == "configure_experiment":
                        value = validate_configuration(command.get("configuration", {}))
                        thresholds = value["thresholds"]
                        for name in ("delta_correct_angle_deg", "feeder_radius_approach_px", "wall_margin_px"):
                            number = thresholds.get(name)
                            if number is not None and (type(number) not in (int, float) or not math.isfinite(number) or number < 0):
                                raise ValueError(f"invalid controller threshold: {name}")
                        window_ms = value["protocol"].get("services_params", {}).get("controller_window_ms")
                        if window_ms is not None and (type(window_ms) not in (int, float) or not math.isfinite(window_ms) or not 10 <= window_ms <= 10000):
                            raise ValueError("controller_window_ms must be in 10..10000")
                        if self.recording.get("active") and value["config_revision"] != self.last_input_revision:
                            raise ValueError("cannot change configuration during recording")
                        self.interval_s = window_ms / 1000 if window_ms is not None else self.deployment_interval_s
                        changed = value != self.configuration
                        self.configuration = value
                        if changed:
                            self.window.delta_angle = None
                            self.window.wall_margin = None
                            self.window.wire_configuration = {"thresholds": value["thresholds"], "zones": value["zones"],
                                                              "config_revision": value["config_revision"],
                                                              "source_size": value["source_context"].get("source_size")}
                            self.window._reset(self.window.clock())
                        reply = {"type": "configure_experiment_result", "ok": True,
                                 "config_revision": value["config_revision"]}
                    else:
                        reply = handle_command(msg, self.window, self.log)
                except (ValueError, TypeError, KeyError) as error:
                    reply = {"type": "configure_experiment_result", "ok": False, "detail": str(error)}
                await ws.send(json.dumps(reply))
        except Exception:
            pass
        finally:
            self.clients.discard(ws)
            self.log(f"[controller] API client left ({len(self.clients)})")


    # ------------------------------------------------------- what the gui asks
    #
    # Fed by the frame loop rather than measured on demand: answering "is the
    # controller working" must not itself need a frame, a lock or a round trip
    # to the capture server.

    def configured_frame(self, data):
        """Only analyze frames belonging to the configuration received from hub."""
        from experiment_config import legacy_geometry
        if self.last_input_revision != data.get("config_revision"):
            self.window._reset(self.window.clock())
        self.last_input_revision = data.get("config_revision")
        value = self.configuration or {}
        matched = bool(value) and data.get("config_revision") == value["config_revision"]
        result = dict(data)
        result["thresholds"] = value.get("thresholds", {}) if matched else {}
        result["zones"] = value.get("zones", []) if matched else []
        if not matched:
            result["config_revision"] = None
            self.window.delta_angle = None
            self.window.wall_margin = None
        return legacy_geometry(result)

    def note_upstream(self, url=None, connected=None, error=None):
        if url is not None:
            self.upstream["url"] = url
        if connected is not None:
            self.upstream["connected"] = bool(connected)
        if error is not None:
            self.upstream["last_error"] = error

    def note_frame(self):
        self.upstream["frames"] += 1
        self.upstream["last_frame"] = time.monotonic()

    def health_document(self):
        """Liveness as this process sees it.

        Three answers the caller can get, and they mean different things:
        no reply at all (the process is gone, or its loop is wedged),
        `degraded` (it is running but not producing verdicts - and `detail`
        says why), `ok`.

        Whether a recording is running is NOT health. A controller judging an
        unrecorded session is working exactly as intended.
        """
        now = time.monotonic()

        def age(t):
            return None if t is None else round(now - t, 3)

        frame_age = age(self.upstream["last_frame"])
        why = []
        if not self.upstream["connected"]:
            why.append("not connected to the capture server"
                       + (f": {self.upstream['last_error']}"
                          if self.upstream["last_error"] else ""))
        elif frame_age is None:
            why.append("connected, but no frame has arrived yet")
        elif frame_age > HEALTH_STALE_S:
            why.append(f"no frame for {frame_age:.1f}s")
        return {
            "service": "controller",
            "config_revision": (self.configuration or {}).get("config_revision"),
            "status": "degraded" if why else "ok",
            "detail": "; ".join(why),
            "uptime_s": round(now - self.started, 1),
            "versions": {"heading": HEADING_MSG_VERSION,
                         "recording": RECORDING_MSG_VERSION},
            "upstream": {"url": self.upstream["url"],
                         "connected": self.upstream["connected"],
                         "frames": self.upstream["frames"],
                         "last_frame_age_s": frame_age,
                         "last_error": self.upstream["last_error"]},
            "api": {"port": self.port,
                    "clients": len(self.clients),
                    "publish_ms": round(self.interval_s * 1000.0, 1),
                    "published": self.published,
                    "last_publish_age_s": age(self.last_publish)},
            "target_reward_site": reward_site_id(self.window.target.feeder),
            # the recording in force, for an operator reading this directly
            "recording": {k: v for k, v in self.recording.items()
                          if k not in ("type", "v", "sent_utc_ns")},
        }

    def _http(self, connection, request):
        """Serve GET /healthz and GET /schema on the WebSocket's own port.

        The same port on purpose. Compose publishes 8002 and nothing else, so
        a health endpoint of its own would need another `ports:` line, another
        variable and another hole in whatever the rig has in front of it - for
        a question the socket it sits beside could answer. websockets hands a
        request here before the handshake and treats a Response as "stop, do
        not upgrade"; returning None lets the WebSocket proceed as before.

        **Always 200, even when degraded.** A 503 would make the gui's fetch
        fail, and the whole value of this endpoint is telling "the controller
        says it is unwell" apart from "the controller did not answer" - which
        a transport-level failure would merge back together. The status is in
        the body; read it there.
        """
        path = (request.path or "/").split("?")[0].rstrip("/") or "/"
        if path == "/healthz":
            doc = self.health_document()
        elif path == "/schema":
            doc = schema_document()
        else:
            return None                 # not ours: let the handshake happen
        body = json.dumps(doc, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        return Response(200, "OK", Headers({
            "Content-Type": "application/json; charset=utf-8",
            "Content-Length": str(len(body)),
            # read-only, and the gui may well be served from another origin
            "Access-Control-Allow-Origin": "*",
        }), body)

    def announce(self, msg):
        """A recording edge, out of band.

        NOT on the publish grid: that cadence exists because a verdict window
        is a rate, but a start or a stop is worth a packet the moment it
        happens - a subscriber is deciding whether to run at all, and up to
        one interval of delay is one interval of data recorded under the
        wrong name (or none).

        Synchronous: websockets.broadcast() does not await, so this is safe to
        call straight from the frame loop without turning each edge into a
        task whose ordering against the next edge is anyone's guess.
        """
        self.recording = msg
        if self.clients:
            broadcast(self.clients, json.dumps(msg))

    def stamp_into(self, msg):
        """Replace a heading message's `recording` with the authoritative one.

        The window derives its own from the last frame it saw, so a window in
        which NO frame arrived reported null - which reads as "the recording
        stopped", and one stalled interval was enough to cause it. Only
        rel_ns stays frame-derived: it is the one genuinely per-frame part,
        and null rel_ns during a live recording honestly means "no frame in
        this window to measure against t-zero".
        """
        stamp = self.stamp()
        if stamp is not None:
            stamp["rel_ns"] = (msg.get("recording") or {}).get("rel_ns")
        msg["recording"] = stamp
        return msg

    def stamp(self):
        """The `recording` field for a heading message: what is open now.

        Deliberately narrow - the same four fields the capture server puts in
        every /control frame. archive_prefix, identity and started_utc_ns do
        not change for the life of a recording (PUT /identity is refused while
        one runs), so they ride the `recording` message and the greeting a new
        client gets, and repeating them ten times a second would only be the
        same fact said twice.

        What this does NOT inherit from the old field is where it comes from:
        this is the recording the capture server has open, not whatever the
        window's last frame happened to say.
        """
        r = self.recording
        if not r.get("active"):
            return None
        return {k: r.get(k) for k in
                ("active", "experiment_id", "recording_id")}

    async def start(self, host, port):
        self.server = await serve(self._handler, host, port,
                                  process_request=self._http)
        self._task = asyncio.create_task(self._publish())
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def _publish(self):
        # a fixed grid of deadlines, so the rate does not drift with the time
        # the window rendering takes; after a stall, start a new grid instead
        # of firing the missed ticks back to back
        loop = asyncio.get_running_loop()
        next_at = loop.time() + self.interval_s
        while True:
            await asyncio.sleep(max(0.0, next_at - loop.time()))
            msg = self.stamp_into(self.window.take())
            self.published += 1
            # time.monotonic(), not loop.time(): health_document reads
            # the same clock, and the two sharing an epoch is a CPython
            # implementation detail rather than a promise.
            self.last_publish = time.monotonic()
            if self.clients:
                broadcast(self.clients, json.dumps(msg))
            next_at += self.interval_s
            if next_at < loop.time():
                next_at = loop.time() + self.interval_s

    async def close(self):
        if self._task:
            self._task.cancel()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
