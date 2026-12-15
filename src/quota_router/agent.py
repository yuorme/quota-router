"""launchd agents (macOS): `quota-router record` every 10 minutes, and `quota-router web` kept running.

`quota-router agent install` writes ~/Library/LaunchAgents/dev.quota-router.record.plist and
dev.quota-router.web.plist and loads them with `launchctl bootstrap gui/<uid>`; `uninstall` boots them out and
removes the files; `status` shows whether each file exists and whether launchd has it loaded. The directory and
the launchctl runner are parameters, so tests never touch the real LaunchAgents directory or launchd.
"""

from __future__ import annotations

import os
import plistlib
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import default_state_dir, expand_path
from .sensors._proc import run_command

LAUNCH_AGENTS_DIR = Path("~/Library/LaunchAgents")
RECORD_LABEL = "dev.quota-router.record"
WEB_LABEL = "dev.quota-router.web"
RECORD_INTERVAL_SECONDS = 600
# Passed through to the agents so they find the vendor CLIs and the same state directory as the shell.
PASS_ENV = ("PATH", "HOME", "LANG", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")

Launchctl = Callable[[list[str]], tuple[int, str]]


def launchctl(args: list[str]) -> tuple[int, str]:
    result = run_command(["launchctl", *args], timeout=20)
    return (result.returncode if result.returncode is not None else -1), result.stdout.decode(errors="replace")


@dataclass(frozen=True)
class Agent:
    label: str
    path: Path
    plist: dict


def _base_args(config_path: str | Path | None) -> list[str]:
    args = [sys.executable, "-m", "quota_router"]
    if config_path is not None:
        args += ["--config", str(Path(expand_path(config_path, "--config")).resolve())]
    return args


def agents(
    directory: str | Path, *, config_path: str | Path | None, port: int, state_dir: Path | None = None
) -> list[Agent]:
    state_dir = state_dir or default_state_dir()
    logs = state_dir / "logs"
    env = {k: os.environ[k] for k in PASS_ENV if os.environ.get(k)}
    base = _base_args(config_path)
    record = {
        "Label": RECORD_LABEL,
        "ProgramArguments": [*base, "record"],
        "StartInterval": RECORD_INTERVAL_SECONDS,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": str(logs / "record.log"),
        "StandardErrorPath": str(logs / "record.log"),
        "EnvironmentVariables": env,
    }
    web = {
        "Label": WEB_LABEL,
        "ProgramArguments": [*base, "web", "--port", str(port)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "web.log"),
        "StandardErrorPath": str(logs / "web.log"),
        "EnvironmentVariables": env,
    }
    directory = Path(expand_path(directory, "--dir"))
    return [
        Agent(RECORD_LABEL, directory / f"{RECORD_LABEL}.plist", record),
        Agent(WEB_LABEL, directory / f"{WEB_LABEL}.plist", web),
    ]


def _domain() -> str:
    return f"gui/{os.getuid()}"


def install(items: list[Agent], *, run: Launchctl | None, state_dir: Path | None = None) -> list[str]:
    """Write each plist (replacing a loaded one) and, with a runner, load it. Returns log lines."""
    state_dir = state_dir or default_state_dir()
    # mkdir's mode only applies to the last directory, so create the state directory itself 0700 first.
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (state_dir / "logs").mkdir(exist_ok=True, mode=0o700)
    lines = []
    for a in items:
        a.path.parent.mkdir(parents=True, exist_ok=True)
        if run is not None:
            run(["bootout", f"{_domain()}/{a.label}"])  # ignore failure: it may not be loaded
        a.path.write_bytes(plistlib.dumps(a.plist))
        lines.append(f"wrote {a.path}")
        if run is not None:
            code, _ = run(["bootstrap", _domain(), str(a.path)])
            lines.append(
                f"loaded {a.label}" if code == 0 else f"launchctl bootstrap {a.label} failed (exit {code})"
            )
    return lines


def uninstall(items: list[Agent], *, run: Launchctl | None) -> list[str]:
    lines = []
    for a in items:
        if run is not None:
            code, _ = run(["bootout", f"{_domain()}/{a.label}"])
            if code == 0:
                lines.append(f"unloaded {a.label}")
        if a.path.exists():
            a.path.unlink()
            lines.append(f"removed {a.path}")
    return lines or ["nothing installed"]


def status(items: list[Agent], *, run: Launchctl | None) -> list[dict]:
    out = []
    for a in items:
        loaded = None
        if run is not None:
            code, _ = run(["print", f"{_domain()}/{a.label}"])
            loaded = code == 0
        out.append({"label": a.label, "path": str(a.path), "installed": a.path.exists(), "loaded": loaded})
    return out
