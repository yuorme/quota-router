"""User configuration: ~/.config/quota-router/config.toml (optional; every key has a default).

max_age_seconds = 900          # older vendor data is reported as stale

[claude]
probe = true                   # run a tiny `claude -p` to read rate limits (spends a little quota)
probe_model = "haiku"
probe_min_interval_seconds = 900   # minimum time between ordinary probe attempts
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

[web]                          # `quota-router web`
port = 8787                    # binds 127.0.0.1 only
allowed_hosts = []             # extra Host header values, e.g. the `tailscale serve` name
project = "~/repo/.quota-router.toml"   # optional: show this project's role plans

[prices."gpt-6.2-sol"]         # ledger: blended API-equivalent price per million tokens
usd_per_mtok = 4.0
estimated = true
source = "https://..."

[pace]                         # advisory forecast; never gates (see pace.py)
enabled = true
margin_points = 15             # hot at target + 15 or above, cold at target - 15 or below
min_hours = { weekly = 12, five_hour = 1 }   # weekly hot starts can warn after 1 hour

overrides.json beside the config file is layered on top (see overrides.py).
"""

from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ._checks import finite_number
from .overrides import OverrideError, overrides_path_for, read_overrides, validate
from .policy import PolicyError, ProviderPolicy, parse_providers

DEFAULT_CONFIG_PATH = Path("~/.config/quota-router/config.toml")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Price:
    """A blended API-equivalent price per million tokens, for the ledger's usd_estimate (display only)."""

    usd_per_mtok: float
    estimated: bool = True
    source: str | None = None


@dataclass(frozen=True)
class PaceSettings:
    """`[pace]`: the advisory forecast (pace.py). It never gates; see README "Pace"."""

    enabled: bool = True
    margin_points: float = 15.0  # hot at target + margin or above, cold at target - margin or below
    min_hours_weekly: float = 12.0  # normal span for weekly and seven_day, except hot starts
    min_hours_five_hour: float = 1.0


@dataclass(frozen=True)
class Config:
    max_age_seconds: float = 900.0
    claude_probe: bool = True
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
    web_port: int = 8787
    web_allowed_hosts: tuple[str, ...] = ()
    web_project: Path | None = None
    web_keep_days: int = 90
    prices: dict[str, Price] = field(default_factory=dict)
    pace: PaceSettings = field(default_factory=PaceSettings)
    # Keys set by overrides.json (after validation), for `status` to mark them.
    overrides: dict[str, object] = field(default_factory=dict)


MAX_KEEP_DAYS = 36500  # [web] keep_days: history older than this many days is pruned by `record`


def expand_path(value: str | Path, source: str) -> str:
    """Expand before Path can normalize a literal ./~/ prefix into a home reference."""
    raw = os.fspath(value)
    try:
        if "\0" in raw:
            raise ValueError
        if not raw.startswith("~"):
            return raw
        expanded = os.path.expanduser(raw)
        if expanded == raw:  # expanduser leaves an unresolved home unchanged.
            raise ValueError
        return expanded
    except RuntimeError, ValueError, OSError:
        raise ConfigError(f"{source}: cannot expand home directory") from None


def default_state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME")
    return Path(expand_path(base or "~/.local/state", "XDG_STATE_HOME" if base else "HOME")) / "quota-router"


# Where the vendors' installers put their binaries when they are not on PATH.
_FALLBACK_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")


def resolve_binary(name: str) -> str | None:
    """Return an absolute path for `name`, or None. Absolute or relative paths are checked as given."""
    if os.sep in name:
        path = Path(name)  # Config parsing already expanded the binary path.
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    for d in _FALLBACK_DIRS:
        candidate = Path(expand_path(d, "HOME")) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _positive(value: object, key: str) -> float:
    """A finite, positive number (NaN, infinity and huge integers are rejected)."""
    number = finite_number(value)
    if number is None or number <= 0:
        raise ConfigError(f"{key} must be a finite positive number, got {value!r}")
    return number


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key} must be a non-empty string, got {value!r}")
    return value


def parse_config(data: dict) -> Config:
    """Build a Config from parsed TOML. Unknown keys are rejected so typos don't silently fall back."""
    allowed = {
        "": {"max_age_seconds", "claude", "codex", "gemini", "providers", "web", "prices", "pace"},
        "claude": {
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
    for name, section in sections.items():
        if "binary" in section:
            key = f"{name}.binary"
            binary = _text(section["binary"], key)
            if "\0" in binary or (os.sep in binary and binary.startswith("~")):
                binary = expand_path(binary, key)
            kwargs[f"{name}_binary"] = binary
        if "timeout_seconds" in section:
            key = f"{name}.timeout_seconds"
            kwargs[f"{name}_timeout_seconds"] = _positive(section["timeout_seconds"], key)
    if "providers" in data:
        try:
            kwargs["providers"] = parse_providers(data["providers"])
        except PolicyError as e:
            raise ConfigError(str(e)) from e
    if "web" in data:
        kwargs.update(_web_section(data["web"]))
    if "prices" in data:
        kwargs["prices"] = _prices(data["prices"])
    if "pace" in data:
        kwargs["pace"] = _pace(data["pace"])
    return Config(**{**cfg.__dict__, **kwargs})


def _pace(section: object) -> PaceSettings:
    if not isinstance(section, dict):
        raise ConfigError("[pace] must be a table")
    for key in section:
        if key not in {"enabled", "margin_points", "min_hours"}:
            raise ConfigError(f"unknown key pace.{key}")
    kwargs: dict[str, object] = {}
    if "enabled" in section:
        if not isinstance(section["enabled"], bool):
            raise ConfigError(f"pace.enabled must be true or false, got {section['enabled']!r}")
        kwargs["enabled"] = section["enabled"]
    if "margin_points" in section:
        margin = finite_number(section["margin_points"])
        if margin is None or margin < 0:
            got = section["margin_points"]
            raise ConfigError(f"pace.margin_points must be a finite number of at least 0, got {got!r}")
        kwargs["margin_points"] = margin
    if "min_hours" in section:
        table = section["min_hours"]
        if not isinstance(table, dict):
            raise ConfigError("pace.min_hours must be a table like { weekly = 12, five_hour = 1 }")
        for key, value in table.items():
            if key not in {"weekly", "five_hour"}:
                raise ConfigError(f"unknown key pace.min_hours.{key} (known: weekly, five_hour)")
            kwargs[f"min_hours_{key}"] = _positive(value, f"pace.min_hours.{key}")
    return PaceSettings(**kwargs)


def _web_section(section: object) -> dict[str, object]:
    if not isinstance(section, dict):
        raise ConfigError("[web] must be a table")
    for key in section:
        if key not in {"port", "allowed_hosts", "project", "keep_days"}:
            raise ConfigError(f"unknown key web.{key}")
    kwargs: dict[str, object] = {}
    if "port" in section:
        port = section["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ConfigError(f"web.port must be a whole number from 1 to 65535, got {port!r}")
        kwargs["web_port"] = port
    if "allowed_hosts" in section:
        hosts = section["allowed_hosts"]
        if not isinstance(hosts, list):
            raise ConfigError("web.allowed_hosts must be a list of host names")
        for i, host in enumerate(hosts):
            if not isinstance(host, str) or not host or any(c.isspace() or c in "/@" for c in host):
                raise ConfigError(f"web.allowed_hosts[{i}] must be a host name (optionally :port), got {host!r}")
        kwargs["web_allowed_hosts"] = tuple(h.lower() for h in hosts)
    if "project" in section:
        kwargs["web_project"] = Path(expand_path(_text(section["project"], "web.project"), "web.project"))
    if "keep_days" in section:
        days = section["keep_days"]
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_KEEP_DAYS:
            raise ConfigError(f"web.keep_days must be a whole number from 1 to {MAX_KEEP_DAYS}, got {days!r}")
        kwargs["web_keep_days"] = days
    return kwargs


def _prices(table: object) -> dict[str, Price]:
    if not isinstance(table, dict):
        raise ConfigError('[prices] must be a table of [prices."<model id>"] tables')
    prices = {}
    for model, entry in table.items():
        key = f"prices.{model!r}"
        if not isinstance(entry, dict):
            raise ConfigError(f"[{key}] must be a table")
        for k in entry:
            if k not in {"usd_per_mtok", "estimated", "source"}:
                raise ConfigError(f"unknown key {key}.{k}")
        if "usd_per_mtok" not in entry:
            raise ConfigError(f"{key} is missing usd_per_mtok")
        price = finite_number(entry["usd_per_mtok"])
        if price is None or price < 0:
            got = entry["usd_per_mtok"]
            raise ConfigError(f"{key}.usd_per_mtok must be a finite number of at least 0, got {got!r}")
        estimated = entry.get("estimated", True)
        if not isinstance(estimated, bool):
            raise ConfigError(f"{key}.estimated must be true or false, got {estimated!r}")
        source = _text(entry["source"], f"{key}.source") if "source" in entry else None
        prices[model] = Price(usd_per_mtok=price, estimated=estimated, source=source)
    return prices


def _claude_section(section: dict) -> dict[str, object]:
    kwargs: dict[str, object] = {}
    if "probe_state_file" in section:
        key = "claude.probe_state_file"
        kwargs["claude_probe_state_file"] = Path(expand_path(_text(section["probe_state_file"], key), key))
    if "probe" in section:
        if not isinstance(section["probe"], bool):
            raise ConfigError(f"claude.probe must be true or false, got {section['probe']!r}")
        kwargs["claude_probe"] = section["probe"]
    if "probe_model" in section:
        kwargs["claude_probe_model"] = _text(section["probe_model"], "claude.probe_model")
    if "probe_min_interval_seconds" in section:
        key = "claude.probe_min_interval_seconds"
        kwargs["claude_probe_min_interval_seconds"] = _positive(section["probe_min_interval_seconds"], key)
    return kwargs


@dataclass(frozen=True)
class Layers:
    """The parsed config.toml, the overrides layered on it, and the effective Config."""

    config_path: Path
    overrides_path: Path
    raw: dict
    overrides: dict[str, object]
    config: Config


def load_layers(path: str | Path | None = None) -> Layers:
    """Load config.toml, then overrides.json beside it. A missing default config file means defaults; a missing
    explicit one is an error. A missing overrides file means no overrides; an invalid one is an error naming the
    file and the key."""
    explicit = path is not None
    path = Path(
        expand_path(path if explicit else DEFAULT_CONFIG_PATH, "--config" if explicit else "default config")
    )
    data: dict = {}
    if path.exists():
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            raise ConfigError(f"{path}: {e}") from e
    elif explicit:
        raise ConfigError(f"{path}: not found")
    try:
        base = parse_config(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from e
    opath = overrides_path_for(path)
    try:
        values = read_overrides(opath)
        cfg = validate(data, values, parse_config, str(opath)) if values else base
    except OverrideError as e:
        raise ConfigError(str(e)) from e
    if values:
        cfg = Config(**{**cfg.__dict__, "overrides": dict(values)})
    return Layers(config_path=path, overrides_path=opath, raw=data, overrides=dict(values), config=cfg)


def load_config(path: str | Path | None = None) -> Config:
    """The effective config: config.toml with overrides.json applied (see load_layers)."""
    return load_layers(path).config
