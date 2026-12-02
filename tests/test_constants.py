"""Test-only recording overrides, kept out of the operator's .env example.

Importing this module does not change the environment. Suites must apply the
overrides explicitly before importing the server's configuration. Production
defaults remain in server/config.py; production code must not import this file.
"""

# Replay recordings have synthetic timestamps; enable them only for tests.
ALLOW_RECORD_FROM_FILE = "1"

# Seconds of artificial null-sink delay. Increase for overflow experiments;
# leave at zero for recording-completeness tests.
RECORD_SINK_DELAY_S = "0"

RECORDING_TEST_ENV = {
    "ALLOW_RECORD_FROM_FILE": ALLOW_RECORD_FROM_FILE,
    "RECORD_SINK_DELAY_S": RECORD_SINK_DELAY_S,
}
