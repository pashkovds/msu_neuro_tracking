"""Which .env keys the Settings tab offers, and how each one is shown.

This is the whole surface for adding a setting: append an entry to FIELDS and
the tab grows a row. Nothing in settings_controls.py knows what a field means.

A field is a dict:

    key        the .env variable, written by shared/envfile.py surgically -
               the rest of the file, including the S3 credentials, is not
               touched
    label      the row's caption
    hint       the grey line under the entry; say what the operator types,
               not what the variable is called
    kind       "text", "choice" (an editable combobox - the list is a
               suggestion, a typed value is always allowed) or "bool"
    choices    for "choice": () -> [str], called when the tab is loaded
    default    what to show when .env has the key blank or absent. A field
               with one is never empty: the default is filled in on load and
               written on the next Save, which is the point of having it
    show       the .env value -> what the entry displays   (default: as is)
               It is called with None when the key is ABSENT and "" when it
               is present but empty - a distinction ALLOW_RECORD_FROM_FILE
               needs, because the server reads a blank as ON
    store      what the entry holds -> the .env value      (default: as is)
    needs      what has to happen for the change to take effect, shown once
               under the Save button

`show` and `store` must round-trip: a value loaded and saved back unedited
has to come out byte-identical, or opening the tab would rewrite .env on its
own. tests/test_panel_settings.py checks that over every field, including for
values these helpers do not recognise. The deliberate exception is a blank
field with a `default` - it is filled in, which is a change by design.
"""

import panel_devices

# Every key here except CAM_DEVICE is read by the SERVER process when it
# starts. In Docker that means a recreate, because Compose reads .env when it
# builds the container's environment, not when the process inside it restarts.
SERVER_RESTART = ("the capture server reads this at startup  -  "
                  "`docker compose up -d` to recreate it")

# Startup fields that require restarting the capture server or recreating its
# container. Camera-device mapping is also applied only at container creation.
RESTART_KEYS = frozenset({"MODEL_S3_URI", "INFER_DEVICE", "CAM_DEVICE",
                          "RECORD_PART_SECONDS", "ALLOW_RECORD_FROM_FILE",
                          "RECORDER_ID", "S3_BUCKET"})

# The one model layout this rig publishes to. An operator types the folder
# name - "rat_openfield1" - and gets the full key back, because the rest of it
# is the same for every model and retyping it is how a weights path ends up
# subtly wrong.
MODEL_PREFIX = "s3://rnd-behavioral-experiments/rat_detection/yolo_models/"
MODEL_SUFFIX = "/train/weights/best.pt"


def model_show(uri):
    """The stored URI -> the short name, when it is one of ours.

    Anything else - a different bucket, a local path, a URI with no /train/
    in it - comes back UNCHANGED and is shown in full. The field is a
    convenience for the common layout, not a cage: a model that lives
    somewhere else must still be readable and savable here.
    """
    uri = (uri or "").strip()
    if uri.startswith(MODEL_PREFIX) and uri.endswith(MODEL_SUFFIX):
        name = uri[len(MODEL_PREFIX):-len(MODEL_SUFFIX)]
        # one path segment, or it is not a model folder name
        if name and "/" not in name:
            return name
    return uri


def model_store(name):
    """The short name -> the full URI.

    Blank stays blank: that is how .env says "no S3 model, use MODEL_PATH"
    (shared/model_loader.py), and inventing a URI for an empty field would
    take that choice away. A value that already looks like a URI or a path is
    passed through, so pasting a full key still works.

    A name is a SINGLE segment. "/app/weights/custom.pt" is a location and
    must come back exactly as typed - an earlier version stripped the outer
    slashes first and so could not tell it from a sloppily typed name, which
    turned an absolute path into a bucket key.
    """
    name = (name or "").strip()
    if not name:
        return ""
    core = name.strip("/")
    if "://" in name or name.endswith(".pt") or "/" in core:
        return name                      # already a full location
    return MODEL_PREFIX + core + MODEL_SUFFIX


# ---------------------------------------------------------------- flags

# The spellings server/config.py:_flag calls false. Mirrored rather than
# simplified to "0"/"1", because a .env written by hand may well say `false`
# and a checkbox that showed it as ON would be lying about what the server
# does.
_FALSE = ("0", "false", "no", "off")


TRUE, FALSE = "true", "false"


def flag_show(raw, default="0"):
    """A .env value -> the word the dropdown shows, read the way the SERVER
    reads it - not the way the comment above it in .env.example suggests.

    The case this exists for: `ALLOW_RECORD_FROM_FILE=` with nothing after
    the `=`. `"" not in _FALSE`, so the server treats it as ON. A control
    showing "false" there would be describing something other than what the
    rig does. It shows `true`, and an operator who did not want that can now
    SEE it and pick `false` - which is the whole point of a two-value
    dropdown over a tickbox: with a word in the box there is no blank state
    left to misread.

    An absent key (raw is None) falls to `default`, matching the server's own
    `os.environ.get(name, default)`.
    """
    value = default if raw is None else raw
    return TRUE if value.strip().lower() not in _FALSE else FALSE


def flag_store(word):
    """The dropdown -> the word written to .env.

    `true` / `false` rather than `1` / `0`: both are read identically by
    server/config.py:_flag, and the words are what the dropdown shows, so
    the file says what the panel says. Saving also ends the ambiguity for
    good - a blank value becomes an explicit word.
    """
    return TRUE if str(word).strip().lower() not in _FALSE else FALSE


def flag_choices(current=""):
    return [FALSE, TRUE]


# INFER_DEVICE is handed straight to ultralytics' predict(device=...). Blank
# is "auto", and the word "auto" is NOT a device - passing it through would
# reach torch and fail - so the field shows blank as `auto` and turns it back
# into blank on the way out. That also makes an operator who types "auto"
# right rather than wrong.
AUTO = "auto"


def device_show(raw):
    return (raw or "").strip() or AUTO


def device_store(value):
    value = (value or "").strip()
    return "" if value.lower() == AUTO else value


def device_choices(current=""):
    """What to offer. Editable, so this is a menu and not a limit: a rig with
    two GPUs wants `1`, and torch accepts forms not listed here."""
    values = [AUTO, "cpu", "0", "cuda:0"]
    if current and current not in values:
        values.insert(1, current)
    return values


FIELDS = (
    {
        "key": "MODEL_S3_URI",
        "label": "Pose model",
        "hint": ("the model folder name, e.g. rat_openfield1  -  blank uses "
                 "MODEL_PATH instead"),
        "kind": "text",
        "show": model_show,
        "store": model_store,
        "needs": SERVER_RESTART,
    },
    {
        "key": "INFER_DEVICE",
        "label": "Inference device",
        "hint": ("auto = the GPU if there is a usable one  -  cpu forces the "
                 "CPU, which is 10-30x slower per frame"),
        "kind": "choice",
        "choices": device_choices,
        "show": device_show,
        "store": device_store,
        "needs": SERVER_RESTART,
    },
    {
        "key": "CAM_DEVICE",
        "label": "Camera device",
        "hint": ("the HOST device Compose maps into the server  -  a native "
                 "Windows run takes an index instead (0, 1, ...)"),
        "kind": "choice",
        "choices": panel_devices.choices,
        "needs": "Compose reads this when the container is CREATED",
    },
    {
        "key": "RECORD_PART_SECONDS",
        "label": "Record chunk, s",
        "hint": ("one video part per chunk  -  an MP4 keeps its index at the "
                 "END, so a power cut costs at most this many seconds"),
        "kind": "text",
        "default": "60",
        "needs": SERVER_RESTART,
    },
    {
        "key": "ALLOW_RECORD_FROM_FILE",
        "label": "Allow recording from a video file",
        "hint": ("off by default: the timestamps would come from the replay "
                 "pacing rather than a camera, so the result looks real "
                 "without being real. For testing only"),
        "kind": "choice",
        # Closed, unlike the other dropdowns: there are exactly two answers,
        # and anything else typed here would be read by _flag as "true".
        "strict": True,
        "choices": flag_choices,
        "default": "0",
        "show": flag_show,
        "store": flag_store,
        "needs": SERVER_RESTART,
    },
    {
        "key": "RECORDER_ID",
        "label": "Recorder id",
        "hint": ("which machine this is - it goes into every uploaded "
                 "experiment, because several rigs share one bucket"),
        "kind": "text",
        "default": "PC_345",
        "needs": SERVER_RESTART,
    },
    {
        "key": "S3_BUCKET",
        "label": "S3 bucket",
        "hint": ("where the archive lives  -  the credentials and endpoint "
                 "stay in the S3_* block of .env and are not editable here"),
        "kind": "text",
        "default": "rnd-behavioral-experiments",
        "needs": SERVER_RESTART,
    },
)


def show(field, value):
    """The .env value as the widget should hold it.

    `value` is None when the key is ABSENT and "" when it is present and
    empty. Both reach the field's own `show`, which is the only place that
    can know whether the difference matters - for ALLOW_RECORD_FROM_FILE it
    decides between off and on.
    """
    fn = field.get("show")
    return fn(value) if fn is not None else (value or "")


def store(field, value):
    return field.get("store", lambda v: v)(value or "")


def default_for(field, raw):
    """What to show when the file has nothing useful - or None to leave the
    shown value alone. A field with a `default` is never empty.

    Keyed on the SHOWN value, not on the raw one: `ALLOW_RECORD_FROM_FILE=`
    is blank in the file but means ON to the server, and flag_show already
    says so. Overriding that with the default would make the checkbox
    disagree with the thing it describes.
    """
    if "default" not in field:
        return None
    if raw is None or show(field, raw) == "":
        return show(field, field["default"])
    return None
