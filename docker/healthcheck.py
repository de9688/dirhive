# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""The health check of the Docker image: does the server answer /api/health with 200?

Docker runs this every 30 seconds and gives it 10; the Compose worker starts only once the
api container is healthy. It is run as `python -I -S` and loads one module more than Python
starts with, so that it costs about as much as starting Python.

The check it replaces asked with urllib.request, which loads a hundred modules of the
standard library. Where starting a process is slow that is what counts: on the ARM image
under emulation each check took 20 seconds, though the server itself answered in a tenth
of one. The container was marked unhealthy and the worker never started. The socket module
would do, at a third of that cost; _socket, which it is built on, is all that is needed
here.

usage: healthcheck.py [port]
"""
import _socket
import sys


def healthy(port: int = 8000, timeout: float = 4.0) -> bool:
    conn = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout)
        conn.connect(("127.0.0.1", port))
        conn.sendall(b"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1:%d\r\n\r\n" % port)
        status = b""
        while len(status) < 12:  # "HTTP/1.1 200"
            part = conn.recv(12 - len(status))
            if not part:
                break
            status += part
    except OSError:  # refused, timed out, reset
        return False
    finally:
        conn.close()
    return status.startswith(b"HTTP/") and status[8:] == b" 200"


if __name__ == "__main__":
    sys.exit(0 if healthy(*(int(arg) for arg in sys.argv[1:2])) else 1)
