"""Subprocess edge. The only module (with the Claude file read) that touches the outside world.

Both runners always enforce a timeout and never raise: failures come back as RunResult.error so sensors can
turn them into an `unknown` report.
"""

from __future__ import annotations

import contextlib
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class RunResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    error: str | None = None  # set when the command could not start, timed out, or failed to answer


Runner = Callable[..., RunResult]


def run_command(
    argv: list[str], timeout: float, *, cwd: str | None = None, env: dict[str, str] | None = None
) -> RunResult:
    """Run a command to completion with stdin closed, in its own process group.

    On timeout the whole group is killed, so children the command started can't keep the pipes open.
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
    except OSError as e:
        return RunResult(None, b"", b"", error=f"could not run {argv[0]}: {e}")
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            stdout, stderr = b"", b""
        return RunResult(None, stdout or b"", stderr or b"", error=f"timed out after {timeout:g}s")
    return RunResult(proc.returncode, stdout, stderr)


def run_until(
    argv: list[str], stdin_lines: list[bytes], done: Callable[[bytes], bool], timeout: float
) -> RunResult:
    """Start a stdio server, send lines, read stdout lines until `done(line)` is true, then shut it down.

    Used for JSON-RPC servers (codex app-server) that exit on stdin EOF before answering, so stdin must stay
    open until the reply arrives.
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as e:
        return RunResult(None, b"", b"", error=f"could not run {argv[0]}: {e}")

    lines: queue.Queue[bytes | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    err_chunks: list[bytes] = []

    def pump_stderr() -> None:
        assert proc.stderr is not None
        err_chunks.extend(proc.stderr)

    threading.Thread(target=pump, daemon=True).start()
    err_thread = threading.Thread(target=pump_stderr, daemon=True)
    err_thread.start()
    out: list[bytes] = []
    error = None
    try:
        assert proc.stdin is not None
        for line in stdin_lines:
            proc.stdin.write(line.rstrip(b"\n") + b"\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                error = f"timed out after {timeout:g}s waiting for a reply"
                break
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                error = "server closed stdout before replying"
                break
            out.append(line)
            if done(line):
                break
    except OSError as e:
        error = f"pipe to {argv[0]} failed: {e}"
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            # Servers exit on stdin EOF; one that already failed to answer gets little grace.
            proc.wait(timeout=2 if error is None else 0.2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    err_thread.join(timeout=1)  # a grandchild holding stderr open must not hang us
    return RunResult(proc.returncode, b"".join(out), b"".join(err_chunks), error=error)
