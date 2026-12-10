"""Codex sensor: asks `codex app-server` for the account's rate limits over JSON-RPC (stdio).

Protocol (from `codex app-server generate-json-schema`, codex-cli 0.172.0): send `initialize` (id 1) with
`clientInfo`, the `initialized` notification, then `account/rateLimits/read` (id 2). The server exits on stdin
EOF before answering, so stdin stays open until the id-2 reply arrives. One request, then close.

Response (GetAccountRateLimitsResponse): `rateLimits` (required, a RateLimitSnapshot) and optionally
`rateLimitsByLimitId` (limit id -> RateLimitSnapshot), `ordinaryUsageAllowed`, `rateLimitResetCredits`
(`availableCount`). A snapshot has `primary` / `secondary` windows (`usedPercent` int, `windowDurationMins`,
`resetsAt` Unix seconds), `credits` (`hasCredits`, `unlimited`, `balance` decimal string), `planType`,
`rateLimitReachedType`, `spendControlReached`. `accountId` is deliberately not read.
"""

from __future__ import annotations

import json
from datetime import datetime

from .. import __version__
from ..model import Credits, ProviderReport, Status, Window, finalize, unknown
from ._proc import RunResult, run_until
from ._validate import (
    ParseError,
    boolean,
    decimal_string,
    epoch_seconds,
    fail_closed,
    integer,
    loads,
    non_negative_int,
    obj,
    optional,
    percent,
    req,
    string,
)

PROVIDER = "codex"
SOURCE = "codex app-server account/rateLimits/read"
NAMES_BY_MINUTES = {300: "five_hour", 10080: "weekly"}

INIT_ID = 1
READ_ID = 2


def request_lines() -> list[bytes]:
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": INIT_ID,
            "method": "initialize",
            "params": {"clientInfo": {"name": "quota-router", "version": __version__}},
        },
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": READ_ID, "method": "account/rateLimits/read", "params": {}},
    ]
    return [json.dumps(m).encode() for m in msgs]


def is_read_reply(line: bytes) -> bool:
    try:
        msg = loads(line)
    except ParseError:
        return False
    return isinstance(msg, dict) and type(msg.get("id")) is int and msg["id"] == READ_ID


def _window(value: object, path: str, group: str, observed_at: datetime) -> Window:
    w = obj(value, path)
    minutes = optional(w, "windowDurationMins", path, integer)
    if minutes is not None and minutes <= 0:
        raise ParseError(f"{path}.windowDurationMins: not positive")
    return Window(
        name=NAMES_BY_MINUTES.get(minutes, f"{minutes}m" if minutes else path.rsplit(".", 1)[-1]),
        used_percent=percent(req(w, "usedPercent", path), f"{path}.usedPercent"),
        resets_at=optional(w, "resetsAt", path, epoch_seconds),
        source=SOURCE,
        observed_at=observed_at,
        group=group,
        window_minutes=minutes,
    )


def _snapshot(value: object, path: str, group: str, observed_at: datetime):
    snap = obj(value, path)
    limit_id = optional(snap, "limitId", path, string)
    if limit_id is not None and limit_id != group:
        raise ParseError(f"{path}.limitId: does not match its bucket key")
    windows = [
        _window(snap[slot], f"{path}.{slot}", group, observed_at)
        for slot in ("primary", "secondary")
        if snap.get(slot) is not None
    ]
    credits = None
    if snap.get("credits") is not None:
        c = obj(snap["credits"], f"{path}.credits")
        credits = Credits(
            has_credits=boolean(req(c, "hasCredits", f"{path}.credits"), f"{path}.credits.hasCredits"),
            unlimited=boolean(req(c, "unlimited", f"{path}.credits"), f"{path}.credits.unlimited"),
            balance=optional(c, "balance", f"{path}.credits", decimal_string),
        )
    flags = {
        "plan_type": optional(snap, "planType", path, string),
        "rate_limit_reached_type": optional(snap, "rateLimitReachedType", path, string),
        "spend_control_reached": optional(snap, "spendControlReached", path, boolean),
    }
    return windows, credits, flags


@fail_closed(PROVIDER, SOURCE)
def parse_rate_limits_result(result: object, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    """Normalize the `result` of an account/rateLimits/read reply.

    With `rateLimitsByLimitId`, every bucket keeps its own identity (window group = limit id) and the legacy
    `rateLimits` mirror must equal the bucket it names; credits and top-level flags come from that bucket.
    Other buckets' limit flags are reported as `<limit id>.<flag>` details. Any contradiction is unknown.
    """
    res = obj(result, "result")
    mirror = obj(req(res, "rateLimits", "result"), "result.rateLimits")
    selected = optional(mirror, "limitId", "result.rateLimits", string) or "codex"
    by_id = res.get("rateLimitsByLimitId")
    extra: dict[str, str | int | bool | None] = {}
    mirror_parsed = _snapshot(mirror, "result.rateLimits", selected, now)
    windows, credits, flags = mirror_parsed
    if by_id is not None:
        buckets = obj(by_id, "result.rateLimitsByLimitId")
        if selected not in buckets:
            raise ParseError("result.rateLimits: names a bucket missing from rateLimitsByLimitId")
        windows = []
        # Paths use positions, never the vendor's bucket keys.
        for i, (limit_id, snap) in enumerate(sorted(buckets.items())):
            ws, c, f = _snapshot(snap, f"result.rateLimitsByLimitId[{i}]", limit_id, now)
            windows.extend(ws)
            if limit_id == selected:
                # Compare only after both copies passed typed validation (0 is not false).
                if (ws, c, f) != mirror_parsed or snap != mirror:  # typed AND raw: fields we don't read count too
                    raise ParseError("result.rateLimits: does not match its rateLimitsByLimitId bucket")
            else:
                for key in ("rate_limit_reached_type", "spend_control_reached"):
                    if f[key] is not None:
                        extra[f"{limit_id}.{key}"] = f[key]
    details: dict[str, str | int | bool | None] = dict(flags)
    details["ordinary_usage_allowed"] = optional(res, "ordinaryUsageAllowed", "result", boolean)
    resets = res.get("rateLimitResetCredits")
    details["reset_credits_available"] = (
        None
        if resets is None
        else non_negative_int(
            req(obj(resets, "result.rateLimitResetCredits"), "availableCount", "result.rateLimitResetCredits"),
            "result.rateLimitResetCredits.availableCount",
        )
    )
    details.update(extra)
    if not windows and credits is None:
        return unknown(PROVIDER, SOURCE, "reply has no rate-limit windows and no credits")
    report = ProviderReport(
        provider=PROVIDER,
        status=Status.OK,
        source=SOURCE,
        observed_at=now,
        windows=tuple(windows),
        credits=credits,
        details=details,
    )
    return finalize(report, now, max_age_seconds)


HINT = "run `codex login status` to check the sign-in"


@fail_closed(PROVIDER, SOURCE)
def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    """Turn an app-server exchange into a report. Only a complete, clean exchange counts:
    no runner error, a clean exit (or our deliberate stop after the reply), every line JSON, unique reply ids,
    a successful initialize and a successful read. Reasons carry codes only, never vendor text.
    """
    if run.error:
        return unknown(PROVIDER, SOURCE, f"codex app-server {run.error}; {HINT}")
    if run.returncode != 0 and not run.stopped_after_reply:
        return unknown(PROVIDER, SOURCE, f"codex app-server exited {run.returncode}; {HINT}")
    replies: dict[int, dict] = {}
    for line in run.stdout.splitlines():
        if not line.strip():
            continue
        try:
            msg = loads(line)
        except ParseError:
            return unknown(PROVIDER, SOURCE, "codex app-server printed a line that is not JSON or repeats a key")
        if not isinstance(msg, dict):
            return unknown(PROVIDER, SOURCE, "codex app-server printed a JSON value that is not an object")
        if "error" in msg and (type(msg.get("id")) is not int or msg["id"] not in (INIT_ID, READ_ID)):
            code = msg["error"].get("code") if isinstance(msg["error"], dict) else None
            code_text = str(code) if type(code) is int else "unknown"
            return unknown(
                PROVIDER, SOURCE, f"codex app-server sent an error reply (JSON-RPC code {code_text}); {HINT}"
            )
        if "id" in msg:
            if type(msg["id"]) is not int:
                return unknown(PROVIDER, SOURCE, "codex app-server sent a reply whose id is not an integer")
            if msg["id"] not in (INIT_ID, READ_ID):
                return unknown(PROVIDER, SOURCE, "codex app-server sent an unexpected reply id")
            if msg["id"] in replies:
                return unknown(PROVIDER, SOURCE, "codex app-server sent two replies with the same id")
            replies[msg["id"]] = msg
    for rid, name in ((INIT_ID, "initialize"), (READ_ID, "account/rateLimits/read")):
        reply = replies.get(rid)
        if reply is None:
            return unknown(PROVIDER, SOURCE, f"no reply to {name}; {HINT}")
        if "error" in reply:
            code = reply["error"].get("code") if isinstance(reply["error"], dict) else None
            code_text = str(code) if isinstance(code, int) and not isinstance(code, bool) else "unknown"
            return unknown(PROVIDER, SOURCE, f"{name} failed with JSON-RPC error code {code_text}; {HINT}")
        if not isinstance(reply.get("result"), dict):
            return unknown(PROVIDER, SOURCE, f"{name} reply has no result object")
    return parse_rate_limits_result(replies[READ_ID]["result"], now=now, max_age_seconds=max_age_seconds)


def read(binary: str | None, *, timeout: float, now: datetime, max_age_seconds: float) -> ProviderReport:
    if binary is None:
        return unknown(PROVIDER, SOURCE, "codex binary not found; install Codex CLI or set [codex] binary")
    run = run_until([binary, "app-server"], request_lines(), is_read_reply, timeout)
    return parse_run(run, now=now, max_age_seconds=max_age_seconds)
