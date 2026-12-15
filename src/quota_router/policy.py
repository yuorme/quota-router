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

from ._checks import finite_number

# Kept in step with sensors.PROVIDERS (a test checks it); config can't import the sensors package.
PROVIDER_NAMES = ("claude", "codex", "gemini")

# A job started with under 1% of the week left would run into the limit mid-job, so weekly windows stop at 99.
DEFAULT_STOP_AT = {"five_hour": 95.0, "weekly": 99.0, "seven_day": 99.0}
DEFAULT_STOP_AT_OTHER = 100.0  # any window the vendor names differently

EPS = 1e-9  # percentage points


def reached(used: float, threshold: float) -> bool:
    """Count float roundoff at an inclusive boundary as a tie so gates can only block earlier."""
    return used >= threshold - EPS


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Floor:
    window: str
    reserve: float  # 0 <= reserve < 100; jobs may not start once the window is at or above 100 - reserve


@dataclass(frozen=True)
class ProviderPolicy:
    stop_at: dict[str, float] = field(default_factory=dict)
    orchestrator: bool = False
    orchestrator_floor: Floor | None = None
    allow_credits: bool = False
    max_concurrent: int | None = None

    def stop_for(self, window: str) -> float:
        if window in self.stop_at:
            return self.stop_at[window]
        return DEFAULT_STOP_AT.get(window, DEFAULT_STOP_AT_OTHER)


def _number(value: object, key: str, *, low: float, high: float | None = None, low_ok: bool = False) -> float:
    """A finite number above `low` (or equal to it with `low_ok`) and at most `high`, or below it."""
    number = finite_number(value)
    if number is None or number < low or (number == low and not low_ok):
        bound = f"at least {low:g}" if low_ok else f"above {low:g}"
        raise PolicyError(f"{key} must be a finite number {bound}, got {value!r}")
    if high is not None and number >= high:
        raise PolicyError(f"{key} must be below {high:g}, got {value!r}")
    return number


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
    stop_at: dict[str, float] = {}
    if "stop_at" in data:
        table = data["stop_at"]
        if not isinstance(table, dict):
            raise PolicyError(f"{prefix}.stop_at must be a table of window = percent")
        for window, value in table.items():
            # Above 100 disables the gate; only useful together with allow_credits.
            stop_at[_window_name(window, f"{prefix}.stop_at key")] = _number(
                value, f"{prefix}.stop_at.{window}", low=0
            )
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
