"""Normalized usage model shared by every sensor.

Everything here is plain data. Sensors build these objects from vendor output; the CLI (and, later, the
planner) only reads them. Numbers are always the vendor's own: nothing in this package estimates usage.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Context, Decimal, localcontext
from enum import StrEnum

SCHEMA_VERSION = 1

# Enough digits to add even the smallest and largest finite float inputs without losing either.
PERCENT_CONTEXT = Context(prec=700)


def decimal_percent(value: float | Decimal, *, fraction: bool = False, remaining: bool = False) -> Decimal:
    """Scale and complement validated inputs in decimal so equality survives percentage arithmetic."""
    with localcontext(PERCENT_CONTEXT):
        percent = value if isinstance(value, Decimal) else Decimal(str(value))
        if fraction:
            percent *= 100
        return 100 - percent if remaining else percent


class Status(StrEnum):
    OK = "ok"  # fresh, well-formed vendor data
    STALE = "stale"  # well-formed, but older than max age or a window has reset since it was read
    UNKNOWN = "unknown"  # could not read well-formed vendor data; no numbers are reported


@dataclass(frozen=True)
class Window:
    """One usage window as the vendor reports it."""

    name: str  # normalized: five_hour, seven_day, weekly, or a vendor name when unrecognized
    used_percent: float  # 0-100
    resets_at: datetime | None  # UTC; None when the vendor reports no reset time
    source: str
    observed_at: datetime  # when the vendor produced (or we read) this number
    group: str | None = None  # vendor pool the window belongs to, e.g. "Gemini Models"
    window_minutes: int | None = None
    # Fraction conversions can carry more digits than the float used by JSON and history charts.
    exact_percent: Decimal | None = field(default=None, kw_only=True)

    @property
    def usage(self) -> Decimal:
        """The unrounded percentage for all usage gates."""
        return self.exact_percent if self.exact_percent is not None else decimal_percent(self.used_percent)


@dataclass(frozen=True)
class Credits:
    """Pay-as-you-go credit state exactly as the vendor reports it (Codex today)."""

    has_credits: bool
    unlimited: bool
    balance: str | None  # the vendor's exact decimal string; never converted or inferred


@dataclass(frozen=True)
class ProviderReport:
    provider: str
    status: Status
    source: str
    reason: str | None = None
    observed_at: datetime | None = None
    windows: tuple[Window, ...] = ()
    credits: Credits | None = None
    # Extra typed flags the vendor reports (plan type, reset-credit count, ...). Values are str/int/bool/None.
    details: dict[str, str | int | bool | None] = field(default_factory=dict)


def unknown(provider: str, source: str, reason: str) -> ProviderReport:
    return ProviderReport(provider=provider, status=Status.UNKNOWN, source=source, reason=reason)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


CLOCK_SKEW_SECONDS = 60  # an observation further in the future than this is not trusted


NORMALIZED_NAMES = ("five_hour", "seven_day", "weekly")


# Gemini (agy) leaves `reset_time` off a five-hour bucket that is barely used (the window seems to start at first
# use). Only that case may keep a window with `resets_at = None`: Gemini, five_hour, and below this used percent.
# A five-hour bucket at or above it, a weekly bucket, and every other provider stay fatal. Keyed on the report's
# provider, which survives the store round trip, so every later `finalize` (web server, planner) agrees.
GEMINI_IDLE_FIVE_HOUR_PERCENT = 5


def _reset_optional(provider: str, w: Window) -> bool:
    return provider == "gemini" and w.name == "five_hour" and w.usage < GEMINI_IDLE_FIVE_HOUR_PERCENT


def _label(i: int, w: Window) -> str:
    """Reasons name windows by position plus our own normalized name; vendor-chosen keys never appear."""
    return f"windows[{i}] {w.name}" if w.name in NORMALIZED_NAMES else f"windows[{i}]"


def _merge_reasons(*parts: str | None) -> str | None:
    seen: list[str] = []
    for part in parts:
        for item in (part or "").split("; "):
            if item and not any(item in kept for kept in seen):  # also skips "[source] item" repeats
                seen.append(item)
    return "; ".join(seen) or None


def finalize(report: ProviderReport, now: datetime, max_age_seconds: float) -> ProviderReport:
    """Apply the shared fail-closed rules to a report, checking EVERY window against `now`.

    unknown (numbers dropped): duplicate window identities; a non-zero window with no reset time (except an idle
    Gemini five-hour window, see GEMINI_IDLE_FIVE_HOUR_PERCENT); an observation more than CLOCK_SKEW_SECONDS in
    the future.
    stale (numbers kept): an observation older than max_age_seconds; a reset time that has passed.
    Idempotent, so it can run again with a later `now` (after a subprocess returns).
    """
    if report.status is Status.UNKNOWN:
        return report
    fatal: list[str] = []
    stale: list[str] = []
    seen: set[tuple[str | None, str]] = set()
    for i, w in enumerate(report.windows):
        key = (w.group, w.name)
        if key in seen:
            fatal.append(f"duplicate window {_label(i, w)}")
        seen.add(key)
        if w.usage > 0 and w.resets_at is None and not _reset_optional(report.provider, w):
            fatal.append(f"{_label(i, w)} is {w.used_percent:g}% used but has no reset time")
        age = (now - w.observed_at).total_seconds()
        if age < -CLOCK_SKEW_SECONDS:
            fatal.append(f"{_label(i, w)} observation is in the future")
        elif age > max_age_seconds:
            stale.append(f"{_label(i, w)} observed at {iso(w.observed_at)}, over {int(max_age_seconds)}s ago")
        if w.resets_at is not None and w.resets_at <= now:
            stale.append(f"{_label(i, w)} reset at {iso(w.resets_at)}, after it was observed")
    if report.observed_at is not None and (now - report.observed_at).total_seconds() < -CLOCK_SKEW_SECONDS:
        fatal.append("observation is in the future")
    if fatal:
        return unknown(report.provider, report.source, "; ".join(fatal))
    prior = report.reason if report.status is Status.STALE else None
    if not stale and prior is None:
        return report
    return replace(report, status=Status.STALE, reason=_merge_reasons(prior, *stale))


def report_to_dict(report: ProviderReport) -> dict:
    return {
        "provider": report.provider,
        "status": str(report.status),
        "reason": report.reason,
        "source": report.source,
        "observed_at": iso(report.observed_at),
        "windows": [
            {
                "name": w.name,
                "group": w.group,
                "used_percent": w.used_percent,
                "resets_at": iso(w.resets_at),
                "window_minutes": w.window_minutes,
                "source": w.source,
                "observed_at": iso(w.observed_at),
            }
            for w in report.windows
        ],
        "credits": None
        if report.credits is None
        else {
            "has_credits": report.credits.has_credits,
            "unlimited": report.credits.unlimited,
            "balance": report.credits.balance,
        },
        "details": dict(report.details),
    }


def status_document(reports: list[ProviderReport], now: datetime) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso(now),
        "providers": [report_to_dict(r) for r in reports],
    }
