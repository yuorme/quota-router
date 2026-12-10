"""Strict field readers for vendor JSON. Any missing or mistyped required field raises ParseError."""

from __future__ import annotations

import math
from datetime import UTC, datetime


class ParseError(ValueError):
    """Vendor output is missing a required field or has the wrong shape."""


def obj(value: object, path: str) -> dict:
    if not isinstance(value, dict):
        raise ParseError(f"{path}: expected an object, got {type(value).__name__}")
    return value


def req(d: dict, key: str, path: str) -> object:
    if key not in d or d[key] is None:
        raise ParseError(f"{path}.{key}: missing")
    return d[key]


def number(value: object, path: str) -> float:
    # bool is a subclass of int in Python; a JSON true is never a number.
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ParseError(f"{path}: expected a number, got {value!r}")
    return float(value)


def integer(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParseError(f"{path}: expected an integer, got {value!r}")
    return value


def string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise ParseError(f"{path}: expected a string, got {value!r}")
    return value


def boolean(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise ParseError(f"{path}: expected true/false, got {value!r}")
    return value


def optional(d: dict, key: str, path: str, reader):
    value = d.get(key)
    return None if value is None else reader(value, f"{path}.{key}")


def percent(value: object, path: str) -> float:
    p = number(value, path)
    if not 0 <= p <= 100:
        raise ParseError(f"{path}: percentage {p} outside 0-100")
    return p


def epoch_seconds(value: object, path: str) -> datetime:
    seconds = integer(value, path) if not isinstance(value, float) else number(value, path)
    # Reject milliseconds or nonsense: anything outside 2001-2286 is not a Unix-seconds timestamp.
    if not 1_000_000_000 <= seconds < 10_000_000_000:
        raise ParseError(f"{path}: {value!r} is not a Unix timestamp in seconds")
    return datetime.fromtimestamp(seconds, UTC)


def iso_datetime(value: object, path: str) -> datetime:
    text = string(value, path)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise ParseError(f"{path}: {text!r} is not an ISO 8601 time") from e
    if dt.tzinfo is None:
        raise ParseError(f"{path}: {text!r} has no time zone")
    return dt.astimezone(UTC)
