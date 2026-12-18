"""Per-provider planning limits: the `[providers.<name>]` tables of the user config.

[providers.claude]
stop_at = { five_hour = 95, seven_day = 99 }       # new jobs blocked at or above these (window names as `status`)
orchestrator = true                                # the orchestrator runs on this provider
orchestrator_floor = { window = "five_hour", reserve = 20 }
allow_credits = false                              # true lets jobs draw on purchased credits
max_concurrent = 2                                 # running jobs (from the job log) allowed at once
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ._checks import finite_number

# Kept in step with sensors.PROVIDERS (a test checks it); config can't import the sensors package.
PROVIDER_NAMES = ("claude", "codex", "gemini")

# A job started with under 1% of the week left would run into the limit mid-job, so weekly windows stop at 99.
DEFAULT_STOP_AT = {"five_hour": 95.0, "weekly": 99.0, "seven_day": 99.0}
DEFAULT_STOP_AT_OTHER = 100.0  # any window the vendor names differently

EPS = 1e-9  # percentage points

DAY = timedelta(days=1)
WEEK_DAYS = 7
WEEK = timedelta(days=WEEK_DAYS)
SCHEDULE_PROVIDER = "claude"
SCHEDULE_WINDOW = "seven_day"


def fmt_pct(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".") + "%"


def reached(used: float, threshold: float) -> bool:
    """Count float roundoff at an inclusive boundary as a tie so gates can only block earlier."""
    return used >= threshold - EPS


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class DailySchedule:
    """Daily-step stop_at schedule for Claude's seven_day window.

    Effective limit = min(max, per_day * day), where day = floor((now - (resets_at - 7d)) / 24h) + 1,
    clamped to 1..7. Pace target is the end-of-window limit min(max, per_day * 7).
    """

    per_day: float
    max: float = DEFAULT_STOP_AT[SCHEDULE_WINDOW]

    @property
    def pace_target(self) -> float:
        return min(self.max, self.per_day * WEEK_DAYS)

    def day_at(self, resets_at: datetime, now: datetime) -> int:
        window_start = resets_at - WEEK
        day = (now - window_start) // DAY + 1
        return max(1, min(WEEK_DAYS, day))

    def limit_for_day(self, day: int) -> float:
        return min(self.max, self.per_day * day)

    def effective_at(self, resets_at: datetime, now: datetime) -> tuple[float, int]:
        day = self.day_at(resets_at, now)
        return self.limit_for_day(day), day

    def wait_until(self, resets_at: datetime, now: datetime) -> datetime:
        """Next day boundary (when the limit rises), or resets_at if already on day 7 or capped at max."""
        day = self.day_at(resets_at, now)
        if day >= WEEK_DAYS or self.limit_for_day(day) >= self.max:
            return resets_at
        boundary = (resets_at - WEEK) + timedelta(days=day)
        return min(boundary, resets_at)

    def describe(self, day: int | None = None) -> str:
        if day is None:
            return f"{fmt_pct(self.per_day)}/day, max {fmt_pct(self.max)}"
        return f"{fmt_pct(self.per_day)}/day, day {day} of {WEEK_DAYS}"


StopAt = float | DailySchedule


@dataclass(frozen=True)
class EffectiveStop:
    """Resolved stop_at for one window at a specific time. `limit` is None iff scheduled without resets_at."""

    limit: float | None
    schedule: DailySchedule | None = None
    day: int | None = None
    wait_until: datetime | None = None


@dataclass(frozen=True)
class Floor:
    window: str
    reserve: float  # 0 <= reserve < 100; jobs may not start once the window is at or above 100 - reserve


@dataclass(frozen=True)
class ProviderPolicy:
    stop_at: dict[str, StopAt] = field(default_factory=dict)
    orchestrator: bool = False
    orchestrator_floor: Floor | None = None
    allow_credits: bool = False
    max_concurrent: int | None = None

    def schedule_for(self, window: str) -> DailySchedule | None:
        entry = self.stop_at.get(window)
        return entry if isinstance(entry, DailySchedule) else None

    def stop_for(self, window: str) -> float:
        """Fixed stop_at, default, or end-of-window pace target for a daily schedule.
        Gates must use `effective_stop()` with the window's reset time and `now`."""
        if window in self.stop_at:
            entry = self.stop_at[window]
            return entry.pace_target if isinstance(entry, DailySchedule) else entry
        return DEFAULT_STOP_AT.get(window, DEFAULT_STOP_AT_OTHER)

    def effective_stop(self, window: str, resets_at: datetime | None, now: datetime) -> EffectiveStop:
        schedule = self.schedule_for(window)
        if schedule is None:
            return EffectiveStop(limit=self.stop_for(window), wait_until=resets_at)
        if resets_at is None:
            return EffectiveStop(limit=None, schedule=schedule, day=None, wait_until=None)
        limit, day = schedule.effective_at(resets_at, now)
        return EffectiveStop(
            limit=limit,
            schedule=schedule,
            day=day,
            wait_until=schedule.wait_until(resets_at, now),
        )


def _number(
    value: object,
    key: str,
    *,
    low: float,
    high: float | None = None,
    low_ok: bool = False,
    high_ok: bool = False,
) -> float:
    """A finite number above `low` (or equal to it with `low_ok`) and below `high` (or equal with `high_ok`)."""
    number = finite_number(value)
    if number is None or number < low or (number == low and not low_ok):
        bound = f"at least {low:g}" if low_ok else f"above {low:g}"
        raise PolicyError(f"{key} must be a finite number {bound}, got {value!r}")
    if high is not None and (number > high or (number == high and not high_ok)):
        bound = f"at most {high:g}" if high_ok else f"below {high:g}"
        raise PolicyError(f"{key} must be {bound}, got {value!r}")
    return number


def _daily_schedule(value: dict, key: str) -> DailySchedule:
    for k in value:
        if k not in {"per_day", "max"}:
            raise PolicyError(f"unknown key {key}.{k} (known: per_day, max)")
    if "per_day" not in value:
        raise PolicyError(f"{key} is missing per_day")
    per_day = _number(value["per_day"], f"{key}.per_day", low=0, high=100, high_ok=True)
    max_limit = (
        _number(value["max"], f"{key}.max", low=0, high=100, high_ok=True)
        if "max" in value
        else DEFAULT_STOP_AT[SCHEDULE_WINDOW]
    )
    return DailySchedule(per_day=per_day, max=max_limit)


def _bool(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise PolicyError(f"{key} must be true or false, got {value!r}")
    return value


def _window_name(value: object, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise PolicyError(f'{key} must be a window name such as "five_hour", got {value!r}')
    return value


def _policy(name: str, data: object) -> ProviderPolicy:
    prefix = f"providers.{name}"
    if not isinstance(data, dict):
        raise PolicyError(f"[{prefix}] must be a table")
    allowed = {"stop_at", "orchestrator", "orchestrator_floor", "allow_credits", "max_concurrent"}
    for key in data:
        if key not in allowed:
            raise PolicyError(f"unknown key {prefix}.{key}")
    stop_at: dict[str, StopAt] = {}
    if "stop_at" in data:
        table = data["stop_at"]
        if not isinstance(table, dict):
            raise PolicyError(f"{prefix}.stop_at must be a table of window = percent")
        for window, value in table.items():
            win_name = _window_name(window, f"{prefix}.stop_at key")
            key = f"{prefix}.stop_at.{win_name}"
            if isinstance(value, dict):
                if (name, win_name) != (SCHEDULE_PROVIDER, SCHEDULE_WINDOW):
                    raise PolicyError(
                        f"{key} cannot use a daily schedule "
                        f"(only providers.{SCHEDULE_PROVIDER}.stop_at.{SCHEDULE_WINDOW} supports it)"
                    )
                stop_at[win_name] = _daily_schedule(value, key)
            else:
                # Above 100 disables the gate; only useful together with allow_credits.
                stop_at[win_name] = _number(value, key, low=0)
    orchestrator = _bool(data["orchestrator"], f"{prefix}.orchestrator") if "orchestrator" in data else False
    floor = None
    if "orchestrator_floor" in data:
        table = data["orchestrator_floor"]
        if not isinstance(table, dict) or set(table) != {"window", "reserve"}:
            raise PolicyError(f'{prefix}.orchestrator_floor must be {{ window = "five_hour", reserve = 20 }}')
        if not orchestrator:
            raise PolicyError(f"{prefix}.orchestrator_floor needs {prefix}.orchestrator = true")
        floor = Floor(
            window=_window_name(table["window"], f"{prefix}.orchestrator_floor.window"),
            reserve=_number(
                table["reserve"], f"{prefix}.orchestrator_floor.reserve", low=0, high=100, low_ok=True
            ),
        )
    allow_credits = _bool(data["allow_credits"], f"{prefix}.allow_credits") if "allow_credits" in data else False
    max_concurrent = None
    if "max_concurrent" in data:
        value = data["max_concurrent"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise PolicyError(f"{prefix}.max_concurrent must be a whole number of at least 1, got {value!r}")
        max_concurrent = value
    return ProviderPolicy(
        stop_at=stop_at,
        orchestrator=orchestrator,
        orchestrator_floor=floor,
        allow_credits=allow_credits,
        max_concurrent=max_concurrent,
    )


def parse_providers(data: object) -> dict[str, ProviderPolicy]:
    """Parse the `[providers]` table. Providers without a table get the defaults (see ProviderPolicy)."""
    if not isinstance(data, dict):
        raise PolicyError("[providers] must be a table")
    policies = {}
    for name, table in data.items():
        if name not in PROVIDER_NAMES:
            raise PolicyError(f"unknown provider providers.{name} (known: {', '.join(PROVIDER_NAMES)})")
        policies[name] = _policy(name, table)
    orchestrators = [name for name, p in policies.items() if p.orchestrator]
    if len(orchestrators) > 1:
        raise PolicyError(f"only one provider may set orchestrator = true, got {', '.join(orchestrators)}")
    return policies
