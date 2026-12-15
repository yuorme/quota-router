import json
from datetime import UTC, datetime
from decimal import localcontext

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import store
from quota_router.config import load_config
from quota_router.model import Status
from quota_router.planner import Decision, plan
from quota_router.policy import ProviderPolicy
from quota_router.project import Candidate, Role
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


def idle_json(*, five_remaining=None, five_reset=None, weekly_reset=True) -> bytes:
    """The real shape of 2026-12-11: the Gemini five-hour bucket has no reset_time. Variants edit that bucket."""
    doc = json.loads(fixture_bytes("gemini", "idle_five_hour_no_reset.json"))
    buckets = doc["command"]["data"]["groups"][0]["buckets"]
    if five_remaining is not None:
        buckets[1]["remaining_fraction"] = five_remaining
    if five_reset is not None:
        buckets[1]["reset_time"] = five_reset
    if not weekly_reset:
        del buckets[0]["reset_time"]
    return json.dumps(doc).encode()


def parse_bytes(raw: bytes):
    return gemini.parse_usage(raw, now=NOW, max_age_seconds=MAX_AGE)


@pytest.mark.parametrize(("remaining", "stop"), [(0.8, 20), (0.9875, 1.25)])
def test_exact_five_hour_stop_waits_for_reset(remaining, stop):
    report = parse_bytes(idle_json(five_remaining=remaining, five_reset="2026-12-10T21:00:00Z"))
    assert report.status is Status.OK, report.reason
    candidate = Candidate("gemini", "neon", "high", group="Gemini Models")
    five = next(w for w in report.windows if w.group == candidate.group and w.name == "five_hour")
    assert five.used_percent == stop
    # The fixture's weekly usage already exceeds the default stop.
    policy = ProviderPolicy(stop_at={"weekly": 100, "five_hour": stop})
    p = plan(Role("r", (candidate,), allow_wait=True), {"gemini": report}, {"gemini": policy}, [], {}, NOW)
    assert p.decision is Decision.WAIT
    assert p.wait_until == datetime(2026, 12, 10, 21, tzinfo=UTC)


@pytest.mark.parametrize(
    ("remaining", "stop", "reserve", "decision"),
    [
        ("0.057359827946175415", 95, "5.7359827946175415", Decision.WAIT),
        ("0.48756640087646694", "51.243359912353306", 0, Decision.WAIT),
        ("0.666", 95, "66.6", Decision.WAIT),
        ("0.8", 20, 0, Decision.WAIT),
        ("0.9875", "1.25", 0, Decision.WAIT),
        ("1e-324", 95, 0, Decision.WAIT),
        (0.05123456789012345, 95, 5.123456789012345, Decision.WAIT),
        (0.35000000000000003, 65, 0, Decision.RUN),
        (6e-17, 95, 0, Decision.WAIT),
        (5e-324, 95, 0, Decision.WAIT),
        (0, 95, 0, Decision.VETO),
    ],
)
def test_fraction_gates_live_and_recorded(tmp_path, remaining, stop, reserve, decision):
    candidate = Candidate("gemini", "neon", "high", group="Gemini Models")
    role = Role("r", (candidate,), allow_wait=True)
    path = tmp_path / "config.toml"
    path.write_text(
        f"""[providers.gemini]
orchestrator = true
stop_at = {{ weekly = 100, five_hour = {stop} }}
orchestrator_floor = {{ window = "five_hour", reserve = {reserve} }}
"""
    )
    # Inject literal JSON numbers without a float round trip in the test itself.
    raw = fixture_bytes("gemini", "live.json").replace(
        b'"remaining_fraction": 1,', f'"remaining_fraction": {remaining},'.encode(), 1
    )
    with localcontext(prec=2):
        policies = load_config(path).providers
        live = parse_bytes(raw)
        assert live.status is Status.OK, live.reason
        with store.opened(tmp_path / "quota.db") as conn:
            store.record(conn, [live], NOW)
            saved = store.latest_reports(conn, ("gemini",))["gemini"].report
        for reading in (live, saved):
            p = plan(role, {"gemini": reading}, policies, [], {}, NOW)
            assert p.decision is decision


def test_idle_five_hour_bucket_without_reset_keeps_the_reading_ok():  # issue #15
    r = parse("idle_five_hour_no_reset.json")
    assert r.status is Status.OK, r.reason
    got = {(w.group, w.name): w for w in r.windows}
    weekly = got[("Gemini Models", "weekly")]
    assert weekly.used_percent == pytest.approx(99.9175, abs=1e-3)
    assert weekly.resets_at == datetime(2026, 12, 14, 6, 40, 50, tzinfo=UTC)
    five = got[("Gemini Models", "five_hour")]
    assert five.used_percent == pytest.approx(0.374287, abs=1e-6)
    assert five.resets_at is None and five.window_minutes == 300
    # The other pool's reset-less windows at 0% were always accepted.
    assert got[("Claude and GPT models", "five_hour")].resets_at is None


def test_idle_five_hour_without_reset_in_claude_and_gpt_pool():
    doc = json.loads(fixture_bytes("gemini", "idle_five_hour_no_reset.json"))
    doc["command"]["data"]["groups"][1]["buckets"][1]["remaining_fraction"] = 0.99
    r = parse_bytes(json.dumps(doc).encode())
    assert r.status is Status.OK, r.reason
    five = next(w for w in r.windows if w.group == "Claude and GPT models" and w.name == "five_hour")
    assert five.used_percent == pytest.approx(1) and five.resets_at is None


def test_just_below_the_threshold_is_still_exempt():
    r = parse_bytes(idle_json(five_remaining=0.9501))  # 4.99% used
    assert r.status is Status.OK, r.reason


@pytest.mark.parametrize("remaining", [0.95, 0.9, 0.0])
def test_five_hour_at_or_above_the_threshold_without_reset_is_unknown(remaining):
    r = parse_bytes(idle_json(five_remaining=remaining))
    assert r.status is Status.UNKNOWN
    assert "windows[1] five_hour" in r.reason and "has no reset time" in r.reason
    assert r.windows == ()


def test_weekly_with_usage_and_no_reset_is_unknown():
    r = parse_bytes(idle_json(weekly_reset=False))
    assert r.status is Status.UNKNOWN
    assert "windows[0] weekly" in r.reason and "has no reset time" in r.reason


def test_exemption_does_not_hide_a_stale_reset_on_a_reset_bearing_bucket():
    r = parse_bytes(idle_json(five_reset="2026-12-10T10:00:00Z"))
    assert r.status is Status.STALE and "windows[1] five_hour reset at" in r.reason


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
        ("empty_window_name.json", "groups[0].buckets[2].window: empty"),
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
