"""Claude probe (opt-in): run a one-turn headless Claude Code request and read its rate-limit event.

Some Claude Code front ends (desktop app, SDK harnesses) never run the status line command, so the status line
file goes stale. With `[claude] probe = true`, quota-router runs Claude Code itself:

    claude -p --model haiku --output-format stream-json --verbose --max-turns 1 --tools "" ... -- hi

Claude Code prints a `rate_limit_event` whose `rate_limit_info.unifiedWindows.<five_hour|seven_day>` carry
`utilization` (0-1) and `resetsAt` (Unix seconds). This goes through the official CLI under the user's own
login (no credentials are read or forwarded), but each run spends a little Claude quota, so the reading is
cached in a state file and reused while it is newer than `probe_min_interval_seconds`.

Assumptions (from Claude Code 2.1.326 stream-json output on 2026-12-10), enforced so changes show as unknown:
- the last `rate_limit_event` in the stream wins; a `result` line with `is_error: true` fails the probe;
- every `unifiedWindows` entry needs `utilization` in [0, 1] and an integer `resetsAt`;
- `status`, `overageStatus`, `overageEnabled`, `isUsingOverage` and `overageDisabledReason` are optional and
  reported as typed details when present.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..model import ProviderReport, Status, Window, apply_freshness, unknown
from ._proc import Runner, RunResult, run_command
from ._validate import ParseError, boolean, epoch_seconds, number, obj, optional, req, string

PROVIDER = "claude"
SOURCE = "claude -p rate_limit_event"
CACHE_SOURCE = "claude probe cache"
KNOWN_MINUTES = {"five_hour": 300, "seven_day": 10080}
CACHE_VERSION = 1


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


def parse_event(
    event: object, *, source: str, observed_at: datetime, now: datetime, max_age_seconds: float
) -> ProviderReport:
    """Normalize one `rate_limit_event` object."""
    try:
        info = obj(req(obj(event, "event"), "rate_limit_info", "event"), "event.rate_limit_info")
        path = "event.rate_limit_info.unifiedWindows"
        unified = obj(req(info, "unifiedWindows", "event.rate_limit_info"), path)
        windows = []
        for name, value in sorted(unified.items()):
            wpath = f"{path}.{name}"
            w = obj(value, wpath)
            utilization = number(req(w, "utilization", wpath), f"{wpath}.utilization")
            if not 0 <= utilization <= 1:
                raise ParseError(f"{wpath}.utilization: {utilization} outside 0-1")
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
    except ParseError as e:
        return unknown(PROVIDER, source, str(e))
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
    return apply_freshness(report, now, max_age_seconds)


def parse_stream(stdout: bytes, *, now: datetime, max_age_seconds: float) -> tuple[ProviderReport, dict | None]:
    """Parse the probe's stream-json output. Returns the report and the event it came from (for caching)."""
    event = None
    for i, line in enumerate(stdout.splitlines(), 1):
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            return unknown(PROVIDER, SOURCE, f"probe output line {i} is not JSON"), None
        if not isinstance(msg, dict):
            return unknown(PROVIDER, SOURCE, f"probe output line {i} is not an object"), None
        if msg.get("type") == "result" and msg.get("is_error") is not False:
            return unknown(PROVIDER, SOURCE, f"probe result is an error ({msg.get('subtype')})"), None
        if msg.get("type") == "rate_limit_event":
            event = msg
    if event is None:
        return unknown(PROVIDER, SOURCE, "probe output has no rate_limit_event"), None
    report = parse_event(event, source=SOURCE, observed_at=now, now=now, max_age_seconds=max_age_seconds)
    return report, (event if report.status is not Status.UNKNOWN else None)


def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> tuple[ProviderReport, dict | None]:
    if run.error:
        return unknown(PROVIDER, SOURCE, f"claude probe: {run.error}"), None
    if run.returncode != 0:
        tail = run.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        hint = f": {tail[0][:200]}" if tail else ""
        return unknown(PROVIDER, SOURCE, f"claude probe exited {run.returncode}{hint}"), None
    return parse_stream(run.stdout, now=now, max_age_seconds=max_age_seconds)


@dataclass(frozen=True)
class CachedReading:
    observed_at: datetime
    event: dict


def load_cache(path: Path) -> CachedReading | None:
    """Read the cached probe event. An unreadable or malformed cache counts as absent."""
    try:
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
            return None
        observed = epoch_seconds(data.get("observed_at"), "cache.observed_at")
        event = obj(data.get("event"), "cache.event")
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return CachedReading(observed, event)


def save_cache(path: Path, event: dict, observed_at: datetime) -> None:
    payload = {"version": CACHE_VERSION, "observed_at": int(observed_at.timestamp()), "event": event}
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # caching is an optimisation; the reading itself is still returned


def read(
    *,
    binary: str | None,
    model: str,
    timeout: float,
    state_file: Path,
    min_interval_seconds: float,
    now: datetime,
    max_age_seconds: float,
    allow_run: bool = True,
    force: bool = False,
    run: Runner | None = None,
) -> ProviderReport:
    """Return the cached probe reading while it is fresh enough, else run a new probe (when allowed)."""
    cached = load_cache(state_file)

    def from_cache() -> ProviderReport:
        assert cached is not None
        return parse_event(
            cached.event,
            source=CACHE_SOURCE,
            observed_at=cached.observed_at,
            now=now,
            max_age_seconds=max_age_seconds,
        )

    if cached and not force and (now - cached.observed_at).total_seconds() < min_interval_seconds:
        return from_cache()
    if not (allow_run or force):
        return from_cache() if cached else unknown(PROVIDER, SOURCE, "no probe reading cached")
    if binary is None:
        failure = "claude binary not found; install Claude Code or set [claude] binary"
    else:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}  # allow running inside Claude Code
        result = (run or run_command)(probe_argv(binary, model), timeout, cwd=tempfile.gettempdir(), env=env)
        report, event = parse_run(result, now=now, max_age_seconds=max_age_seconds)
        if event is not None:
            save_cache(state_file, event, now)
            return report
        failure = report.reason or "probe failed"
    if cached:
        old = from_cache()
        if old.status is Status.OK:
            return old
        return ProviderReport(
            provider=PROVIDER,
            status=old.status,
            source=old.source,
            reason=f"{old.reason}; new probe failed: {failure}",
            observed_at=old.observed_at,
            windows=old.windows,
            details=old.details,
        )
    return unknown(PROVIDER, SOURCE, failure)
