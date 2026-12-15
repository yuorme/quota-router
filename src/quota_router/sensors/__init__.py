"""Sensors: one per vendor. `collect` is the seam the CLI (and the PR 2 planner) calls."""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic

from ..config import Config, resolve_binary
from ..model import ProviderReport, finalize, unknown
from . import claude_probe, codex, gemini

PROVIDERS = ("claude", "codex", "gemini")
logger = logging.getLogger(__name__)

Sensor = Callable[[Config, datetime], ProviderReport]


def read_claude(cfg: Config, now: datetime) -> ProviderReport:
    """Read Claude's rate limits from the probe or its cache."""
    if not cfg.claude_probe:
        return unknown("claude", claude_probe.SOURCE, "Claude probe disabled by [claude] probe = false")
    return claude_probe.read(
        binary=resolve_binary(cfg.claude_binary),
        model=cfg.claude_probe_model,
        timeout=cfg.claude_timeout_seconds,
        state_file=cfg.claude_probe_state_file,
        min_interval_seconds=cfg.claude_probe_min_interval_seconds,
        now=now,
        max_age_seconds=cfg.max_age_seconds,
        force=cfg.claude_probe_force,
    )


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
    """Read requested providers concurrently, returning reports in PROVIDERS order and the time they hold at.

    Each sensor runs under one guard (any exception -> unknown). After ALL sensors return, one clock reading
    is taken and every report is finalized against it, so a reset that passes during a slower provider's read
    still downgrades a faster report. That reading is also the document time. `now` pins the clock (tests);
    `refresh` forces a Claude probe when the probe is enabled.
    """
    sensors = sensors or SENSORS
    if clock is None:
        clock = (lambda: now) if now is not None else (lambda: datetime.now(UTC))
    if refresh:
        cfg = replace(cfg, claude_probe_force=True)

    def read(name: str) -> ProviderReport:
        start = monotonic()
        try:
            return sensors[name](cfg, clock())
        except Exception as e:
            return unknown(name, "sensor", f"sensor failed ({type(e).__name__})")
        finally:
            logger.debug("%s sensor took %.0f ms", name, (monotonic() - start) * 1000)

    wanted = [name for name in PROVIDERS if not providers or name in providers]
    with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
        raw = list(pool.map(read, wanted))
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
