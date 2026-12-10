"""Claude sensor: reads the rate limits that Claude Code hands to its status line command.

Claude Code passes `rate_limits` (five_hour / seven_day windows with `used_percentage` and `resets_at`) to the
status line command on every refresh. A status line snippet (contrib/claude-statusline-snippet.sh) saves them to
a JSON file; this sensor only reads that file. It never calls an Anthropic endpoint and never touches Claude.ai
credentials.

File shape (extra keys are ignored):

    {"five_hour": {"used_percentage": 42, "resets_at": 1796459400, "source_at": 1796459123},
     "seven_day": {"used_percentage": 65, "resets_at": 1796778000, "source_at": 1796450000},
     "updated": 1796459123}       # when the status line last wrote the file (informational)

Keys other than five_hour and seven_day count as windows only when they hold `used_percentage`.
Every window must carry its own `source_at` (the time of the API reply it came from). A window without one is
unverified and the whole reading is unknown; the file-wide `updated` and `source_at` are ignored.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from ..model import ProviderReport, Status, Window, finalize, unknown
from ._proc import read_regular_file
from ._validate import ParseError, epoch_seconds, fail_closed, obj, optional, percent, req

PROVIDER = "claude"
KNOWN_MINUTES = {"five_hour": 300, "seven_day": 10080}
REQUIRED_WINDOWS = ("five_hour", "seven_day")
_META_KEYS = {"updated", "source_at"}
SNIPPET_HINT = "add contrib/claude-statusline-snippet.sh to your Claude Code status line"


@fail_closed(PROVIDER, "status line file")
def parse_rate_limits_file(raw: bytes, *, source: str, now: datetime, max_age_seconds: float) -> ProviderReport:
    try:
        data = obj(json.loads(raw), "file")
    except (ValueError, UnicodeDecodeError) as e:
        return unknown(PROVIDER, source, f"not valid JSON ({type(e).__name__})")
    windows = []
    for name, value in sorted(data.items()):
        if name in _META_KEYS:
            continue
        # Known windows are validated strictly; other objects are windows only if they look like one,
        # so a new Claude Code window is picked up and an unrelated extra key is ignored.
        if name not in KNOWN_MINUTES and not (isinstance(value, dict) and "used_percentage" in value):
            continue
        path = f"file.{name}"
        value = obj(value, path)
        if not value.get("source_at"):
            # Only a per-window observation time proves when THIS window was read. A file-wide `updated` or
            # `source_at` moves on every refresh, even one that carried only the other window.
            raise ParseError(f"{path}.source_at: missing, so the observation time is unverified; {SNIPPET_HINT}")
        windows.append(
            Window(
                name=name,
                used_percent=percent(req(value, "used_percentage", path), f"{path}.used_percentage"),
                resets_at=optional(value, "resets_at", path, epoch_seconds),
                source=source,
                observed_at=epoch_seconds(value["source_at"], f"{path}.source_at"),
                window_minutes=KNOWN_MINUTES.get(name),
            )
        )
    if not windows:
        return unknown(PROVIDER, source, "file has no rate-limit windows")
    report = ProviderReport(
        provider=PROVIDER,
        status=Status.OK,
        source=source,
        observed_at=min(w.observed_at for w in windows),
        windows=tuple(windows),
    )
    return finalize(report, now, max_age_seconds)


def read(path: Path, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    source = f"file:{path}"
    try:
        raw = read_regular_file(path)
    except FileNotFoundError:
        return unknown(PROVIDER, source, f"{path} not found; {SNIPPET_HINT}")
    except OSError as e:
        return unknown(PROVIDER, source, f"cannot read the status line file ({e.strerror or e})")
    return parse_rate_limits_file(raw, source=source, now=now, max_age_seconds=max_age_seconds)


# Billing signals from the probe. Booleans are OR-ed across fresh sources so a veto is never dropped.
_OR_FLAGS = ("is_using_overage", "overage_enabled")
_TEXT_FLAGS = ("rate_limit_status", "overage_status", "overage_disabled_reason")


def _merge_details(reports: list[ProviderReport]) -> dict[str, str | int | bool | None]:
    newest_first = sorted(reports, key=lambda r: r.observed_at or datetime.min.replace(tzinfo=UTC), reverse=True)
    details: dict[str, str | int | bool | None] = {}
    for key in _OR_FLAGS:
        values = [r.details[key] for r in newest_first if r.details.get(key) is not None]
        if values:
            details[key] = any(values)
    for key in _TEXT_FLAGS:
        values = [r.details[key] for r in newest_first if r.details.get(key) is not None]
        if values:
            details[key] = values[0]
    return details


def select(reports: list[ProviderReport], now: datetime, max_age_seconds: float) -> ProviderReport:
    """Combine the Claude sources (status line file, probe) into one fail-closed report.

    - Each window comes from the fresh observation with the HIGHEST usage (a 100% reading is never hidden by
      a lower one from another source; a reset makes the old reading stale, so it can't linger).
    - Billing flags are merged from every fresh source (booleans OR-ed).
    - ok only when both five_hour and seven_day are covered by fresh readings; otherwise stale, listing the
      missing windows and every source's reason. With no fresh window at all: the freshest stale reading, or
      unknown.
    """
    checked = [finalize(r, now, max_age_seconds) for r in reports]
    fresh = [r for r in checked if r.status is Status.OK]
    reasons = [f"[{r.source}] {r.reason}" for r in checked if r.status is not Status.OK and r.reason]
    chosen: dict[str, Window] = {}
    for r in fresh:
        for w in r.windows:
            current = chosen.get(w.name)
            if current is None or (w.used_percent, w.observed_at) > (current.used_percent, current.observed_at):
                chosen[w.name] = w
    if chosen:
        windows = tuple(chosen[name] for name in sorted(chosen))
        missing = [name for name in REQUIRED_WINDOWS if name not in chosen]
        sources = sorted({w.source for w in windows})
        report = ProviderReport(
            provider=PROVIDER,
            status=Status.STALE if missing else Status.OK,
            source=" + ".join(sources),
            reason="; ".join([f"no fresh {', '.join(missing)} window", *reasons]) if missing else None,
            observed_at=min(w.observed_at for w in windows),
            windows=windows,
            details=_merge_details(fresh),
        )
        return report
    stale = [r for r in checked if r.status is Status.STALE]
    if not stale:
        return unknown(PROVIDER, " + ".join(r.source for r in checked), "; ".join(reasons) or "no reading")
    best = max(stale, key=lambda r: r.observed_at or datetime.min.replace(tzinfo=UTC))
    return ProviderReport(
        provider=PROVIDER,
        status=Status.STALE,
        source=best.source,
        reason="; ".join(reasons),
        observed_at=best.observed_at,
        windows=best.windows,
        details=best.details,
    )
