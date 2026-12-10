"""Claude sensor: reads the rate limits that Claude Code hands to its status line command.

Claude Code passes `rate_limits` (five_hour / seven_day windows with `used_percentage` and `resets_at`) to the
status line command on every refresh. A status line snippet (contrib/claude-statusline-snippet.sh) saves them to
a JSON file; this sensor only reads that file. It never calls an Anthropic endpoint and never touches Claude.ai
credentials.

File shape (extra keys are ignored):

    {"five_hour": {"used_percentage": 42, "resets_at": 1796459400},
     "seven_day": {"used_percentage": 65, "resets_at": 1796778000},
     "updated": 1796459123,       # when the status line last wrote the file (Unix seconds)
     "source_at": 1796459123}     # optional: time of the API reply these numbers came from (0 = unknown)

A window object may carry its own `source_at`. The observation time of a window is its own `source_at`, else
the file's `source_at`, else `updated`; the report's observation time is the oldest of them.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from ..model import ProviderReport, Status, Window, apply_freshness, unknown
from ._validate import ParseError, epoch_seconds, integer, obj, optional, percent, req

PROVIDER = "claude"
KNOWN_MINUTES = {"five_hour": 300, "seven_day": 10080}
_META_KEYS = {"updated", "source_at"}


def _source_time(d: dict, path: str) -> datetime | None:
    value = d.get("source_at")
    if value is None or (integer(value, f"{path}.source_at") == 0):
        return None  # 0 is what the status line writes when it could not read its transcript
    return epoch_seconds(value, f"{path}.source_at")


def parse_rate_limits_file(
    raw: bytes, *, source: str, now: datetime, max_age_seconds: float
) -> ProviderReport:
    try:
        data = obj(json.loads(raw), "file")
    except (ValueError, UnicodeDecodeError) as e:
        return unknown(PROVIDER, source, f"not valid JSON: {e}")
    try:
        updated = epoch_seconds(req(data, "updated", "file"), "file.updated")
        file_observed = _source_time(data, "file") or updated
        windows = []
        for name, value in sorted(data.items()):
            if name in _META_KEYS or not isinstance(value, dict):
                continue
            path = f"file.{name}"
            windows.append(
                Window(
                    name=name,
                    used_percent=percent(
                        req(value, "used_percentage", path), f"{path}.used_percentage"
                    ),
                    resets_at=optional(value, "resets_at", path, epoch_seconds),
                    source=source,
                    observed_at=_source_time(value, path) or file_observed,
                    window_minutes=KNOWN_MINUTES.get(name),
                )
            )
    except ParseError as e:
        return unknown(PROVIDER, source, str(e))
    if not windows:
        return unknown(PROVIDER, source, "file has no rate-limit windows")
    report = ProviderReport(
        provider=PROVIDER,
        status=Status.OK,
        source=source,
        observed_at=min(w.observed_at for w in windows),
        windows=tuple(windows),
    )
    return apply_freshness(report, now, max_age_seconds)


def read(path: Path, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    source = f"file:{path}"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return unknown(
            PROVIDER,
            source,
            f"{path} not found; add contrib/claude-statusline-snippet.sh to your Claude Code status line",
        )
    except OSError as e:
        return unknown(PROVIDER, source, f"cannot read {path}: {e}")
    return parse_rate_limits_file(raw, source=source, now=now, max_age_seconds=max_age_seconds)
