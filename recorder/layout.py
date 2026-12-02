"""Where a recording lives on disk, and what is allowed to name it.

There is ONE layout. The path on this disk and the key in the bucket are the
same string, and `local_path` is `archive_key` with the separators changed:

    <RECORD_DIR>/                        <- or the bucket, with S3_PREFIX on top
      experiment_data/<arena_id>/<protocol_id>/<rat_id>/<session_id>/
        video_tracking/recording_<n>_<yyyy.mm.dd_hh.mm>/
          journal.sqlite                 <- local only, never uploaded
          manifest.json
          cameras/{camera_id}/
            video/vid_{part_index:05d}.mp4
            frames/frames_{part_index:05d}.parquet
            analysis/keypoints_{part_index:05d}.parquet

The four ids above the session come from the registry (recorder/identity.py)
and are resolved before a recording starts. The session is derived there too.
Together they are the whole of a recording's identity: there is no second,
local-only name for the same thing, which is what the `revision_<n>` scheme
used to be. Removing it removed the translation step between the two trees,
and with it the class of bug where a recording is filed correctly in one and
wrongly in the other.

What identifies one recording inside a session is `recording_<n>`, numbered
from 1 within that session and suffixed with the local minute it started. The
counter stops this machine reusing a number; the claim is the mkdir itself, so
two recordings started in the same instant cannot both come away believing
they own recording_00004. The minute stamp is what keeps two machines apart -
they would have to start a recording for the same rat, in the same session,
inside the same minute to collide.

The same preference for readable names runs all the way down. Every part
object is `<kind>_<part>`: `vid_00007.mp4`, `frames_00007.parquet`,
`keypoints_00007.parquet` - what it is and which part it covers, and the three
files of one part line up by number. Keypoints sit directly in `analysis/`;
the analysis run that produced them (`analysis_1`) is recorded in the manifest
and in each chunk's metadata rather than as an extra directory level. The
manifest is plain `manifest.json`, since there is exactly one per recording.

No filename carries a hash, video included. Every sha256 lives in the manifest,
and `python -m recorder verify` is what re-checks it. The cost is that a video
part copied out of the tree on its own no longer says which bytes it should
be; the manifest does.

Names that are not content-addressed can be reused, which is why publication
refuses to upload over an S3 key that already holds different bytes, and why a
future re-analysis must write keypoints under new names rather than over
`keypoints_<part>.parquet`.

The five-digit padding on a part index is not decoration. Keys sort as text in
an S3 listing, so without it part 10 comes back before part 2. `recording_<n>`
is padded for the same reason.

Every id that becomes a path segment goes through `safe_id` first. The camera
id in a path must be a validated internal identifier and never arbitrary path
input - CAMERA_ID comes from the environment, so without this check a stray
`../` in a .env file would write outside the tree. The registry ids get the
same treatment in `archive_prefix`.
"""

import os
import re
from .timezones import recording_datetime

# uuid4 and short logical names both fit; '/', '\', '..' and leading dots do not
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

DEFAULT_RECORD_DIR = os.environ.get("RECORD_DIR", "/app/recordings")

# The root of the layout (s3_layout.md): every object a recording produces
# hangs under experiment_data/<arena>/<protocol>/<rat>/<session>/, on this disk
# and in the bucket alike.
ARCHIVE_ROOT = "experiment_data"

# The directory level that separates video tracking from the other things a
# session produces (behaviour analysis, and whatever comes after it).
VIDEOTRACKING = "video_tracking"


def safe_id(value, what="id"):
    """Return `value` if it is safe to use as one path segment, else raise."""
    s = "" if value is None else str(value)
    if not _ID_RE.match(s) or ".." in s:
        raise ValueError(
            f"unsafe {what}: {value!r} - must match {_ID_RE.pattern} "
            f"(it becomes a path segment and an object key)")
    return s


# recording_<n>_<yyyy.mm.dd_hh.mm>, numbered from 1 within ONE session. The
# trailing stamp is optional in the pattern only so a half-written name still
# parses for diagnostics; everything this module writes carries it.
_RECORDING_RE = re.compile(r"^recording_(\d+)(?:_([0-9._]+))?$")
RECORDING_STAMP_FORMAT = "%Y.%m.%d_%H.%M"

# analysis_<n>. Recorded in the manifest and in every keypoints chunk, but no
# longer a directory: each recording gets exactly one analysis run, written
# straight into analysis/. A future re-analysis must choose new file names -
# see the module docstring.
DEFAULT_ANALYSIS_RUN_ID = "analysis_1"

MANIFEST_NAME = "manifest.json"


def video_part_name(part_index):
    """vid_00007.mp4 - named like frames_00007 / keypoints_00007."""
    return f"vid_{int(part_index):05d}.mp4"


def video_fragment_name(part_index):
    """The active, fragmented file for a part before it is finalized."""
    return f"vid_{int(part_index):05d}.frag.mp4"


def legacy_video_fragment_name(part_index):
    """Fragment name used before vid_ naming, so recovery can still salvage
    a recording that was interrupted under the old scheme."""
    return f"{int(part_index):05d}.frag.mp4"


def archive_prefix(ids, session_id=None):
    """experiment_data/<arena>/<protocol>/<rat>[/<session>] - as an S3 key
    prefix, always '/' separated.

    Lives here rather than in identity.py because it is the one place the four
    registry ids turn into path segments, and both trees are built from it.
    identity.py re-exports it for callers that think in ids rather than paths.
    """
    parts = [ARCHIVE_ROOT] + [safe_id(ids[f], f) for f in
                              ("arena_id", "protocol_id", "rat_id")]
    if session_id:
        parts.append(safe_id(session_id, "experiment_id"))
    return "/".join(parts)


def archive_key(identity, recording_id=None, *parts):
    """The key one object gets, which is also its path on this disk.

    `identity` is the block recorder/identity.py resolves at the start of a
    recording - the four registry ids plus the session. It is required: a
    recording that cannot say which animal it belongs to is refused long before
    it reaches here (Recorder.start), so arriving without one is a bug rather
    than an old recording.
    """
    if not identity:
        raise ValueError(
            "archive_key needs the identity block resolved at the start of the "
            "recording (arena, protocol, rat, session). A recording cannot "
            "start without one - see recorder/identity.py.")
    key = archive_prefix(identity, identity.get("experiment_id"))
    if recording_id is None:
        return key
    return "/".join((key, VIDEOTRACKING,
                     safe_id(recording_id, "recording_id")) + parts)


def local_path(root, identity, recording_id=None, *parts):
    """The same thing, on this machine. One layout, two separators."""
    return os.path.join(root, *archive_key(identity, recording_id,
                                           *parts).split("/"))


def recordings_dir(root, identity):
    """<root>/experiment_data/<arena>/<protocol>/<rat>/<session>/video_tracking

    The directory `recording_<n>` is counted and claimed in.
    """
    return os.path.join(root, *(archive_key(identity).split("/")
                                + [VIDEOTRACKING]))


def recording_number(recording_id):
    """The n in recording_<n>_<stamp>, or None.

    For sorting: 'recording_00010' sorts after 'recording_00002' as text only
    because of the padding, and a name from somewhere else may not have it.
    """
    m = _RECORDING_RE.match(str(recording_id or ""))
    return int(m.group(1)) if m else None


def recording_stamp(when=None):
    """The local recording minute in RECORDING_TIMEZONE (default UTC+3).

    The recording counter still distinguishes recordings when a local minute
    repeats. UTC and monotonic timestamps in metadata are unaffected.
    """
    return recording_datetime(when).strftime(RECORDING_STAMP_FORMAT)


def format_recording_id(n, stamp=None):
    """Five-digit padding so an S3 listing sorts 2 before 10."""
    return f"recording_{int(n):05d}_{stamp or recording_stamp()}"


def existing_recording_numbers(rec_dir):
    """The recording numbers already present in one session."""
    try:
        entries = os.listdir(long_path(rec_dir))
    except OSError:
        return []
    found = []
    for entry in entries:
        m = _RECORDING_RE.match(entry)
        if m:
            found.append(int(m.group(1)))
    return sorted(found)


def next_recording_number(rec_dir):
    """What the next recording number would be, without claiming it."""
    return max(existing_recording_numbers(rec_dir) or [0]) + 1


def allocate_recording_id(rec_dir, stamp=None):
    """Claim the next free recording_<n>_<stamp> by creating its directory.

    Two guards, against different things:

      * The **counter** keeps this machine from reusing a number within the
        session. The claim is the mkdir itself - it fails if the name is taken,
        so two recordings started in the same instant cannot both come away
        believing they own recording_00004. Counting the directories and adding
        one would allow exactly that, and the loser would overwrite the winner.
      * The **stamp** keeps two machines apart. Their counters are independent,
        so both will reach recording_00001; they would have to record the same
        rat, in the same session, inside the same minute for the full name to
        collide - and a session belongs to one rig at a time.

    Narrower than a UUID's guarantee, and deliberate: the names are readable.
    Publication still refuses to write over a key that already holds different
    bytes rather than trust the name to be free.
    """
    makedirs(rec_dir)
    stamp = stamp or recording_stamp()
    n = next_recording_number(rec_dir)
    while n < 1_000_000:
        recording_id = format_recording_id(n, stamp)
        try:
            claimed = os.path.join(rec_dir, recording_id)
            os.mkdir(long_path(claimed))
            adopt(claimed, is_dir=True)
            return safe_id(recording_id, "recording_id")
        except FileExistsError:
            n += 1
    raise RuntimeError(f"could not allocate a recording id under {rec_dir}")


def record_root_of(rec_dir):
    """<root>/experiment_data/<arena>/<protocol>/<rat>/<session>/video_tracking/<recording>
    -> <root>.

    Seven levels, and the count is the single layout's one real cost: the tree
    got deeper, so this walks further. It is derived from ARCHIVE_ROOT rather
    than written as a literal so that a change to the depth breaks here loudly
    instead of silently returning the wrong root.
    """
    # experiment_data + arena + protocol + rat + session == the prefix, then
    # video_tracking, then the recording directory itself.
    up = [os.pardir] * (len(archive_prefix(_DEPTH_PROBE, "s").split("/")) + 2)
    return os.path.abspath(os.path.join(rec_dir, *up))


# Only ever used to count the segments of a prefix; the values are irrelevant.
_DEPTH_PROBE = {"arena_id": "a", "protocol_id": "p", "rat_id": "r"}


def camera_dir(rec_dir, camera_id):
    return os.path.join(rec_dir, "cameras", safe_id(camera_id, "camera_id"))


def make_tree(rec_dir, camera_id):
    """Create the whole tree up front and return the leaf directories."""
    cam = camera_dir(rec_dir, camera_id)
    dirs = {
        "recording": rec_dir,
        "camera": cam,
        "video": os.path.join(cam, "video"),
        "frames": os.path.join(cam, "frames"),
        "analysis": os.path.join(cam, "analysis"),
    }
    for d in dirs.values():
        makedirs(d)
    return dirs


def long_path(path):
    """Windows-only: opt out of the 260-character MAX_PATH limit.

    The key pattern of S6 is deep by design - arena, protocol, rat, session,
    recording, camera,
    kind, then the filename. Readable names made the leaves far shorter than
    the uuid-and-sha256 scheme they replaced, but the tree can sit under a
    long record root, so the limit is still reachable - and Windows fails the rename
    with a bare 'path not found' that looks nothing like a length problem.
    The \\\\?\\ prefix lifts the limit for the Python-side file
    operations. Recording targets Linux, where the limit is 4096 and this
    is a no-op, but the natively-run Windows dev path needs it to work at all.
    """
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    return absolute if absolute.startswith("\\\\?\\") else "\\\\?\\" + absolute


def exists(path):
    """os.path.exists that survives a >260-character path on Windows."""
    return os.path.exists(long_path(path))


def getsize(path):
    """os.path.getsize that survives a >260-character path on Windows."""
    return os.path.getsize(long_path(path))


# ---------------------------------------------------------- host-visible ownership

# The server runs as root inside the container, so everything it writes to the
# bind-mounted recordings directory lands on the host as root:root 0644 - and
# the person who ran the experiment then needs sudo to open, move or delete
# their own data. That is not a Docker quirk to live with; it is a bug in the
# output.
#
# Every file and directory the recorder creates is therefore handed to a real
# host user before anyone sees it. Who that is, in order:
#
#   1. RECORD_UID / RECORD_GID, if set explicitly.
#   2. Whoever owns the recordings directory itself. A bind mount shows the
#      HOST's numeric owner inside the container, so if you created ./recordings
#      before the first `docker compose up`, this needs no configuration at all.
#   3. Nobody - if the directory is root-owned too (Docker created it for you),
#      there is nothing to learn from it. Modes are still applied, and a warning
#      says what to set.
_OWNERSHIP = {"uid": None, "gid": None, "file_mode": 0o664, "dir_mode": 0o775,
              "note": "not configured", "warned": False}

# Single seam for "does this platform have POSIX ownership at all". A module
# flag rather than an inline os.name check so the decision logic - which only
# ever runs on Linux in production - can be exercised by a test on any host.
CAN_CHOWN = os.name != "nt" and hasattr(os, "chown")


def _env_int(name):
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def _env_mode(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        # octal, with or without the 0o prefix: 0664, 0o664 and 664 all work
        return int(raw, 8)
    except ValueError:
        return default


def configure_ownership(root=None, uid=None, gid=None, file_mode=None,
                        dir_mode=None, log=None):
    """Decide who new files belong to. Call once, before recording starts."""
    if not CAN_CHOWN:
        _OWNERSHIP.update(uid=None, gid=None, note="not applicable on this OS")
        return dict(_OWNERSHIP)

    uid = uid if uid is not None else _env_int("RECORD_UID")
    gid = gid if gid is not None else _env_int("RECORD_GID")
    note = "RECORD_UID / RECORD_GID"

    if uid is None and root:
        try:
            st = os.stat(root)
            if st.st_uid != 0:
                uid, gid = st.st_uid, (gid if gid is not None else st.st_gid)
                note = f"inherited from {root}"
        except OSError:
            pass

    if uid is None:
        whoami = os.getuid() if hasattr(os, "getuid") else "?"
        note = (f"unset - files stay owned by uid {whoami}. If they land on the "
                f"host as root, set RECORD_UID=$(id -u) and RECORD_GID=$(id -g), "
                f"or create the recordings directory on the host before starting "
                f"the container.")

    _OWNERSHIP.update(
        uid=uid, gid=gid, warned=False, note=note,
        file_mode=file_mode if file_mode is not None
        else _env_mode("RECORD_FILE_MODE", 0o664),
        dir_mode=dir_mode if dir_mode is not None
        else _env_mode("RECORD_DIR_MODE", 0o775))
    if log:
        log(f"[recorder] output ownership: uid={uid} gid={gid} "
            f"({note}), files {oct(_OWNERSHIP['file_mode'])}, "
            f"dirs {oct(_OWNERSHIP['dir_mode'])}")
    return dict(_OWNERSHIP)


def ownership():
    return dict(_OWNERSHIP)


def adopt(path, is_dir=False):
    """Give one path to the host user. Best effort - never fails a recording.

    A permissions problem must not cost anyone their data: if the chown is
    refused (we are not root, or the filesystem does not support it) the file
    is still written, still correct, and still readable. It just needs sudo to
    move, and the warning says so once.
    """
    if not CAN_CHOWN:
        return False
    target = long_path(path)
    mode = _OWNERSHIP["dir_mode"] if is_dir else _OWNERSHIP["file_mode"]
    ok = True
    try:
        if mode is not None:
            os.chmod(target, mode)
    except OSError:
        ok = False
    uid = _OWNERSHIP["uid"]
    if uid is not None:
        try:
            os.chown(target, uid, _OWNERSHIP["gid"] if _OWNERSHIP["gid"] is not None
                     else -1)
        except OSError as e:
            ok = False
            if not _OWNERSHIP["warned"]:
                _OWNERSHIP["warned"] = True
                print(f"[recorder] could not hand {path} to uid {uid} ({e}); "
                      f"recordings will keep the container's ownership and may "
                      f"need sudo on the host", flush=True)
    return ok


def adopt_tree(root):
    """Walk a finished recording and hand the whole thing over.

    Used by `python -m recorder fix-permissions` for recordings that were
    written before ownership was configured.
    """
    if not CAN_CHOWN:
        return 0
    n = 0
    if os.path.isdir(root):
        adopt(root, is_dir=True)
        n += 1
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            adopt(os.path.join(dirpath, d), is_dir=True)
            n += 1
        for f in filenames:
            adopt(os.path.join(dirpath, f))
            n += 1
    return n


def makedirs(path):
    """makedirs + adopt every level this call actually created."""
    target = long_path(path)
    if os.path.isdir(target):
        return path
    missing = []
    probe = path
    while probe and not os.path.isdir(long_path(probe)):
        missing.append(probe)
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    os.makedirs(target, exist_ok=True)
    for created in reversed(missing):
        adopt(created, is_dir=True)
    return path


# --------------------------------------------------------------------- durability

def fsync_file(path):
    """fsync a closed file by reopening it. Cheap, and the only way to know the
    bytes are on the platter rather than in the page cache.

    Opened O_RDWR because Windows' os.fsync maps to _commit(), which refuses a
    read-only handle with EBADF. POSIX accepts either, so one path serves both
    and the durability guarantee is identical.
    """
    fd = os.open(long_path(path), os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(path):
    """fsync a directory so a rename into it survives power loss.

    Renaming is atomic, but on most filesystems the *directory entry* is not
    durable until the directory itself is synced - without this, a crash can
    leave a file that was validated and renamed simply absent on reboot.
    Not supported on Windows; recording targets Linux, so this is a no-op there
    rather than an error.
    """
    try:
        fd = os.open(long_path(path), os.O_RDONLY)
    except (OSError, AttributeError):
        return False
    try:
        os.fsync(fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def atomic_publish(tmp_path, final_path):
    """fsync the file, hand it to the host user, rename it into place, fsync
    the parent directory.

    Ownership is set on the temporary file, BEFORE the rename, so the object
    never appears at its final name with the wrong owner even for an instant.
    """
    fsync_file(tmp_path)
    adopt(tmp_path)
    os.replace(long_path(tmp_path), long_path(final_path))
    fsync_dir(os.path.dirname(final_path) or ".")
    return final_path
