"""Which device inference asked for, and which one it is actually using.

These are two different facts and the server used to report only the first.
`INFER_DEVICE` is a request; with it unset - the default - Ultralytics picks a
device itself, so "auto" in the metrics meant "I did not say", never "a GPU was
found". A rig quietly running pose inference on the CPU at 200 ms a frame looked
exactly like one running it on a GPU at 8 ms, and the only way to tell them
apart was to read the throughput and know what to expect.

So: `requested()` reads the configuration, `observe()` reads the model after it
has run. The second needs a real inference to have happened, because Ultralytics
moves the weights lazily - asking before the first frame reports where the model
was built, not where it will run.

Nothing here imports torch at module scope. The server has to start and say what
is wrong on a machine where torch is broken or missing, which is the exact
machine where this question matters most.
"""

# What counts as "a GPU was asked for". An empty INFER_DEVICE means auto, and
# auto means "use the accelerator if there is one" - so it is a yes. Only an
# explicit cpu is a no.
_CPU = ("cpu",)


def requested(infer_device):
    """True if this configuration would use a GPU when one is present."""
    want = (infer_device or "").strip().lower()
    return want not in _CPU


def is_gpu(device):
    """True if a resolved device string names an accelerator rather than a CPU."""
    d = (device or "").strip().lower()
    if not d:
        return None                      # nothing observed yet; not a 'no'
    return not d.startswith("cpu")


def observe(model):
    """The device a loaded model is really on, as a string, or None.

    Tried in order of how directly each answers the question. `model.device` is
    Ultralytics' own answer; the parameter's device is torch's, and is the one
    that is true even if the wrapper is out of step with the weights.
    """
    for probe in (_from_attr, _from_parameters):
        try:
            d = probe(model)
        except Exception:                # noqa: BLE001 - never fail a capture
            continue
        if d:
            return d
    return None


def _from_attr(model):
    d = getattr(model, "device", None)
    return str(d) if d is not None else None


def _from_parameters(model):
    inner = getattr(model, "model", None)
    if inner is None:
        return None
    params = getattr(inner, "parameters", None)
    if params is None:
        return None
    for p in params():
        return str(p.device)
    return None


def block(infer_device, observed):
    """What GET /metrics reports under pipeline.gpu.

    `active` is None until a frame has actually been inferred. Reporting False
    there would be a guess, and a wrong one on every GPU rig for the first
    second after start - the display says so rather than picking a side.
    """
    return {
        "requested": requested(infer_device),
        "active": is_gpu(observed),
        "device": observed,
        "requested_device": (infer_device or "").strip() or "auto",
    }
