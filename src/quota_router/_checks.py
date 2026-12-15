"""Shared value checks for config, policy, inventory and job-log input. Each returns None when invalid."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal


def finite_number(value: object) -> float | None:
    """A real, finite number. Booleans, NaN, infinities and integers too large for a float are rejected."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    try:
        number = float(value)
    except OverflowError, ValueError:
        return None
    return number if math.isfinite(number) else None


def finite_threshold(value: object) -> float | Decimal | None:
    """Validate the usual finite range without discarding a TOML threshold's decimal digits."""
    number = finite_number(value)
    return value if number is not None and isinstance(value, Decimal) else number


def utc(value: datetime) -> datetime | None:
    """Convert an aware datetime to UTC. None when it is naive or falls outside datetime's range in UTC."""
    if value.tzinfo is None:
        return None
    try:
        return value.astimezone(UTC)
    except OverflowError, ValueError:
        return None
