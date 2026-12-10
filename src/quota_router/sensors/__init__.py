"""Sensors: one per vendor. `collect` is the seam the CLI (and the PR 2 planner) calls."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from ..config import Config, resolve_binary
from ..model import ProviderReport, Status, finalize, unknown
from . import claude, claude_probe, codex, gemini

PROVIDERS = ("claude", "codex", "gemini")

Sensor = Callable[[Config, datetime], ProviderReport]


def read_claude(cfg: Config, now: datetime) -> ProviderReport:
    """Status line file, plus the opt-in probe. The probe only runs when the file isn't ok (or on --refresh)."""
    from_file = claude.read(cfg.claude_rate_limits_file, now=now, max_age_seconds=cfg.max_age_seconds)
    file_only = claude.select([from_file], now, cfg.max_age_seconds)
    if not cfg.claude_probe:
        return file_only
    from_probe = claude_probe.read(
        binary=resolve_binary(cfg.claude_binary),
        model=cfg.claude_probe_model,
        timeout=cfg.claude_timeout_seconds,
        state_file=cfg.claude_probe_state_file,
        min_interval_seconds=cfg.claude_probe_min_interval_seconds,
        now=now,
        max_age_seconds=cfg.max_age_seconds,
        known=[from_file],
        allow_run=file_only.status is not Status.OK,
        force=cfg.claude_probe_force,
    )
    return claude.select([from_file, from_probe], now, cfg.max_age_seconds)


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


def collect_at(
    cfg: Config,
    now: datetime | None = None,
    providers: list[str] | None = None,
    sensors: dict[str, Sensor] | None = None,
    refresh: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> tuple[list[ProviderReport], datetime]:
    """Read each requested provider once, in PROVIDERS order; return the reports and the time they hold at.

    Each sensor runs under one guard (any exception -> unknown). After ALL sensors return, one clock reading
    is taken and every report is finalized against it, so a reset that passes during a later provider's read
    still downgrades an earlier report. That reading is also the document time. `now` pins the clock (tests);
    `refresh` forces a Claude probe when the probe is enabled.
    """
    sensors = sensors or SENSORS
    if clock is None:
        clock = (lambda: now) if now is not None else (lambda: datetime.now(UTC))
    if refresh:
        cfg = replace(cfg, claude_probe_force=True)
    wanted = providers or list(PROVIDERS)
    raw = []
    for name in PROVIDERS:
        if name not in wanted:
            continue
        try:
            raw.append(sensors[name](cfg, clock()))
        except Exception as e:
            raw.append(unknown(name, "sensor", f"sensor failed ({type(e).__name__})"))
    end = clock()
    return [finalize(r, end, cfg.max_age_seconds) for r in raw], end


def collect(
    cfg: Config,
    now: datetime | None = None,
    providers: list[str] | None = None,
    sensors: dict[str, Sensor] | None = None,
    refresh: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> list[ProviderReport]:
    """collect_at without the time (the seam the planner uses)."""
    return collect_at(cfg, now, providers, sensors, refresh, clock)[0]
