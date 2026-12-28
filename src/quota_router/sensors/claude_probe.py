"""Claude sensor: run a one-turn headless Claude Code request and read its rate-limit event.

With `[claude] probe` enabled (the default), quota-router runs Claude Code itself:

    claude -p --model haiku --output-format stream-json --verbose --max-turns 1 --tools "" ... -- hi

Claude Code prints a `rate_limit_event` whose `rate_limit_info.unifiedWindows.<five_hour|seven_day>` carry
`utilization` (0-1) and `resetsAt` (Unix seconds). Each run spends a little Claude quota, so it is guarded:

- Billing: the probe's environment is built from an allowlist (ENV_ALLOWLIST) of non-credential variables, so
  the CLI uses its own stored sign-in. No token, API key, base URL or Bedrock / Vertex / Foundry setting
  reaches the probe.
- Veto: no probe while the last known reading has a window at 100% or reports overage in use and the relevant
  reset hasn't passed, since a request then would be billed as extra usage.
- Rate: the decision is made inside a non-blocking `fcntl` lock: the cache and its billing state and the
  attempt record are re-read there, the attempt is recorded before launch, and the next attempt waits
  `probe_min_interval_seconds` (`--refresh`: FORCE_FLOOR_SECONDS). A held lock, an unreadable or future attempt
  record, or an attempt that can't be recorded means no probe. A sign-in failure is added to the attempt record
  (as a fixed code with the environment fingerprint) so calls skipped by the cooldown can still name it.

Assumptions (from Claude Code 2.1.326 stream-json output on 2026-12-10), enforced so changes show as unknown:
- every stdout line is a JSON object; the stream ends with a `result` whose `is_error` is false;
- every `rate_limit_event` is validated (one malformed event makes the stream unknown) and the last one wins;
  every `unifiedWindows` entry needs `utilization` in [0, 1] and an integer `resetsAt`;
- `status`, `overageStatus`, `overageEnabled`, `isUsingOverage` and `overageDisabledReason` are optional and
  reported as typed details when present.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..model import CLOCK_SKEW_SECONDS, ProviderReport, Status, Window, finalize, unknown
from ._proc import Runner, RunResult, read_regular_file, run_command, write_private_file
from ._validate import ParseError, boolean, epoch_seconds, fail_closed, loads, number, obj, optional, req, string

PROVIDER = "claude"
SOURCE = "claude -p rate_limit_event"
CACHE_SOURCE = "claude probe cache"
KNOWN_MINUTES = {"five_hour": 300, "seven_day": 10080}
CACHE_VERSION = 2
FORCE_FLOOR_SECONDS = 60
HINT = "run `claude -p hi` to see details"
SIGNIN_REASON = "Claude sign-in expired or missing; run `claude auth login`"
# Fixed failure codes kept in the attempt record, and the reasons they stand for.
FAILURE_REASONS = {"signin": SIGNIN_REASON}
ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TERM",
    "TMPDIR",
    "CLAUDE_CONFIG_DIR",
)
ENV_PREFIXES = ("LC_", "XDG_")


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


def probe_env(environ) -> dict[str, str]:
    """Only allowlisted variables; others' values are never even read."""
    env = {k: environ[k] for k in list(environ) if k in ENV_ALLOWLIST or k.startswith(ENV_PREFIXES)}
    if env.get("CLAUDE_CONFIG_DIR") == "":
        del env["CLAUDE_CONFIG_DIR"]
    return env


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
    for i, (name, value) in enumerate(sorted(unified.items())):
        wpath = f"{path}.{name}" if name in KNOWN_MINUTES else f"{path}[{i}]"  # never a vendor-chosen key
        w = obj(value, wpath)
        utilization = number(req(w, "utilization", wpath), f"{wpath}.utilization")
        if not 0 <= utilization <= 1:
            raise ParseError(f"{wpath}.utilization: outside 0-1")
        windows.append(
            Window(
                name=name,
                used_percent=utilization * 100,  # vendor precision; displays round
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
    missing = [name for name in KNOWN_MINUTES if name not in unified]
    report = ProviderReport(
        provider=PROVIDER,
        status=Status.STALE if missing else Status.OK,
        source=source,
        reason=f"no fresh {', '.join(missing)} window" if missing else None,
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
            msg = loads(line)
        except ParseError:
            return unknown(PROVIDER, SOURCE, f"probe output line {i} is not JSON or repeats a key"), None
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
    # Every event is validated on its own first: one malformed or empty event makes the whole stream unknown.
    for i, e in enumerate(events):
        checked = parse_event(e, source=SOURCE, observed_at=now, now=now, max_age_seconds=max_age_seconds)
        if checked.status is Status.UNKNOWN:
            return replace(checked, reason=f"rate_limit_event {i}: {checked.reason}"), None
    event = events[-1]  # the last valid event decides the windows
    # Overage reported by ANY event in the stream is kept: a later partial event can't clear it.
    overage = [
        boolean(e["rate_limit_info"]["isUsingOverage"], "event.rate_limit_info.isUsingOverage")
        for e in events
        if isinstance(e.get("rate_limit_info"), dict) and e["rate_limit_info"].get("isUsingOverage") is not None
    ]
    if any(overage):
        event = {
            **event,
            "rate_limit_info": {
                **obj(event.get("rate_limit_info"), "event.rate_limit_info"),
                "isUsingOverage": True,
            },
        }
    report = parse_event(event, source=SOURCE, observed_at=now, now=now, max_age_seconds=max_age_seconds)
    return report, (event if report.status is not Status.UNKNOWN else None)


def signin_failed(stdout: bytes) -> bool:
    """True only for a well-formed stream that ends in an error result and has an `assistant` message whose
    structured `error` code is exactly `authentication_failed`. No vendor text is read."""
    messages = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            msg = loads(line)
        except ParseError:
            return False
        if not isinstance(msg, dict):
            return False
        messages.append(msg)
    if not messages or messages[-1].get("type") != "result" or messages[-1].get("is_error") is not True:
        return False
    return any(m.get("type") == "assistant" and m.get("error") == "authentication_failed" for m in messages)


def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> tuple[ProviderReport, dict | None]:
    """Only a clean exit with a complete stream counts. Reasons carry the exit code, never Claude's output."""
    if run.error:
        return unknown(PROVIDER, SOURCE, f"claude probe {run.error}; {HINT}"), None
    if signin_failed(run.stdout):
        return unknown(PROVIDER, SOURCE, SIGNIN_REASON), None
    if run.returncode != 0:
        return unknown(PROVIDER, SOURCE, f"claude probe exited {run.returncode}; {HINT}"), None
    return parse_stream(run.stdout, now=now, max_age_seconds=max_age_seconds)


def normalized_event(event: dict) -> dict:
    """The fields of a validated rate_limit_event that quota-router reads, and nothing else (no ids)."""
    info = event["rate_limit_info"]
    keep = ("status", "overageStatus", "overageEnabled", "isUsingOverage", "overageDisabledReason")
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "unifiedWindows": {
                name: {"utilization": w["utilization"], "resetsAt": w["resetsAt"]}
                for name, w in info["unifiedWindows"].items()
            },
            **{k: info[k] for k in keep if info.get(k) is not None},
        },
    }


# --- state: cached reading, attempt record, lock -----------------------------------------------------------


@dataclass(frozen=True)
class CachedReading:
    observed_at: datetime
    event: dict
    fingerprint: str


def _fingerprint(env: dict[str, str]) -> str:
    # JSON null distinguishes unset from an empty HOME. The probe treats an empty CLAUDE_CONFIG_DIR as unset.
    values = (env.get("CLAUDE_CONFIG_DIR"), env.get("HOME"))
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _clock() -> datetime:
    return datetime.now(UTC)


def _not_future(t: datetime, now: datetime) -> bool:
    return (t - now).total_seconds() <= CLOCK_SKEW_SECONDS


def load_cache(path: Path, now: datetime) -> CachedReading | None:
    """The cached probe event, fully validated; anything unreadable, malformed or from the future is absent."""
    try:
        data = loads(read_regular_file(path))
        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is not int or version != CACHE_VERSION:
            return None
        fingerprint = string(req(data, "fingerprint", "cache"), "cache.fingerprint")
        observed = epoch_seconds(data.get("observed_at"), "cache.observed_at")
        event = obj(data.get("event"), "cache.event")
    except OSError, ValueError:
        return None
    if event.get("type") != "rate_limit_event" or not _not_future(observed, now):
        return None
    return CachedReading(observed, event, fingerprint)


def _write_json(path: Path, payload: dict) -> None:
    write_private_file(path, (json.dumps(payload) + "\n").encode())


def save_cache(path: Path, event: dict, observed_at: datetime, fingerprint: str) -> None:
    payload = {
        "version": CACHE_VERSION,
        "fingerprint": fingerprint,
        "observed_at": int(observed_at.timestamp()),
        "event": normalized_event(event),
    }
    with contextlib.suppress(OSError):  # the old file is already invalidated; the caller still has the reading
        _write_json(path, payload)


def _last_attempt(path: Path, now: datetime, fingerprint: str) -> tuple[datetime | None, str | None, str | None]:
    """(time of the last attempt, None, its recorded failure reason or None) or (None, why the record can't
    establish the cooldown, None). A failure code that is missing, unknown or from another environment is None."""
    try:
        raw = read_regular_file(path)
    except FileNotFoundError:
        return None, None, None
    except OSError:
        return None, "the attempt record can't be read", None
    try:
        data = obj(loads(raw), "attempt")
        value = data.get("attempted_at")
        attempted = epoch_seconds(value, "attempt.attempted_at")
    except ValueError:
        return None, "the attempt record is malformed", None
    if not _not_future(attempted, now):
        return None, "the attempt record is in the future", None
    if type(value) is int:
        # The old writer discarded the fraction, so the attempt may have been at the end of this second.
        attempted += timedelta(seconds=1)
    code = data.get("failure")
    failure = FAILURE_REASONS.get(code) if type(code) is str and data.get("fingerprint") == fingerprint else None
    return attempted, None, failure


def _veto(report: ProviderReport, now: datetime) -> str | None:
    """Why a probe would be billed as extra usage, even if the last reading is stale."""
    exhausted = [w for w in report.windows if w.used_percent >= 100 and w.resets_at is not None]
    for w in exhausted:
        if w.resets_at > now:
            label = w.name if w.name in KNOWN_MINUTES else "a window"
            return f"{label} was at 100% (until {w.resets_at:%Y-%m-%d %H:%M}Z)"
    if report.details.get("is_using_overage") is True:
        # Overage applies until the last exhausted window resets, or the last reported window if none is at 100%.
        resets = [w.resets_at for w in exhausted or report.windows if w.resets_at is not None]
        if not resets or max(resets) > now:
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
    force: bool = False,
    run: Runner | None = None,
) -> ProviderReport:
    """Return a fresh probe when allowed and safe, else the validated cached reading."""

    env = probe_env(os.environ)
    fingerprint = _fingerprint(env)

    def cached_view(cached: CachedReading | None, at: datetime) -> ProviderReport:
        if cached is None:
            return unknown(PROVIDER, CACHE_SOURCE, "no cached probe reading")
        if cached.fingerprint != fingerprint:
            return unknown(PROVIDER, CACHE_SOURCE, "cached probe reading is for a different Claude environment")
        return parse_event(
            cached.event,
            source=CACHE_SOURCE,
            observed_at=cached.observed_at,
            now=at,
            max_age_seconds=max_age_seconds,
        )

    def without_probe(cached_report: ProviderReport, why: str) -> ProviderReport:
        if cached_report.status is Status.UNKNOWN:
            return unknown(PROVIDER, SOURCE, f"{cached_report.reason}; probe skipped: {why}")
        if cached_report.status is Status.OK:
            return cached_report
        return replace(cached_report, reason=f"{cached_report.reason}; probe skipped: {why}")

    cached_report = cached_view(load_cache(state_file, now), now)
    if cached_report.status is Status.OK and not force:
        return cached_report
    if binary is None:
        return without_probe(cached_report, "claude binary not found; install Claude Code or set [claude] binary")

    lock_path = state_file.with_name(state_file.name + ".lock")
    attempt_path = state_file.with_name(state_file.name + ".attempt")
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NONBLOCK, 0o600)
    except OSError as e:
        return without_probe(cached_report, f"cannot use the probe state directory ({e.strerror})")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return without_probe(cached_report, "another probe is running")
        # Everything that decides whether to spend is re-read under the lock: another process may have probed.
        checked_at = _clock()
        cached = load_cache(state_file, checked_at)
        cached_report = cached_view(cached, checked_at)
        if cached_report.status is Status.OK and not force:
            return cached_report
        veto = _veto(cached_report, checked_at)
        if veto:
            return without_probe(cached_report, f"{veto}; a probe would be billed as extra usage")
        last, problem, failure = _last_attempt(attempt_path, checked_at, fingerprint)
        if problem:
            return without_probe(cached_report, f"{problem}; delete {attempt_path.name} to allow probing")
        cooldown = FORCE_FLOOR_SECONDS if force else min_interval_seconds
        if last is not None and (checked_at - last).total_seconds() < cooldown:
            why = f"last attempt at {last:%H:%M:%S}Z is within the {cooldown:g}s cooldown"
            return without_probe(cached_report, f"{why}; last probe failed: {failure}" if failure else why)
        argv = probe_argv(binary, model)
        cwd = tempfile.gettempdir()
        # Invalidate before launching, while the lock is held. A new reading might supersede the old
        # one when the filesystem can no longer publish it.
        try:
            state_file.unlink(missing_ok=True)
        except OSError as e:
            return without_probe(cached_report, f"cannot invalidate the prior probe reading ({e.strerror})")
        try:
            _write_json(attempt_path, {"attempted_at": checked_at.timestamp()})
        except OSError as e:
            if cached is not None and cached_report.status is not Status.UNKNOWN:
                save_cache(state_file, cached.event, cached.observed_at, fingerprint)
            return without_probe(cached_report, f"cannot record the probe attempt ({e.strerror})")
        result = (run or run_command)(argv, timeout, cwd=cwd, env=env)
        report, event = parse_run(result, now=checked_at, max_age_seconds=max_age_seconds)
        codes = [code for code, reason in FAILURE_REASONS.items() if report.reason == reason]
        if codes:  # same attempt time; if this write fails, the plain record still holds the cooldown
            with contextlib.suppress(OSError):
                attempt = {"attempted_at": checked_at.timestamp(), "failure": codes[0], "fingerprint": fingerprint}
                _write_json(attempt_path, attempt)
        if event is not None:
            save_cache(state_file, event, checked_at, fingerprint)
            return report
        if cached is None or cached_report.status is Status.UNKNOWN:
            return report
        save_cache(state_file, cached.event, cached.observed_at, fingerprint)
        if cached_report.status is Status.OK:
            return cached_report
        return replace(cached_report, reason=f"{cached_report.reason}; new probe failed: {report.reason}")
    finally:
        os.close(lock)  # releases the flock
