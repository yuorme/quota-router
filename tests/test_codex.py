import json
import sys
import textwrap
from datetime import UTC, datetime

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router.model import Status
from quota_router.sensors import codex
from quota_router.sensors._proc import RunResult, run_until


def run(name: str, *, error=None, stderr=b"", returncode=0, stopped=False) -> RunResult:
    return RunResult(returncode, fixture_bytes("codex", name), stderr, error=error, stopped_after_reply=stopped)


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


def test_deliberate_stop_after_the_reply_is_ok():  # B6: our own close is not a failure
    assert parse(run("live_stdout.jsonl", returncode=-9, stopped=True)).status is Status.OK


def test_account_id_is_never_reported():
    r = parse(run("live_stdout.jsonl"))
    assert "account" not in json.dumps(r.details)


def test_buckets_keep_identity_and_their_own_flags():  # B5
    r = parse(run("two_buckets.jsonl"))
    assert r.status is Status.OK, r.reason
    got = [(w.group, w.name, w.used_percent) for w in r.windows]
    assert got == [("codex", "five_hour", 20), ("codex", "weekly", 55), ("codex_other", "weekly", 3)]
    assert r.details["ordinary_usage_allowed"] is True
    assert r.details["reset_credits_available"] == 1
    assert r.details["codex_other.spend_control_reached"] is True


def test_expired_reset_is_stale():
    r = parse(run("live_stdout.jsonl"), now=datetime(2026, 12, 13, tzinfo=UTC))
    assert r.status is Status.STALE
    assert "windows[0] weekly reset at" in r.reason


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("missing_rate_limits.jsonl", "rateLimits: missing"),
        ("wrong_type.jsonl", "usedPercent: expected a number, got str"),
        ("wrong_type_credits.jsonl", "hasCredits: expected true/false, got str"),
        ("empty_windows.jsonl", "no rate-limit windows"),
        ("mirror_mismatch.jsonl", "does not match its rateLimitsByLimitId bucket"),  # B5
        ("limit_id_mismatch.jsonl", "limitId: does not match its bucket key"),  # B5
        ("bad_balance.jsonl", "balance: not a decimal number"),  # B8
        ("negative_count.jsonl", "availableCount: negative"),  # B8
        ("used_without_reset.jsonl", "has nonzero usage but has no reset time"),  # B8
        ("huge_number.jsonl", "number out of range"),  # B8
        ("garbage_prefix.jsonl", "not JSON"),  # B6
        ("init_without_result.jsonl", "initialize reply has no result"),  # B6
        ("duplicate_ids.jsonl", "two replies with the same id"),  # B6
        ("bool_id.jsonl", "id is not an integer"),  # F5
        ("mirror_raw_mismatch.jsonl", "does not match its rateLimitsByLimitId bucket"),  # R3-2
        ("mirror_bool_number.jsonl", "does not match its rateLimitsByLimitId bucket"),
        ("unsolicited_error.jsonl", "sent an error reply"),  # R3-4
        ("unexpected_id.jsonl", "unexpected reply id"),  # R3-4
        ("nan_constant.jsonl", "not JSON"),  # R3-4
        ("duplicate_key.jsonl", "not JSON or repeats a key"),  # F5
        ("mirror_zero_for_false.jsonl", "spendControlReached: expected true/false, got int"),  # F5
        ("secret_bucket_key.jsonl", "result.rateLimitsByLimitId[1].primary.usedPercent"),  # F9
        ("error_reply.jsonl", "account/rateLimits/read failed with JSON-RPC error code -32600"),
        ("init_error.jsonl", "initialize failed with JSON-RPC error code -32603"),
        ("init_only.jsonl", "no reply to account/rateLimits/read"),
        ("garbage.txt", "not JSON"),
    ],
)
def test_bad_replies_are_unknown(name, needle):
    r = parse(run(name))
    assert r.status is Status.UNKNOWN
    assert needle in r.reason
    assert r.windows == () and r.credits is None


def test_runner_error_is_unknown_even_with_a_reply():  # B6 (was expected ok)
    r = parse(run("live_stdout.jsonl", error="server closed stdout before replying"))
    assert r.status is Status.UNKNOWN


def test_nonzero_exit_after_reply_is_unknown():  # B6
    r = parse(run("live_stdout.jsonl", returncode=7))
    assert r.status is Status.UNKNOWN and "exited 7" in r.reason


def test_reasons_omit_rejected_percentages():
    raw = fixture_bytes("codex", "used_without_reset.jsonl")
    for value, constraint in [(b"9876543", "usedPercent: percentage outside 0-100"), (b"37", "has no reset time")]:
        reply = raw.replace(b'"usedPercent": 8', b'"usedPercent": ' + value)
        report = parse(RunResult(0, reply, b""))
        assert report.status is Status.UNKNOWN
        assert constraint in report.reason
        assert value.decode() not in report.reason


def test_reasons_never_carry_vendor_text():  # B10
    secret = b"sk-SECRET-123"
    reasons = [
        parse(run("error_reply.jsonl")).reason,
        parse(run("init_error.jsonl")).reason,
        parse(run("init_only.jsonl", error="timed out after 20s waiting for a reply", stderr=secret)).reason,
        parse(run("live_stdout.jsonl", returncode=3, stderr=secret)).reason,
    ]
    for reason in reasons:
        assert "SECRET" not in reason and "example.com" not in reason
        assert "codex login status" in reason or "JSON-RPC error code" in reason


FAKE_SERVER = textwrap.dedent(
    """
    import json, subprocess, sys
    {spawn}
    for line in sys.stdin:
        msg = json.loads(line)
        if msg.get("id") == 1:
            print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
        if msg.get("id") == 2:
            print(json.dumps({{"id": 2, "result": {reply}}}), flush=True)
            sys.exit({code})
    """
)
REPLY = {
    "rateLimits": {
        "limitId": "codex",
        "primary": {"usedPercent": 8, "windowDurationMins": 300, "resetsAt": 1796940000},
    }
}


def fake_server(code: int, spawn: str = "") -> list[str]:
    return [sys.executable, "-c", FAKE_SERVER.format(spawn=spawn, reply=json.dumps(REPLY), code=code)]


def test_real_child_exit_after_a_valid_reply_is_unknown():  # B6, end to end
    result = run_until(fake_server(7), codex.request_lines(), codex.is_read_reply, timeout=10)
    assert parse(result).status is Status.UNKNOWN
    clean = run_until(fake_server(0), codex.request_lines(), codex.is_read_reply, timeout=10)
    assert parse(clean).status is Status.OK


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


def test_reasons_use_positions_not_vendor_keys():  # F9
    r = parse(run("secret_bucket_key.jsonl"))
    assert r.status is Status.UNKNOWN and "SECRET" not in r.reason
