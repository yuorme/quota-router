import json
from datetime import UTC, datetime, timedelta

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router.config import Config
from quota_router.model import ProviderReport, Status, Window, unknown
from quota_router.planner import Decision, plan
from quota_router.project import Candidate, Role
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


def test_probe_env_is_an_allowlist(tmp_path, monkeypatch):  # B1, F1
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_BEDROCK",
        "AWS_SECRET_ACCESS_KEY",
        "SOME_TOKEN",
        "CLAUDECODE",
    ):
        monkeypatch.setenv(key, "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "secret")  # R3-5: the CLI uses its own stored sign-in
    for key in ("LC_ALL", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(key, "kept")
    run = FakeRunner(OK_RUN)
    assert probe(tmp_path, run).status is Status.OK
    argv, timeout, env = run.calls[0]
    assert argv[:2] == ["/bin/claude", "-p"] and "--max-turns" in argv and argv[argv.index("--tools") + 1] == ""
    assert timeout == 60
    assert "secret" not in env.values()
    assert {k: env[k] for k in ("LC_ALL", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")} == {
        k: "kept" for k in ("LC_ALL", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")
    }
    assert "PATH" in env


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
    assert run.calls == [] and "five_hour was at 100%" in r.reason and "billed as extra usage" in r.reason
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


@pytest.mark.parametrize(
    ("record", "needle"),
    [
        ("{not json", "malformed"),
        ('{"attempted_at": 1, "attempted_at": 1}', "malformed"),
        ("future", "in the future"),
    ],
)
def test_unusable_attempt_record_means_no_probe(tmp_path, record, needle):  # F2
    state = tmp_path / "state"
    state.mkdir()
    if record == "future":
        record = json.dumps({"attempted_at": int((NOW + timedelta(hours=1)).timestamp())})
    (state / "claude-probe.json.attempt").write_text(record)
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run)
    assert run.calls == [] and needle in r.reason


def test_billing_state_is_reread_under_the_lock(tmp_path, monkeypatch):  # F2
    vetoed = {
        "version": 1,
        "observed_at": int(NOW.timestamp()) - 3600,
        "event": {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "five_hour": {"utilization": 1.0, "resetsAt": int(NOW.timestamp()) + 3600},
                    "seven_day": {"utilization": 0.5, "resetsAt": int(NOW.timestamp()) + 86400},
                },
                "isUsingOverage": True,
            },
        },
    }
    state = tmp_path / "state" / "claude-probe.json"
    real_load = claude_probe.load_cache
    calls = []

    def load(path, now):
        calls.append(1)
        if len(calls) == 2:  # another process published a vetoing reading before we took the lock
            state.parent.mkdir(exist_ok=True)
            state.write_text(json.dumps(vetoed))
        return real_load(path, now)

    monkeypatch.setattr(claude_probe, "load_cache", load)
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run)
    assert run.calls == [] and "was at 100%" in r.reason


def test_cache_holds_only_normalized_data_with_private_mode(tmp_path):  # non-blocking note, F8
    import os
    import stat

    old = os.umask(0o022)
    try:
        probe(tmp_path, FakeRunner(OK_RUN))
    finally:
        os.umask(old)
    for name in ("claude-probe.json", "claude-probe.json.attempt"):
        path = tmp_path / "state" / name
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = (tmp_path / "state" / "claude-probe.json").read_text()
    assert "session" not in text and "uuid" not in text
    assert json.loads(text)["event"]["rate_limit_info"]["isUsingOverage"] is False


def test_predictable_temp_name_fifo_does_not_block(tmp_path):  # F8
    import os
    import time

    state = tmp_path / "state"
    state.mkdir()
    os.mkfifo(state / f".claude-probe.json.attempt.{os.getpid()}.tmp")
    start = time.monotonic()
    assert probe(tmp_path, FakeRunner(OK_RUN)).status is Status.OK
    assert time.monotonic() - start < 2


def test_select_keeps_a_fresh_exhausted_window_over_a_complete_lower_source():  # F3
    file_r = report("file", window("five_hour", 100, 0, "file"), window("seven_day", 10, 60, "file"))
    cache_r = report("cache", window("five_hour", 5, 1, "cache"), window("seven_day", 20, 1, "cache"))
    r = claude.select([file_r, cache_r], NOW, MAX_AGE)
    assert r.status is Status.OK
    assert {w.name: w.used_percent for w in r.windows} == {"five_hour": 100, "seven_day": 20}


def test_select_keeps_an_old_exhausted_window_until_its_reset():  # F3
    old = report(
        "file", window("five_hour", 100, 120, "file", resets_hours=2), window("seven_day", 10, 120, "file")
    )
    new = report("cache", window("five_hour", 5, 1, "cache"), window("seven_day", 20, 1, "cache"))
    r = claude.select([old, new], NOW, MAX_AGE)
    assert r.status is Status.STALE
    assert {w.name: w.used_percent for w in r.windows}["five_hour"] == 100


def test_select_keeps_overage_veto_while_its_limit_is_live():  # F3
    cache_r = report(
        "cache",
        window("five_hour", 40, 30, "cache", resets_hours=-0.1),
        window("seven_day", 100, 30, "cache", resets_hours=48),
        details={"is_using_overage": True},
        status=Status.STALE,
    )
    file_r = report("file", window("five_hour", 3, 0, "file"), window("seven_day", 50, 0, "file"))
    r = claude.select([file_r, cache_r], NOW, MAX_AGE)
    assert r.details["is_using_overage"] is True
    assert {w.name: w.used_percent for w in r.windows}["seven_day"] == 100
    newer_false = report(
        "probe",
        window("five_hour", 3, 0, "probe"),
        window("seven_day", 50, 0, "probe"),
        details={"is_using_overage": False},
    )
    assert claude.select([newer_false, cache_r], NOW, MAX_AGE).details["is_using_overage"] is False


def test_overage_from_any_event_in_the_stream_is_kept():  # R3-3
    report, _ = stream("probe_overage_then_partial.jsonl")
    assert report.status is Status.OK
    assert report.details["is_using_overage"] is True


_LIVE_LINES = LIVE.splitlines()
(_EVENT_LINE,) = [n for n, line in enumerate(_LIVE_LINES) if b'"rate_limit_event"' in line]


def live_event(windows: dict | None = None) -> dict:
    """The live rate_limit_event, optionally with `windows` (name -> {utilization, resetsAt}) as unifiedWindows."""
    event = json.loads(_LIVE_LINES[_EVENT_LINE])
    if windows is not None:
        event["rate_limit_info"]["unifiedWindows"] = windows
    return event


def live_stream(*events: dict) -> bytes:
    """The live probe output with its rate_limit_event replaced by `events`, in order."""
    encoded = [json.dumps(e).encode() for e in events]
    return b"\n".join([*_LIVE_LINES[:_EVENT_LINE], *encoded, *_LIVE_LINES[_EVENT_LINE + 1 :]])


def at(hours: float) -> int:
    return int((NOW + timedelta(hours=hours)).timestamp())


def claude_plan(report):
    merged = claude.select([report], NOW, MAX_AGE)
    return plan(Role("r", (Candidate("claude", "opus", "high"),)), {"claude": merged}, {}, [], {}, NOW)


def test_last_event_decides_and_a_stream_overage_veto_survives(tmp_path, monkeypatch):  # #9 r3, as on main
    # At T a probe's first event has the healthy required windows, an extra window at 100% whose reset passed
    # 120 s ago and isUsingOverage false; its last event has only the required windows and isUsingOverage true.
    # The last event decides the windows, so the overage flag stays live until those windows reset. At T+901 s
    # (cache older than max_age) a fresh status line file covers both required windows: the provider keeps the
    # flag, the planner vetoes, and a forced refresh doesn't run a probe.
    required = {
        "five_hour": {"utilization": 0.1, "resetsAt": at(2)},
        "seven_day": {"utilization": 0.2, "resetsAt": at(48)},
    }
    first = live_event({**required, "secret_extra": {"utilization": 1.0, "resetsAt": at(-120 / 3600)}})
    first["rate_limit_info"]["isUsingOverage"] = False
    last = live_event(required)
    last["rate_limit_info"]["isUsingOverage"] = True
    run = FakeRunner(RunResult(0, live_stream(first, last), b""))
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path, claude_probe=True, max_age_seconds=900)
    at_t = read_claude(cfg, NOW)  # no status line file yet, so the probe runs
    assert len(run.calls) == 1 and at_t.status is Status.OK
    assert {w.name for w in at_t.windows} == {"five_hour", "seven_day"}
    assert at_t.details["is_using_overage"] is True

    later = NOW + timedelta(seconds=901)
    src = int(later.timestamp()) - 5
    fresh = {
        "five_hour": {"used_percentage": 10, "resets_at": at(2), "source_at": src},
        "seven_day": {"used_percentage": 20, "resets_at": at(48), "source_at": src},
    }
    (tmp_path / "rl.json").write_text(json.dumps(fresh))
    r = read_claude(cfg, later)
    assert r.status is Status.OK and r.details["is_using_overage"] is True
    p = plan(Role("r", (Candidate("claude", "opus", "high"),)), {"claude": r}, {}, [], {}, later)
    assert p.decision is Decision.VETO
    assert p.reasons == ("claude/opus: vendor reports usage is drawing on overage credits",)
    force_cfg = make_cfg(tmp_path, claude_probe=True, max_age_seconds=900, claude_probe_force=True)
    forced = read_claude(force_cfg, later)
    assert len(run.calls) == 1  # the overage veto keeps the forced refresh from probing
    assert forced.details["is_using_overage"] is True


HEALTHY = {
    "five_hour": {"utilization": 0.1, "resetsAt": at(1)},
    "seven_day": {"utilization": 0.2, "resetsAt": at(1)},
}


@pytest.mark.parametrize(
    ("events", "needle"),
    [
        # #9 r2: a healthy event, then one with no windows.
        ([live_event(HEALTHY), live_event({})], "rate_limit_event 1: rate_limit_event has no windows"),
        # #9 r2: a malformed seven_day (string utilization), then a valid event with only seven_day.
        (
            [
                live_event({**HEALTHY, "seven_day": {"utilization": "0.2", "resetsAt": at(100)}}),
                live_event({"seven_day": {"utilization": 0.2, "resetsAt": at(100)}}),
            ],
            "rate_limit_event 0: event.rate_limit_info.unifiedWindows.seven_day.utilization",
        ),
    ],
    ids=["empty-windows", "string-utilization-then-valid"],
)
def test_a_malformed_event_makes_the_whole_stream_unknown(tmp_path, events, needle):
    report = probe(tmp_path, FakeRunner(RunResult(0, live_stream(*events), b"")))
    assert report.status is Status.UNKNOWN and report.windows == ()
    assert needle in report.reason
    assert not (tmp_path / "state" / "claude-probe.json").exists()  # nothing cached
    assert claude_plan(report).decision is Decision.HOLD
