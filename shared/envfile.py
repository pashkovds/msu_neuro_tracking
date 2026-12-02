"""Surgical edits to a .env file.

The control panel writes four keys - SOURCE_MODE, VIDEO_PATH, VIDEO_LOOP,
VIDEO_REALTIME - into a file that is otherwise 170 lines of documentation,
S3 credentials and tuning the operator has commented for themselves. Parsing it
into a dict and writing the dict back would be one line of code and would throw
all of that away.

So this is line-oriented: find the line that assigns the key, replace the value
on it, leave every other byte exactly as it was. What comes out differs from
what went in by precisely the lines that changed, which is the property that
makes it safe to point at a file holding credentials.

Reading is deliberately minimal - enough to show the operator what is currently
saved, not a general .env parser. `docker compose` is the thing that actually
interprets this file, and the moment this module starts having opinions about
variable expansion or multi-line values it will disagree with Compose about
what the file means.
"""

import errno
import os
import re
import shutil
import tempfile

PANEL_HEADER = "# --- written by the control panel ---"

# KEY=value, tolerating leading whitespace and an optional `export`
_ASSIGN = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(\s*=)(.*)$")

# a bare value we can write without quotes: no whitespace, no quote, no '#'
_BARE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]*$")


def _split_lines(text):
    """Split keeping the file's own line ending, so a CRLF file stays CRLF."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    return lines, newline


def _unquote(raw):
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        body = v[1:-1]
        if v[0] == '"':
            return body.replace('\\"', '"').replace("\\\\", "\\")
        return body
    # an unquoted value ends at the first ' #' comment
    cut = v.find(" #")
    return (v[:cut] if cut >= 0 else v).strip()


def quote(value):
    """Render a value for the right-hand side of KEY=."""
    s = "" if value is None else str(value)
    if _BARE.match(s):
        return s
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def read(path):
    """{KEY: value} for the assignments in `path`. Missing file -> {}."""
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            text = f.read()
    except OSError:
        return {}
    out = {}
    lines, _ = _split_lines(text)
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        m = _ASSIGN.match(line)
        if m:
            out[m.group(2)] = _unquote(m.group(4))
    return out


def load(path, override=False):
    """Put `path`'s assignments into os.environ. Returns the keys it set.

    For NATIVE runs only. `docker compose` reads .env itself and hands the
    result to the containers, so the entry points call this only when a .env
    sits next to them in a repo tree - which is never the case in an image.

    A variable that is already set wins: an explicit `SOURCE_MODE=file python
    server/server.py`, a compose `environment:` entry and a PowerShell `$env:`
    must all beat the file, or the file silently overrules the thing the
    operator just typed. `override=True` is for tests.

    Read with this module's own parser rather than python-dotenv, so a native
    run and Compose agree about what a line means (no expansion, no multi-line
    values, a trailing ` #` comment stripped).
    """
    out = []
    for key, value in read(path).items():
        if not override and key in os.environ:
            continue
        os.environ[key] = value
        out.append(key)
    return out


def autoload(script_path, log=None):
    """Load the repo's .env for a script run natively from the repo tree.

    `script_path` is the entry point's __file__; the .env is looked for beside
    the repo root above it, or wherever ENV_FILE points. Returns the path it
    loaded, or None - which is the normal answer inside a container, where the
    environment already carries everything and there is no .env to find.
    """
    path = os.environ.get("ENV_FILE", "").strip() or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(script_path))), ".env")
    if not os.path.isfile(path):
        return None
    keys = load(path)
    if log:
        log(f"{os.path.basename(path)}: {len(keys)} settings loaded "
            f"({len(read(path)) - len(keys)} already set in the environment)")
    return path


def update(path, changes, template=None):
    """Set each key in `changes`, preserving everything else. Returns the keys
    that actually changed.

    A key already present is edited **in place**, keeping the rest of its line -
    including any trailing `# comment`, which is usually the only explanation
    of what the setting does.

    A key that is absent, or present only as a comment, is appended under
    PANEL_HEADER. A commented-out assignment is deliberately NOT uncommented:
    the operator disabled it on purpose, and silently reactivating their line
    would be a different change from the one that was asked for.
    """
    if not os.path.exists(path):
        # Never create a bare file. A .env holding only the four keys the panel
        # writes would start a server with no S3 credentials, no experiment
        # name and no queue budgets, and the failure would look unrelated.
        if template and os.path.exists(template):
            shutil.copyfile(template, path)
        else:
            raise FileNotFoundError(
                f"{path} does not exist and no template was given - "
                f"copy .env.example to .env first")

    with open(path, "r", encoding="utf-8", newline="") as f:
        text = f.read()
    lines, newline = _split_lines(text)

    pending = dict(changes)
    changed = []

    # read() and native startup use the last assignment for a duplicate key.
    # Edit that same effective assignment: checking the first can report a
    # no-op while a later line still overrides the requested value.
    effective_lines = {}
    for i, line in enumerate(lines):
        m = _ASSIGN.match(line)
        if m:
            effective_lines[m.group(2)] = i

    for i, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        m = _ASSIGN.match(line)
        if not m:
            continue
        key = m.group(2)
        if key not in pending or effective_lines[key] != i:
            continue
        lead, _, eq, rest = m.groups()
        new_value = quote(pending.pop(key))
        if _unquote(rest) == _unquote(new_value):
            continue
        # keep a trailing comment, which is where the docs for this key live
        tail = ""
        stripped = rest.strip()
        if not (stripped[:1] in "\"'"):
            cut = rest.find(" #")
            if cut >= 0:
                tail = rest[cut:]
        lines[i] = f"{lead}{key}{eq}{new_value}{tail}"
        changed.append(key)

    if pending:
        if lines and lines[-1] == "":
            lines.pop()                      # trailing newline, re-added below
        if PANEL_HEADER not in lines:
            lines += ["", PANEL_HEADER]
        for key, value in pending.items():
            lines.append(f"{key}={quote(value)}")
            changed.append(key)
        lines.append("")

    if not changed:
        return []

    _atomic_write(path, newline.join(lines))
    return changed


# Errnos that mean "this path cannot be replaced by a rename", as opposed to
# "the write failed". A file bind-mounted into a container is the case that
# matters here: /app/.env is its own mount point, so renaming over it returns
# EBUSY, and even if it did not, the rename would swap the inode and detach the
# file from the host - the container would be happily editing something the host
# never sees. EACCES/EPERM cover a directory the process may write into but not
# create new entries in.
_NO_RENAME = frozenset(
    e for e in (getattr(errno, n, None)
                for n in ("EBUSY", "EXDEV", "EINVAL", "EACCES", "EPERM"))
    if e is not None)


def _atomic_write(path, text):
    """Write via a sibling temp file, then rename; fall back to in place.

    The same shape as save_camera_config: a half-written .env is a server that
    will not start, and truncating in place makes that outcome reachable by
    anything that interrupts the write.

    The fallback exists for one specific situation - the panel running in a
    container, where .env is bind-mounted as a single file. There, writing in
    place is not a degraded choice but the only correct one: it is what reaches
    the host. It gives up the atomicity, so the file is briefly incomplete; that
    window is why `update` reads, edits and renders the whole text in memory
    before this is called, rather than streaming it out.

    config/camera.json is unaffected - it is mounted as a directory, so the
    rename path works there and keeps its guarantee.
    """
    parent = os.path.dirname(os.path.abspath(path)) or "."
    # mkstemp creates its file 0600 and os.replace carries that mode onto the
    # final path, so the rename path would silently re-permission the caller's
    # .env. Whatever mode the operator chose for a file holding S3 credentials
    # is theirs; carry it across instead of imposing one.
    try:
        keep_mode = os.stat(path).st_mode & 0o7777
    except OSError:
        keep_mode = None
    try:
        fd, tmp = tempfile.mkstemp(dir=parent, suffix=".tmp")
    except OSError as e:
        if e.errno not in _NO_RENAME:
            raise
        return _write_in_place(path, text)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if keep_mode is not None:
            try:
                os.chmod(tmp, keep_mode)
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        if e.errno not in _NO_RENAME:
            raise
        return _write_in_place(path, text)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return "renamed"


def _write_in_place(path, text):
    """Overwrite the file's own inode, keeping a bind mount attached."""
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    return "in-place"
