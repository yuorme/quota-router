import json
from datetime import UTC, datetime, timedelta

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router.config import Config
from quota_router.model import ProviderReport, Status, unknown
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
        ("probe_error_result.jsonl", "probe result is an error (error_during_execution)"),
        ("probe_wrong_type_overage.jsonl", "isUsingOverage: expected true/false"),
        ("probe_garbage.txt", "line 1 is not JSON"),
    ],
)
def test_bad_probe_output_is_unknown(name, needle):
    report, event = stream(name)
    assert report.status is Status.UNKNOWN
    assert needle in report.reason
    assert event is None and report.windows == ()


def test_nonzero_exit_and_timeout_are_unknown():
    report, _ = claude_probe.parse_run(RunResult(1, LIVE, b"x\nnot logged in\n"), now=NOW, max_age_seconds=MAX_AGE)
    assert report.status is Status.UNKNOWN and report.reason == "claude probe exited 1: not logged in"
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


def test_probe_runs_once_then_reuses_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    run = FakeRunner(RunResult(0, LIVE, b""))
    first = probe(tmp_path, run)
    assert first.status is Status.OK and first.source == claude_probe.SOURCE
    argv, timeout, env = run.calls[0]
    assert argv[:2] == ["/bin/claude", "-p"] and "--max-turns" in argv and argv[argv.index("--tools") + 1] == ""
    assert "CLAUDECODE" not in env and timeout == 60
    second = probe(tmp_path, run, now=NOW + timedelta(minutes=10))
    assert len(run.calls) == 1
    assert second.status is Status.OK and second.source == claude_probe.CACHE_SOURCE
    assert second.observed_at == NOW


def test_old_cache_triggers_a_new_probe_and_force_bypasses_cache(tmp_path):
    run = FakeRunner(RunResult(0, LIVE, b""))
    probe(tmp_path, run)
    probe(tmp_path, run, now=NOW + timedelta(minutes=16))
    assert len(run.calls) == 2
    probe(tmp_path, run, now=NOW + timedelta(minutes=17), force=True)
    assert len(run.calls) == 3


def test_no_run_allowed_and_no_cache(tmp_path):
    run = FakeRunner(RunResult(0, LIVE, b""))
    r = probe(tmp_path, run, allow_run=False)
    assert r.status is Status.UNKNOWN and run.calls == []


def test_failed_probe_falls_back_to_cache(tmp_path):
    probe(tmp_path, FakeRunner(RunResult(0, LIVE, b"")))
    bad = FakeRunner(RunResult(1, b"", b"boom\n"))
    still_ok = probe(tmp_path, bad, now=NOW + timedelta(seconds=600), min_interval_seconds=300)
    assert still_ok.status is Status.OK and len(bad.calls) == 1
    stale = probe(tmp_path, bad, now=NOW + timedelta(minutes=20))
    assert stale.status is Status.STALE
    assert "new probe failed: claude probe exited 1: boom" in stale.reason


def test_failed_probe_without_cache_is_unknown(tmp_path):
    r = probe(tmp_path, FakeRunner(RunResult(None, b"", b"", "timed out after 60s")))
    assert r.status is Status.UNKNOWN and "timed out" in r.reason
    assert not (tmp_path / "state" / "claude-probe.json").exists()


def test_missing_binary(tmp_path):
    r = probe(tmp_path, FakeRunner(RunResult(0, LIVE, b"")), binary=None)
    assert r.status is Status.UNKNOWN and "claude binary not found" in r.reason


def test_corrupt_cache_is_ignored(tmp_path):
    state = tmp_path / "state" / "claude-probe.json"
    state.parent.mkdir()
    state.write_text("{not json")
    run = FakeRunner(RunResult(0, LIVE, b""))
    assert probe(tmp_path, run).status is Status.OK and len(run.calls) == 1
    assert json.loads(state.read_text())["version"] == 1


def report(status, observed_minutes_ago, source):
    observed = NOW - timedelta(minutes=observed_minutes_ago)
    if status is Status.UNKNOWN:
        return unknown("claude", source, f"{source} failed")
    return ProviderReport(
        "claude", status, source, reason=None if status is Status.OK else "old", observed_at=observed
    )


def test_select_freshest_ok():
    picked = claude.select([report(Status.OK, 5, "file"), report(Status.OK, 1, "probe")])
    assert picked.source == "probe"
    assert claude.select([report(Status.STALE, 1, "file"), report(Status.OK, 9, "probe")]).source == "probe"


def test_select_fails_closed_with_both_reasons():
    stale = claude.select([report(Status.STALE, 60, "file"), report(Status.UNKNOWN, 0, "probe")])
    assert stale.status is Status.STALE and stale.source == "file"
    assert stale.reason == "[file] old; [probe] probe failed"
    unk = claude.select([report(Status.UNKNOWN, 0, "file"), report(Status.UNKNOWN, 0, "probe")])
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
    (tmp_path / "rl.json").write_bytes(fixture_bytes("claude", "live.json"))  # written 2026-12-05
    run = FakeRunner(RunResult(0, LIVE, b""))
    monkeypatch.setattr(claude_probe, "run_command", run)
    assert read_claude(make_cfg(tmp_path), NOW).status is Status.STALE  # probe off by default
    assert run.calls == []
    r = read_claude(make_cfg(tmp_path, claude_probe=True), NOW)
    assert r.status is Status.OK and r.source == claude_probe.SOURCE and len(run.calls) == 1


def test_read_claude_skips_probe_when_file_is_fresh(tmp_path, monkeypatch):
    (tmp_path / "rl.json").write_bytes(fixture_bytes("claude", "fresh.json"))
    run = FakeRunner(RunResult(0, LIVE, b""))
    monkeypatch.setattr(claude_probe, "run_command", run)
    now = datetime.fromtimestamp(1796929060, UTC)
    r = read_claude(make_cfg(tmp_path, claude_probe=True), now)
    assert r.status is Status.OK and r.source.startswith("file:") and run.calls == []
    forced = read_claude(make_cfg(tmp_path, claude_probe=True, claude_probe_force=True), now)
    assert len(run.calls) == 1 and forced.status is Status.OK
