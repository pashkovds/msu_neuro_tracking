"""Model retry lifecycle without GPU, S3, or a running HTTP server.

Execute the actual worker and route function bodies with controlled dependencies.
Run: python tests/test_model_reload.py
"""
import ast
from pathlib import Path
import threading
import time
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]


def function(path, name, namespace):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    node.decorator_list = []
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


def wait_for(predicate):
    end = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < end, "worker timed out"
        time.sleep(0.01)


state = SimpleNamespace(
    model_lock=threading.Lock(), model_retry=threading.Event(),
    model_status={"state": "loading", "detail": ""},
    capture_state={}, shutting_down=threading.Event(), mode_change=threading.Event(),
    provenance={}, runtime={"mode": "camera"},
    sessions=SimpleNamespace(status=lambda: {"recording": False}),
    recorder=SimpleNamespace(running=False),
)
loader = Mock(side_effect=[OSError("S3 unavailable"), OSError("still unavailable"), "weights.pt"])
opened = []
def run_source(model, mode):
    opened.append((model, mode))
    state.shutting_down.set()
    return "test complete"

namespace = dict(state=state, traceback=traceback, get_model_path=loader,
                 YOLO=lambda path: path, os=__import__("os"),
                 detection=SimpleNamespace(model_hash=lambda path: "hash"),
                 config=SimpleNamespace(INFER_DEVICE="cpu"), _run_source=run_source)
worker = function("server/capture_loop.py", "capture_worker", namespace)
reload_model = function("server/routes_http.py", "reload_model",
                        dict(state=state, HTTPException=HTTPException))

def refused():
    try:
        reload_model()
    except HTTPException as error:
        assert error.status_code == 409
    else:
        raise AssertionError("reload should be refused")

refused()  # startup already loading
thread = threading.Thread(target=worker)
thread.start()
try:
    wait_for(lambda: state.model_status["state"] == "error")
    assert "S3 unavailable" in state.model_status["detail"]
    assert not opened and loader.call_count == 1
    state.recorder.running = True
    refused()
    state.recorder.running = False
    assert reload_model()["state"] == "loading"
    wait_for(lambda: state.model_status["state"] == "error")
    assert "still unavailable" in state.model_status["detail"]
    assert loader.call_count == 2 and not opened
    assert reload_model()["state"] == "loading"
    wait_for(lambda: state.model_status["state"] == "ready")
    thread.join(3)
    assert not thread.is_alive()
    assert opened == [("weights.pt", "camera")]
    assert state.provenance["model_hash"] == "hash"
    refused()  # shutdown
    state.shutting_down.clear()
    refused()  # already ready
finally:
    state.shutting_down.set()
    state.model_retry.set()
    thread.join(3)
print("ALL PASS: failed load, recording guard, repeated failure, retry recovery, source resume")
