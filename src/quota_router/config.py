"""User configuration: ~/.config/quota-router/config.toml (optional; every key has a default).

max_age_seconds = 900          # older vendor data is reported as stale

[claude]
rate_limits_file = "~/.claude/rate-limits.json"
probe = false                  # opt in: run a tiny `claude -p` to read rate limits (spends a little quota)
probe_model = "haiku"
probe_min_interval_seconds = 900   # reuse the cached probe reading while it is newer than this
binary = "claude"              # used by the probe only
timeout_seconds = 60           # probe timeout
probe_state_file = "~/.local/state/quota-router/claude-probe.json"   # default honours $XDG_STATE_HOME

[codex]
binary = "codex"               # name on PATH or absolute path
timeout_seconds = 20

[gemini]
binary = "agy"
timeout_seconds = 20

[providers.<name>]             # planning limits per provider; see policy.py
"""

from __future__ import annotations

import math
import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .policy import PolicyError, ProviderPolicy, parse_providers

DEFAULT_CONFIG_PATH = Path("~/.config/quota-router/config.toml")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    max_age_seconds: float = 900.0
    claude_rate_limits_file: Path = field(default_factory=lambda: Path("~/.claude/rate-limits.json").expanduser())
    claude_probe: bool = False
    claude_probe_model: str = "haiku"
    claude_probe_min_interval_seconds: float = 900.0
    claude_binary: str = "claude"
    claude_timeout_seconds: float = 60.0
    claude_probe_state_file: Path = field(default_factory=lambda: default_state_dir() / "claude-probe.json")
    # Runtime only (set by `status --refresh`, not read from TOML): run a fresh probe even if the cache is new.
    claude_probe_force: bool = False
    codex_binary: str = "codex"
    codex_timeout_seconds: float = 20.0
    gemini_binary: str = "agy"
    gemini_timeout_seconds: float = 20.0
    providers: dict[str, ProviderPolicy] = field(default_factory=dict)


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser() / "quota-router"


# Where the vendors' installers put their binaries when they are not on PATH.
_FALLBACK_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")


def resolve_binary(name: str) -> str | None:
    """Return an absolute path for `name`, or None. Absolute or relative paths are checked as given."""
    if os.sep in name:
        path = Path(name).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    for d in _FALLBACK_DIRS:
        candidate = Path(d).expanduser() / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _positive(value: object, key: str) -> float:
    """A finite, positive number (NaN, infinity and huge integers are rejected)."""
    try:
        number = float(value) if isinstance(value, int | float) and not isinstance(value, bool) else math.nan
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or number <= 0:
        raise ConfigError(f"{key} must be a finite positive number, got {value!r}")
    return number


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key} must be a non-empty string, got {value!r}")
    return value


def parse_config(data: dict) -> Config:
    """Build a Config from parsed TOML. Unknown keys are rejected so typos don't silently fall back."""
    allowed = {
        "": {"max_age_seconds", "claude", "codex", "gemini", "providers"},
        "claude": {
            "rate_limits_file",
            "probe",
            "probe_model",
            "probe_min_interval_seconds",
            "binary",
            "timeout_seconds",
            "probe_state_file",
        },
        "codex": {"binary", "timeout_seconds"},
        "gemini": {"binary", "timeout_seconds"},
    }
    for key in data:
        if key not in allowed[""]:
            raise ConfigError(f"unknown key {key!r}")
    sections = {}
    for name in ("claude", "codex", "gemini"):
        section = data.get(name, {})
        if not isinstance(section, dict):
            raise ConfigError(f"[{name}] must be a table")
        for key in section:
            if key not in allowed[name]:
                raise ConfigError(f"unknown key {name}.{key}")
        sections[name] = section

    cfg = Config()
    kwargs: dict[str, object] = {}
    if "max_age_seconds" in data:
        kwargs["max_age_seconds"] = _positive(data["max_age_seconds"], "max_age_seconds")
    kwargs.update(_claude_section(sections["claude"]))
    for name in ("codex", "gemini"):
        if "binary" in sections[name]:
            kwargs[f"{name}_binary"] = _text(sections[name]["binary"], f"{name}.binary")
        if "timeout_seconds" in sections[name]:
            key = f"{name}.timeout_seconds"
            kwargs[f"{name}_timeout_seconds"] = _positive(sections[name]["timeout_seconds"], key)
    if "providers" in data:
        try:
            kwargs["providers"] = parse_providers(data["providers"])
        except PolicyError as e:
            raise ConfigError(str(e)) from e
    return Config(**{**cfg.__dict__, **kwargs})


def _claude_section(section: dict) -> dict[str, object]:
    kwargs: dict[str, object] = {}
    for key in ("rate_limits_file", "probe_state_file"):
        if key in section:
            kwargs[f"claude_{key}"] = Path(_text(section[key], f"claude.{key}")).expanduser()
    if "probe" in section:
        if not isinstance(section["probe"], bool):
            raise ConfigError(f"claude.probe must be true or false, got {section['probe']!r}")
        kwargs["claude_probe"] = section["probe"]
    for key in ("probe_model", "binary"):
        if key in section:
            kwargs[f"claude_{key}"] = _text(section[key], f"claude.{key}")
    for key in ("probe_min_interval_seconds", "timeout_seconds"):
        if key in section:
            kwargs[f"claude_{key}"] = _positive(section[key], f"claude.{key}")
    return kwargs


def load_config(path: Path | None = None) -> Config:
    """Load the user config. A missing default file means defaults; a missing explicit file is an error."""
    explicit = path is not None
    path = (path or DEFAULT_CONFIG_PATH).expanduser()
    if not path.exists():
        if explicit:
            raise ConfigError(f"{path}: not found")
        return Config()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    try:
        return parse_config(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from e
