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


CLAUDE_FIX = (
    "Add contrib/claude-statusline-snippet.sh to your Claude Code status line command (see README), then "
    "send any message in a Claude Code session; the file is rewritten after each reply."
)
CLAUDE_STALE_FIX = (
    "Use any Claude Code session to refresh it (the file only updates after an API reply). If it never "
    "updates, run your status line command by hand with a sample input and check that it writes the file; "
    "rate_limits are only sent for Claude.ai subscription logins."
)
PROBE_HINT = (
    " If your sessions run where the status line never executes (desktop app, SDK harnesses), enable the "
    "probe instead: add `[claude]` `probe = true` to ~/.config/quota-router/config.toml. Each probe is a "
    "one-turn Haiku request that spends a little Claude quota; readings are cached for "
    "probe_min_interval_seconds (default 900)."
)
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

    def data_check(provider: str, label: str, fix: str, stale_fix: str | None = None) -> None:
        report = sensors[provider](cfg, now)
        if report.status is Status.OK:
            checks.append(Check(provider, label, True, f"ok ({len(report.windows)} windows)"))
        else:
            use = stale_fix if (report.status is Status.STALE and stale_fix) else fix
            checks.append(Check(provider, label, False, f"{report.status}: {report.reason}", use))

    if "claude" in wanted:
        path = cfg.claude_rate_limits_file
        if cfg.claude_probe:
            binary = resolve(cfg.claude_binary)
            if binary is None:
                checks.append(Check("claude", "binary", False, f"{cfg.claude_binary!r} not found", CLAUDE_BIN_FIX))
            else:
                checks.append(Check("claude", "binary", True, binary))
            state = "present" if path.is_file() else "absent"
            checks.append(Check("claude", "rate-limits file", True, f"{path} {state} (optional with the probe)"))
            data_check("claude", "rate limits (file or probe)", CLAUDE_PROBE_FIX)
        elif path.is_file():
            checks.append(Check("claude", "rate-limits file", True, str(path)))
            data_check("claude", "rate-limits data", CLAUDE_FIX + PROBE_HINT, CLAUDE_STALE_FIX + PROBE_HINT)
        else:
            checks.append(Check("claude", "rate-limits file", False, f"{path} not found", CLAUDE_FIX + PROBE_HINT))

    for provider, binary, label, bin_fix, read_fix in (
        ("codex", cfg.codex_binary, "app-server rate limits", CODEX_BIN_FIX, CODEX_READ_FIX),
        ("gemini", cfg.gemini_binary, "agy usage", GEMINI_BIN_FIX, GEMINI_READ_FIX),
    ):
        if provider not in wanted:
            continue
        path = resolve(binary)
        if path is None:
            checks.append(Check(provider, "binary", False, f"{binary!r} not found", bin_fix))
            continue
        checks.append(Check(provider, "binary", True, path))
        data_check(provider, label, read_fix)
    return checks


def format_checks(checks: list[Check]) -> str:
    lines = []
    for c in checks:
        mark = "PASS" if c.ok else "FAIL"
        lines.append(f"[{mark}] {c.provider}: {c.name}: {c.detail}")
        if c.fix:
            lines.append(f"       fix: {c.fix}")
    return "\n".join(lines)
