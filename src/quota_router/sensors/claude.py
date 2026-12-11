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

from datetime import UTC, datetime
from pathlib import Path

from ..model import CLOCK_SKEW_SECONDS, ProviderReport, Status, Window, finalize, unknown
from ._proc import read_regular_file
from ._validate import ParseError, epoch_seconds, fail_closed, loads, obj, optional, percent, req

PROVIDER = "claude"
KNOWN_MINUTES = {"five_hour": 300, "seven_day": 10080}
REQUIRED_WINDOWS = ("five_hour", "seven_day")
_META_KEYS = {"updated", "source_at"}
SNIPPET_HINT = "add contrib/claude-statusline-snippet.sh to your Claude Code status line"


@fail_closed(PROVIDER, "status line file")
def parse_rate_limits_file(raw: bytes, *, source: str, now: datetime, max_age_seconds: float) -> ProviderReport:
    data = obj(loads(raw), "file")
    windows = []
    for i, (name, value) in enumerate(sorted(data.items())):
        if name in _META_KEYS:
            continue
        # Known windows are validated strictly; other objects are windows only if they look like one,
        # so a new Claude Code window is picked up and an unrelated extra key is ignored.
        if name not in KNOWN_MINUTES and not (isinstance(value, dict) and "used_percentage" in value):
            continue
        path = f"file.{name}" if name in KNOWN_MINUTES else f"file.window[{i}]"  # never a vendor-chosen key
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


# Billing signals from the probe.
_TEXT_FLAGS = ("rate_limit_status", "overage_status", "overage_disabled_reason")
_EPOCH = datetime.min.replace(tzinfo=UTC)


def _window_fresh(w: Window, now: datetime, max_age_seconds: float) -> bool:
    age = (now - w.observed_at).total_seconds()
    return -CLOCK_SKEW_SECONDS <= age <= max_age_seconds and (w.resets_at is None or w.resets_at > now)


def _window_veto(w: Window, now: datetime) -> bool:
    """A window at 100% stays exhausted until its reset, however old the reading."""
    return w.used_percent >= 100 and w.resets_at is not None and w.resets_at > now


def overage_live(r: ProviderReport, now: datetime) -> bool:
    """Overage reported in use still applies until the limit that caused it resets: the reading's exhausted
    (100%) windows if it has any, else all of its windows. With no reset time at all it stays live."""
    if r.details.get("is_using_overage") is not True:
        return False
    exhausted = [w.resets_at for w in r.windows if w.used_percent >= 100 and w.resets_at is not None]
    resets = exhausted or [w.resets_at for w in r.windows if w.resets_at is not None]
    return not resets or max(resets) > now


def _lapsed_extra_windows(
    usable: list[ProviderReport], chosen: dict[str, Window], now: datetime, max_age: float
) -> int:
    """Extra windows (not five_hour or seven_day, which `missing` covers) read within max_age whose reset has
    passed, with no fresh reading of the same window. The reading predates the reset, so what the window holds
    now is unknown until a new reading arrives; the merge must not drop it into an ok result. Older windows are
    left out: their source is stale anyway, and a status line file that is no longer written would otherwise
    keep the probe from ever being ok."""
    names = {
        w.name
        for r in usable
        for w in r.windows
        if w.name not in chosen
        and w.name not in REQUIRED_WINDOWS
        and w.resets_at is not None
        and w.resets_at <= now
        and (now - w.observed_at).total_seconds() <= max_age
    }
    return len(names)


def _merge_details(fresh: list[ProviderReport], usable: list[ProviderReport], now: datetime) -> dict:
    details: dict[str, str | int | bool | None] = {}
    # is_using_overage: the newest relevant reading wins (ties go to true); a true reading stays relevant
    # until its reset passes even when it is no longer fresh.
    candidates = [r for r in usable if r in fresh or overage_live(r, now)]
    candidates = [r for r in candidates if r.details.get("is_using_overage") is not None]
    if candidates:
        newest = max(candidates, key=lambda r: (r.observed_at or _EPOCH, r.details["is_using_overage"] is True))
        details["is_using_overage"] = newest.details["is_using_overage"]
    enabled = [r.details["overage_enabled"] for r in fresh if r.details.get("overage_enabled") is not None]
    if enabled:
        details["overage_enabled"] = any(enabled)
    newest_first = sorted(fresh, key=lambda r: r.observed_at or _EPOCH, reverse=True)
    for key in _TEXT_FLAGS:
        values = [r.details[key] for r in newest_first if r.details.get(key) is not None]
        if values:
            details[key] = values[0]
    return details


def select(reports: list[ProviderReport], now: datetime, max_age_seconds: float) -> ProviderReport:
    """Combine the Claude sources (status line file, probe) PER WINDOW into one fail-closed report.

    - Each window takes the highest of its fresh readings across sources. A reading at 100% whose reset has
      not passed is always a candidate, even when old, so an exhausted window is never hidden; if it is old the
      result is stale.
    - Billing flags: `is_using_overage` from the newest relevant reading (a true one stays relevant until its
      earliest reset); `overage_enabled` OR-ed over fresh sources; text flags from the newest fresh source.
    - ok only when both five_hour and seven_day are covered; otherwise stale, naming the missing windows.
      An extra window read within max_age whose reset has passed, with no fresh reading of it, is also stale.
      With no candidate window at all: the freshest stale reading, or unknown.
    """
    checked = [finalize(r, now, max_age_seconds) for r in reports]
    usable = [r for r in checked if r.status is not Status.UNKNOWN]
    fresh = [r for r in checked if r.status is Status.OK]
    reasons = [f"[{r.source}] {r.reason}" for r in checked if r.status is not Status.OK and r.reason]
    chosen: dict[str, Window] = {}
    for r in usable:
        for w in r.windows:
            if not (_window_fresh(w, now, max_age_seconds) or _window_veto(w, now)):
                continue
            current = chosen.get(w.name)
            if current is None or (w.used_percent, w.observed_at) > (current.used_percent, current.observed_at):
                chosen[w.name] = w
    if chosen:
        windows = tuple(chosen[name] for name in sorted(chosen))
        missing = [name for name in REQUIRED_WINDOWS if name not in chosen]
        gaps = [f"no fresh {', '.join(missing)} window"] if missing else []
        lapsed = _lapsed_extra_windows(usable, chosen, now, max_age_seconds)
        if lapsed:
            # Vendor window names are never echoed in a reason; only the count.
            gaps.append(f"{lapsed} extra window(s) reset after the last reading, with no fresh reading since")
        report = ProviderReport(
            provider=PROVIDER,
            status=Status.STALE if gaps else Status.OK,
            source=" + ".join(sorted({w.source for w in windows})),
            reason="; ".join([*gaps, *reasons]) if gaps else None,
            observed_at=min(w.observed_at for w in windows),
            windows=windows,
            details=_merge_details(fresh, usable, now),
        )
        return finalize(report, now, max_age_seconds)  # an old 100% window makes it stale
    stale = [r for r in checked if r.status is Status.STALE]
    if not stale:
        return unknown(PROVIDER, " + ".join(r.source for r in checked), "; ".join(reasons) or "no reading")
    best = max(stale, key=lambda r: r.observed_at or _EPOCH)
    return ProviderReport(
        provider=PROVIDER,
        status=Status.STALE,
        source=best.source,
        reason="; ".join(reasons),
        observed_at=best.observed_at,
        windows=best.windows,
        details=best.details,
    )
