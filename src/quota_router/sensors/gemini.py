"""Gemini / Antigravity sensor: runs `agy usage --json`.

The JSON shape is undocumented. Everything below was inferred from real output of agy on 2026-12-10, and each
assumption is enforced so a format change shows up as `unknown`, not as a wrong number:

- Top level: `status` is "SUCCESS" on success; `command.name` is "usage"; `command.data.groups` is a list.
  The human-readable tab-separated `response` text is ignored (the structured groups carry the same numbers).
- Each group has a `name` (a model pool, e.g. "Gemini Models", "Claude and GPT models") and `buckets`.
- Each bucket has `id`, `window` ("weekly" or "5h"), and `remaining_fraction` in [0, 1]: the share of the
  limit still available, so used_percent = (1 - remaining_fraction) * 100.
- `reset_time` is an ISO 8601 UTC time and may be absent; absence is read as "no reset scheduled" (seen on
  untouched pools at 100% remaining), so the window's resets_at is None.
- Running `agy usage` spends no model quota (it reports zero tokens and zero turns).

`agy -p /credits` is not used: it starts a model session, and wrapping `agy -p` is reportedly unsupported on
consumer plans.
"""

from __future__ import annotations

import json
from datetime import datetime

from ..model import ProviderReport, Status, Window, apply_freshness, unknown
from ._proc import RunResult, run_command
from ._validate import ParseError, iso_datetime, number, obj, optional, req, string

PROVIDER = "gemini"
SOURCE = "agy usage --json"
NAMES = {"weekly": ("weekly", 10080), "5h": ("five_hour", 300)}


def parse_usage(raw: bytes, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    try:
        data = obj(json.loads(raw), "output")
    except (ValueError, UnicodeDecodeError) as e:
        return unknown(PROVIDER, SOURCE, f"not valid JSON: {e}")
    try:
        status = string(req(data, "status", "output"), "output.status")
        if status != "SUCCESS":
            return unknown(PROVIDER, SOURCE, f"agy reported status {status!r}")
        command = obj(req(data, "command", "output"), "output.command")
        name = string(req(command, "name", "output.command"), "output.command.name")
        if name != "usage":
            raise ParseError(f"output.command.name: expected 'usage', got {name!r}")
        payload = obj(req(command, "data", "output.command"), "output.command.data")
        groups = req(payload, "groups", "output.command.data")
        if not isinstance(groups, list):
            raise ParseError("output.command.data.groups: expected a list")
        windows = []
        for i, g in enumerate(groups):
            gpath = f"groups[{i}]"
            group = obj(g, gpath)
            group_name = string(req(group, "name", gpath), f"{gpath}.name")
            buckets = req(group, "buckets", gpath)
            if not isinstance(buckets, list):
                raise ParseError(f"{gpath}.buckets: expected a list")
            for j, b in enumerate(buckets):
                bpath = f"{gpath}.buckets[{j}]"
                bucket = obj(b, bpath)
                string(req(bucket, "id", bpath), f"{bpath}.id")
                window = string(req(bucket, "window", bpath), f"{bpath}.window")
                remaining = number(
                    req(bucket, "remaining_fraction", bpath), f"{bpath}.remaining_fraction"
                )
                if not 0 <= remaining <= 1:
                    raise ParseError(f"{bpath}.remaining_fraction: {remaining} outside 0-1")
                wname, minutes = NAMES.get(window, (window, None))
                windows.append(
                    Window(
                        name=wname,
                        used_percent=round((1 - remaining) * 100, 4),
                        resets_at=optional(bucket, "reset_time", bpath, iso_datetime),
                        source=SOURCE,
                        observed_at=now,
                        group=group_name,
                        window_minutes=minutes,
                    )
                )
    except ParseError as e:
        return unknown(PROVIDER, SOURCE, str(e))
    if not windows:
        return unknown(PROVIDER, SOURCE, "agy usage returned no buckets")
    report = ProviderReport(
        provider=PROVIDER, status=Status.OK, source=SOURCE, observed_at=now, windows=tuple(windows)
    )
    return apply_freshness(report, now, max_age_seconds)


def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    if run.error:
        return unknown(PROVIDER, SOURCE, f"agy usage: {run.error}")
    if run.returncode != 0:
        tail = run.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        hint = f": {tail[0][:200]}" if tail else ""
        return unknown(PROVIDER, SOURCE, f"agy usage exited {run.returncode}{hint}")
    return parse_usage(run.stdout, now=now, max_age_seconds=max_age_seconds)


def read(
    binary: str | None, *, timeout: float, now: datetime, max_age_seconds: float
) -> ProviderReport:
    if binary is None:
        return unknown(
            PROVIDER, SOURCE, "agy binary not found; install Antigravity CLI or set [gemini] binary"
        )
    run = run_command([binary, "usage", "--json"], timeout)
    return parse_run(run, now=now, max_age_seconds=max_age_seconds)
