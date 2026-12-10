"""Sensors: one per vendor. `collect` is the seam the CLI (and the PR 2 planner) calls."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from ..config import Config, resolve_binary
from ..model import ProviderReport
from . import claude, codex, gemini

PROVIDERS = ("claude", "codex", "gemini")

Sensor = Callable[[Config, datetime], ProviderReport]


def read_claude(cfg: Config, now: datetime) -> ProviderReport:
    return claude.read(cfg.claude_rate_limits_file, now=now, max_age_seconds=cfg.max_age_seconds)


def read_codex(cfg: Config, now: datetime) -> ProviderReport:
    return codex.read(
        resolve_binary(cfg.codex_binary),
        timeout=cfg.codex_timeout_seconds,
        now=now,
        max_age_seconds=cfg.max_age_seconds,
    )


def read_gemini(cfg: Config, now: datetime) -> ProviderReport:
    return gemini.read(
        resolve_binary(cfg.gemini_binary),
        timeout=cfg.gemini_timeout_seconds,
        now=now,
        max_age_seconds=cfg.max_age_seconds,
    )


SENSORS: dict[str, Sensor] = {"claude": read_claude, "codex": read_codex, "gemini": read_gemini}


def collect(
    cfg: Config,
    now: datetime,
    providers: list[str] | None = None,
    sensors: dict[str, Sensor] | None = None,
) -> list[ProviderReport]:
    """Read each requested provider once, in PROVIDERS order."""
    sensors = sensors or SENSORS
    wanted = providers or list(PROVIDERS)
    return [sensors[name](cfg, now) for name in PROVIDERS if name in wanted]
