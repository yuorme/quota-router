"""Sensors: one per vendor. `collect` is the seam the CLI (and the PR 2 planner) calls."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime

from ..config import Config, resolve_binary
from ..model import ProviderReport, Status
from . import claude, claude_probe, codex, gemini

PROVIDERS = ("claude", "codex", "gemini")

Sensor = Callable[[Config, datetime], ProviderReport]


def read_claude(cfg: Config, now: datetime) -> ProviderReport:
    """Status line file, plus the opt-in probe. The probe only runs when the file isn't ok (or on --refresh)."""
    from_file = claude.read(cfg.claude_rate_limits_file, now=now, max_age_seconds=cfg.max_age_seconds)
    if not cfg.claude_probe:
        return from_file
    from_probe = claude_probe.read(
        binary=resolve_binary(cfg.claude_binary),
        model=cfg.claude_probe_model,
        timeout=cfg.claude_timeout_seconds,
        state_file=cfg.claude_probe_state_file,
        min_interval_seconds=cfg.claude_probe_min_interval_seconds,
        now=now,
        max_age_seconds=cfg.max_age_seconds,
        allow_run=from_file.status is not Status.OK,
        force=cfg.claude_probe_force,
    )
    return claude.select([from_file, from_probe])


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
    refresh: bool = False,
) -> list[ProviderReport]:
    """Read each requested provider once, in PROVIDERS order. `refresh` forces a Claude probe when enabled."""
    sensors = sensors or SENSORS
    if refresh:
        cfg = replace(cfg, claude_probe_force=True)
    wanted = providers or list(PROVIDERS)
    return [sensors[name](cfg, now) for name in PROVIDERS if name in wanted]
