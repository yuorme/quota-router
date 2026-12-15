"""Advisory pace: each window's least-squares projection to its reset, against the usable ceiling.

The pure core is `assess()`. It takes the recorded history points, the live reports, the provider policies,
the free-reset inventory, the `[pace]` settings and `now`, and returns one Assessment per window it can pace:
`weekly`, `seven_day` and `five_hour` windows of `ok` reports. The fit is `history.fit` (the dashboard's
projection, unclamped above) over the recorded readings of the live window since its last reset (the latest
readings whose reset time exactly matches the live window's), and it is projected from the live reading:

    projected = max(used, used + slope * hours until the reset)
    target    = stop_at for the window (or 100 - reserve when the orchestrator floor is lower)
                + 100 * free resets expiring after now and before the reset (weekly windows only)
    hot       projected >= target + margin
    cold      projected <= target - margin
    on pace   otherwise

Before `min_hours`, a weekly fit can warn of a hot start if the week's usage so far agrees. It still needs
history.PROJECTION_MIN_POINTS matching readings spanning at least an hour. Thin data means no pace for that
window, with a note saying why. The only I/O is `read_points()`, which opens the history database read-only
and never creates or migrates it; `collect()` turns every failure into no pace.

Pace is advisory (AGENTS.md "Pace"): the planner may reorder candidates that already pass every gate and add a
`pace:` reason. Nothing here can hold, veto, wait or run a candidate.
"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum
from pathlib import Path

from . import history, store
from .config import PaceSettings
from .free_resets import FreeReset
from .model import PERCENT_CONTEXT, ProviderReport, Status, Window, decimal_percent
from .policy import ProviderPolicy
from .store import Point

# The planner's WEEKLY_NAMES (a test keeps them equal; the planner imports this module, not the reverse).
WEEKLY_NAMES = ("weekly", "seven_day")
WEEK = timedelta(weeks=1)
HOT_START_MIN_HOURS = 1.0
FIVE_HOUR = "five_hour"
STORE_TIMEOUT_SECONDS = 2.0

PaceKey = tuple[str, str | None, str]  # (provider, group, window name)


class PaceState(StrEnum):
    HOT = "hot"
    COLD = "cold"
    ON_PACE = "on_pace"


# Ranking among candidates that pass every gate: cold first, then on pace or no pace, then hot.
RANK = {PaceState.COLD: 0, PaceState.ON_PACE: 1, None: 1, PaceState.HOT: 2}


@dataclass(frozen=True)
class WindowPace:
    provider: str
    group: str | None
    window: str
    resets_at: datetime  # the live window's reset; the planner applies pace only to that exact window
    used: float  # the live reading
    per_hour: float  # the fitted slope, percentage points per hour
    projected: float  # used% at the reset at this pace, unclamped
    target: float
    free_resets: int  # free resets counted in `target`
    state: PaceState
    hours_early: float | None  # hot: hours before the reset at which `target` is reached
    points_unused: float | None  # cold: points of `target` left unused at the reset
    readings: int
    basis_hours: float  # span of the readings fitted
    confidence_note: str | None = None


@dataclass(frozen=True)
class Assessment:
    """One window of a live report, with its pace or the reason it has none."""

    provider: str
    group: str | None
    window: str
    used: float
    resets_at: datetime | None
    pace: WindowPace | None
    note: str | None  # why there is no pace


class HistoryUnavailable(RuntimeError):
    pass


def pace_key(provider: str, group: str | None, window: str) -> PaceKey:
    return (provider, group, window)


def is_paced(w: Window) -> bool:
    return w.name in WEEKLY_NAMES or w.name == FIVE_HOUR


def target_for(
    provider: str,
    w: Window,
    policy: ProviderPolicy,
    free_resets: Sequence[FreeReset],
    now: datetime,
) -> tuple[Decimal, int]:
    """The usable ceiling of a window and the number of free resets counted in it. Free resets count only for
    weekly windows, exactly as `planner.urgency` counts them (expiring after now and before the reset)."""
    target = decimal_percent(policy.stop_for(w.name))
    floor = policy.orchestrator_floor
    if floor is not None and floor.window == w.name:
        target = min(target, decimal_percent(floor.reserve, remaining=True))
    counted = 0
    if w.name in WEEKLY_NAMES and w.resets_at is not None:
        counted = sum(1 for r in free_resets if r.provider == provider and now < r.expires_at < w.resets_at)
    with localcontext(PERCENT_CONTEXT):
        return target + 100 * counted, counted


def same_reset(points: list[Point], resets_at: datetime) -> list[Point]:
    """Keep consecutive readings back to the first reset mismatch, even if usage never dropped."""
    start = len(points)
    while start > 0 and points[start - 1].resets_at == resets_at:
        start -= 1
    return points[start:]


def _supports_hot_start(w: Window, fit: history.Fit, now: datetime, threshold: Decimal) -> bool:
    """A short burst can be misleading. Check a hot fit against average use since the weekly reset."""
    if w.name not in WEEKLY_NAMES or fit.basis_hours < HOT_START_MIN_HOURS:
        return False
    start = fit.reset - WEEK
    # Cross-multiply to keep equality at the elapsed fraction of the weekly threshold.
    elapsed = (now - start) // timedelta(microseconds=1)
    week = WEEK // timedelta(microseconds=1)
    return start <= fit.first.at and w.usage * week >= threshold * elapsed


def _assess_window(
    report: ProviderReport,
    w: Window,
    raw: list[Point],
    policy: ProviderPolicy,
    free_resets: Sequence[FreeReset],
    settings: PaceSettings,
    now: datetime,
) -> Assessment:
    def none(note: str) -> Assessment:
        return Assessment(report.provider, w.group, w.name, w.used_percent, w.resets_at, None, note)

    if report.status is not Status.OK:
        return none(f"the reading is {report.status}")
    if w.resets_at is None or w.resets_at <= now:
        return none("no future reset time")
    points = history.since_last_reset(raw)
    if not points:
        return none("no recorded readings")
    points = same_reset(points, w.resets_at)
    points = history.current_window(points) if points else []
    if not points:
        return none("no recorded readings of the current window")
    need = history.PROJECTION_MIN_POINTS
    if len(points) < need:
        return none(f"{len(points)} recorded reading(s) since the last reset; pace needs {need}")
    f = history.fit(points, now, min_span=timedelta(0))  # pace checks the span below
    hours_left = (w.resets_at - now).total_seconds() / 3600
    if f is None:
        return none("no usable slope")
    target, counted = target_for(report.provider, w, policy, free_resets, now)
    with localcontext(PERCENT_CONTEXT):
        # A falling fit projects the live reading. Keep both sides of the inclusive comparisons
        # in decimal, even when the live reading or target falls between two floats.
        # Multiply before dividing so a fractional number of hours cannot move an exact tie.
        micros_left = (w.resets_at - now) // timedelta(microseconds=1)
        growth = decimal_percent(max(0.0, f.slope)) * micros_left / 3_600_000_000
        projected = w.usage + growth
        if not math.isfinite(float(projected)):
            return none("no usable slope")
        margin = decimal_percent(settings.margin_points)
        hot_threshold = target + margin
        hot = projected >= hot_threshold
        min_hours = settings.min_hours_five_hour if w.name == FIVE_HOUR else settings.min_hours_weekly
        confidence_note = None
        if f.basis_hours < min_hours:
            if not hot or not _supports_hot_start(w, f, now, hot_threshold):
                return none(f"readings since the last reset span {f.basis_hours:.1f}h; pace needs {min_hours:g}h")
            confidence_note = f"low confidence from {f.readings} readings over {f.basis_hours:.1f}h"
        early = unused = None
        if hot:
            state = PaceState.HOT
            # A hot projection above live usage requires a positive slope.
            reach = 0.0 if w.usage >= target else float(target - w.usage) / f.slope
            early = max(0.0, hours_left - reach)
        elif projected <= target - margin:
            state = PaceState.COLD
            unused = float(target - projected)
        else:
            state = PaceState.ON_PACE
    pace = WindowPace(
        provider=report.provider,
        group=w.group,
        window=w.name,
        resets_at=w.resets_at,
        used=w.used_percent,
        per_hour=f.slope,
        projected=float(projected),
        target=float(target),
        free_resets=counted,
        state=state,
        hours_early=early,
        points_unused=unused,
        readings=f.readings,
        basis_hours=f.basis_hours,
        confidence_note=confidence_note,
    )
    return Assessment(report.provider, w.group, w.name, w.used_percent, w.resets_at, pace, None)


def assess(
    points: Iterable[Point],
    reports: Iterable[ProviderReport],
    policies: Mapping[str, ProviderPolicy],
    free_resets: Sequence[FreeReset],
    settings: PaceSettings,
    now: datetime,
) -> list[Assessment]:
    """One Assessment per paced window of every report, in report order. Each window is fitted only on recorded
    readings of the same provider, group and window name."""
    by_key: dict[PaceKey, list[Point]] = defaultdict(list)
    for p in points:
        by_key[pace_key(p.provider, p.group, p.window)].append(p)
    out = []
    for r in reports:
        policy = policies.get(r.provider, ProviderPolicy())
        for w in r.windows:
            if is_paced(w):
                raw = by_key.get(pace_key(r.provider, w.group, w.name), [])
                out.append(_assess_window(r, w, raw, policy, free_resets, settings, now))
    return out


def unassessed(reports: Iterable[ProviderReport], note: str) -> list[Assessment]:
    """Every paced window with no pace and the same note (pace disabled, or the history is unavailable)."""
    return [
        Assessment(r.provider, w.group, w.name, w.used_percent, w.resets_at, None, note)
        for r in reports
        for w in r.windows
        if is_paced(w)
    ]


def pace_map(assessments: Iterable[Assessment]) -> dict[PaceKey, WindowPace]:
    """The paced windows, for `planner.plan(pace=...)`."""
    return {pace_key(a.provider, a.group, a.window): a.pace for a in assessments if a.pace is not None}


def read_points(path: Path, now: datetime) -> list[Point]:
    """Recorded window readings of the last history.LOOKBACK, read-only. Raises HistoryUnavailable when there is
    no database or its schema differs from this version's; other errors propagate (callers catch them)."""
    if not path.is_file():
        raise HistoryUnavailable("no history recorded (run `quota-router record`)")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=STORE_TIMEOUT_SECONDS)
    try:
        conn.row_factory = sqlite3.Row
        if store.schema_version(conn) != store.SCHEMA_VERSION:
            raise HistoryUnavailable("the history database has another schema version")
        return store.window_points(conn, now - history.LOOKBACK, now)
    finally:
        conn.close()


def collect(
    db_path: Path,
    reports: Sequence[ProviderReport],
    policies: Mapping[str, ProviderPolicy],
    free_resets: Sequence[FreeReset],
    settings: PaceSettings,
    now: datetime,
) -> tuple[list[Assessment], str | None]:
    """Read the history and assess every window. Never raises: pace disabled, a missing or unreadable history,
    or any error at all gives no pace, with a note saying why."""
    if not settings.enabled:
        return unassessed(reports, "pace is disabled"), "pace is disabled ([pace] enabled = false)"
    try:
        points = read_points(db_path, now)
        return assess(points, reports, policies, free_resets, settings, now), None
    except HistoryUnavailable as e:
        note = str(e)
    except Exception as e:  # a pace failure must never break plan, status or advise
        note = f"the history could not be read ({type(e).__name__})"
    try:
        return unassessed(reports, note), note
    except Exception:
        return [], note


def combined_state(paces: Iterable[WindowPace]) -> PaceState | None:
    """A candidate's state from its paced windows: hot if any window is hot; cold if a weekly window is cold
    (a cold five-hour window alone is not a reason to prefer a provider); on pace otherwise."""
    paces = list(paces)
    if not paces:
        return None
    if any(p.state is PaceState.HOT for p in paces):
        return PaceState.HOT
    if any(p.state is PaceState.COLD and p.window in WEEKLY_NAMES for p in paces):
        return PaceState.COLD
    return PaceState.ON_PACE


def state_text(state: PaceState | None) -> str:
    return "no pace" if state is None else str(state).replace("_", " ")


def projection_text(p: WindowPace) -> str:
    """One window's projection for status and planner reasons."""
    text = f"{p.projected:.0f}% at reset vs target {p.target:g}%"
    if p.state is PaceState.HOT and p.hours_early is not None:
        text += f", reached ~{p.hours_early:.0f}h early"
    elif p.state is PaceState.COLD and p.points_unused is not None:
        text += f", ~{p.points_unused:.0f} pts unused"
    if p.confidence_note:
        text += f", {p.confidence_note}"
    return text


def describe(label: str, p: WindowPace) -> str:
    """One window's pace for a reason. `label` is the planner's positional label: no vendor text."""
    base = f"{label} projects {projection_text(p)}"
    return f"{base}, on pace" if p.state is PaceState.ON_PACE else base


def window_pace_to_dict(p: WindowPace) -> dict:
    data = {
        "window": p.window,
        "group": p.group,
        "state": str(p.state),
        "used_percent": p.used,
        "projected": round(p.projected, 2),
        "target": round(p.target, 2),
        "free_resets": p.free_resets,
        "per_hour": round(p.per_hour, 4),
        "hours_early": None if p.hours_early is None else round(p.hours_early, 2),
        "points_unused": None if p.points_unused is None else round(p.points_unused, 2),
        "readings": p.readings,
        "basis_hours": round(p.basis_hours, 2),
    }
    if p.confidence_note:
        data["confidence_note"] = p.confidence_note
    return data
