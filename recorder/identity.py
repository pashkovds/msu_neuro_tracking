"""Who a recording belongs to: arena, protocol, rat, operator - and the session.

Four ids sit above every recording, on this disk and in the bucket alike:

    experiment_data/<arena_id>/<protocol_id>/<rat_id>/<experiment_id>/...

The first four are LAB-WIDE names, not local ones. They are issued by a separate
registry service and reach this server over HTTP (PUT /identity), so that one rat
carries one id on every rig - two machines inventing "KK3" independently is
exactly the mix-up the registry exists to prevent. Until that service exists they
are seeded from .env (ARENA_ID, PROTOCOL_ID, RAT_ID, OPERATOR_ID) with test_*
placeholders, which is enough to exercise the whole layout end to end.

The fifth - the session, which s3_layout.md calls `experiment_id` - is NOT
fetched. It is derived here from the date and a counter:

    <yyyy_mm_dd>_session_<n>        2026_10_15_session_1

`n` is one more than the highest `session_<n>` already stored for that rat, over
its whole history rather than restarting each day, so a session number is never
reused for one animal and the date stays in the name for reading. One rat is run
on one machine at a time, so the counter has no second writer to race against:
the highest number already stored is the whole truth about what has been used.

The claim is the mkdir itself, exactly as `recording_<n>` is claimed in
layout.py. Counting the directories and adding one would let two recordings
started in the same instant both come away believing they own session_3, and
the loser would write its metadata over the winner's.

The session date uses RECORDING_TIMEZONE, like recording folder names. The
counter keeps sessions distinct, while manifest timestamps remain UTC.

This is a recording's WHOLE identity. There is no second, local-only name for
the same thing - `revision_<n>` under `experiments/<EXPERIMENT_NAME>/` used to
be exactly that, and the cost of keeping two was a translation step between the
tree on disk and the keys in the bucket, with a class of bug where a recording
is filed correctly in one and wrongly in the other. One tree, one name, and the
local path is the object key with the separators changed (`layout.local_path`).

They are REQUIRED. A recording cannot start without an identity - Recorder.start
refuses - which is what lets `layout.archive_key` have exactly one way to build
a key rather than choosing between schemes.
"""

import os
import re
import threading
from .timezones import recording_datetime

from .layout import (adopt, archive_prefix, long_path, makedirs,  # noqa: F401
                     recordings_dir)

# The four registry ids, in the order they nest in the archive path.
FIELDS = ("arena_id", "protocol_id", "rat_id", "operator_id")

# Every one of these becomes a directory name and an object key, so the rule is
# layout.safe_id's: no '/', no '\', no '..', no leading dot. Checked rather than
# sanitized - silently turning "open field" into "open_field" would mean the id
# the registry issued and the id in the archive differ, and nobody would find
# out until they went looking for a session.
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# <yyyy_mm_dd>_session_<n>
_SESSION_RE = re.compile(r"^(\d{4}_\d{2}_\d{2})_session_(\d+)$")
SESSION_DATE_FORMAT = "%Y_%m_%d"

DEFAULTS = {"arena_id": "test_arena", "protocol_id": "test_protocol",
            "rat_id": "test_rat", "operator_id": "test_operator"}

_lock = threading.Lock()
_current = {}
_source = {}          # per field: "env", "default" or "http"


def validate(value, what="id"):
    """Return `value` if it can be one path segment, else raise ValueError."""
    s = "" if value is None else str(value).strip()
    if not _ID_RE.match(s) or ".." in s:
        raise ValueError(
            f"{what}={value!r} cannot be used as an identifier. It becomes a "
            f"directory name and an object key, so it must be letters, digits, "
            f"dot, dash or underscore - no spaces, no slashes - starting with a "
            f"letter or digit, at most 64 characters.")
    return s


def _seed():
    """Read .env once. A bad value falls back to the placeholder and says so,
    rather than refusing to start: a typo in ARENA_ID must not cost an
    experiment that is otherwise ready to run."""
    for field in FIELDS:
        raw = os.environ.get(field.upper(), "").strip()
        if not raw:
            _current[field], _source[field] = DEFAULTS[field], "default"
            continue
        try:
            _current[field], _source[field] = validate(raw, field.upper()), "env"
        except ValueError as e:
            _current[field], _source[field] = DEFAULTS[field], "default"
            print(f"[identity] {e} Using {DEFAULTS[field]!r}.", flush=True)


_seed()


def current():
    """The four ids as they stand now. A copy: callers must not mutate them."""
    with _lock:
        return dict(_current)


def document():
    """What GET /identity returns."""
    with _lock:
        return {"ids": dict(_current), "source": dict(_source),
                "prefix": archive_prefix(dict(_current))}


def replace(**ids):
    """Set one or more ids. Absent (or None) means leave that one alone.

    All-or-nothing: every value is validated before any is stored, so a request
    that names four ids and gets one of them wrong changes none of them. Half an
    identity is worse than none - it would file the next session under a rat
    that was never in the arena.
    """
    incoming = {}
    for field, value in ids.items():
        if field not in FIELDS:
            raise ValueError(f"unknown id {field!r} - expected one of "
                             f"{', '.join(FIELDS)}")
        if value is None:
            continue
        incoming[field] = validate(value, field)
    if not incoming:
        raise ValueError("nothing to change - send at least one of "
                         + ", ".join(FIELDS))
    with _lock:
        _current.update(incoming)
        for field in incoming:
            _source[field] = "http"
        return {"ids": dict(_current), "source": dict(_source),
                "prefix": archive_prefix(dict(_current)),
                "changed": sorted(incoming)}


# ------------------------------------------------------------------- the tree

def local_dir(root, ids, session_id=None):
    """Where the same prefix lives on this machine.

    This is the recording tree itself, not a staging area beside it: everything
    a session produces is written here and uploaded from here, and the key each
    object gets is this path with the separators changed. It is also what the
    session counter reads.
    """
    return os.path.join(root, *archive_prefix(ids, session_id).split("/"))


def format_session_id(n, when=None):
    when = recording_datetime(when)
    return f"{when.strftime(SESSION_DATE_FORMAT)}_session_{int(n)}"


def session_number(session_id):
    """The n in <date>_session_<n>, or None.

    For sorting: '..._session_10' sorts before '..._session_2' as text, which
    would list an animal's history in an order that looks deliberately wrong.
    """
    m = _SESSION_RE.match(str(session_id or ""))
    return int(m.group(2)) if m else None


def existing_session_numbers(root, ids):
    base = local_dir(root, ids)
    try:
        entries = os.listdir(long_path(base))
    except OSError:
        return []
    return sorted(n for n in (session_number(e) for e in entries) if n is not None)


def next_session_number(root, ids):
    """What the next session number would be, without claiming it."""
    return max(existing_session_numbers(root, ids) or [0]) + 1


def allocate_session_id(root, ids, when=None):
    """Claim the next free <date>_session_<n> by creating its directory."""
    base = local_dir(root, ids)
    makedirs(base)
    when = recording_datetime(when)
    n = next_session_number(root, ids)
    while n < 1_000_000:
        session_id = format_session_id(n, when)
        try:
            claimed = os.path.join(base, session_id)
            os.mkdir(long_path(claimed))
            adopt(claimed, is_dir=True)
            return session_id
        except FileExistsError:
            # Same date, number already taken - or a different date reusing a
            # number this rat has used before. Either way the next number is
            # the answer, and the loop settles it without a second listing.
            n += 1
    raise RuntimeError(f"could not allocate a session id under {base}")


# The session currently open on this rig: the ids it belongs to, and the id it
# was given. One entry, deliberately - see `resolve`.
_open_session = {"ids": None, "experiment_id": None}


def current_session():
    """The open session's id, or None. For status displays."""
    with _lock:
        return _open_session["experiment_id"]


def end_session():
    """Forget the open session, so the next recording claims a new one.

    Nothing on disk is touched; a session is only ever a directory that already
    exists. Exposed for the operator-facing path and for tests.
    """
    with _lock:
        _open_session.update(ids=None, experiment_id=None)


def resolve(root, ids=None, when=None, claim=True):
    """The identity block a recording carries: the four ids plus its session.

    Called once per recording, at start. Returns a plain dict so it can go
    straight into the journal meta and out again in the manifest.

    A session SPANS recordings. It is claimed by the first recording made under
    a given set of ids and reused by every recording after it, so three runs
    with one rat land in one session as `recording_00001..00003`. What ends it
    is the identity changing: the cache holds exactly one session, so moving to
    another rat and back again finds a mismatch and claims `session_2` rather
    than reopening `session_1`. That is the boundary an operator already draws
    by hand at the rig, which is why it needs no separate control - and
    reopening a session that was finished an hour ago would be the wrong
    answer far more often than a new one is.

    A server restart also ends it. The cache is process state, and a restart
    mid-study is a seam worth seeing in the archive rather than papering over.

    Deliberately NOT ended by the date changing. A session that runs past
    midnight is one block of work and stays one directory; its name keeps the
    date it started, which is the date the operator would look under.

    `claim=False` works out the same session id without creating its directory,
    for the RECORD_SINK=null path: nothing is stored, so there is nothing to
    claim - and nothing is cached either, since no directory was taken.
    """
    ids = dict(ids or current())
    for field in FIELDS:
        validate(ids.get(field), field)
    if not claim:
        session_id = format_session_id(next_session_number(root, ids), when)
        return {**ids, "experiment_id": session_id,
                "archive_prefix": archive_prefix(ids, session_id)}
    with _lock:
        open_ids = _open_session["ids"]
        if open_ids == ids and _open_session["experiment_id"]:
            session_id = _open_session["experiment_id"]
        else:
            session_id = allocate_session_id(root, ids, when)
            _open_session.update(ids=dict(ids), experiment_id=session_id)
    return {**ids, "experiment_id": session_id,
            "archive_prefix": archive_prefix(ids, session_id)}
