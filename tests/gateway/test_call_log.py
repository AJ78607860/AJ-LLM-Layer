"""The line for each answered call has to reach the log, not only be written to a logger nobody listens to."""
import subprocess
import sys

SCRIPT = """
import logging
from fastapi.testclient import TestClient
from aj_llm_layer.api import app
for _ in range(2):          # a second start must not print everything twice
    with TestClient(app):
        pass
logging.getLogger("aj.llm_layer.gateway").info("llm_call answered")
logging.getLogger("aj.llm_layer.gateway.responses").info("llm_responses answered")
"""


def test_answered_calls_are_printed_once_each():
    out = subprocess.run([sys.executable, "-c", SCRIPT], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stderr.count("llm_call answered") == 1 and out.stderr.count("llm_responses answered") == 1
