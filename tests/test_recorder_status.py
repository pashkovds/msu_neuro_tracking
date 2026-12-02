"""Recorder finalization stays visible while sink threads drain."""
import sys
import threading
from pathlib import Path


def test_recorder_reports_sink_threads_still_draining_after_stop_deadline():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from recorder.recorder import Recorder
    recorder = Recorder(sink='null')
    release = threading.Event()
    thread = threading.Thread(target=lambda: release.wait(5))
    recorder._draining_threads = [thread]
    thread.start()
    try:
        assert recorder.status()['finalizing'] is True
    finally:
        release.set()
        thread.join(5)
    assert recorder.status()['finalizing'] is False
