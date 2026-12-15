"""Gemini / Antigravity sensor: runs `agy usage --json`.

The JSON shape is undocumented. Everything below was inferred from real output of agy on 2026-12-10, and each
assumption is enforced so a format change shows up as `unknown`, not as a wrong number:

- Top level: `status` is "SUCCESS" on success; `command.name` is "usage"; `command.data.groups` is a list.
  The human-readable tab-separated `response` text is ignored (the structured groups carry the same numbers).
- Each group has a `name` (a model pool, e.g. "Gemini Models", "Claude and GPT models") and `buckets`.
- Each bucket has `id`, `window` ("weekly" or "5h"), and `remaining_fraction` in [0, 1]: the share of the
  limit still available, so used_percent = (1 - remaining_fraction) * 100.
- `reset_time` is an ISO 8601 UTC time and may be absent. Absence was seen on untouched pools at 100% remaining
  and, on 2026-12-11, on a five-hour bucket at 0.37-1.0% used (that window seems to start at first use) while the
  weekly bucket carried one. A bucket with usage and no reset time is unknown (the shared rule in model.finalize),
  with one exemption: a five-hour bucket below model.GEMINI_IDLE_FIVE_HOUR_PERCENT (5%) keeps its window with
  `resets_at = None`, and the weekly window still gates. A five-hour bucket at or above 5%, or a weekly bucket,
  with usage and no reset time is still unknown.
- bucket ids are unique; a repeated id (or a repeated group/window pair) is unknown.
- every pool has both a weekly and a 5h bucket; a pool missing either makes the whole reading unknown.
- Running `agy usage` spends no model quota (it reports zero tokens and zero turns).

`agy -p /credits` is not used: it starts a model session, and wrapping `agy -p` is reportedly unsupported on
consumer plans.
"""

from __future__ import annotations

from datetime import datetime

from ..model import ProviderReport, Status, Window, decimal_percent, finalize, unknown
from ._proc import RunResult, run_command
from ._validate import ParseError, fail_closed, iso_datetime, loads, number, obj, optional, req, string

PROVIDER = "gemini"
SOURCE = "agy usage --json"
NAMES = {"weekly": ("weekly", 10080), "5h": ("five_hour", 300)}


@fail_closed(PROVIDER, SOURCE)
def parse_usage(raw: bytes, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    data = obj(loads(raw), "output")
    try:
        status = string(req(data, "status", "output"), "output.status")
        if status != "SUCCESS":
            return unknown(PROVIDER, SOURCE, f"agy reported a status other than SUCCESS; {HINT}")
        command = obj(req(data, "command", "output"), "output.command")
        name = string(req(command, "name", "output.command"), "output.command.name")
        if name != "usage":
            raise ParseError("output.command.name: expected 'usage'")
        payload = obj(req(command, "data", "output.command"), "output.command.data")
        groups = req(payload, "groups", "output.command.data")
        if not isinstance(groups, list):
            raise ParseError("output.command.data.groups: expected a list")
        windows = []
        bucket_ids: set[str] = set()
        for i, g in enumerate(groups):
            gpath = f"groups[{i}]"
            group = obj(g, gpath)
            group_name = string(req(group, "name", gpath), f"{gpath}.name")
            raw_windows: set[str] = set()
            buckets = req(group, "buckets", gpath)
            if not isinstance(buckets, list):
                raise ParseError(f"{gpath}.buckets: expected a list")
            for j, b in enumerate(buckets):
                bpath = f"{gpath}.buckets[{j}]"
                bucket = obj(b, bpath)
                bucket_id = string(req(bucket, "id", bpath), f"{bpath}.id")
                if bucket_id in bucket_ids:
                    raise ParseError(f"{bpath}.id: duplicate bucket id")
                bucket_ids.add(bucket_id)
                window = string(req(bucket, "window", bpath), f"{bpath}.window")
                if not window:
                    raise ParseError(f"{bpath}.window: empty")
                remaining = number(req(bucket, "remaining_fraction", bpath), f"{bpath}.remaining_fraction")
                if not 0 <= remaining <= 1:
                    raise ParseError(f"{bpath}.remaining_fraction: outside 0-1")
                wname, minutes = NAMES.get(window, (window, None))
                raw_windows.add(window)
                used = decimal_percent(remaining, fraction=True, remaining=True)
                windows.append(
                    Window(
                        name=wname,
                        used_percent=float(used),
                        exact_percent=used,
                        resets_at=optional(bucket, "reset_time", bpath, iso_datetime),
                        source=SOURCE,
                        observed_at=now,
                        group=group_name,
                        window_minutes=minutes,
                    )
                )
            missing = [name for tag, (name, _) in NAMES.items() if tag not in raw_windows]
            if missing:
                # A pool missing a bucket could hide an exhausted limit; the whole reading is incomplete.
                raise ParseError(f"{gpath}: missing its {', '.join(missing)} bucket")
    except ParseError as e:
        return unknown(PROVIDER, SOURCE, str(e))
    if not windows:
        return unknown(PROVIDER, SOURCE, "agy usage returned no buckets")
    report = ProviderReport(
        provider=PROVIDER, status=Status.OK, source=SOURCE, observed_at=now, windows=tuple(windows)
    )
    return finalize(report, now, max_age_seconds)


HINT = "run `agy usage` to see details"


def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    """Only a clean exit counts. Reasons carry the exit code, never agy's own output."""
    if run.error:
        return unknown(PROVIDER, SOURCE, f"agy usage {run.error}; {HINT}")
    if run.returncode != 0:
        return unknown(PROVIDER, SOURCE, f"agy usage exited {run.returncode}; {HINT}")
    return parse_usage(run.stdout, now=now, max_age_seconds=max_age_seconds)


def read(binary: str | None, *, timeout: float, now: datetime, max_age_seconds: float) -> ProviderReport:
    if binary is None:
        return unknown(PROVIDER, SOURCE, "agy binary not found; install Antigravity CLI or set [gemini] binary")
    run = run_command([binary, "usage", "--json"], timeout)
    return parse_run(run, now=now, max_age_seconds=max_age_seconds)
