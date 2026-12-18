"""Overrides layer: ~/.config/quota-router/overrides.json, layered over config.toml (which is never rewritten).

{"version": 1, "values": {"providers.codex.allow_credits": true, "providers.claude.stop_at.five_hour": 90}}

Only the keys `editable_keys()` lists can be overridden: `allow_credits`, `stop_at.<window>` and
`max_concurrent` per provider, the orchestrator's `orchestrator_floor.reserve` (when config.toml sets a floor) and
`claude.probe`. The loader applies each override to the parsed TOML and runs the ordinary config validation, so an
override is checked exactly like the same value in config.toml. An invalid file, an unknown key or a value the
config would reject is an error naming the file and the key (exit 2): overrides are never silently ignored.

The file sits next to the config file in use (`overrides.json` beside `config.toml`). Edits go through
`set_override`, which holds the shared lock on the file across read-validate-write and writes it atomically with
mode 0600.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from ._checks import finite_number
from ._lock import locked
from .model import ProviderReport, Status
from .policy import PROVIDER_NAMES, WEEK_DAYS, DailySchedule, ProviderPolicy

OVERRIDES_VERSION = 1
OVERRIDES_FILE = "overrides.json"

# Windows each provider reports (the WINDOW column of `status`); their stop_at is editable.
PROVIDER_WINDOWS = {
    "claude": ("five_hour", "seven_day"),
    "codex": ("five_hour", "weekly"),
    "gemini": ("five_hour", "weekly"),
}


class OverrideError(ValueError):
    pass


def overrides_path_for(config_path: Path) -> Path:
    return config_path.parent / OVERRIDES_FILE


def _table(raw: dict, *keys: str) -> dict:
    """raw[keys[0]][keys[1]]..., or {} when any level is missing or not a table."""
    node: object = raw
    for k in keys:
        if not isinstance(node, dict):
            return {}
        node = node.get(k, {})
    return node if isinstance(node, dict) else {}


def editable_keys(raw: dict) -> dict[str, str]:
    """Every key the web page may override, with its type: "bool", "percent" or "int".

    `raw` is the parsed config.toml: `orchestrator_floor.reserve` is editable only where it sets a floor, and a
    `stop_at` window config.toml names is editable even when the provider doesn't normally report it."""
    keys = {"claude.probe": "bool"}
    for p in PROVIDER_NAMES:
        keys[f"providers.{p}.allow_credits"] = "bool"
        windows = list(PROVIDER_WINDOWS[p])
        windows += [w for w in _table(raw, "providers", p, "stop_at") if isinstance(w, str) and w not in windows]
        for w in windows:
            keys[f"providers.{p}.stop_at.{w}"] = "percent"
        if _table(raw, "providers", p, "orchestrator_floor"):
            keys[f"providers.{p}.orchestrator_floor.reserve"] = "percent"
        keys[f"providers.{p}.max_concurrent"] = "int"
    return keys


def _split(key: str) -> list[str]:
    """A dotted key into its parts. Window names never contain dots (the keys come from `editable_keys`)."""
    parts = key.split(".")
    if parts[0] == "providers" and len(parts) > 4:
        return [*parts[:3], ".".join(parts[3:])]  # a stop_at window name with a dot, from config.toml
    return parts


def check_type(key: str, kind: str, value: object) -> object:
    """The JSON value's type, before the config's own range checks."""
    if kind == "bool":
        if not isinstance(value, bool):
            raise OverrideError(f"{key} must be true or false, got {value!r}")
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise OverrideError(f"{key} must be a whole number, got {value!r}")
        return value
    number = finite_number(value)
    if number is None:
        raise OverrideError(f"{key} must be a finite number, got {value!r}")
    return value


def apply(raw: dict, values: dict[str, object]) -> dict:
    """A deep copy of the parsed config.toml with each override written at its dotted key."""
    merged = copy.deepcopy(raw)
    for key, value in values.items():
        parts = _split(key)
        node = merged
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise OverrideError(f"{key}: config.toml has a non-table at {part!r}")
            node = child
        node[parts[-1]] = value
    return merged


def read_overrides(path: Path) -> dict[str, object]:
    """The `values` of the overrides file ({} when it doesn't exist). Shape and types are checked here; keys
    against the config by `validate`."""
    from .sensors._proc import read_regular_file  # imported here: the sensors package imports config
    from .sensors._validate import ParseError, loads

    if not path.exists():
        return {}
    try:
        doc = loads(read_regular_file(path))
    except (OSError, ParseError) as e:
        raise OverrideError(f"{path}: {e}") from e
    if not isinstance(doc, dict) or set(doc) != {"version", "values"}:
        raise OverrideError(f'{path}: must be {{"version": {OVERRIDES_VERSION}, "values": {{...}}}}')
    if doc["version"] != OVERRIDES_VERSION or isinstance(doc["version"], bool):
        raise OverrideError(f"{path}: version must be {OVERRIDES_VERSION}, got {doc['version']!r}")
    values = doc["values"]
    if not isinstance(values, dict):
        raise OverrideError(f"{path}: values must be an object")
    return values


def validate(raw: dict, values: dict[str, object], parse: Callable[[dict], object], where: str) -> object:
    """Check every override against the config and return parse(merged). `parse` raises ValueError on a bad
    config; each override is applied alone first so the error names its key. `where` prefixes messages."""
    keys = editable_keys(raw)
    for key, value in values.items():
        kind = keys.get(key)
        if kind is None:
            raise OverrideError(f"{where}: {key}: not an editable key")
        try:
            check_type(key, kind, value)
            parse(apply(raw, {key: value}))
        except ValueError as e:
            raise OverrideError(f"{where}: {key}: {e}") from e
    try:
        return parse(apply(raw, values))
    except ValueError as e:
        raise OverrideError(f"{where}: {e}") from e


def write_overrides(path: Path, values: dict[str, object]) -> None:
    from .sensors._proc import write_private_file

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"version": OVERRIDES_VERSION, "values": dict(sorted(values.items()))}
    write_private_file(path, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))


def set_override(
    path: Path,
    raw: dict,
    key: str,
    value: object,
    parse: Callable[[dict], object],
    then: Callable[[dict, dict], object] | None = None,
) -> object:
    """Set (or, with value None, remove) one override under the file's lock.

    The whole file is re-read and validated inside the lock, so concurrent edits never drop a key and an invalid
    result is never written. `then(old_values, new_values)` runs after the write, still under the lock, so what
    it reports (the response, the audit row) is exactly this update; its result is returned. Without `then`,
    returns (old, new) override values."""
    keys = editable_keys(raw)
    if key not in keys:
        raise OverrideError(f"{key}: not an editable key")
    if value is not None:
        check_type(key, keys[key], value)
    with locked(path):
        values = read_overrides(path)
        previous = dict(values)
        old = values.get(key)
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
        validate(raw, values, parse, str(path))
        write_overrides(path, values)
        if then is not None:
            return then(previous, dict(values))
    return old, value


def _schedule_for_key(key: str, cfg: object) -> DailySchedule | None:
    parts = _split(key)
    if len(parts) == 4 and parts[0] == "providers" and parts[2] == "stop_at":
        policy: ProviderPolicy = cfg.providers.get(parts[1], ProviderPolicy())
        return policy.schedule_for(parts[3])
    return None


def schedule_dict(
    provider: str,
    window: str,
    schedule: DailySchedule,
    reports: Mapping[str, ProviderReport] | None = None,
    now: datetime | None = None,
) -> dict:
    """Serialize a DailySchedule with today's effective limit and day when a fresh reading is available."""
    effective: float | None = None
    day: int | None = None
    if reports is not None and now is not None:
        report = reports.get(provider)
        if report is not None and report.status is Status.OK:
            w = next((w for w in report.windows if w.name == window), None)
            if w is not None and w.resets_at is not None and w.resets_at > now:
                effective, day = schedule.effective_at(w.resets_at, now)
    return {
        "per_day": schedule.per_day,
        "max": schedule.max,
        "pace_target": schedule.pace_target,
        "effective": effective,
        "day": day,
        "days": WEEK_DAYS,
        "label": schedule.describe(day),
    }


def effective_value(key: str, cfg: object) -> object:
    """The value a key has in the effective config (after overrides)."""
    if key == "claude.probe":
        return cfg.claude_probe
    parts = _split(key)
    policy: ProviderPolicy = cfg.providers.get(parts[1], ProviderPolicy())
    field = parts[2]
    if field == "allow_credits":
        return policy.allow_credits
    if field == "max_concurrent":
        return policy.max_concurrent
    if field == "stop_at":
        if policy.schedule_for(parts[3]) is not None:
            return None
        return policy.stop_for(parts[3])
    if field == "orchestrator_floor":
        return policy.orchestrator_floor.reserve if policy.orchestrator_floor else None
    raise KeyError(key)


def in_config(key: str, raw: dict) -> bool:
    parts = _split(key)
    return parts[-1] in _table(raw, *parts[:-1])


def settings(
    raw: dict,
    values: dict[str, object],
    cfg: object,
    *,
    reports: Mapping[str, ProviderReport] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Every editable key with its effective value, its source and its type."""
    out = []
    for key, kind in editable_keys(raw).items():
        source = "override" if key in values else ("config" if in_config(key, raw) else "default")
        schedule = _schedule_for_key(key, cfg)
        if schedule is not None:
            parts = _split(key)
            info = schedule_dict(parts[1], parts[3], schedule, reports, now)
            out.append({"key": key, "value": info["effective"], "source": source, "type": kind, "schedule": info})
        else:
            out.append({"key": key, "value": effective_value(key, cfg), "source": source, "type": kind})
    return out
