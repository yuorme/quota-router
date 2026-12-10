"""Claude probe (opt-in): run a one-turn headless Claude Code request and read its rate-limit event.

Some Claude Code front ends (desktop app, SDK harnesses) never run the status line command, so the status line
file goes stale. With `[claude] probe = true`, quota-router runs Claude Code itself:

    claude -p --model haiku --output-format stream-json --verbose --max-turns 1 --tools "" ... -- hi

Claude Code prints a `rate_limit_event` whose `rate_limit_info.unifiedWindows.<five_hour|seven_day>` carry
`utilization` (0-1) and `resetsAt` (Unix seconds). Each run spends a little Claude quota, so it is guarded:

- Billing: the probe's environment drops ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, ANTHROPIC_BASE_URL and
  CLAUDE_CODE_USE_BEDROCK / CLAUDE_CODE_USE_VERTEX, which would bill an API key or a cloud account instead of
  the subscription. CLAUDE_CODE_OAUTH_TOKEN is kept: it IS the subscription login (from `claude setup-token`),
  and removing it would break headless auth. quota-router itself never reads any of these values.
- Veto: no probe while the last known reading has a window at 100% or reports overage in use and the relevant
  reset hasn't passed, since a request then could draw purchased usage credits.
- Rate: every attempt (failed ones included) is recorded before launch under a non-blocking `fcntl` lock, and
  the next attempt waits `probe_min_interval_seconds` (`--refresh`: FORCE_FLOOR_SECONDS). If the lock is held
  or the attempt can't be recorded, no probe runs.

Assumptions (from Claude Code 2.1.326 stream-json output on 2026-12-10), enforced so changes show as unknown:
- every stdout line is a JSON object; the stream ends with a `result` whose `is_error` is false;
- the last `rate_limit_event` wins; every `unifiedWindows` entry needs `utilization` in [0, 1] and an integer
  `resetsAt`;
- `status`, `overageStatus`, `overageEnabled`, `isUsingOverage` and `overageDisabledReason` are optional and
  reported as typed details when present.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from ..model import CLOCK_SKEW_SECONDS, ProviderReport, Status, Window, finalize, unknown
from ._proc import Runner, RunResult, read_regular_file, run_command
from ._validate import ParseError, boolean, epoch_seconds, fail_closed, number, obj, optional, req, string

PROVIDER = "claude"
SOURCE = "claude -p rate_limit_event"
CACHE_SOURCE = "claude probe cache"
KNOWN_MINUTES = {"five_hour": 300, "seven_day": 10080}
CACHE_VERSION = 1
FORCE_FLOOR_SECONDS = 60
HINT = "run `claude -p hi` to see details"
STRIPPED_ENV = (
    "CLAUDECODE",  # lets the probe start from inside a Claude Code session
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)


def probe_argv(binary: str, model: str) -> list[str]:
    return [
        binary,
        "-p",
        "--model",
        model,
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        "1",
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--settings",
        '{"disableAllHooks":true}',
        "--no-session-persistence",
        "--",
        "hi",
    ]


def probe_env(environ: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in environ.items() if k not in STRIPPED_ENV}


@fail_closed(PROVIDER, "probe event")
def parse_event(
    event: object, *, source: str, observed_at: datetime, now: datetime, max_age_seconds: float
) -> ProviderReport:
    """Normalize one `rate_limit_event` object."""
    ev = obj(event, "event")
    if ev.get("type") != "rate_limit_event":
        raise ParseError("event.type: not rate_limit_event")
    info = obj(req(ev, "rate_limit_info", "event"), "event.rate_limit_info")
    path = "event.rate_limit_info.unifiedWindows"
    unified = obj(req(info, "unifiedWindows", "event.rate_limit_info"), path)
    windows = []
    for name, value in sorted(unified.items()):
        wpath = f"{path}.{name}"
        w = obj(value, wpath)
        utilization = number(req(w, "utilization", wpath), f"{wpath}.utilization")
        if not 0 <= utilization <= 1:
            raise ParseError(f"{wpath}.utilization: outside 0-1")
        windows.append(
            Window(
                name=name,
                used_percent=round(utilization * 100, 4),
                resets_at=epoch_seconds(req(w, "resetsAt", wpath), f"{wpath}.resetsAt"),
                source=source,
                observed_at=observed_at,
                window_minutes=KNOWN_MINUTES.get(name),
            )
        )
    ipath = "event.rate_limit_info"
    details: dict[str, str | int | bool | None] = {
        "rate_limit_status": optional(info, "status", ipath, string),
        "overage_status": optional(info, "overageStatus", ipath, string),
        "overage_enabled": optional(info, "overageEnabled", ipath, boolean),
        "is_using_overage": optional(info, "isUsingOverage", ipath, boolean),
        "overage_disabled_reason": optional(info, "overageDisabledReason", ipath, string),
    }
    if not windows:
        return unknown(PROVIDER, source, "rate_limit_event has no windows")
    report = ProviderReport(
        provider=PROVIDER,
        status=Status.OK,
        source=source,
        observed_at=observed_at,
        windows=tuple(windows),
        details=details,
    )
    return finalize(report, now, max_age_seconds)


@fail_closed(PROVIDER, SOURCE, pair=True)
def parse_stream(stdout: bytes, *, now: datetime, max_age_seconds: float) -> tuple[ProviderReport, dict | None]:
    """Parse a complete probe stream. Returns the report and the event it came from (for caching)."""
    messages = []
    for i, line in enumerate(stdout.splitlines(), 1):
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return unknown(PROVIDER, SOURCE, f"probe output line {i} is not JSON"), None
        if not isinstance(msg, dict):
            return unknown(PROVIDER, SOURCE, f"probe output line {i} is not an object"), None
        messages.append(msg)
    if not messages or messages[-1].get("type") != "result":
        return unknown(PROVIDER, SOURCE, f"probe output does not end with a result; {HINT}"), None
    for msg in messages:
        if msg.get("type") == "result" and msg.get("is_error") is not False:
            return unknown(PROVIDER, SOURCE, f"probe result is an error; {HINT}"), None
    events = [m for m in messages if m.get("type") == "rate_limit_event"]
    if not events:
        return unknown(PROVIDER, SOURCE, "probe output has no rate_limit_event"), None
    report = parse_event(events[-1], source=SOURCE, observed_at=now, now=now, max_age_seconds=max_age_seconds)
    return report, (events[-1] if report.status is not Status.UNKNOWN else None)


def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> tuple[ProviderReport, dict | None]:
    """Only a clean exit with a complete stream counts. Reasons carry the exit code, never Claude's output."""
    if run.error:
        return unknown(PROVIDER, SOURCE, f"claude probe {run.error}; {HINT}"), None
    if run.returncode != 0:
        return unknown(PROVIDER, SOURCE, f"claude probe exited {run.returncode}; {HINT}"), None
    return parse_stream(run.stdout, now=now, max_age_seconds=max_age_seconds)


# --- state: cached reading, attempt record, lock -----------------------------------------------------------


@dataclass(frozen=True)
class CachedReading:
    observed_at: datetime
    event: dict


def _not_future(t: datetime, now: datetime) -> bool:
    return (t - now).total_seconds() <= CLOCK_SKEW_SECONDS


def load_cache(path: Path, now: datetime) -> CachedReading | None:
    """The cached probe event, fully validated; anything unreadable, malformed or from the future is absent."""
    try:
        data = json.loads(read_regular_file(path))
        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is not int or version != CACHE_VERSION:
            return None
        observed = epoch_seconds(data.get("observed_at"), "cache.observed_at")
        event = obj(data.get("event"), "cache.event")
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if event.get("type") != "rate_limit_event" or not _not_future(observed, now):
        return None
    return CachedReading(observed, event)


def _write_json(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_cache(path: Path, event: dict, observed_at: datetime) -> None:
    with contextlib.suppress(OSError):  # the attempt record already limits spend; the reading is still returned
        _write_json(path, {"version": CACHE_VERSION, "observed_at": int(observed_at.timestamp()), "event": event})


def _last_attempt(path: Path, now: datetime) -> datetime | None:
    try:
        data = json.loads(read_regular_file(path))
        attempted = epoch_seconds(data.get("attempted_at"), "attempt") if isinstance(data, dict) else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return attempted if attempted is not None and _not_future(attempted, now) else None


def _veto(known: list[ProviderReport], now: datetime) -> str | None:
    """Why a probe could draw purchased credits right now, from the last known readings (any freshness)."""
    for report in known:
        for w in report.windows:
            if w.used_percent >= 100 and w.resets_at is not None and w.resets_at > now:
                return f"{w.name} was at 100% (until {w.resets_at:%Y-%m-%d %H:%M}Z)"
        resets = [w.resets_at for w in report.windows if w.resets_at is not None]
        if report.details.get("is_using_overage") is True and (not resets or min(resets) > now):
            return "overage was in use at the last reading"
    return None


def read(
    *,
    binary: str | None,
    model: str,
    timeout: float,
    state_file: Path,
    min_interval_seconds: float,
    now: datetime,
    max_age_seconds: float,
    known: list[ProviderReport] = (),
    allow_run: bool = True,
    force: bool = False,
    run: Runner | None = None,
    clock=None,
) -> ProviderReport:
    """Return the probe's view: a fresh probe when allowed and safe, else the validated cached reading.

    `known` holds the other readings (status line file) for the billing veto. `clock` gives the time after the
    probe returns (defaults to `now`).
    """
    cached = load_cache(state_file, now)
    cached_report = (
        parse_event(
            cached.event,
            source=CACHE_SOURCE,
            observed_at=cached.observed_at,
            now=now,
            max_age_seconds=max_age_seconds,
        )
        if cached
        else None
    )

    def without_probe(why: str) -> ProviderReport:
        if cached_report is None or cached_report.status is Status.UNKNOWN:
            return unknown(PROVIDER, SOURCE, f"no probe reading: {why}")
        if cached_report.status is Status.OK:
            return cached_report
        return replace(cached_report, reason=f"{cached_report.reason}; probe skipped: {why}")

    if cached_report is not None and cached_report.status is Status.OK and not force:
        return cached_report
    if not (allow_run or force):
        return without_probe("not needed while the status line file is fresh")
    veto = _veto([*known, *([cached_report] if cached_report else [])], now)
    if veto:
        return without_probe(f"{veto}; a probe could draw purchased usage credits")
    if binary is None:
        return without_probe("claude binary not found; install Claude Code or set [claude] binary")

    lock_path = state_file.with_name(state_file.name + ".lock")
    attempt_path = state_file.with_name(state_file.name + ".attempt")
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        return without_probe(f"cannot use the probe state directory ({e.strerror})")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return without_probe("another probe is running")
        cooldown = FORCE_FLOOR_SECONDS if force else min_interval_seconds
        last = _last_attempt(attempt_path, now)
        if last is not None and (now - last).total_seconds() < cooldown:
            return without_probe(f"last attempt at {last:%H:%M:%S}Z is within the {int(cooldown)}s cooldown")
        try:
            _write_json(attempt_path, {"attempted_at": int(now.timestamp())})
        except OSError as e:
            return without_probe(f"cannot record the probe attempt ({e.strerror})")
        result = (run or run_command)(
            probe_argv(binary, model), timeout, cwd=tempfile.gettempdir(), env=probe_env(dict(os.environ))
        )
        after = clock() if clock else now
        report, event = parse_run(result, now=after, max_age_seconds=max_age_seconds)
        if event is not None:
            save_cache(state_file, event, after)
            return report
        if cached_report is None or cached_report.status is Status.UNKNOWN:
            return report
        return replace(cached_report, reason=f"{cached_report.reason}; new probe failed: {report.reason}")
    finally:
        os.close(lock)  # releases the flock
