"""Running tofu, ansible-playbook and scripts: output to a log file, cancellable as a group."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

CANCEL = threading.Event()
_running: set[subprocess.Popen] = set()
_lock = threading.Lock()


class Cancelled(Exception):
    pass


def run(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log: TextIO,
    echo: Callable[[str], None] | None = None,
) -> int:
    """Runs cmd, writing combined output to log (and echo). Returns the exit code."""
    if CANCEL.is_set():
        raise Cancelled()
    log.write(f"$ {' '.join(cmd)}\n")
    log.flush()
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        bufsize=1,
        start_new_session=True,  # its own process group, so Ctrl-C reaches it only through us
    )
    with _lock:
        _running.add(proc)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            log.write(line)
            log.flush()
            if echo:
                echo(line.rstrip("\n"))
        return proc.wait()
    finally:
        with _lock:
            _running.discard(proc)
        if CANCEL.is_set():
            raise Cancelled()


def capture(cmd: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def cancel_all(grace: float = 30.0) -> None:
    """Interrupts every running child the way Ctrl-C would, then escalates.

    tofu treats SIGINT as a request to stop cleanly and save state, so it is
    given time before anything harsher.
    """
    CANCEL.set()
    with _lock:
        procs = list(_running)
    for proc in procs:
        _signal(proc, signal.SIGINT)
    deadline = time.monotonic() + grace
    for proc in procs:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _signal(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _signal(proc, signal.SIGKILL)


def _signal(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def sleep(seconds: float) -> None:
    """A sleep that ends early on cancel."""
    if CANCEL.wait(timeout=seconds):
        raise Cancelled()
