"""Where an authored protocol is read from, and what counts as a usable one.

A protocol is an INPUT. It is written before the experiment, by whoever defines
the task, and the rig obeys it: how many feeders exist, what each zone is for,
which threshold gives a zone its margin. Nothing here ever authors one.

There are two places it can come from, and they are not equals:

  s3     the real one, and the default. The protocol lives in the bucket at
         experiment_data/<arena>/<protocol>/protocol_metadata.json, beside the
         sessions recorded under it, so the record of what a protocol WAS
         travels with the data collected under it.

  local  demo_protocols/<arena>/<protocol>/protocol_metadata.json on this
         machine. For debugging and for the test suites, which need a protocol
         without needing a bucket.

The local route has to be asked for by name - PROTOCOL_SOURCE=local - and every
container sets PROTOCOL_SOURCE=s3 explicitly rather than relying on this
default, so that the only way to reach a demo protocol during real work is to
have gone out of one's way to. The failure it guards against is quiet: a
session recorded against a demo protocol looks exactly like a real one
afterwards, and the thing that would have caught it - a mismatch against the
bucket's authored file - is the very thing that got bypassed.

`catalog` at the bottom answers the other half of the question: not "what does
this protocol say" but "which arenas and protocols are there to pick from".
Same two sources, same shape of answer, so a gui offering a choice and a rig
obeying one are reading the same tree.
"""

import json
import os

from .layout import ARCHIVE_ROOT, exists, long_path, safe_id
from .metadata import PROTOCOL_NAME, zone_faults

S3, LOCAL = "s3", "local"

# Relative to the repository root, and deliberately not under config/: these
# are checked in and shared, not per-rig settings somebody has to write.
DEMO_ROOT = "demo_protocols"


def source():
    """Which of the two places to read from. `s3` unless asked otherwise."""
    want = os.environ.get("PROTOCOL_SOURCE", "").strip().lower()
    return LOCAL if want == LOCAL else S3


def demo_dir(repo_root):
    return os.path.join(repo_root, DEMO_ROOT)


def demo_path(repo_root, arena_id, protocol_id):
    """Where a demo protocol for this pair would sit.

    The same <arena>/<protocol>/protocol_metadata.json shape the bucket uses,
    so a file can be copied between the two without being rewritten, and so
    there is one layout to remember rather than two.

    Both ids go through safe_id first. They arrive from a request, and a
    protocol id of `../../..` would otherwise walk out of demo_protocols/ and
    read whatever it liked - the one route here that touches the local disk by
    a name somebody else chose.
    """
    return os.path.join(demo_dir(repo_root), safe_id(arena_id, "arena_id"),
                        safe_id(protocol_id, "protocol_id"), PROTOCOL_NAME)


def object_key(arena_id, protocol_id):
    """Where an authored protocol for this pair sits in the bucket."""
    return "/".join([ARCHIVE_ROOT, safe_id(arena_id, "arena_id"),
                     safe_id(protocol_id, "protocol_id"), PROTOCOL_NAME])


# ------------------------------------------------------------------ the result
#
# Every read answers with the same four things, because every caller has to
# tell the same four cases apart and guessing between them is where a protocol
# gate goes wrong:
#
#   found   there is a protocol and it parsed
#   doc     it, or None
#   reason  why not, in a sentence a person can act on
#   faults  it parsed but says something that does not resolve
#
# `found` false with an empty `reason` never happens: not finding one is always
# explicable, and "no" without "why" is what makes an operator distrust a gate.

def _result(found=False, doc=None, reason="", faults=None, where=""):
    return {"found": found, "protocol": doc, "reason": reason,
            "faults": list(faults or []), "where": where}


def _parse(raw, where):
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return _result(reason=f"{where} is not readable json: {e}", where=where)
    if not isinstance(doc, dict):
        return _result(reason=f"{where} is a {type(doc).__name__}, "
                              f"not a protocol object", where=where)
    # A parsed protocol with dangling references is still returned. Which half
    # the author meant is not ours to guess, and a caller that refuses to
    # record is better served by the faults than by a bare "no".
    return _result(True, doc, faults=zone_faults(doc), where=where)


def load_local(repo_root, arena_id, protocol_id):
    try:
        path = demo_path(repo_root, arena_id, protocol_id)
    except ValueError as e:
        return _result(reason=str(e))
    where = os.path.relpath(path, repo_root)
    if not exists(path):
        return _result(reason=f"no demo protocol at {where}", where=where)
    try:
        with open(long_path(path), "rb") as f:
            raw = f.read()
    except OSError as e:
        return _result(reason=f"{where} could not be read: {e}", where=where)
    return _parse(raw, where)


def load_s3(store, arena_id, protocol_id):
    try:
        key = object_key(arena_id, protocol_id)
    except ValueError as e:
        return _result(reason=str(e))
    if store is None:
        return _result(reason="this machine has no object store configured, "
                              "so there is nowhere to read the protocol from",
                       where=key)
    try:
        raw = store.get_bytes(key, missing_ok=True)
    except Exception as e:                                   # noqa: BLE001
        # Network, credentials, a bucket that moved. Reported rather than
        # raised: the caller decides whether an unreachable bucket should stop
        # a session, and it needs the sentence to say so with.
        return _result(reason=f"{type(e).__name__}: {e}", where=key)
    if raw is None:
        return _result(reason=f"no protocol has been authored at {key}",
                       where=key)
    return _parse(raw, key)


def load(arena_id, protocol_id, store=None, repo_root=None):
    """The authored protocol for one pair, from whichever source is in force."""
    if not arena_id or not protocol_id:
        return _result(reason="an arena id and a protocol id are both needed "
                              "to find a protocol")
    if source() == LOCAL:
        return load_local(repo_root or os.getcwd(), arena_id, protocol_id)
    return load_s3(store, arena_id, protocol_id)


# -------------------------------------------------------------- the catalogue
#
# Which arenas and which protocols EXIST, for the two fields that are a
# registry rather than free text. An arena and a protocol are not things an
# operator invents at the keyboard: the protocol is authored and uploaded
# before the experiment, and the pair names a prefix that already exists. So
# the gui offers the ones that are there instead of a textbox and a refusal
# afterwards.
#
# One level per question, by design. The names come from a DELIMITED listing
# (ObjectStore.list_names), so asking "which arenas" costs one request that
# returns a dozen names rather than a walk over every object the archive holds.
#
# This lists FOLDERS, and a folder is not a promise. A prefix with no
# protocol_metadata.json in it - an arena somebody created and never authored
# for, a protocol whose file was never uploaded - is offered here and then
# refused by the protocol gate, which says so in a sentence. Checking each one
# would be a request per protocol to replace a refusal that already reads
# correctly.


def _names(got=None, reason="", where=""):
    return {"names": list(got or []), "reason": reason, "where": where}


def _usable(names):
    """The names that can be used as ids, which is all a dropdown may offer.

    A folder in the bucket is whatever created it called it, and nothing
    stops that being a name `safe_id` refuses. Offering one would produce a
    choice that cannot be selected - the identity PUT answers it with 422 -
    so it is left out rather than shown and then refused.
    """
    out = []
    for name in names:
        try:
            out.append(safe_id(name))
        except ValueError:
            continue
    return out


def _local_names(repo_root, *parts):
    base = os.path.join(demo_dir(repo_root), *parts)
    where = os.path.relpath(base, repo_root)
    if not os.path.isdir(long_path(base)):
        return _names(reason=f"no {where} directory on this machine",
                      where=where)
    try:
        found = sorted(n for n in os.listdir(long_path(base))
                       if os.path.isdir(long_path(os.path.join(base, n))))
    except OSError as e:
        return _names(reason=f"{where} could not be listed: {e}", where=where)
    return _names(_usable(found), where=where)


def _bucket_names(store, *parts):
    prefix = "/".join([ARCHIVE_ROOT] + list(parts)) + "/"
    if store is None:
        return _names(reason="this machine has no object store configured, "
                             "so there is nothing to list", where=prefix)
    try:
        found = store.list_names(prefix)
    except Exception as e:                                   # noqa: BLE001
        # Same treatment as a protocol that would not load: reported as a
        # sentence, because the caller is a dropdown that has to say why it
        # is empty rather than look like there is nothing there.
        return _names(reason=f"{type(e).__name__}: {e}", where=prefix)
    return _names(_usable(found), where=prefix)


def _level(store, repo_root, *parts):
    if source() == LOCAL:
        return _local_names(repo_root or os.getcwd(), *parts)
    return _bucket_names(store, *parts)


def catalog(arena_id="", store=None, repo_root=None):
    """The arenas that exist, and the protocols under one of them.

    Both in one answer, because the caller needs both on the one occasion it
    asks: a page opening already has an arena in force and wants that arena's
    protocols with it. `protocols` is empty when no arena is named - there is
    no such thing as the protocols of no arena.

    `reason` is why a list is empty, and an empty list with an empty reason
    means the prefix really is empty. The two are different things to show an
    operator: "the bucket would not answer" is something to go and fix, and a
    dropdown that renders both as no options is how a credentials problem
    gets mistaken for an empty archive.
    """
    arenas = _level(store, repo_root)
    out = {"source": source(), "arena_id": arena_id or "",
           "arenas": arenas["names"], "protocols": [],
           "reason": arenas["reason"], "where": arenas["where"],
           "protocols_reason": ""}
    if not arena_id:
        return out
    try:
        safe_id(arena_id, "arena_id")
    except ValueError as e:
        # Not this route's refusal to make - PUT /identity says it better -
        # but there is no listing to be had for an id that cannot be a path.
        out["protocols_reason"] = str(e)
        return out
    under = _level(store, repo_root, arena_id)
    out["protocols"] = under["names"]
    out["protocols_reason"] = under["reason"]
    return out


def thresholds(doc):
    """The numbers the protocol fixes. Read-only everywhere downstream.

    Returned flat and empty-when-absent so a caller can display them without
    first establishing whether a protocol exists - an operator looking at the
    panel wants to see either the real numbers or nothing, never a half-filled
    form that invites typing into it.
    """
    found = (doc or {}).get("thresholds")
    return dict(found) if isinstance(found, dict) else {}
