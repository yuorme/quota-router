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
from ..model import Credits, ProviderReport, Status, Window, apply_freshness, unknown
from ._proc import RunResult, run_until
from ._validate import (
    ParseError,
    boolean,
    epoch_seconds,
    integer,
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


def _messages(stdout: bytes) -> dict[int, dict]:
    """Index JSON-RPC replies by id. Notifications and unparseable lines are skipped."""
    replies: dict[int, dict] = {}
    for line in stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(msg, dict)
            and isinstance(msg.get("id"), int)
            and not isinstance(msg["id"], bool)
        ):
            replies[msg["id"]] = msg
    return replies


def is_read_reply(line: bytes) -> bool:
    try:
        msg = json.loads(line)
    except ValueError:
        return False
    return isinstance(msg, dict) and msg.get("id") == READ_ID


def _window(value: object, path: str, group: str, observed_at: datetime) -> Window:
    w = obj(value, path)
    minutes = optional(w, "windowDurationMins", path, integer)
    if minutes is not None and minutes <= 0:
        raise ParseError(f"{path}.windowDurationMins: {minutes} is not positive")
    return Window(
        name=NAMES_BY_MINUTES.get(minutes, f"{minutes}m" if minutes else path.rsplit(".", 1)[-1]),
        used_percent=percent(req(w, "usedPercent", path), f"{path}.usedPercent"),
        resets_at=optional(w, "resetsAt", path, epoch_seconds),
        source=SOURCE,
        observed_at=observed_at,
        group=group,
        window_minutes=minutes,
    )


def _snapshot(value: object, path: str, default_group: str, observed_at: datetime):
    snap = obj(value, path)
    group = optional(snap, "limitId", path, string) or default_group
    windows = [
        _window(snap[slot], f"{path}.{slot}", group, observed_at)
        for slot in ("primary", "secondary")
        if snap.get(slot) is not None
    ]
    credits = None
    if snap.get("credits") is not None:
        c = obj(snap["credits"], f"{path}.credits")
        credits = Credits(
            has_credits=boolean(
                req(c, "hasCredits", f"{path}.credits"), f"{path}.credits.hasCredits"
            ),
            unlimited=boolean(req(c, "unlimited", f"{path}.credits"), f"{path}.credits.unlimited"),
            balance=optional(c, "balance", f"{path}.credits", string),
        )
    flags = {
        "plan_type": optional(snap, "planType", path, string),
        "rate_limit_reached_type": optional(snap, "rateLimitReachedType", path, string),
        "spend_control_reached": optional(snap, "spendControlReached", path, boolean),
    }
    return group, windows, credits, flags


def parse_rate_limits_result(
    result: object, *, now: datetime, max_age_seconds: float
) -> ProviderReport:
    """Normalize the `result` of an account/rateLimits/read reply."""
    try:
        res = obj(result, "result")
        main_group, windows, credits, flags = _snapshot(
            req(res, "rateLimits", "result"), "result.rateLimits", "codex", now
        )
        by_id = res.get("rateLimitsByLimitId")
        if by_id is not None:
            # The multi-bucket view supersedes the single-bucket mirror when present.
            windows = []
            for limit_id, snap in sorted(obj(by_id, "result.rateLimitsByLimitId").items()):
                _, ws, _, _ = _snapshot(
                    snap, f"result.rateLimitsByLimitId.{limit_id}", limit_id, now
                )
                windows.extend(ws)
        details: dict[str, str | int | bool | None] = dict(flags)
        details["ordinary_usage_allowed"] = optional(res, "ordinaryUsageAllowed", "result", boolean)
        resets = res.get("rateLimitResetCredits")
        details["reset_credits_available"] = (
            None
            if resets is None
            else integer(
                req(obj(resets, "result.rateLimitResetCredits"), "availableCount", "result"),
                "result.rateLimitResetCredits.availableCount",
            )
        )
    except ParseError as e:
        return unknown(PROVIDER, SOURCE, str(e))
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
    return apply_freshness(report, now, max_age_seconds)


def parse_run(run: RunResult, *, now: datetime, max_age_seconds: float) -> ProviderReport:
    """Turn a finished app-server exchange into a report."""
    replies = _messages(run.stdout)
    if run.error and READ_ID not in replies:
        return unknown(PROVIDER, SOURCE, f"codex app-server: {run.error}{_stderr_hint(run)}")
    if INIT_ID not in replies:
        return unknown(PROVIDER, SOURCE, f"no reply to initialize{_stderr_hint(run)}")
    if "error" in replies[INIT_ID]:
        return unknown(PROVIDER, SOURCE, f"initialize failed: {_error_text(replies[INIT_ID])}")
    reply = replies.get(READ_ID)
    if reply is None:
        return unknown(PROVIDER, SOURCE, f"no reply to account/rateLimits/read{_stderr_hint(run)}")
    if "error" in reply:
        return unknown(PROVIDER, SOURCE, f"account/rateLimits/read failed: {_error_text(reply)}")
    if "result" not in reply:
        return unknown(PROVIDER, SOURCE, "account/rateLimits/read reply has no result")
    return parse_rate_limits_result(reply["result"], now=now, max_age_seconds=max_age_seconds)


def _error_text(reply: dict) -> str:
    err = reply.get("error")
    if not isinstance(err, dict):
        return repr(err)
    text = f"{err.get('message')!s} (code {err.get('code')!s})"
    data = err.get("data")
    if isinstance(data, dict) and data.get("reason"):
        text += f", reason {data['reason']}"
    return text


def _stderr_hint(run: RunResult) -> str:
    tail = run.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
    return f"; stderr: {tail[0][:200]}" if tail else ""


def read(
    binary: str | None, *, timeout: float, now: datetime, max_age_seconds: float
) -> ProviderReport:
    if binary is None:
        return unknown(
            PROVIDER, SOURCE, "codex binary not found; install Codex CLI or set [codex] binary"
        )
    run = run_until([binary, "app-server"], request_lines(), is_read_reply, timeout)
    return parse_run(run, now=now, max_age_seconds=max_age_seconds)
