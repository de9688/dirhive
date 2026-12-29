# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The parts of the Docker image that can be tried without building it: its health check."""

import http.server
import importlib.util
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dirhive.api import create_app

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "docker" / "healthcheck.py"
IN_THE_IMAGE = "/usr/local/share/dirhive/healthcheck.py"


def _healthy(*args, **kwargs) -> bool:
    spec = importlib.util.spec_from_file_location("dirhive_healthcheck", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.healthy(*args, **kwargs)


@pytest.fixture
def answering():
    """A server that answers /api/health with the status it is told: (port, what to answer)."""
    says = {"status": 200}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(says["status"] if self.path == "/api/health" else 404)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1], says
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)


@pytest.fixture
def served(settings, db):
    """DirHive itself, listening as `dirhive serve` does: its port."""
    import uvicorn

    listening = socket.socket()
    listening.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(create_app(settings, db), log_level="warning", proxy_headers=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listening]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield listening.getsockname()[1]
    server.should_exit = True
    thread.join(timeout=20)
    listening.close()


def test_the_health_check_says_whether_the_server_answers(answering):
    port, says = answering
    assert _healthy(port)
    says["status"] = 500
    assert not _healthy(port)
    says["status"] = 404
    assert not _healthy(port)

    with socket.socket() as silent:  # accepts and never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        began = time.monotonic()
        assert not _healthy(silent.getsockname()[1], timeout=0.3)
        assert time.monotonic() - began < 5
        closed = silent.getsockname()[1]
    assert not _healthy(closed)  # nothing listens there any more


def test_the_health_check_is_answered_by_dirhive(served):
    assert _healthy(served)
    done = subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(served)], timeout=60)
    assert done.returncode == 0


def test_the_health_check_starts_with_little_more_than_python(answering):
    """It asked with urllib.request, which loads a hundred modules of the standard library.
    On the ARM image under emulation, where starting a process is slow, each check took 20
    seconds of the 10 Docker gives it: the container was unhealthy, and the Compose worker,
    which waits for a healthy api, never started."""
    port, says = answering

    def loaded(*what: str) -> set[str]:
        done = subprocess.run([sys.executable, "-I", "-S", "-X", "importtime", *what],
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return {line.rsplit("|", 1)[1].strip() for line in done.stderr.splitlines() if line.startswith("import time:")}

    assert loaded(str(SCRIPT), str(port)) - loaded("-c", "pass") == {"_socket"}
    says["status"] = 503
    assert subprocess.run([sys.executable, "-I", "-S", str(SCRIPT), str(port)], timeout=60).returncode == 1

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert f"COPY docker/healthcheck.py {IN_THE_IMAGE}\n" in dockerfile
    check = re.search(r"^HEALTHCHECK .*\\\n\s*CMD (.*)$", dockerfile, re.M)
    assert check and check.group(1) == f'["python", "-I", "-S", "{IN_THE_IMAGE}"]', check
