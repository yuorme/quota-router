"""Normalized usage model shared by every sensor.

Everything here is plain data. Sensors build these objects from vendor output; the CLI (and, later, the
planner) only reads them. Numbers are always the vendor's own: nothing in this package estimates usage.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

SCHEMA_VERSION = 1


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


def apply_freshness(
    report: ProviderReport, now: datetime, max_age_seconds: float
) -> ProviderReport:
    """Downgrade an ok report to stale when it is too old or a window has reset since it was observed.

    A window whose reset time has passed no longer describes current usage, so the whole report is stale
    rather than silently showing an old percentage as current.
    """
    if report.status is not Status.OK:
        return report
    reasons = []
    if report.observed_at is not None:
        age = (now - report.observed_at).total_seconds()
        if age > max_age_seconds:
            reasons.append(f"data is {int(age)}s old (max {int(max_age_seconds)}s)")
        elif age < -300:
            reasons.append(f"observed_at {iso(report.observed_at)} is in the future")
    for w in report.windows:
        if w.resets_at is not None and w.resets_at <= now:
            label = f"{w.group}/{w.name}" if w.group else w.name
            reasons.append(f"{label} reset at {iso(w.resets_at)}, after it was observed")
    if not reasons:
        return report
    return ProviderReport(
        provider=report.provider,
        status=Status.STALE,
        source=report.source,
        reason="; ".join(reasons),
        observed_at=report.observed_at,
        windows=report.windows,
        credits=report.credits,
        details=report.details,
    )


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
