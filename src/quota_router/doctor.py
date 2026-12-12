"""`quota-router doctor`: check each sensor's prerequisites and say how to fix what fails."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .config import Config, resolve_binary
from .model import Status
from .sensors import PROVIDERS, SENSORS, Sensor


@dataclass(frozen=True)
class Check:
    provider: str
    name: str
    ok: bool
    detail: str
    fix: str | None = None


CLAUDE_DISABLED_FIX = "Set [claude] probe = true in the config or enable the probe in dashboard Settings."
CLAUDE_BIN_FIX = "Install Claude Code, or set [claude] binary in the config file (the probe runs `claude -p`)."
CLAUDE_PROBE_FIX = (
    "Run `quota-router status --refresh --provider claude` to see the probe error. Check that `claude -p hi` "
    "works and that you are signed in with a Claude.ai subscription."
)
CODEX_BIN_FIX = "Install the Codex CLI, or set [codex] binary in ~/.config/quota-router/config.toml."
CODEX_READ_FIX = (
    "Run `codex login` (ChatGPT sign-in). If you use an API key or a custom provider, Codex has no plan "
    "limits to report."
)
GEMINI_BIN_FIX = "Install the Antigravity CLI (agy), or set [gemini] binary in the config file."
GEMINI_READ_FIX = "Run `agy usage` by hand; sign in to Antigravity if it asks."


def run_doctor(
    cfg: Config,
    now: datetime,
    providers: list[str] | None = None,
    sensors: dict[str, Sensor] | None = None,
    resolve: Callable[[str], str | None] = resolve_binary,
) -> list[Check]:
    sensors = sensors or SENSORS
    wanted = providers or list(PROVIDERS)
    checks: list[Check] = []

    for provider, binary, label, bin_fix, read_fix in (
        ("claude", cfg.claude_binary, "probe rate limits", CLAUDE_BIN_FIX, CLAUDE_PROBE_FIX),
        ("codex", cfg.codex_binary, "app-server rate limits", CODEX_BIN_FIX, CODEX_READ_FIX),
        ("gemini", cfg.gemini_binary, "agy usage", GEMINI_BIN_FIX, GEMINI_READ_FIX),
    ):
        if provider not in wanted:
            continue
        if provider == "claude" and not cfg.claude_probe:
            checks.append(Check(provider, "probe", False, "disabled by configuration", CLAUDE_DISABLED_FIX))
            continue
        path = resolve(binary)
        if path is None:
            checks.append(Check(provider, "binary", False, f"{binary!r} not found", bin_fix))
            continue
        checks.append(Check(provider, "binary", True, path))
        report = sensors[provider](cfg, now)
        if report.status is Status.OK:
            checks.append(Check(provider, label, True, f"ok ({len(report.windows)} windows)"))
        else:
            checks.append(Check(provider, label, False, f"{report.status}: {report.reason}", read_fix))
    return checks


def format_checks(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        mark = "PASS" if c.ok else "FAIL"
        lines.append(f"[{mark}] {c.provider}: {c.name}: {c.detail}")
        if c.fix:
            lines.append(f"       fix: {c.fix}")
    return "\n".join(lines)
