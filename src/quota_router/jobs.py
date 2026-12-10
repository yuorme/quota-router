"""Job log: $XDG_STATE_HOME/quota-router/jobs.jsonl (default ~/.local/state/quota-router/jobs.jsonl).

One JSON object per line. `log-job start` appends a `start` record with the provider's window percentages at
that moment; `log-job end` appends an `end` record with the new percentages and the change in each window.

The log is informational: the planner uses it only to count running jobs (a `start` with no `end`, started
within the last 24 hours) against `max_concurrent`. Nothing here estimates usage.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .model import ProviderReport, iso

RUNNING_MAX_AGE = timedelta(hours=24)


class JobLogError(ValueError):
    pass


def default_jobs_path() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(state).expanduser() / "quota-router" / "jobs.jsonl"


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
        dt = datetime.fromisoformat(value)
    except ValueError as e:
        raise JobLogError(f"{where}: bad time {value!r}") from e
    if dt.tzinfo is None:
        raise JobLogError(f"{where}: time {value!r} has no UTC offset")
    return dt.astimezone(UTC)


def _field(rec: dict, key: str, where: str) -> str:
    value = rec.get(key)
    if not isinstance(value, str) or not value:
        raise JobLogError(f"{where}: {key} must be a non-empty string")
    return value


def read_jobs(path: Path) -> list[Job]:
    """Read the log, oldest first. A malformed line is an error: miscounting running jobs could overbook."""
    path = path.expanduser()
    if not path.exists():
        return []
    jobs: dict[str, Job] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise JobLogError(f"{path}: {e}") from e
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        where = f"{path}:{n}"
        try:
            rec = json.loads(line)
        except ValueError as e:
            raise JobLogError(f"{where}: not JSON: {e}") from e
        if not isinstance(rec, dict):
            raise JobLogError(f"{where}: expected an object")
        job_id = _field(rec, "id", where)
        event = rec.get("event")
        if event == "start":
            if job_id in jobs:
                raise JobLogError(f"{where}: job {job_id} started twice")
            jobs[job_id] = Job(
                id=job_id,
                provider=_field(rec, "provider", where),
                model=_field(rec, "model", where),
                role=_field(rec, "role", where),
                started_at=_time(rec.get("at"), where),
                start_windows=tuple(rec.get("windows") or ()),
            )
        elif event == "end":
            job = jobs.get(job_id)
            if job is None:
                raise JobLogError(f"{where}: end for unknown job {job_id}")
            tokens = rec.get("tokens")
            if tokens is not None and (isinstance(tokens, bool) or not isinstance(tokens, int)):
                raise JobLogError(f"{where}: tokens must be an integer")
            jobs[job_id] = Job(
                **{
                    **job.__dict__,
                    "ended_at": _time(rec.get("at"), where),
                    "tokens": tokens,
                    "end_windows": tuple(rec.get("windows") or ()),
                    "deltas": tuple(rec.get("deltas") or ()),
                }
            )
        else:
            raise JobLogError(f"{where}: event must be start or end, got {event!r}")
    return list(jobs.values())


def running_counts(jobs: list[Job], now: datetime) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in jobs:
        if job.running(now):
            counts[job.provider] = counts.get(job.provider, 0) + 1
    return counts


def new_job_id(now: datetime) -> str:
    return f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"


def _append(path: Path, record: dict) -> None:
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    # One write per record in append mode, so concurrent writers don't interleave within a line.
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def log_start(
    path: Path,
    *,
    report: ProviderReport,
    model: str,
    role: str,
    now: datetime,
    job_id: str | None = None,
) -> dict:
    jobs = {j.id: j for j in read_jobs(path)}
    job_id = job_id or new_job_id(now)
    if job_id in jobs:
        raise JobLogError(f"job id {job_id} is already in the log")
    record = {
        "event": "start",
        "id": job_id,
        "at": iso(now),
        "provider": report.provider,
        "model": model,
        "role": role,
        "status": str(report.status),
        "windows": window_snapshot(report),
    }
    _append(path, record)
    return record


def log_end(path: Path, job_id: str, *, report: ProviderReport, now: datetime, tokens: int | None) -> dict:
    jobs = {j.id: j for j in read_jobs(path)}
    job = jobs.get(job_id)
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
