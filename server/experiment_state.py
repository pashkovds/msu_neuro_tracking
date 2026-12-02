"""Hub-owned configuration adoption and recording readiness."""
import copy
import threading
from functools import wraps

from experiment_config import validate

lock = threading.RLock()
configuration = None
ready = False


def serialized(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with lock:
            return function(*args, **kwargs)
    return wrapped


def invalidate():
    global ready
    with lock:
        ready = False


def adopt(value):
    global configuration, ready
    configuration = validate(value)
    ready = False
    return copy.deepcopy(configuration)


def status():
    with lock:
        return {"config_revision": (configuration or {}).get("config_revision"),
                "ready": ready}
