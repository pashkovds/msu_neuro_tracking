"""Who owns a config file the (root) server writes into a host bind mount.

The server runs as root, so anything it creates under ./config lands on the
host as root:root, and the operator then needs sudo to edit, move or delete
it. These helpers hand such files - and the directory they live in - to the
host user instead.

Whom to give them to, first match wins:

    1. RECORD_UID / RECORD_GID, if set;
    2. the owner of the file's directory, if not root;
    3. the owner of that directory's parent, if not root (./config, which
       comes from the git checkout and so belongs to the user even when
       Docker created a missing ./config/arena as root);
    4. nobody - the caller is told, so it can warn instead of silently
       leaving a root-owned file behind.

Everything here is best effort and never raises: losing a setting the
operator just made because a chown failed would be the worse outcome.
Windows and non-root processes skip the ownership part (only root can give a
file away, and only POSIX has owners); modes are still applied.
"""

import os


def _env_int(name):
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def can_chown():
    """True when this process could give a file away (POSIX root)."""
    return (os.name != "nt" and hasattr(os, "chown")
            and hasattr(os, "geteuid") and os.geteuid() == 0)


def resolve_owner(directory, levels=2):
    """(uid, gid) for files in `directory`, or None if only root is known.

    `levels` is how many directories to look at: the directory itself, then
    its parent. Two is enough for config/arena -> config.
    """
    uid, gid = _env_int("RECORD_UID"), _env_int("RECORD_GID")
    if uid is not None:
        return uid, (gid if gid is not None else -1)
    d = os.path.abspath(directory or ".")
    for _ in range(levels):
        try:
            st = os.stat(d)
        except OSError:
            st = None
        if st is not None and st.st_uid != 0:
            return st.st_uid, (gid if gid is not None else st.st_gid)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def adopt_file(path, mode=0o644, levels=2):
    """chmod `path`, and as root chown it to the resolved owner.

    Returns False only when running as root and no non-root owner could be
    found, i.e. the file is left root-owned. True otherwise (including when
    not root: then the file already belongs to whoever runs this).
    """
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    if not can_chown():
        return True
    owner = resolve_owner(os.path.dirname(os.path.abspath(path)), levels)
    if owner is None:
        return False
    try:
        os.chown(path, owner[0], owner[1])
        return True
    except OSError:
        return False


def adopt_dir(directory, mode=0o755, levels=2):
    """Give a root-owned `directory` to the resolved owner.

    Only a directory that root owns is touched: one that already belongs to
    someone is theirs, and its mode is theirs to choose. Without this the
    user could read a file in it but not delete or replace it - that needs
    write permission on the directory.

    Returns False when the directory is root-owned and stays so.
    """
    if not can_chown():
        return True
    try:
        st = os.stat(directory)
    except OSError:
        return True
    if st.st_uid != 0:
        return True
    # the directory itself is root's, so learn the owner from above it
    owner = resolve_owner(os.path.dirname(os.path.abspath(directory)), levels - 1 or 1)
    if owner is None:
        return False
    try:
        os.chown(directory, owner[0], owner[1])
        os.chmod(directory, mode)
        return True
    except OSError:
        return False
