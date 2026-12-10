"""I/O edge: subprocesses and file reads. Nothing else in the package touches the outside world.

Runners always enforce a timeout and never raise: failures come back as RunResult.error. Every child runs in its
own process group, and the whole group is killed when the runner returns, so no descendant outlives a read.
"""

from __future__ import annotations

import contextlib
import os
import queue
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MAX_FILE_BYTES = 1 << 20


@dataclass(frozen=True)
class RunResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    error: str | None = None  # set when the command could not start, timed out, or failed to answer
    # run_until only: we closed the server after its reply and had to kill it (a deliberate stop, not a failure)
    stopped_after_reply: bool = False


Runner = Callable[..., RunResult]


def _kill_group(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def read_regular_file(path: Path, limit: int = MAX_FILE_BYTES) -> bytes:
    """Read a regular file of at most `limit` bytes without blocking (a FIFO or device raises OSError)."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise OSError(f"{path} is larger than {limit} bytes")
    return data


def write_private_file(path: Path, data: bytes) -> None:
    """Atomically replace `path` with `data`: an exclusive mode-0600 temp file in the same directory, renamed."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def run_command(
    argv: list[str], timeout: float, *, cwd: str | None = None, env: dict[str, str] | None = None
) -> RunResult:
    """Run a command to completion with stdin closed, in its own process group."""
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
        return RunResult(None, b"", b"", error=f"could not run {Path(argv[0]).name}: {e.strerror}")
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            stdout, stderr = b"", b""
        return RunResult(None, stdout or b"", stderr or b"", error=f"timed out after {timeout:g}s")
    _kill_group(proc)  # descendants that outlived the command
    return RunResult(proc.returncode, stdout, stderr)


def run_until(
    argv: list[str], stdin_lines: list[bytes], done: Callable[[bytes], bool], timeout: float
) -> RunResult:
    """Start a stdio server, send lines, read stdout lines until `done(line)` is true, then shut it down.

    Used for JSON-RPC servers (codex app-server) that exit on stdin EOF before answering, so stdin must stay
    open until the reply arrives. After the reply, stdin is closed; a server that then exits on its own reports
    its exit code, and one that has to be killed after a grace period has `stopped_after_reply` set.
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as e:
        return RunResult(None, b"", b"", error=f"could not run {Path(argv[0]).name}: {e.strerror}")

    lines: queue.Queue[bytes | None] = queue.Queue()
    err_chunks: list[bytes] = []

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    def pump_stderr() -> None:
        assert proc.stderr is not None
        err_chunks.extend(proc.stderr)

    threading.Thread(target=pump, daemon=True).start()
    err_thread = threading.Thread(target=pump_stderr, daemon=True)
    err_thread.start()
    out: list[bytes] = []
    error = None
    replied = False
    stopped = False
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
                replied = True
                break
    except OSError as e:
        error = f"pipe to {Path(argv[0]).name} failed: {e.strerror}"
    finally:
        with contextlib.suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            # Servers exit on stdin EOF; one that already failed to answer gets little grace.
            proc.wait(timeout=2 if replied else 0.2)
        except subprocess.TimeoutExpired:
            stopped = replied
        _kill_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
    err_thread.join(timeout=1)  # a grandchild holding stderr open must not hang us
    return RunResult(
        proc.returncode, b"".join(out), b"".join(err_chunks), error=error, stopped_after_reply=stopped
    )
