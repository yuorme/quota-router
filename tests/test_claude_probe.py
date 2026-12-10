import json
from datetime import UTC, datetime, timedelta

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router.config import Config
from quota_router.model import ProviderReport, Status, Window, unknown
from quota_router.sensors import claude, claude_probe, read_claude
from quota_router.sensors._proc import RunResult

# The live probe fixture was captured at this moment.
NOW = datetime(2026, 12, 10, 19, 13, 17, tzinfo=UTC)
LIVE = fixture_bytes("claude", "probe_live.jsonl")


def stream(name: str, now=NOW):
    return claude_probe.parse_stream(fixture_bytes("claude", name), now=now, max_age_seconds=MAX_AGE)


def test_live_probe_stream():
    report, event = stream("probe_live.jsonl")
    assert report.status is Status.OK, report.reason
    assert event["type"] == "rate_limit_event"
    got = {w.name: w for w in report.windows}
    assert got["five_hour"].used_percent == 89
    assert got["five_hour"].resets_at == datetime(2026, 12, 10, 22, 50, tzinfo=UTC)
    assert got["seven_day"].used_percent == 82
    assert got["seven_day"].window_minutes == 10080
    assert report.details == {
        "rate_limit_status": "allowed_warning",
        "overage_status": "rejected",
        "overage_enabled": False,
        "is_using_overage": False,
        "overage_disabled_reason": "org_level_disabled",
    }


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("probe_no_event.jsonl", "no rate_limit_event"),
        ("probe_out_of_range.jsonl", "outside 0-1"),
        ("probe_missing_resets.jsonl", "seven_day.resetsAt: missing"),
        ("probe_empty_windows.jsonl", "has no windows"),
        ("probe_error_result.jsonl", "probe result is an error"),
        ("probe_no_result.jsonl", "does not end with a result"),  # B6
        ("probe_wrong_type_overage.jsonl", "isUsingOverage: expected true/false"),
        ("probe_garbage.txt", "line 1 is not JSON"),
    ],
)
def test_bad_probe_output_is_unknown(name, needle):
    report, event = stream(name)
    assert report.status is Status.UNKNOWN
    assert needle in report.reason
    assert event is None and report.windows == ()


def test_nonzero_exit_and_timeout_are_unknown_without_vendor_text():  # B6, B10
    report, _ = claude_probe.parse_run(
        RunResult(1, LIVE, b"key sk-SECRET-123\n"), now=NOW, max_age_seconds=MAX_AGE
    )
    assert report.status is Status.UNKNOWN
    assert report.reason == "claude probe exited 1; run `claude -p hi` to see details"
    report, _ = stream("probe_error_result.jsonl")
    assert "SECRET" not in report.reason
    report, _ = claude_probe.parse_run(
        RunResult(None, b"", b"", "timed out after 60s"), now=NOW, max_age_seconds=MAX_AGE
    )
    assert report.status is Status.UNKNOWN and "timed out" in report.reason


class FakeRunner:
    def __init__(self, result: RunResult):
        self.result = result
        self.calls = []

    def __call__(self, argv, timeout, *, cwd=None, env=None):
        self.calls.append((argv, timeout, env))
        return self.result


OK_RUN = RunResult(0, LIVE, b"")


def probe(tmp_path, run, now=NOW, **kw):
    args = {
        "binary": "/bin/claude",
        "model": "haiku",
        "timeout": 60,
        "state_file": tmp_path / "state" / "claude-probe.json",
        "min_interval_seconds": 900,
        "now": now,
        "max_age_seconds": MAX_AGE,
        "run": run,
    }
    return claude_probe.read(**{**args, **kw})


def test_probe_env_strips_billing_overrides(tmp_path, monkeypatch):  # B1
    for key in (
        "CLAUDECODE",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.setenv(key, "dummy")
    run = FakeRunner(OK_RUN)
    assert probe(tmp_path, run).status is Status.OK
    argv, timeout, env = run.calls[0]
    assert argv[:2] == ["/bin/claude", "-p"] and "--max-turns" in argv and argv[argv.index("--tools") + 1] == ""
    assert timeout == 60
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "dummy"  # the subscription login stays
    for key in claude_probe.STRIPPED_ENV:
        assert key not in env


def test_fresh_cache_is_reused_without_a_run(tmp_path):
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    second = probe(tmp_path, run, now=NOW + timedelta(minutes=10))
    assert len(run.calls) == 1
    assert second.status is Status.OK and second.source == claude_probe.CACHE_SOURCE
    assert second.observed_at == NOW


def test_cooldown_counts_failed_attempts(tmp_path):  # B2
    bad = FakeRunner(RunResult(None, b"", b"", "timed out after 60s"))
    assert probe(tmp_path, bad).status is Status.UNKNOWN
    again = probe(tmp_path, bad, now=NOW + timedelta(seconds=1))
    assert len(bad.calls) == 1
    assert "within the 900s cooldown" in again.reason
    probe(tmp_path, bad, now=NOW + timedelta(seconds=901))
    assert len(bad.calls) == 2


def test_refresh_honors_a_60s_floor(tmp_path):  # B2
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    probe(tmp_path, run, now=NOW + timedelta(seconds=30), force=True)
    assert len(run.calls) == 1
    probe(tmp_path, run, now=NOW + timedelta(seconds=61), force=True)
    assert len(run.calls) == 2


def test_held_lock_means_no_probe(tmp_path):  # B2
    import fcntl
    import os

    state = tmp_path / "state" / "claude-probe.json"
    state.parent.mkdir()
    fd = os.open(str(state) + ".lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        run = FakeRunner(OK_RUN)
        r = probe(tmp_path, run)
        assert run.calls == [] and "another probe is running" in r.reason
    finally:
        os.close(fd)


def test_unwritable_state_means_no_probe(tmp_path):  # B2
    blocker = tmp_path / "state"
    blocker.write_text("a file, not a directory")
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run)
    assert run.calls == [] and r.status is Status.UNKNOWN
    assert "cannot use the probe state directory" in r.reason


def test_no_probe_while_a_window_is_at_100_percent(tmp_path):  # B1
    exhausted = ProviderReport(
        "claude",
        Status.STALE,
        "file:test",
        reason="old",
        windows=(Window("five_hour", 100, NOW + timedelta(hours=1), "file:test", NOW - timedelta(hours=1)),),
    )
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run, known=[exhausted])
    assert run.calls == [] and "five_hour was at 100%" in r.reason and "purchased usage credits" in r.reason
    later = probe(tmp_path, run, known=[exhausted], now=NOW + timedelta(hours=2))
    assert later.status is Status.OK and len(run.calls) == 1  # the reset passed


def test_no_probe_while_overage_is_in_use(tmp_path):  # B1
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    state = tmp_path / "state" / "claude-probe.json"
    data = json.loads(state.read_text())
    data["event"]["rate_limit_info"]["isUsingOverage"] = True
    state.write_text(json.dumps(data))
    r = probe(tmp_path, run, now=NOW + timedelta(minutes=20))
    assert len(run.calls) == 1 and "overage was in use" in r.reason


def test_no_run_allowed_and_no_cache(tmp_path):
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run, allow_run=False)
    assert r.status is Status.UNKNOWN and run.calls == []


def test_failed_probe_falls_back_to_stale_cache(tmp_path):
    probe(tmp_path, FakeRunner(OK_RUN))
    bad = FakeRunner(RunResult(1, b"", b"boom\n"))
    stale = probe(tmp_path, bad, now=NOW + timedelta(minutes=20))
    assert len(bad.calls) == 1
    assert stale.status is Status.STALE
    assert "new probe failed: claude probe exited 1" in stale.reason


def test_missing_binary(tmp_path):
    r = probe(tmp_path, FakeRunner(OK_RUN), binary=None)
    assert r.status is Status.UNKNOWN and "claude binary not found" in r.reason


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(version=True),  # B4: bool is not the version
        lambda d: d["event"].update(type="unrelated"),  # B4
        lambda d: d.update(observed_at=int((NOW + timedelta(days=1)).timestamp())),  # B4: future cache
        lambda d: d.update(event="nope"),
    ],
)
def test_invalid_cache_is_ignored_and_does_not_block_a_probe(tmp_path, mutate):
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    state = tmp_path / "state" / "claude-probe.json"
    data = json.loads(state.read_text())
    mutate(data)
    state.write_text(json.dumps(data))
    (tmp_path / "state" / "claude-probe.json.attempt").unlink()
    r = probe(tmp_path, run, now=NOW + timedelta(seconds=5))
    assert len(run.calls) == 2 and r.source == claude_probe.SOURCE


def window(name, used, observed_minutes_ago, source, resets_hours=1):
    return Window(
        name, used, NOW + timedelta(hours=resets_hours), source, NOW - timedelta(minutes=observed_minutes_ago)
    )


def report(source, *windows, details=None, status=Status.OK):
    return ProviderReport(
        "claude",
        status,
        source,
        observed_at=min(w.observed_at for w in windows),
        windows=windows,
        details=details or {},
    )


def test_select_keeps_the_highest_fresh_reading_and_or_s_billing_flags():  # B4
    file_r = report("file", window("five_hour", 15, 0, "file"))
    probe_r = report(
        "probe",
        window("five_hour", 100, 1, "probe"),
        window("seven_day", 40, 1, "probe"),
        details={"is_using_overage": True, "overage_status": "allowed"},
    )
    r = claude.select([file_r, probe_r], NOW, MAX_AGE)
    assert r.status is Status.OK
    assert {w.name: w.used_percent for w in r.windows} == {"five_hour": 100, "seven_day": 40}
    assert r.details["is_using_overage"] is True and r.details["overage_status"] == "allowed"


def test_select_needs_fresh_coverage_of_both_windows():  # B4
    file_r = report("file", window("five_hour", 15, 0, "file"))
    probe_r = report("probe", window("five_hour", 10, 60, "probe"), window("seven_day", 40, 60, "probe"))
    r = claude.select([file_r, probe_r], NOW, MAX_AGE)
    assert r.status is Status.STALE
    assert r.reason.startswith("no fresh seven_day window; [probe]")


def test_select_fails_closed_with_every_reason():
    stale = claude.select(
        [report("file", window("five_hour", 5, 60, "file")), unknown("claude", "probe", "probe failed")],
        NOW,
        MAX_AGE,
    )
    assert stale.status is Status.STALE and stale.source == "file"
    assert "[probe] probe failed" in stale.reason and "[file]" in stale.reason
    unk = claude.select([unknown("claude", "file", "a"), unknown("claude", "probe", "b")], NOW, MAX_AGE)
    assert unk.status is Status.UNKNOWN and unk.windows == ()


def make_cfg(tmp_path, **kw):
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    base = {
        "claude_rate_limits_file": tmp_path / "rl.json",
        "claude_binary": str(exe),
        "claude_probe_state_file": tmp_path / "probe.json",
    }
    return Config(**{**base, **kw})


def test_read_claude_uses_probe_when_file_is_stale(tmp_path, monkeypatch):
    (tmp_path / "rl.json").write_bytes(fixture_bytes("claude", "fresh.json"))  # observed 17 min before NOW
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    assert read_claude(make_cfg(tmp_path), NOW).status is Status.STALE  # probe off by default
    assert run.calls == []
    r = read_claude(make_cfg(tmp_path, claude_probe=True), NOW)
    assert r.status is Status.OK and r.source == claude_probe.SOURCE and len(run.calls) == 1


def test_read_claude_skips_probe_when_file_is_fresh(tmp_path, monkeypatch):
    (tmp_path / "rl.json").write_bytes(fixture_bytes("claude", "fresh.json"))
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    now = datetime.fromtimestamp(1796929060, UTC)
    r = read_claude(make_cfg(tmp_path, claude_probe=True), now)
    assert r.status is Status.OK and r.source.startswith("file:") and run.calls == []
    forced = read_claude(make_cfg(tmp_path, claude_probe=True, claude_probe_force=True), now)
    assert len(run.calls) == 1 and forced.status is Status.OK
