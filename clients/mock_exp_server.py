"""Mock experiment server: the thing that would run a real experiment.

It is a client of the controller's heading API (ws://localhost:8002) and
nothing else - it never talks to the capture server. One socket carries both
directions: heading messages come in, `set_target` commands go out.

What it does with them:

    decision CORRECT                  -> an 8 kHz tone plays, continuously
    decision INCORRECT / null         -> the tone stops
    decision AT_REWARD_SITE                -> the tone stops, and this is a trial's
                                         end: pick a different feeder, send it
                                         as the new target, and write the track
                                         the rat took to get here

So a trial is "the rat is somewhere, facing a feeder; the tone tells it when it
is facing the right one; it walks there; arriving ends the trial and the next
feeder is chosen at random". A session is trials back to back, and this script
is what closes that loop while the real experiment software does not exist yet.

The arena circle drawn in the gui rides along in the same messages and is
drawn in black around the track: a path means little without the walls it was
made inside.

The track is built from `averaged_keypoints["back"]` in each heading message -
the mean position of the rat's back over that message's window, in pixels of
`source_size` (v8 of the heading message). One message is one point, so the
track's resolution is CONTROLLER_PUBLISH_MS (100 ms by default), not the frame
rate.

Deliberate details:

  * **Transitions, not states.** Everything above fires when the decision
    CHANGES to that value. AT_REWARD_SITE arrives ten times a second while the rat
    stands at the feeder; ten new targets and ten PNGs is not what that means.
  * **A new target is never the old one.** Sending back the feeder the rat is
    already standing at would be answered by AT_REWARD_SITE immediately, and the
    session would sit there choosing itself forever.
  * **Every trial keeps its own image.** They land in --out (default
    ./mock_exp_server_results) as track_<session>_<nnn>.png, so a session
    leaves a readable sequence instead of one file overwritten all evening.
  * **Collecting stops with the trial.** After AT_REWARD_SITE the buffer is empty
    and stays empty until the next CORRECT or INCORRECT - i.e. until the rat is
    judged against the new feeder. The frames in between (target_changed, no
    heading, the rat still at the old feeder) belong to no trial.
  * **The sound is a looping WAV, not a beep per frame.** winsound.Beep blocks
    for its whole duration, which would stall the socket; a looped in-memory
    WAV starts and stops on command and costs nothing while it plays.

Run it on the PC that hears the beep, next to (or across the network from) the
controller:

    python clients/mock_exp_server.py
    python clients/mock_exp_server.py --url ws://192.168.1.50:8002 --smooth 15

Needs `websockets` and `matplotlib`, nothing else. Windows plays the tone
through winsound; elsewhere it only logs that the tone would be on, as
--no-sound does everywhere. docs/mock_exp_server.md is the long version.
"""

import argparse
import asyncio
import io
import json
import math
import os
import random
import struct
import sys
import time

CORRECT = "CORRECT"
INCORRECT = "INCORRECT"
AT_FEEDER = "AT_REWARD_SITE"

# Decisions that mean a trial is running and the rat's position is worth
# keeping: it has been judged against the current target. Everything else
# (null, and AT_REWARD_SITE itself) is between trials.
JUDGED = (CORRECT, INCORRECT)

_shared = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       os.pardir, "shared")
if os.path.isdir(_shared):
    sys.path.insert(0, _shared)
try:
    import envfile
    envfile.autoload(__file__, log=lambda m: print(f"[exp] {m}", flush=True))
except ImportError:                  # no shared/ beside it: the env is set
    pass


def log(msg):
    print(f"[exp] {msg}", flush=True)


# --------------------------------------------------------------------- sound

def sine_wav(freq, seconds=0.25, rate=44100, volume=0.35):
    """A mono 16-bit WAV of `freq` Hz, as bytes, built to loop seamlessly.

    The length is rounded to a whole number of cycles AND a whole number of
    samples, so the last sample joins the first without the step that would be
    heard as a click on every repeat.
    """
    cycles = max(1, int(round(freq * seconds)))
    n = int(round(cycles * rate / float(freq)))
    amp = int(32767 * max(0.0, min(1.0, volume)))
    frames = b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / rate)))
                      for i in range(n))
    buf = io.BytesIO()
    buf.write(b"RIFF")
    buf.write(struct.pack("<I", 36 + len(frames)))
    buf.write(b"WAVEfmt ")
    buf.write(struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
    buf.write(b"data")
    buf.write(struct.pack("<I", len(frames)))
    buf.write(frames)
    return buf.getvalue()


class Tone:
    """The CORRECT tone: on() and off(), idempotent.

    Idempotent because on() arrives with every message while the rat keeps
    facing the right way, and restarting the sound ten times a second would
    stutter instead of playing.

    The WAV is written to a temp file rather than played from memory: looping
    needs SND_LOOP, SND_LOOP needs SND_ASYNC, and Python's winsound refuses
    SND_ASYNC together with SND_MEMORY ("Cannot play asynchronously from
    memory"). The file lives as long as the process and is removed on exit.

    A failure here never propagates. The tone is feedback for the animal, and
    losing it should not take down the session that is still recording, still
    retargeting and still drawing tracks - so a broken sound device turns this
    into the same logging no-op as running on Linux, once, with a reason.
    """

    def __init__(self, freq=8000, enabled=True, volume=0.35):
        self.freq = freq
        self.playing = False
        self._winsound = None
        self._path = None
        self.enabled = enabled
        if not enabled:
            return
        try:
            import winsound
        except ImportError:
            log("no winsound (not Windows): the tone is logged, not played")
            return
        try:
            import tempfile
            fd, path = tempfile.mkstemp(prefix="mock_exp_tone_", suffix=".wav")
            with os.fdopen(fd, "wb") as f:
                f.write(sine_wav(freq, volume=volume))
        except OSError as e:
            log(f"could not write the tone's WAV ({e!r}): the tone is logged only")
            return
        self._winsound = winsound
        self._path = path

    def _fail(self, exc):
        log(f"sound stopped working ({exc!r}): the tone is logged from here on")
        self._winsound = None

    def on(self):
        if self.playing:
            return
        self.playing = True
        log(f"tone ON  ({self.freq} Hz)")
        if self._winsound is not None:
            w = self._winsound
            try:
                # SND_LOOP needs SND_ASYNC: the call returns at once and the
                # tone keeps playing until it is purged in off()
                w.PlaySound(self._path,
                            w.SND_FILENAME | w.SND_ASYNC | w.SND_LOOP)
            except Exception as e:                    # noqa: BLE001
                self._fail(e)

    def off(self):
        if not self.playing:
            return
        self.playing = False
        log("tone off")
        if self._winsound is not None:
            try:
                self._winsound.PlaySound(None, self._winsound.SND_PURGE)
            except Exception as e:                    # noqa: BLE001
                self._fail(e)

    def close(self):
        """Silence it and take the temp file with us."""
        self.off()
        if self._path:
            try:
                os.unlink(self._path)
            except OSError:
                pass
            self._path = None


# --------------------------------------------------------------------- track

def smooth(points, window):
    """Moving average over a list of (x, y), same length as the input.

    The ends are extrapolated rather than shortened: a track that lost its
    first and last few points would report a shorter length for no reason other
    than the filter. The extrapolation reflects the track THROUGH its endpoint
    (`2*p[0] - p[k]`, the "odd" reflection), not back onto itself: plain
    mirroring averages the first point with points that all lie ahead of it,
    which drags both ends inwards and shortens every straight run. Odd
    reflection leaves a straight line exactly where it was.

    An even window is rounded up to odd so the average is centred, and a window
    longer than the track is clamped.
    """
    n = len(points)
    if n < 3:
        return list(points)
    w = int(window)
    if w % 2 == 0:
        w += 1
    w = max(3, min(w, n if n % 2 else n - 1))
    half = w // 2

    def at(j):
        """points[j], extended past either end by reflection through it."""
        if j < 0:
            a, b = points[0], points[min(-j, n - 1)]
            return 2 * a[0] - b[0], 2 * a[1] - b[1]
        if j >= n:
            a, b = points[n - 1], points[max(2 * (n - 1) - j, 0)]
            return 2 * a[0] - b[0], 2 * a[1] - b[1]
        return points[j]

    out = []
    for i in range(n):
        xs = ys = 0.0
        for k in range(-half, half + 1):
            x, y = at(i + k)
            xs += x
            ys += y
        out.append((xs / w, ys / w))
    return out


def path_length(points):
    """Total distance along a polyline, in the points' own units (pixels)."""
    return sum(math.dist(points[i - 1], points[i]) for i in range(1, len(points)))


# What the rat was doing along each piece of the track. Grey covers null AND
# AT_REWARD_SITE: neither is a verdict about where the rat faced, and a colour that
# said otherwise would be read as one.
SEG_COLOURS = {CORRECT: "#2ca02c", INCORRECT: "#ff7f0e", None: "#9a9a9a"}
SEG_LABELS = {CORRECT: "correct", INCORRECT: "incorrect", None: "no data"}


def segment_colour(decision):
    return SEG_COLOURS.get(decision, SEG_COLOURS[None])


def segment_lengths(points, states):
    """{decision: length} for the polyline, split by each segment's colour."""
    out = {}
    for i in range(1, len(points)):
        key = states[i - 1] if states[i - 1] in SEG_COLOURS else None
        out[key] = out.get(key, 0.0) + math.dist(points[i - 1], points[i])
    return out


def track_path(directory, trial_no, session):
    """Where this trial's image goes: <dir>/track_<session>_<nnn>.png.

    Every trial keeps its own file - a session is a sequence of them, and a
    single overwritten track.png would leave only the last one. The session
    stamp (when the script started, not when the trial ended) groups a run's
    trials together and keeps two runs on the same day apart; the trial number
    is zero-padded so the shell sorts them in the order they happened.
    """
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"track_{session}_{trial_no:03d}.png")


def draw_track(raw, smoothed, states, out_path, meta):
    """Write the trial's track as a PNG. Runs on a worker thread.

    Both tracks are drawn: the smoothed one is what the length should be read
    from, and the raw one beside it is the evidence for how much was smoothed
    away. Without the raw points a smoothing window that flattened a real
    detour would leave nothing to notice it by.

    The smoothed track is drawn segment by segment in the colour of the
    decision that was in force as the rat LEFT each point - green while it
    faced the target, orange while it did not, grey where there was no verdict.
    The leaving point's decision, not the arriving one's, because the segment is
    the movement that decision was the feedback for.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    from matplotlib.lines import Line2D
    from matplotlib.patches import Circle

    rx, ry = [p[0] for p in raw], [p[1] for p in raw]
    sx, sy = [p[0] for p in smoothed], [p[1] for p in smoothed]

    fig, ax = plt.subplots(figsize=(8.0, 5.6), dpi=130)

    # the arena, as it was drawn in the gui: the track means little without
    # the walls it was made inside
    arena = meta.get("arena_circle")
    if arena:
        ax.add_patch(Circle((arena["x"], arena["y"]), arena["r"], fill=False,
                            edgecolor="black", lw=1.6, zorder=0))
    # the raw track stays a thin dashed hairline, lighter than the "no data"
    # grey, so the two greys cannot be confused for one another
    ax.plot(rx, ry, "--", color="#d4d4d4", lw=0.9, zorder=1)
    ax.plot(rx, ry, ".", color="#c0c0c0", ms=3.0, zorder=2)

    segs = [[(sx[i - 1], sy[i - 1]), (sx[i], sy[i])] for i in range(1, len(sx))]
    colours = [segment_colour(states[i - 1]) for i in range(1, len(sx))]
    ax.add_collection(LineCollection(segs, colors=colours, linewidths=2.4,
                                     capstyle="round", zorder=3))

    ax.plot(sx[0], sy[0], "o", color="#1f77b4", ms=11, zorder=5,
            markeredgecolor="white", markeredgewidth=1.2)
    ax.plot(sx[-1], sy[-1], "*", color="#d62728", ms=20, zorder=5,
            markeredgecolor="white", markeredgewidth=1.0)

    seen = [d for d in (CORRECT, INCORRECT, None)
            if any(segment_colour(s) == SEG_COLOURS[d] for s in states[:-1])]
    handles = [Line2D([], [], color=SEG_COLOURS[d], lw=2.4, label=SEG_LABELS[d])
               for d in seen]
    handles += [
        Line2D([], [], color="#d4d4d4", lw=0.9, ls="--", marker=".",
               label=f"raw (smoothing window {meta['window']})"),
    ]
    if arena:
        handles.append(Line2D([], [], color="black", lw=1.6, label="arena"))
    handles += [
        Line2D([], [], color="#1f77b4", lw=0, marker="o", ms=9, label="start"),
        Line2D([], [], color="#d62728", lw=0, marker="*", ms=14,
               label="finish (at feeder)"),
    ]

    w, h = meta.get("source_size") or (None, None)
    if w and h:
        # the camera frame, so a track is read in the arena's own geometry
        ax.set_xlim(0, w)
        ax.set_ylim(h, 0)          # y grows downwards in image coordinates
    elif arena:
        pad = arena["r"] * 1.1
        ax.set_xlim(arena["x"] - pad, arena["x"] + pad)
        ax.set_ylim(arena["y"] + pad, arena["y"] - pad)
    else:
        ax.invert_yaxis()
    ax.set_aspect("equal", adjustable="box")
    ax.set_xlabel("x, px")
    ax.set_ylabel("y, px")
    ax.grid(True, color="#eeeeee", lw=0.8)
    ax.set_axisbelow(True)

    ax.set_title(f"trial {meta['trial']}: feeder {meta['from_feeder']} "
                 f"→ feeder {meta['to_feeder']}", fontsize=12)
    sub = (f"{meta['n']} points over {meta['seconds']:.1f} s     "
           f"length: smoothed {meta['len_smooth']:.0f} px, "
           f"raw {meta['len_raw']:.0f} px     "
           f"{time.strftime('%Y-%m-%d %H:%M:%S')}")
    parts = meta.get("by_decision") or {}
    if parts:
        sub += "\nsmoothed length by decision:  " + "   ".join(
            f"{SEG_LABELS[d]} {parts[d]:.0f} px"
            for d in (CORRECT, INCORRECT, None) if d in parts)
    fig.text(0.5, 0.93, sub, ha="center", va="top", fontsize=9, color="#555555")
    ax.legend(handles=handles, loc="best", fontsize=8, framealpha=0.9)
    fig.tight_layout(rect=(0, 0, 1, 0.90))
    fig.savefig(out_path)
    plt.close(fig)
    return out_path


class Trial:
    """The positions of one trial, and what they become when it ends."""

    def __init__(self):
        self.points = []
        self.states = []           # the decision each point was published with
        self.started = None
        self.source_size = None
        self.arena_circle = None
        self.collecting = False

    def start(self):
        self.points = []
        self.states = []
        self.started = time.time()
        self.collecting = True

    def add(self, msg):
        # the back keypoint out of the window's averaged keypoints: the one
        # body point the head and the tail cannot swing away from the trunk
        back = (msg.get("averaged_keypoints") or {}).get("back")
        if not self.collecting or not back:
            return
        self.points.append((float(back["x"]), float(back["y"])))
        # kept per point, not per trial: the decision changes several times on
        # the way to a feeder, and that is what the track's colours show
        self.states.append(msg.get("decision"))
        self.source_size = msg.get("source_size") or self.source_size
        self.arena_circle = msg.get("arena_circle") or self.arena_circle

    def stop(self):
        self.collecting = False

    def seconds(self):
        return 0.0 if self.started is None else time.time() - self.started


# ---------------------------------------------------------------- the session

class Session:
    """The decision state machine: sound, target choice and track writing."""

    def __init__(self, args, tone):
        self.args = args
        self.tone = tone
        # fixed at startup: every image of this run carries the same stamp
        self.started = time.strftime("%Y%m%d-%H%M%S")
        self.trial = Trial()
        self.decision = "<none>"          # not a real decision: nothing seen yet
        self.target = None
        self.trial_no = 0
        self.rng = random.Random(args.seed)

    def pick_feeder(self):
        """A feeder other than the current one (there are at least two)."""
        choices = [f for f in self.args.feeders if f != self.target]
        return self.rng.choice(choices or self.args.feeders)

    async def on_message(self, msg, send):
        if msg.get("type") != "heading":
            if msg.get("type") == "set_target_result":
                log(f"controller: {json.dumps(msg)}")
            return
        if msg.get("v") != 8 and not self.args.any_version:
            log(f"heading message v{msg.get('v')}: this script needs v8 "
                f"(`averaged_keypoints`, `arena_circle`). Update the "
                f"controller, or pass --any-version to run without them.")
            self.args.any_version = True          # say it once

        site = msg.get("target_reward_site", self.target)
        self.target = int(site.removeprefix("feeder_")) if isinstance(site, str) else site
        decision = msg.get("decision")
        changed = decision != self.decision

        if changed:
            previous, self.decision = self.decision, decision
            log(f"decision {previous} -> {decision}"
                f"  (feeder {self.target}, {len(self.trial.points)} points)")
            if decision == CORRECT:
                self.tone.on()
            else:
                self.tone.off()
            if decision in JUDGED and not self.trial.collecting:
                # the rat is being judged against the new target: the next
                # trial starts here, and the frames since the arrival - the
                # retarget, the rat still at the old feeder - are left out
                self.trial.start()
                log(f"trial {self.trial_no + 1} started (target feeder {self.target})")

        # after the transition, so the message that STARTS a trial contributes
        # its own position, and the message that ends one contributes the
        # arrival point that the track should finish at
        self.trial.add(msg)

        if changed and decision == AT_FEEDER:
            await self.arrived(send)

    async def arrived(self, send):
        """AT_REWARD_SITE: end the trial, write its track, choose the next feeder."""
        self.trial.stop()
        reached = self.target
        points, seconds = list(self.trial.points), self.trial.seconds()
        states = list(self.trial.states)
        size, arena = self.trial.source_size, self.trial.arena_circle
        self.trial.points = []
        self.trial.states = []

        nxt = self.pick_feeder()
        await send(json.dumps({"type": "set_target", "reward_site": f"feeder_{nxt}"}))
        log(f"at feeder {reached} - new target feeder {nxt} sent")
        self.target = nxt

        if len(points) < 2:
            log(f"no track written: {len(points)} points in this trial")
            return
        self.trial_no += 1
        sm = smooth(points, self.args.smooth)
        meta = {"trial": self.trial_no, "from_feeder": "?" if reached is None else reached,
                "to_feeder": nxt, "n": len(points), "seconds": seconds,
                "window": self.args.smooth, "source_size": size,
                "arena_circle": arena,
                "len_raw": path_length(points), "len_smooth": path_length(sm),
                "by_decision": segment_lengths(sm, states)}
        # Drawing takes a few hundred ms - off the event loop, or the socket
        # would stop reading and the controller would drop us as a slow client.
        out = track_path(self.args.out, self.trial_no, self.started)
        await asyncio.to_thread(draw_track, points, sm, states, out, meta)
        log(f"trial {self.trial_no}: {meta['n']} points, {seconds:.1f} s, "
            f"length {meta['len_smooth']:.0f} px smoothed / "
            f"{meta['len_raw']:.0f} px raw -> {out}")


async def run(args):
    tone = Tone(args.freq, enabled=not args.no_sound, volume=args.volume)
    session = Session(args, tone)
    log(f"connecting to {args.url}")
    try:
        await _connect_loop(args, session, tone)
    finally:
        tone.close()


async def _connect_loop(args, session, tone):
    import websockets

    while True:
        try:
            async with websockets.connect(args.url) as ws:
                log("connected")
                if args.start_feeder:
                    await ws.send(json.dumps({"type": "set_target",
                                              "reward_site": f"feeder_{args.start_feeder}"}))
                    log(f"asked for feeder {args.start_feeder} to start with")
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    await session.on_message(msg, ws.send)
        except asyncio.CancelledError:
            raise
        except Exception as e:                      # noqa: BLE001
            # The controller restarting mid-session must not end the session:
            # the sound stops (nothing is being judged) and we wait for it.
            tone.off()
            session.decision = "<none>"
            session.trial.stop()
            log(f"disconnected ({e!r}) - retrying in {args.retry_s:.0f}s")
            await asyncio.sleep(args.retry_s)


def feeder_list(text):
    out = []
    for part in str(text).replace(",", " ").split():
        n = int(part)
        if not 1 <= n <= 9:
            raise argparse.ArgumentTypeError(f"feeder {n} is not in 1..9")
        out.append(n)
    if len(out) < 2:
        raise argparse.ArgumentTypeError("at least two feeders are needed - the "
                                         "next target is never the current one")
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--url", default=os.environ.get("CONTROLLER_URL")
                   or "ws://127.0.0.1:8002", help="the controller's heading API")
    p.add_argument("--feeders", type=feeder_list, default=[1, 2, 3],
                   help="which feeders the next target is drawn from (default 1,2,3)")
    p.add_argument("--start-feeder", type=int, default=None,
                   help="send this target once on connect")
    p.add_argument("--out", default="mock_exp_server_results", metavar="DIR",
                   help="folder for the track images, one PNG per trial "
                        "(default mock_exp_server_results, created on demand)")
    p.add_argument("--smooth", type=int, default=9,
                   help="moving-average window, in points (default 9 = 0.9 s)")
    p.add_argument("--freq", type=int, default=8000, help="tone frequency, Hz")
    p.add_argument("--volume", type=float, default=0.35, help="tone volume 0..1")
    p.add_argument("--no-sound", action="store_true", help="log the tone, do not play it")
    p.add_argument("--seed", type=int, default=None, help="fix the random feeder order")
    p.add_argument("--retry-s", type=float, default=2.0,
                   help="seconds between reconnection attempts")
    p.add_argument("--any-version", action="store_true",
                   help="do not complain about a heading message older than v8")
    args = p.parse_args(argv)

    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    finally:
        # never leave the tone playing: it outlives the process otherwise.
        # Tone.close() already did this on a clean exit; this covers the paths
        # that did not get there, and costs nothing when there is no sound.
        try:
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
        except ImportError:
            pass
        except Exception:                             # noqa: BLE001
            pass
        log("stopped")


if __name__ == "__main__":
    main()
