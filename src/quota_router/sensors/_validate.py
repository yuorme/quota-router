"""Strict field readers for vendor JSON. Any missing or mistyped required field raises ParseError."""

from __future__ import annotations

import functools
import json
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation


class ParseError(ValueError):
    """Vendor output is missing a required field or has the wrong shape.

    Messages name the field and the expected type, never the vendor's value, so reports can't leak it.
    """


def fail_closed(provider: str, source: str, *, pair: bool = False) -> Callable:
    """Decorate a parser so that ANY exception becomes an `unknown` report (or (report, None) pair).

    ParseError keeps its field-level message; every other exception (overflow, date range, a bug) gets a
    generic reason. This is the one guard that keeps malformed vendor data from crashing the CLI.
    """
    from ..model import unknown

    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ParseError as e:
                report = unknown(provider, source, str(e))
            except Exception as e:
                report = unknown(provider, source, f"malformed {source} output ({type(e).__name__})")
            return (report, None) if pair else report

        return inner

    return wrap


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            # A repeated member could silently replace an earlier veto (e.g. a later "false" over "true").
            raise ParseError("JSON object has a duplicate key")
        result[key] = value
    return result


def _no_constants(name: str) -> object:
    raise ParseError("not valid JSON")  # NaN, Infinity and -Infinity are not JSON


# A valid surrogate pair decodes to one code point, so any surrogate left in a decoded string is unpaired.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _no_lone_surrogates(value: object) -> None:
    """An unpaired surrogate (e.g. a lone "\\ud800" escape) can't be encoded as UTF-8, so it would fail later,
    far from the parser (SQLite, output). Reject it here, in keys and strings alike."""
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if _SURROGATE.search(v):
                raise ParseError("JSON string has an unpaired surrogate")
        elif isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)


def loads(raw: bytes | str, *, decimal_floats: bool = False) -> object:
    """The one JSON decoder for vendor output and our own state: rejects invalid JSON, duplicate keys and
    unpaired surrogates. Fraction sensors need the literal decimal before any conversion to float."""
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_no_constants,
            parse_float=Decimal if decimal_floats else float,
        )
    except ParseError:
        raise
    except ValueError, UnicodeDecodeError, RecursionError, InvalidOperation:
        raise ParseError("not valid JSON") from None
    _no_lone_surrogates(value)
    return value


def _kind(value: object) -> str:
    return type(value).__name__


def obj(value: object, path: str) -> dict:
    if not isinstance(value, dict):
        raise ParseError(f"{path}: expected an object, got {_kind(value)}")
    return value


def req(d: dict, key: str, path: str) -> object:
    if key not in d or d[key] is None:
        raise ParseError(f"{path}.{key}: missing")
    return d[key]


def number(value: object, path: str) -> float:
    # bool is a subclass of int in Python; a JSON true is never a number.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ParseError(f"{path}: expected a number, got {_kind(value)}")
    try:
        result = float(value)
    except OverflowError:
        raise ParseError(f"{path}: number out of range") from None
    if not math.isfinite(result):
        raise ParseError(f"{path}: number is not finite")
    return result


def fraction(value: object, path: str) -> float | Decimal:
    """Keep JSON decimal literals intact. Direct parser callers may also supply ints and floats."""
    result = value if isinstance(value, Decimal) else number(value, path)
    if isinstance(result, Decimal) and not result.is_finite():
        raise ParseError(f"{path}: number is not finite")
    if not 0 <= result <= 1:
        raise ParseError(f"{path}: outside 0-1")
    return result


def integer(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParseError(f"{path}: expected an integer, got {_kind(value)}")
    return value


def string(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise ParseError(f"{path}: expected a string, got {_kind(value)}")
    return value


def boolean(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise ParseError(f"{path}: expected true/false, got {_kind(value)}")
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
    if isinstance(value, Decimal):
        value = float(value)
    seconds = integer(value, path) if not isinstance(value, float) else number(value, path)
    # Reject milliseconds or nonsense: anything outside 2001-2286 is not a Unix-seconds timestamp.
    if not 1_000_000_000 <= seconds < 10_000_000_000:
        raise ParseError(f"{path}: not a Unix timestamp in seconds")
    return datetime.fromtimestamp(seconds, UTC)


def iso_datetime(value: object, path: str) -> datetime:
    text = string(value, path)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise ParseError(f"{path}: not an ISO 8601 time") from e
    if dt.tzinfo is None:
        raise ParseError(f"{path}: time has no time zone")
    try:
        return dt.astimezone(UTC)
    except OverflowError, ValueError:
        raise ParseError(f"{path}: time out of range") from None


_DECIMAL = re.compile(r"-?[0-9]+(\.[0-9]+)?")


def decimal_string(value: object, path: str) -> str:
    text = string(value, path)
    if not _DECIMAL.fullmatch(text):
        raise ParseError(f"{path}: not a decimal number")
    return text


def non_negative_int(value: object, path: str) -> int:
    n = integer(value, path)
    if n < 0:
        raise ParseError(f"{path}: negative")
    return n
