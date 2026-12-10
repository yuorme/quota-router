"""Shared value checks for config, policy, inventory and job-log input. Each returns None when invalid."""

from __future__ import annotations

import math
from datetime import UTC, datetime


def finite_number(value: object) -> float | None:
    """A real, finite number. Booleans, NaN, infinities and integers too large for a float are rejected."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def utc(value: datetime) -> datetime | None:
    """Convert an aware datetime to UTC. None when it is naive or falls outside datetime's range in UTC."""
    if value.tzinfo is None:
        return None
    try:
        return value.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
