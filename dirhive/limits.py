# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Run helper programs (thumbnailers, archive tools) with limits.

File contents come from users, and decoders have bugs. So decoding happens in a child
process with a memory cap, a CPU time cap, a wall-clock timeout, a cap on how much it
may print, no permission to write files, and no way to open the file by name: the file
is opened in the parent (where links are never followed) and passed as an open fd.

``python -m dirhive.limits --memory MB --cpu S -- program args...`` applies the limits
and then runs the program, for helpers that are not written in Python.
"""

from __future__ import annotations

import argparse
import os
import resource
import select
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable


class LimitExceeded(Exception):
    def __init__(self, what: str):
        super().__init__(what)
        self.what = what


def apply(memory_mb: int, cpu_seconds: int, *, allow_files: bool = False,
          max_file_bytes: int | None = None) -> None:
    """Called in the child, before it touches any user data."""
    memory = memory_mb * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if not allow_files:
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # writing to a file kills it
    elif max_file_bytes is not None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_file_bytes, max_file_bytes))
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 256), min(hard, 256)))


@dataclass
class Result:
    returncode: int
    output: bytes
    errors: bytes


NO_ROOM = 28  # the exit code of DirHive's own helpers when the disk they write to is full


def child_env() -> dict[str, str]:
    """The environment helper programs get: none of the server's own settings (the database
    address, plugin secrets), only what they need to run and to read names as UTF-8."""
    env = {"PATH": os.environ.get("PATH") or os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    if "TMPDIR" in os.environ:
        env["TMPDIR"] = os.environ["TMPDIR"]
    return env


def _start(argv: list[str], pass_fds: tuple[int, ...], cwd: str | None,
           stdin_data: bytes | None) -> subprocess.Popen:
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL if stdin_data is None else subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        pass_fds=pass_fds, start_new_session=True, cwd=cwd or "/", env=child_env(),
    )
    if stdin_data is not None:
        # Small enough for the pipe's buffer: written at once, so it never blocks.
        try:
            proc.stdin.write(stdin_data[:4096])
            proc.stdin.close()
        except BrokenPipeError:
            pass
    return proc


def run(argv: list[str], *, pass_fds: tuple[int, ...] = (), timeout: float = 30,
        max_output: int = 16 * 1024 * 1024, max_errors: int = 16 * 1024,
        cwd: str | None = None, keep_partial: bool = False, stdin_data: bytes | None = None) -> Result:
    """Run ``argv`` and collect what it prints, killing it when a limit is passed.
    With ``keep_partial``, output beyond ``max_output`` stops the program but is no error:
    the result holds the first ``max_output`` bytes (for previews of large files).
    ``stdin_data`` (a password, say) is what the program reads; otherwise it reads nothing."""
    proc = _start(argv, pass_fds, cwd, stdin_data)
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        _kill(proc)

    timer = threading.Timer(timeout, kill)
    timer.daemon = True
    errors = bytearray()

    def read_errors() -> None:
        while chunk := proc.stderr.read(4096):
            if len(errors) < max_errors:
                errors.extend(chunk[: max_errors - len(errors)])

    reader = threading.Thread(target=read_errors, daemon=True)
    timer.start()
    reader.start()
    try:
        output = proc.stdout.read(max_output + 1)
        if len(output) > max_output:
            _kill(proc)
            if not keep_partial:
                raise LimitExceeded("output")
            proc.wait()
            timer.cancel()
            return Result(0, output[:max_output], b"")
        returncode = proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            _kill(proc)
            proc.wait()
        reader.join(2)
        proc.stdout.close()
        proc.stderr.close()
    if timed_out.is_set():
        raise LimitExceeded("time")
    if returncode in (-signal.SIGXCPU, -signal.SIGKILL):
        raise LimitExceeded("cpu")
    if returncode == -signal.SIGXFSZ:
        raise LimitExceeded("file write")
    return Result(returncode, output, bytes(errors))


def stream(argv: list[str], *, on_output: Callable[[bytes], None], check: Callable[[], None] | None = None,
           pass_fds: tuple[int, ...] = (), timeout: float = 3600, max_errors: int = 64 * 1024,
           cwd: str | None = None, stdin_data: bytes | None = None,
           on_errors: Callable[[bytes], None] | None = None) -> Result:
    """Run ``argv``, handing what it prints to ``on_output`` as it comes. ``check`` is
    called about once a second and may raise (a cancelled job) to stop the program. Of its
    error output the result keeps the first ``max_errors`` bytes; ``on_errors`` is handed all
    of it as it comes (on another thread), for a caller that must not miss a line."""
    proc = _start(argv, pass_fds, cwd, stdin_data)
    errors = bytearray()

    def read_errors() -> None:
        while chunk := proc.stderr.read(4096):
            if len(errors) < max_errors:
                errors.extend(chunk[: max_errors - len(errors)])
            if on_errors is not None:
                on_errors(chunk)

    reader = threading.Thread(target=read_errors, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    out = proc.stdout.fileno()
    try:
        while True:
            ready, _, _ = select.select([out], [], [], 1.0)
            if check is not None:
                check()
            if time.monotonic() > deadline:
                raise LimitExceeded("time")
            if ready:
                chunk = os.read(out, 65536)
                if not chunk:
                    break
                on_output(chunk)
        returncode = proc.wait()
    finally:
        if proc.poll() is None:
            _kill(proc)
            proc.wait()
        reader.join(2)
        proc.stdout.close()
        proc.stderr.close()
    if returncode in (-signal.SIGXCPU, -signal.SIGKILL):
        raise LimitExceeded("cpu")
    if returncode == -signal.SIGXFSZ:
        raise LimitExceeded("file size")
    return Result(returncode, b"", bytes(errors))


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m dirhive.limits")
    parser.add_argument("--memory", type=int, required=True, help="address space, MB")
    parser.add_argument("--cpu", type=int, required=True, help="CPU seconds")
    parser.add_argument("--allow-files", action="store_true")
    parser.add_argument("--max-file-bytes", type=int, help="with --allow-files: the largest file it may write")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command")
    apply(args.memory, args.cpu, allow_files=args.allow_files, max_file_bytes=args.max_file_bytes)
    # Python ignores these, and ignored signals stay ignored across exec: give the helper
    # the defaults, so passing a limit stops it instead of only failing a call.
    for sig in (signal.SIGXFSZ, signal.SIGPIPE):
        signal.signal(sig, signal.SIG_DFL)
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(sys.argv[1:])
