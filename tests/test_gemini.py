from datetime import UTC, datetime

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router.model import Status
from quota_router.sensors import gemini
from quota_router.sensors._proc import RunResult


def parse(name: str, now=NOW):
    return gemini.parse_usage(fixture_bytes("gemini", name), now=now, max_age_seconds=MAX_AGE)


def test_live_capture_gemini_weekly_exhausted():
    r = parse("live.json")
    assert r.status is Status.OK, r.reason
    got = {(w.group, w.name): w for w in r.windows}
    weekly = got[("Gemini Models", "weekly")]
    assert weekly.used_percent == pytest.approx(99.9175, abs=1e-3)
    assert weekly.resets_at == datetime(2026, 12, 14, 6, 40, 50, tzinfo=UTC)
    assert weekly.window_minutes == 10080
    assert got[("Gemini Models", "five_hour")].used_percent == 0
    third_party = got[("Claude and GPT models", "weekly")]
    assert third_party.used_percent == 0 and third_party.resets_at is None


def test_expired_reset_is_stale():
    r = parse("expired_reset.json")
    assert r.status is Status.STALE
    assert "windows[0] weekly reset at" in r.reason


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("missing_field.json", "remaining_fraction: missing"),
        ("wrong_type.json", "expected a number"),
        ("out_of_range.json", "outside 0-1"),
        ("empty_windows.json", "no buckets"),
        ("status_error.json", "status other than SUCCESS"),
        ("duplicate_bucket.json", "duplicate bucket id"),  # B8
        ("used_without_reset.json", "5% used but has no reset time"),  # B8
        ("year_one.json", "time out of range"),  # B8
        ("huge_number.json", "number out of range"),  # B8
        ("tiny_usage_without_reset.json", "used but has no reset time"),  # F7: no rounding to 0%
        ("duplicate_key.json", "duplicate key"),  # F5
        ("pool_missing_five_hour.json", "groups[0]: missing its five_hour bucket"),  # R3-1
        ("pool_empty.json", "groups[0]: missing its weekly, five_hour bucket"),  # R3-1
        ("missing_command.json", "command: missing"),
        ("garbage.txt", "not valid JSON"),
    ],
)
def test_bad_output_is_unknown(name, needle):
    r = parse(name)
    assert r.status is Status.UNKNOWN
    assert needle in r.reason
    assert r.windows == ()


def test_nonzero_exit_is_unknown_without_vendor_text():  # B10
    run = RunResult(9, b"", b"token=sk-SECRET-123 rejected\n")
    r = gemini.parse_run(run, now=NOW, max_age_seconds=MAX_AGE)
    assert r.status is Status.UNKNOWN
    assert r.reason == "agy usage exited 9; run `agy usage` to see details"


def test_timeout_is_unknown():
    run = RunResult(None, b"", b"", error="timed out after 20s")
    r = gemini.parse_run(run, now=NOW, max_age_seconds=MAX_AGE)
    assert r.status is Status.UNKNOWN and "timed out" in r.reason


def test_success_run_parses_stdout():
    run = RunResult(0, fixture_bytes("gemini", "live.json"), b"")
    assert gemini.parse_run(run, now=NOW, max_age_seconds=MAX_AGE).status is Status.OK


def test_read_without_binary():
    r = gemini.read(None, timeout=1, now=NOW, max_age_seconds=MAX_AGE)
    assert r.status is Status.UNKNOWN and "not found" in r.reason
