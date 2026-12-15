"""Free-reset inventory: ~/.config/quota-router/free-resets.toml, maintained by the user.

A free reset is one extra full window of a provider's weekly quota, usable before `expires_at`. No vendor
reports these, so the user records them (`quota-router free-resets add`) and removes one when they spend it in
the vendor's UI (`quota-router free-resets use`).

[[free_reset]]
provider = "claude"
expires_at = 2026-12-15T00:00:00Z
note = "promo reset"
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ._checks import utc
from ._lock import locked
from .config import expand_path
from .model import iso
from .policy import PROVIDER_NAMES
from .sensors._proc import write_private_file

DEFAULT_FREE_RESETS_PATH = Path("~/.config/quota-router/free-resets.toml")


class FreeResetError(ValueError):
    pass


@dataclass(frozen=True)
class FreeReset:
    provider: str
    expires_at: datetime  # UTC
    note: str | None = None


def parse_time(value: str, key: str = "expires_at") -> datetime:
    """Parse an ISO 8601 time that carries a UTC offset (`Z` or `+hh:mm`)."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as e:
        raise FreeResetError(f"{key}: {value!r} is not an ISO 8601 time") from e
    return _aware(dt, key)


def _aware(dt: datetime, key: str) -> datetime:
    if dt.tzinfo is None:
        raise FreeResetError(f"{key}: {dt.isoformat()!r} has no UTC offset; write e.g. 2026-12-15T00:00:00Z")
    converted = utc(dt)
    if converted is None:
        raise FreeResetError(f"{key}: {dt.isoformat()!r} is out of range in UTC")
    return converted


def _entry(value: object, i: int) -> FreeReset:
    key = f"free_reset[{i}]"
    if not isinstance(value, dict):
        raise FreeResetError(f"{key} must be a table")
    for k in value:
        if k not in {"provider", "expires_at", "note"}:
            raise FreeResetError(f"unknown key {key}.{k}")
    provider = value.get("provider")
    if provider not in PROVIDER_NAMES:
        raise FreeResetError(f"{key}.provider must be one of {', '.join(PROVIDER_NAMES)}, got {provider!r}")
    raw = value.get("expires_at")
    if isinstance(raw, datetime):
        expires_at = _aware(raw, f"{key}.expires_at")
    elif isinstance(raw, str):
        expires_at = parse_time(raw, f"{key}.expires_at")
    else:
        raise FreeResetError(f"{key}.expires_at must be a date-time with a UTC offset, got {raw!r}")
    note = value.get("note")
    if note is not None and not isinstance(note, str):
        raise FreeResetError(f"{key}.note must be a string, got {note!r}")
    return FreeReset(provider=provider, expires_at=expires_at, note=note)


def parse_free_resets(data: dict) -> list[FreeReset]:
    for k in data:
        if k != "free_reset":
            raise FreeResetError(f"unknown key {k!r} (entries are [[free_reset]] tables)")
    raw = data.get("free_reset", [])
    if not isinstance(raw, list):
        raise FreeResetError("free_reset must be an array of tables ([[free_reset]])")
    return sorted((_entry(v, i) for i, v in enumerate(raw)), key=lambda r: (r.expires_at, r.provider))


def load_free_resets(path: Path) -> list[FreeReset]:
    """A missing file is an empty inventory; a malformed one is an error."""
    path = expand_path(path, "free resets file")
    if not path.exists():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise FreeResetError(f"{path}: {e}") from e
    try:
        return parse_free_resets(data)
    except FreeResetError as e:
        raise FreeResetError(f"{path}: {e}") from e


def toml_string(text: str) -> str:
    """A TOML basic string. Every control character (U+0000-U+001F and U+007F) is escaped."""
    out = []
    for ch in text:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def dump_free_resets(resets: list[FreeReset]) -> str:
    lines = ["# quota-router free-reset inventory; edit with `quota-router free-resets add|use`.", ""]
    for r in sorted(resets, key=lambda r: (r.expires_at, r.provider)):
        lines.append("[[free_reset]]")
        lines.append(f'provider = "{r.provider}"')
        lines.append(f"expires_at = {iso(r.expires_at)}")
        if r.note is not None:
            lines.append(f"note = {toml_string(r.note)}")
        lines.append("")
    return "\n".join(lines)


def save_free_resets(path: Path, resets: list[FreeReset]) -> None:
    """Write atomically and privately (mode 0600), so a crash never leaves a half-written inventory."""
    path = expand_path(path, "free resets file")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private_file(path, dump_free_resets(resets).encode("utf-8"))


def add_free_reset(path: Path, entry: FreeReset, then: Callable[[FreeReset], object] | None = None) -> object:
    """Load, add and save under the inventory lock, so concurrent edits never drop an entry. `then(entry)` runs
    after the save, still under the lock (the audit row); its result is returned."""
    path = expand_path(path, "free resets file")
    with locked(path):
        save_free_resets(path, [*load_free_resets(path), entry])
        return then(entry) if then is not None else None


def use_free_reset(
    path: Path, provider: str, now: datetime, then: Callable[[FreeReset], object] | None = None
) -> FreeReset:
    """Remove the provider's soonest-expiring unexpired reset under the inventory lock; return it. `then(used)`
    runs after the save, still under the lock."""
    path = expand_path(path, "free resets file")
    with locked(path):
        used, remaining = take_soonest(load_free_resets(path), provider, now)
        save_free_resets(path, remaining)
        if then is not None:
            then(used)
    return used


def take_soonest(resets: list[FreeReset], provider: str, now: datetime) -> tuple[FreeReset, list[FreeReset]]:
    """Remove the provider's soonest-expiring unexpired reset. Expired entries are left for the user to see."""
    usable = [r for r in resets if r.provider == provider and r.expires_at > now]
    if not usable:
        raise FreeResetError(f"no unexpired free reset recorded for {provider}")
    used = min(usable, key=lambda r: r.expires_at)
    remaining = list(resets)
    remaining.remove(used)
    return used, remaining
