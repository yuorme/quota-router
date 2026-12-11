"""Usage history for the web page: series per window, observed resets and a display-only projection.

Pure functions over recorded points. The projection is for display only: the planner never reads it, and it is
labelled as the pace so far, not a vendor number. (`pace.py` reuses the same fit, unclamped, as an advisory
signal; see README "Pace".) It is a least-squares line over the current window's readings
since its last reset, extended to the window's reset time and clamped to 0-100. The readings used start after
the last reset marker, after the last reading whose own reset time had passed by the latest reading, and at or
after the latest such reset time (a reset hidden by a recording gap). Fewer than PROJECTION_MIN_POINTS readings,
or readings spanning less than PROJECTION_MIN_SPAN, give no projection, and neither does a window missing from
its provider's latest recorded snapshot.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from ._checks import finite_number
from .model import iso
from .store import Point

RANGES = {"5h": timedelta(hours=5), "24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}
# Windows last at most a week; the projection needs the readings since the current window's last reset.
LOOKBACK = timedelta(days=8)
PROJECTION_MIN_POINTS = 3
PROJECTION_MIN_SPAN = timedelta(minutes=30)


def t(dt: datetime) -> str:
    return iso(dt.replace(microsecond=0))


def dedupe(points: list[Point]) -> list[Point]:
    """One point per observation second (the output's resolution): a stale source recorded again and again is a
    single reading."""
    out: list[Point] = []
    for p in points:
        if out and t(out[-1].at) == t(p.at):
            out[-1] = p
        else:
            out.append(p)
    return out


def is_reset(prev: Point, cur: Point) -> bool:
    """A drop in used% together with a later reset time."""
    return (
        cur.used_percent < prev.used_percent
        and prev.resets_at is not None
        and cur.resets_at is not None
        and cur.resets_at > prev.resets_at
    )


def reset_instant(prev: Point, cur: Point) -> datetime:
    """When the window reset: the earlier reading's reset time when it falls between the two readings,
    otherwise the later reading's time."""
    if prev.resets_at is not None and prev.at < prev.resets_at <= cur.at:
        return prev.resets_at
    return cur.at


def resets(points: list[Point]) -> list[tuple[int, datetime]]:
    """(index of the first reading after the reset, reset instant) for each observed reset."""
    return [
        (i, reset_instant(points[i - 1], points[i]))
        for i in range(1, len(points))
        if is_reset(points[i - 1], points[i])
    ]


def current_window(points: list[Point]) -> list[Point]:
    """The readings that belong to the latest reading's window. A reading whose own reset time is at or before
    the latest reading was taken in an earlier window, and so was every reading before it, even when no reset
    marker shows it (a recording gap can hide the drop in used%). So was any reading taken before the latest
    such passed reset time, even one that reports no reset time of its own; a reading at that instant is
    after the reset."""
    last = points[-1]
    start, deadline = 0, None
    for i, p in enumerate(points):
        if p.resets_at is not None and p.resets_at <= last.at:
            start = i + 1
            deadline = p.resets_at if deadline is None else max(deadline, p.resets_at)
    return [p for p in points[start:] if deadline is None or p.at >= deadline]


def since_last_reset(points: Iterable[Point]) -> list[Point]:
    """One window's readings, oldest first and deduped, from the first reading after its last reset marker
    (what `series` passes to `projection`)."""
    pts = dedupe(sorted(points, key=lambda p: p.at))
    found = resets(pts)
    return pts[found[-1][0] :] if found else pts


@dataclass(frozen=True)
class Fit:
    """A least-squares line over one window's current readings, not clamped."""

    first: Point  # the first reading fitted (after `current_window`)
    last: Point
    reset: datetime  # the latest reading's reset time
    slope: float  # percentage points per hour
    readings: int
    projected: float  # last.used_percent + slope * hours from the last reading to `reset`

    @property
    def basis_hours(self) -> float:
        return (self.last.at - self.first.at).total_seconds() / 3600


def fit(points: list[Point], now: datetime, min_span: timedelta = PROJECTION_MIN_SPAN) -> Fit | None:
    """Least-squares line over `points` (the readings since the last reset marker, bounded further by
    `current_window`), extended to the latest reading's reset time. None when the reset time is unknown or
    passed, or the readings are too few or span less than `min_span`. `projection` uses the default span and
    clamps the line for display; pace passes its own `[pace] min_hours` and does not clamp."""
    if len(points) < PROJECTION_MIN_POINTS:
        return None
    last = points[-1]
    reset = last.resets_at
    if reset is None or reset <= max(now, last.at):
        return None
    points = current_window(points)
    if len(points) < PROJECTION_MIN_POINTS:
        return None
    first = points[0]
    if last.at - first.at < min_span:
        return None
    xs = [(p.at - first.at).total_seconds() / 3600 for p in points]
    ys = [p.used_percent for p in points]
    n = len(points)
    mean_x, mean_y = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0:
        return None
    slope = finite_number(sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx)
    if slope is None:
        return None
    hours_left = (reset - last.at).total_seconds() / 3600
    projected = finite_number(last.used_percent + slope * hours_left)
    if projected is None:
        return None
    return Fit(first, last, reset, slope, n, projected)


def projection(points: list[Point], now: datetime) -> dict | None:
    """`fit`, clamped to 0-100 for display."""
    f = fit(points, now)
    if f is None:
        return None
    return {
        "from": [t(f.last.at), f.last.used_percent],
        "to": [t(f.reset), round(min(100.0, max(0.0, f.projected)), 2)],
        "basis_hours": round(f.basis_hours, 2),
    }


def series(
    points: Iterable[Point],
    start: datetime,
    now: datetime,
    latest: Mapping[str, Collection[tuple[str | None, str]]] | None = None,
) -> list[dict]:
    """One series per (provider, group, window): points and resets inside [start, now], the current reset time
    and the projection. `points` may reach back before `start` (LOOKBACK) so the projection sees the whole
    current window. `latest` (from `store.latest_window_keys`) gives the (group, name) of each provider's
    windows in its latest snapshot: a window not among them has vanished (or its provider's latest report is
    unknown or carries no windows), so it gets no projection. Without `latest`, every window is projected."""
    by_key: dict[tuple[str, str | None, str], list[Point]] = defaultdict(list)
    for p in points:
        by_key[(p.provider, p.group, p.window)].append(p)
    out = []
    for (provider, group, window), raw in sorted(
        by_key.items(), key=lambda kv: (kv[0][0], kv[0][1] or "", kv[0][2])
    ):
        pts = dedupe(sorted(raw, key=lambda p: p.at))
        found = resets(pts)
        since = found[-1][0] if found else 0
        in_range = [p for p in pts if p.at >= start]
        if not in_range:
            continue
        present = latest is None or (group, window) in latest.get(provider, ())
        out.append(
            {
                "provider": provider,
                "group": group,
                "window": window,
                "points": [[t(p.at), p.used_percent] for p in in_range],
                "resets": [t(at) for _, at in found if start <= at <= now],
                "current_reset": None if pts[-1].resets_at is None else t(pts[-1].resets_at),
                "projection": projection(pts[since:], now) if present else None,
            }
        )
    return out


def credit_series(rows: Iterable[tuple[str, datetime, str]], start: datetime) -> list[dict]:
    """Codex credit balances as numbers, for the chart only (the status object keeps the vendor's string)."""
    by_provider: dict[str, list] = defaultdict(list)
    for provider, at, balance in rows:
        if at < start:
            continue
        try:
            value = finite_number(float(balance))
        except ValueError:
            value = None
        if value is not None:
            points = by_provider[provider]
            if points and points[-1][0] == t(at):
                points[-1] = [t(at), value]
            else:
                points.append([t(at), value])
    return [{"provider": p, "points": pts} for p, pts in sorted(by_provider.items())]
