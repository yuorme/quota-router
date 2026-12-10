import json
from datetime import UTC, datetime

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router.model import Status
from quota_router.sensors import codex
from quota_router.sensors._proc import RunResult


def run(name: str, *, error=None, stderr=b"") -> RunResult:
    return RunResult(0, fixture_bytes("codex", name), stderr, error=error)


def parse(result: RunResult, now=NOW):
    return codex.parse_run(result, now=now, max_age_seconds=MAX_AGE)


def test_live_capture_weekly_exhausted_with_credits():
    r = parse(run("live_stdout.jsonl"))
    assert r.status is Status.OK, r.reason
    (w,) = r.windows
    assert (w.name, w.group, w.used_percent, w.window_minutes) == ("weekly", "codex", 100, 10080)
    assert w.resets_at == datetime(2026, 12, 12, 16, 16, 53, tzinfo=UTC)
    assert r.credits.has_credits is True
    assert r.credits.unlimited is False
    assert r.credits.balance == "1336.5136950000"  # vendor's exact string, not a float
    assert r.details == {
        "plan_type": "pro",
        "rate_limit_reached_type": "rate_limit_reached",
        "spend_control_reached": False,
        "ordinary_usage_allowed": False,
        "reset_credits_available": 0,
    }


def test_account_id_is_never_reported():
    r = parse(run("live_stdout.jsonl"))
    assert "account" not in json.dumps(r.details)


def test_multi_bucket_view_supersedes_mirror():
    r = parse(run("two_buckets.jsonl"))
    assert r.status is Status.OK
    got = [(w.group, w.name, w.used_percent) for w in r.windows]
    assert got == [("codex", "five_hour", 20), ("codex", "weekly", 55), ("codex_other", "weekly", 3)]
    assert r.details["ordinary_usage_allowed"] is True
    assert r.details["reset_credits_available"] == 1


def test_expired_reset_is_stale():
    r = parse(run("expired_reset.jsonl"))
    assert r.status is Status.STALE
    assert "codex/weekly reset at" in r.reason


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("missing_rate_limits.jsonl", "rateLimits: missing"),
        ("wrong_type.jsonl", "expected a number"),
        ("wrong_type_credits.jsonl", "expected true/false"),
        ("empty_windows.jsonl", "no rate-limit windows"),
        ("error_reply.jsonl", "reason usageUnavailable"),
        ("init_error.jsonl", "initialize failed: not logged in"),
        ("init_only.jsonl", "no reply to account/rateLimits/read"),
        ("garbage.txt", "no reply to initialize"),
    ],
)
def test_bad_replies_are_unknown(name, needle):
    r = parse(run(name))
    assert r.status is Status.UNKNOWN
    assert needle in r.reason
    assert r.windows == () and r.credits is None


def test_timeout_is_unknown_with_stderr_hint():
    r = parse(run("init_only.jsonl", error="timed out after 20s waiting for a reply", stderr=b"warn\nboom\n"))
    assert r.status is Status.UNKNOWN
    assert "timed out" in r.reason and "boom" in r.reason


def test_reply_that_arrived_before_a_late_error_still_counts():
    assert parse(run("live_stdout.jsonl", error="server closed stdout")).status is Status.OK


def test_read_without_binary():
    r = codex.read(None, timeout=1, now=NOW, max_age_seconds=MAX_AGE)
    assert r.status is Status.UNKNOWN and "not found" in r.reason


def test_request_lines_handshake_then_one_read():
    msgs = [json.loads(line) for line in codex.request_lines()]
    assert [m["method"] for m in msgs] == ["initialize", "initialized", "account/rateLimits/read"]
    assert msgs[0]["params"]["clientInfo"]["name"] == "quota-router"
    assert codex.is_read_reply(b'{"id": 2, "result": {}}')
    assert not codex.is_read_reply(b'{"id": 1, "result": {}}')
    assert not codex.is_read_reply(b"nope")
