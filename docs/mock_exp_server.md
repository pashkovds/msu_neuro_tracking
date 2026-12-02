# Mock experiment server

`clients/mock_exp_server.py` closes the experiment loop: it listens to the
controller's verdicts, sounds a tone while the rat faces the right feeder,
picks the next feeder when the rat arrives, and draws the path it took to get
there. It stands in for the real experiment software, which does not exist yet.

It is a **client of the controller only** — it never talks to the capture
server, and the capture server never learns it exists.

```
   server :8000  ──/control──▶  controller  ──heading messages──▶  mock_exp_server
                                     ▲                                  │
                                     └────────  set_target  ────────────┘
                                          (the same WebSocket)
```

Run it natively on the PC that should make the sound. No Docker, no X11, no
control panel.

---

## Running it

Once, if this PC has not run it before:

```powershell
python -m pip install "websockets>=13" matplotlib
```

With the server and the controller already running:

```powershell
python clients/mock_exp_server.py
```

It connects to `ws://127.0.0.1:8002`, logs every decision change, and writes
one image per trial into `mock_exp_server_results/` (git-ignored), created
where you started it.

| Option | Default | Meaning |
|---|---|---|
| `--url URL` | `ws://127.0.0.1:8002` (or `CONTROLLER_URL`) | the controller's heading API; another PC's is `ws://<ip>:8002`, which needs `CONTROLLER_API_BIND=0.0.0.0` there |
| `--feeders 1,2,3` | `1,2,3` | which feeders a new target is drawn from; at least two |
| `--start-feeder N` | — | send this target once, on connect |
| `--out DIR` | `mock_exp_server_results` | folder for the track images, one PNG per trial; created on demand |
| `--smooth N` | `9` | smoothing window, in points (9 points = 0.9 s at the default publish rate) |
| `--freq HZ` | `8000` | tone frequency |
| `--volume 0..1` | `0.35` | tone volume |
| `--no-sound` | off | log the tone instead of playing it |
| `--seed N` | — | fix the random feeder order, for a repeatable session |
| `--retry-s N` | `2` | seconds between reconnection attempts |

It runs until Ctrl+C, reconnecting on its own if the controller restarts. On
exit it always silences the tone.

### On a different PC from the controller

It works across the network unchanged — everything it needs is in the messages,
and no clock is shared. Point it at the other machine and **open the heading
API there**, which is closed to other computers by default:

```powershell
python clients/mock_exp_server.py --url ws://192.168.1.50:8002
```

On the controller's machine, one of the two, depending on how it runs:

| The controller runs as | Open it with | Where |
|---|---|---|
| a container (`docker compose ... controller`) | `CONTROLLER_API_BIND=0.0.0.0`, then `docker compose up -d controller` | that machine's `.env` — it is the address the port is *published* on; inside the container it already listens on `0.0.0.0` |
| natively (`python clients/controller.py`) | `CONTROLLER_API_HOST=0.0.0.0` before starting it | that machine's shell or `.env` |

The machine's firewall must also let TCP 8002 in; that is a change to make
yourself, on that machine.

**The heading API has no authentication.** Anyone who can reach port 8002 can
read the verdicts and change the target feeder, so open it on a lab network or
a VPN, not on anything public.

Coordinates in `back` are pixels of the **camera's** frame, and the tone plays
on the PC running this script, not the controller's.

**It needs heading message v8** (the one carrying `averaged_keypoints` and
`arena_circle`). Against an older controller it says so once and keeps running
without them.

---

## What it does with each decision

Everything below happens on a **change** of `decision`, not on every message.
`AT_REWARD_SITE` arrives ten times a second while the rat stands at the feeder; ten
new targets and ten PNGs is not what that means.

| `decision` becomes | Tone | Track buffer | Target |
|---|---|---|---|
| `CORRECT` | **on** (8 kHz, continuous) | collecting; starts a trial if one is not running | unchanged |
| `INCORRECT` | off | collecting; starts a trial if one is not running | unchanged |
| `null` | off | unchanged — keeps collecting if a trial is running | unchanged |
| `AT_REWARD_SITE` | off | trial ends: the track is drawn, then the buffer is emptied and collecting stops | **a new random feeder is sent** |

`null` is left alone on purpose. It means the window could not be judged — no
rat, no heading, the target just changed — which is a gap in a trial, not the
end of one. The rat walking behind a cable for 200 ms should not split its
track in two.

### The tone

A 0.25 s 8 kHz sine WAV, generated at startup and played on loop through
Windows' `winsound`. Looping a short WAV, rather than beeping per message, is
what makes `on()` and `off()` instant: `winsound.Beep` blocks for its whole
duration and would stall the socket while it sounded. The WAV's length is
rounded to a whole number of cycles, so the loop point is silent rather than a
click ten times a second.

The WAV is written to a temp file, not kept in memory: looping needs
`SND_LOOP`, which needs `SND_ASYNC`, and `winsound` refuses `SND_ASYNC`
together with `SND_MEMORY` (`Cannot play asynchronously from memory`). The file
is deleted when the script exits.

If the sound device fails at any point, the tone becomes a log line and the
session carries on — retargeting and tracks are not lost because a speaker is
not there. It says so once, with the reason.

Anywhere other than Windows there is no `winsound`, so the tone is logged and
not played. `--no-sound` does the same everywhere, which is how to watch a
session without hearing it.

### Choosing the next feeder

On arrival it picks uniformly at random from `--feeders`, **excluding the
feeder the rat just reached**, and sends:

```json
{"type": "set_target", "reward_site": "feeder_3"}
```

Excluding the current one is not a nicety: sending back the feeder the rat is
standing at would be answered with `AT_REWARD_SITE` immediately, and the session
would spend the experiment retargeting itself. The controller replies with
`set_target_result`, which is logged; `"known": false` means that feeder has
not been placed in the gui yet, and frames stay `NO TARGET` until it is.

The script does not know where the feeders are. It only knows their numbers —
positions live in the server and are used by the controller.

---

## The track

**The arena** comes from `arena_circle` in the same messages, in the same
pixels, and is drawn in black behind everything else. A track means little
without the walls it was made inside. It is remembered for the whole trial, so
one message carrying it is enough.

**Points come from `averaged_keypoints["back"]`** in each heading message: the
mean position of the rat's back keypoint over that message's window, in pixels
of `source_size`. One message is one point, so a track's resolution is
`CONTROLLER_PUBLISH_MS` (100 ms by default), not the camera's frame rate.
Messages whose `averaged_keypoints` has no `back` (no rat, or the keypoint
below `vis_min`) add nothing. The controller sends every keypoint it averaged;
this script draws the back and ignores the rest.

**A trial** starts at the first `CORRECT` or `INCORRECT` after an arrival —
that is, as soon as the rat is being judged against the new feeder — and ends
at the next `AT_REWARD_SITE`. The message that starts a trial contributes its own
position, and the arriving message contributes the final point, so the drawn
track runs from where the rat set off to the feeder it reached. What happens
between trials (the retarget, the rat still sitting at the old feeder, frames
with no heading) belongs to no trial and is not collected.

**Smoothing** is a centred moving average, `--smooth` points wide. An even
window is rounded up to odd. At the two ends the track is extended by
reflecting it *through* its endpoint rather than folding it back on itself:
plain mirroring averages the first point with points that all lie ahead of it,
which pulls both ends inwards and shortens every straight approach. With this
extension a straight track comes out exactly where it went in.

**Lengths** are the sum of the distances between consecutive points, in pixels,
for both the raw and the smoothed track. Smoothed is the number to use. The raw
one is always longer, by roughly the amount of per-frame jitter in the keypoint,
and the gap between them is the honest measure of how much the filter removed.
To convert to centimetres, measure a known distance in the camera frame.

**The image** (`track.png`) shows both tracks over the camera frame's own
coordinates, y downwards, axes to scale:

| On the image | |
|---|---|
| **green** stretch | the controller said `CORRECT` — the rat was facing its target, and the tone was sounding |
| **orange** stretch | `INCORRECT` — facing away from it |
| **grey** stretch | no verdict: `null` (no rat, no heading, the target had just changed) or the arriving `AT_REWARD_SITE` message |
| **black circle** | the arena, as drawn in the gui with `C` and relayed by the controller; absent when none is drawn |
| pale dashed line and dots | the raw points, one per message |
| **blue circle** | the start |
| **red star** | the finish, where the rat reached the feeder |
| subtitle | point count, trial duration, both lengths, and the smoothed length split by decision |
| title | the trial number, and which feeder it went from and to |

Each segment takes the colour of the decision in force as the rat **left** that
point — the decision the movement along that segment was the feedback for, not
the one that arrived at its far end. The raw track is a paler grey than the "no
data" grey and dashed, so the two are not read as the same thing.

The subtitle's split — `correct 683 px   incorrect 253 px   no data 44 px` —
adds up to the smoothed length, and is the cheap version of "how much of the
approach was made facing the right way".

**One file per trial**, named `track_<session>_<nnn>.png`, where the session
stamp is when the script started and `nnn` is the trial number:

```
mock_exp_server_results/
  track_20260924-141233_001.png
  track_20260924-141233_002.png
  track_20260924-153901_001.png      <- a second run the same day
```

Nothing is ever overwritten, the shell sorts them in the order they happened,
and two runs on one day stay apart. `--out` puts them somewhere else. The
folder is git-ignored; it is not cleaned up, so delete old sessions yourself.

Drawing takes a few hundred milliseconds and runs on a worker thread, so the
socket keeps reading while it happens. A controller that pushed on while the
script was busy would otherwise drop it as a slow client.

---

## A session, step by step

```
[exp] connected
[exp] decision <none> -> INCORRECT  (feeder 2, 0 points)     the rat faces the wrong way
[exp] trial 1 started (target feeder 2)
[exp] decision INCORRECT -> CORRECT  (feeder 2, 8 points)    it turns towards feeder 2
[exp] tone ON  (8000 Hz)                                     ...and hears the tone
[exp] decision CORRECT -> INCORRECT  (feeder 2, 23 points)   it looks away
[exp] tone off
[exp] decision INCORRECT -> CORRECT  (feeder 2, 25 points)
[exp] tone ON  (8000 Hz)
[exp] decision CORRECT -> AT_REWARD_SITE  (feeder 2, 61 points)   it arrives
[exp] tone off
[exp] at feeder 2 - new target feeder 1 sent
[exp] controller: {"type": "set_target_result", "ok": true, "target_reward_site": "feeder_1", "known": true}
[exp] trial 1: 61 points, 6.1 s, length 1174 px smoothed / 1298 px raw -> track.png
[exp] decision AT_REWARD_SITE -> null  (feeder 1, 0 points)       the target changed: no verdict
[exp] decision null -> INCORRECT  (feeder 1, 0 points)
[exp] trial 2 started (target feeder 1)                      the next trial is running
```

---

## Limits, and what it is not

- **It does not record anything.** Recording is the server's job
  (`POST /recording/start`, or **R** in the gui). The tracks here are a live
  view, drawn from 10 Hz means; the archive holds every frame's keypoints.
- **Nothing is persisted between runs** except the images. Trial numbering
  restarts at 1 each run; the session stamp in the filename is what keeps one
  run's images from mixing with another's.
- **A trial with fewer than two points writes no image** — it still retargets
  and logs why.
- **If the controller restarts**, the tone stops, the current trial is dropped
  and the script reconnects. A trial does not survive a reconnection: its start
  is gone, so its length would be wrong.
- **Pixels, not centimetres**, and image coordinates (y downwards) throughout.
- **There is no "session over"**: it retargets forever until Ctrl+C.

---

## If something does not work

| Symptom | Cause |
|---|---|
| `disconnected (...) - retrying` in a loop | the controller is not running, or `CONTROLLER_API_PORT` is not 8002; from another PC it also needs `CONTROLLER_API_BIND=0.0.0.0` there |
| connects, but no decisions ever change | the server has no frames (idle source), or no target feeder is placed — the controller then judges nothing. Place the feeders in the gui (**K**, then `1`..`9` and a click) |
| `this script needs v8 (averaged_keypoints, arena_circle)` | the controller predates those fields; update it |
| no black circle on the image | no arena circle is drawn for this source: press `K` then `C` in the gui, click the arena's centre, then its edge |
| no sound, but the log says `tone ON` | not Windows, or `--no-sound`. On Windows also check the system volume: 8 kHz is quiet on small speakers |
| `set_target_result ... "known": false` | that feeder has not been placed in the gui; the target is kept and frames are `NO TARGET` until it appears |
| every track is one long straight line | `--smooth` is close to the number of points in a trial; lower it |
| `ModuleNotFoundError: matplotlib` | `python -m pip install matplotlib` |
