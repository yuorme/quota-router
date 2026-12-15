"""Job log: $XDG_STATE_HOME/quota-router/jobs.jsonl (default ~/.local/state/quota-router/jobs.jsonl).

One JSON object per line. `log-job start` appends a `start` record with the provider's window percentages at
that moment; `log-job end` appends an `end` record with the new percentages and the change in each window.

The log is informational: the planner uses it only to count running jobs (a `start` with no `end`, started
within the last 24 hours) against `max_concurrent`. Nothing here estimates usage.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from ._checks import finite_number, utc
from ._lock import locked
from .config import default_state_dir, expand_path
from .model import ProviderReport, iso
from .policy import PROVIDER_NAMES
from .sensors._validate import ParseError, loads

RUNNING_MAX_AGE = timedelta(hours=24)


class JobLogError(ValueError):
    pass


def default_jobs_path() -> Path:
    return default_state_dir() / "jobs.jsonl"


@dataclass(frozen=True)
class Job:
    id: str
    provider: str
    model: str
    role: str
    started_at: datetime
    start_windows: tuple[dict, ...]
    ended_at: datetime | None = None
    tokens: int | None = None
    end_windows: tuple[dict, ...] = ()
    deltas: tuple[dict, ...] = ()

    def running(self, now: datetime) -> bool:
        return self.ended_at is None and now - self.started_at <= RUNNING_MAX_AGE


def window_snapshot(report: ProviderReport) -> list[dict]:
    return [
        {"name": w.name, "group": w.group, "used_percent": w.used_percent, "resets_at": iso(w.resets_at)}
        for w in report.windows
    ]


def window_deltas(start: list[dict] | tuple[dict, ...], end: list[dict]) -> list[dict]:
    """Change per window between two snapshots. `null` when the window reset in between or is missing."""
    before = {(w["name"], w["group"]): w for w in start}
    out = []
    for w in end:
        prev = before.get((w["name"], w["group"]))
        delta = None
        if prev is not None and prev["resets_at"] == w["resets_at"]:
            delta = round(w["used_percent"] - prev["used_percent"], 4)
        out.append({"name": w["name"], "group": w["group"], "delta": delta})
    return out


def _time(value: object, where: str) -> datetime:
    if not isinstance(value, str):
        raise JobLogError(f"{where}: expected an ISO time, got {value!r}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise JobLogError(f"{where}: bad time {value!r}") from e
    dt = utc(parsed)
    if dt is None:
        raise JobLogError(f"{where}: time {value!r} has no UTC offset or is out of range")
    return dt


def _text(rec: dict, key: str, where: str) -> str:
    value = rec.get(key)
    if not isinstance(value, str) or not value:
        raise JobLogError(f"{where}: {key} must be a non-empty string, got {value!r}")
    return value


def _keys(rec: dict, required: set[str], optional: set[str], where: str) -> None:
    missing = required - set(rec)
    if missing:
        raise JobLogError(f"{where}: missing {', '.join(sorted(missing))}")
    extra = set(rec) - required - optional
    if extra:
        raise JobLogError(f"{where}: unknown key {', '.join(sorted(extra))}")


def _group(item: dict, where: str) -> None:
    if item["group"] is not None and not isinstance(item["group"], str):
        raise JobLogError(f"{where}: group must be a string or null, got {item['group']!r}")


def _windows(value: object, where: str) -> None:
    if not isinstance(value, list):
        raise JobLogError(f"{where}: windows must be a list, got {value!r}")
    for i, w in enumerate(value):
        at = f"{where}: windows[{i}]"
        if not isinstance(w, dict):
            raise JobLogError(f"{at} must be an object, got {w!r}")
        _keys(w, {"name", "group", "used_percent", "resets_at"}, set(), at)
        _text(w, "name", at)
        _group(w, at)
        used = finite_number(w["used_percent"])
        if used is None or not 0 <= used <= 100:
            raise JobLogError(f"{at}: used_percent must be a number from 0 to 100, got {w['used_percent']!r}")
        if w["resets_at"] is not None:
            _time(w["resets_at"], f"{at}.resets_at")


def _deltas(value: object, where: str) -> None:
    if not isinstance(value, list):
        raise JobLogError(f"{where}: deltas must be a list, got {value!r}")
    for i, d in enumerate(value):
        at = f"{where}: deltas[{i}]"
        if not isinstance(d, dict):
            raise JobLogError(f"{at} must be an object, got {d!r}")
        _keys(d, {"name", "group", "delta"}, set(), at)
        _text(d, "name", at)
        _group(d, at)
        if d["delta"] is not None and finite_number(d["delta"]) is None:
            raise JobLogError(f"{at}: delta must be a finite number or null, got {d['delta']!r}")


def validate_record(rec: object, where: str) -> dict:
    """The one check for a log record, used both before appending and when reading."""
    if not isinstance(rec, dict):
        raise JobLogError(f"{where}: expected an object")
    event = rec.get("event")
    common = {"event", "id", "at", "status", "windows"}
    if event == "start":
        _keys(rec, common | {"provider", "model", "role"}, set(), where)
        provider = _text(rec, "provider", where)
        if provider not in PROVIDER_NAMES:
            raise JobLogError(f"{where}: unknown provider {provider!r} (known: {', '.join(PROVIDER_NAMES)})")
        _text(rec, "model", where)
        _text(rec, "role", where)
    elif event == "end":
        _keys(rec, common | {"tokens", "deltas"}, set(), where)
        tokens = rec["tokens"]
        if tokens is not None and (isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0):
            raise JobLogError(f"{where}: tokens must be a non-negative integer or null, got {tokens!r}")
        _deltas(rec["deltas"], where)
    else:
        raise JobLogError(f"{where}: event must be start or end, got {event!r}")
    _text(rec, "id", where)
    _time(rec["at"], where)
    _text(rec, "status", where)
    _windows(rec["windows"], where)
    return rec


def _load(path: Path) -> list[Job]:
    """Parse the log. Call with the lock held. A malformed line is an error naming the file and line."""
    if not path.exists():
        return []
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise JobLogError(f"{path}: {e}") from e
    jobs: dict[str, Job] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        where = f"{path}:{n}"
        try:
            rec = loads(line)
        except ParseError as e:
            raise JobLogError(f"{where}: not JSON: {e}") from e
        validate_record(rec, where)
        job_id = rec["id"]
        if rec["event"] == "start":
            if job_id in jobs:
                raise JobLogError(f"{where}: job {job_id} started twice")
            jobs[job_id] = Job(
                id=job_id,
                provider=rec["provider"],
                model=rec["model"],
                role=rec["role"],
                started_at=_time(rec["at"], where),
                start_windows=tuple(rec["windows"]),
            )
            continue
        job = jobs.get(job_id)
        if job is None:
            raise JobLogError(f"{where}: end for unknown job {job_id}")
        if job.ended_at is not None:
            raise JobLogError(f"{where}: job {job_id} ended twice")
        jobs[job_id] = replace(
            job,
            ended_at=_time(rec["at"], where),
            tokens=rec["tokens"],
            end_windows=tuple(rec["windows"]),
            deltas=tuple(rec["deltas"]),
        )
    return list(jobs.values())


def read_jobs(path: Path) -> list[Job]:
    """Read the log, oldest first, under the lock so a half-written append is never seen."""
    path = expand_path(path, "jobs file")
    if not path.exists():
        return []
    with locked(path):
        return _load(path)


def running_counts(jobs: list[Job], now: datetime) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in jobs:
        if job.running(now):
            counts[job.provider] = counts.get(job.provider, 0) + 1
    return counts


def new_job_id(now: datetime) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"


def _append(path: Path, record: dict) -> None:
    """Append one validated record. Call with the lock held; a last line without LF gets one first.

    The record is written and fsynced as a unit: if either fails (EFBIG, ENOSPC, EIO, ...), the file is
    truncated back to its previous end, so a partial line never makes the rest of the log unreadable.
    """
    validate_record(record, f"{path}: new record")
    line = (json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    # A new log is private (0600); an existing one keeps its mode.
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        end = os.lseek(fd, 0, os.SEEK_END)
        if end > 0 and os.pread(fd, 1, end - 1) != b"\n":
            line = b"\n" + line
        try:
            view = memoryview(line)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        except OSError as e:
            code = errno.errorcode.get(e.errno or 0, "an I/O error")
            try:
                os.ftruncate(fd, end)
            except OSError:
                raise JobLogError(
                    f"{path}: append failed ({code}) and the partial record could not be removed"
                ) from e
            raise JobLogError(f"{path}: append failed ({code}); the log is unchanged") from e
    finally:
        os.close(fd)


def log_start(
    path: Path,
    *,
    report: ProviderReport,
    model: str,
    role: str,
    now: datetime,
    job_id: str | None = None,
) -> dict:
    path = expand_path(path, "jobs file")
    record = {
        "event": "start",
        "id": job_id or new_job_id(now),
        "at": iso(now),
        "provider": report.provider,
        "model": model,
        "role": role,
        "status": str(report.status),
        "windows": window_snapshot(report),
    }
    validate_record(record, "new start record")  # before creating any file
    with locked(path):
        if record["id"] in {j.id for j in _load(path)}:
            raise JobLogError(f"job id {record['id']} is already in the log")
        _append(path, record)
    return record


def log_end(path: Path, job_id: str, *, report: ProviderReport, now: datetime, tokens: int | None) -> dict:
    path = expand_path(path, "jobs file")
    with locked(path):
        job = {j.id: j for j in _load(path)}.get(job_id)
        if job is None:
            raise JobLogError(f"no job {job_id} in {path}")
        if job.ended_at is not None:
            raise JobLogError(f"job {job_id} already ended at {iso(job.ended_at)}")
        if report.provider != job.provider:
            raise JobLogError(f"job {job_id} ran on {job.provider}, not {report.provider}")
        end = window_snapshot(report)
        record = {
            "event": "end",
            "id": job_id,
            "at": iso(now),
            "tokens": tokens,
            "status": str(report.status),
            "windows": end,
            "deltas": window_deltas(job.start_windows, end),
        }
        _append(path, record)
    return record


def job_to_dict(job: Job, now: datetime) -> dict:
    return {
        "id": job.id,
        "provider": job.provider,
        "model": job.model,
        "role": job.role,
        "started_at": iso(job.started_at),
        "ended_at": iso(job.ended_at),
        "running": job.running(now),
        "tokens": job.tokens,
        "start_windows": list(job.start_windows),
        "end_windows": list(job.end_windows),
        "deltas": list(job.deltas),
    }
