import copy
import errno
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router import sensors
from quota_router.config import Config
from quota_router.model import Status
from quota_router.planner import Decision, plan
from quota_router.project import Candidate, Role
from quota_router.sensors import claude_probe
from quota_router.sensors._proc import RunResult

# The live probe fixture was captured at this moment.
NOW = datetime(2026, 12, 10, 19, 13, 17, tzinfo=UTC)
LIVE = fixture_bytes("claude", "probe_live.jsonl")


@pytest.fixture(autouse=True)
def default_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


def cache_file(tmp_path):
    return tmp_path / "state" / "claude-probe.json"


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
    with patch.object(claude_probe, "_clock", return_value=now):
        return claude_probe.read(**{**args, **kw})


def read_claude(cfg, now):
    with patch.object(claude_probe, "_clock", return_value=now):
        return sensors.read_claude(cfg, now)


def test_probe_env_is_an_allowlist(tmp_path, monkeypatch):  # B1, F1
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_USE_BEDROCK",
        "AWS_SECRET_ACCESS_KEY",
        "SOME_TOKEN",
        "CLAUDECODE",
    ):
        monkeypatch.setenv(key, "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "secret")  # R3-5: the CLI uses its own stored sign-in
    profile = "~/relative-profile/"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", profile)
    for key in ("LC_ALL", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, "kept")
    run = FakeRunner(OK_RUN)
    assert probe(tmp_path, run).status is Status.OK
    argv, timeout, env = run.calls[0]
    assert argv[:2] == ["/bin/claude", "-p"] and "--max-turns" in argv and argv[argv.index("--tools") + 1] == ""
    assert timeout == 60
    assert "secret" not in env.values()
    assert {k: env[k] for k in ("LC_ALL", "XDG_CONFIG_HOME")} == {k: "kept" for k in ("LC_ALL", "XDG_CONFIG_HOME")}
    assert env["CLAUDE_CONFIG_DIR"] == profile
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


@pytest.mark.parametrize("interval", [0.5, 900])
def test_cooldown_at_fractional_attempt_boundary(tmp_path, interval):
    bad = FakeRunner(RunResult(1, b"", b""))
    started = NOW + timedelta(seconds=0.9)
    probe(tmp_path, bad, now=started, min_interval_seconds=interval)

    deadline = started + timedelta(seconds=interval)
    early = probe(tmp_path, bad, now=deadline - timedelta(microseconds=1), min_interval_seconds=interval)
    assert len(bad.calls) == 1
    assert f"within the {interval:g}s cooldown" in early.reason

    probe(tmp_path, bad, now=deadline, min_interval_seconds=interval)
    assert len(bad.calls) == 2


def test_legacy_attempt_cooldown_uses_end_of_recorded_second(tmp_path):
    attempt = cache_file(tmp_path).with_suffix(".json.attempt")
    attempt.parent.mkdir()
    attempt.write_text(json.dumps({"attempted_at": int(NOW.timestamp())}))
    run = FakeRunner(RunResult(1, b"", b""))

    deadline = NOW + timedelta(seconds=901)
    for early in (NOW + timedelta(seconds=900.1), deadline - timedelta(microseconds=1)):
        skipped = probe(tmp_path, run, now=early)
        assert "within the 900s cooldown" in skipped.reason
        assert not run.calls

    probe(tmp_path, run, now=deadline)
    assert len(run.calls) == 1


def test_refresh_honors_a_60s_floor(tmp_path):  # B2
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    probe(tmp_path, run, now=NOW + timedelta(seconds=30), force=True)
    assert len(run.calls) == 1
    probe(tmp_path, run, now=NOW + timedelta(seconds=61), force=True)
    assert len(run.calls) == 2


@pytest.mark.parametrize("config_dir", [None, "./other-profile"], ids=["unset", "explicit"])
def test_held_lock_means_no_probe(tmp_path, monkeypatch, config_dir):  # B2
    import fcntl

    state = cache_file(tmp_path)
    if config_dir is not None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", config_dir)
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


def test_no_probe_while_a_cached_window_is_at_100_percent(tmp_path):
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    run = FakeRunner(RunResult(0, live_stream(exhausted), b""))
    assert probe(tmp_path, run).status is Status.OK

    vetoed = probe(tmp_path, run, now=NOW + timedelta(minutes=20))
    assert len(run.calls) == 1
    assert vetoed.status is Status.STALE
    assert "five_hour was at 100%" in vetoed.reason and "billed as extra usage" in vetoed.reason

    run.result = OK_RUN
    later = probe(tmp_path, run, now=NOW + timedelta(hours=1))
    assert later.status is Status.OK and len(run.calls) == 2  # the reset passed


def test_no_probe_while_overage_is_in_use(tmp_path):  # B1
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    state = cache_file(tmp_path)
    data = json.loads(state.read_text())
    data["event"]["rate_limit_info"]["isUsingOverage"] = True
    state.write_text(json.dumps(data))
    r = probe(tmp_path, run, now=NOW + timedelta(minutes=20))
    assert len(run.calls) == 1 and "overage was in use" in r.reason


def test_failed_probe_falls_back_to_stale_cache(tmp_path):
    probe(tmp_path, FakeRunner(OK_RUN))
    bad = FakeRunner(RunResult(1, b"", b"boom\n"))
    stale = probe(tmp_path, bad, now=NOW + timedelta(minutes=20))
    assert len(bad.calls) == 1
    assert stale.status is Status.STALE
    assert "new probe failed: claude probe exited 1" in stale.reason


def test_failed_refresh_keeps_a_fresh_cache_ok(tmp_path):
    probe(tmp_path, FakeRunner(OK_RUN))
    bad = FakeRunner(RunResult(1, b"", b"boom\n"))
    cached = probe(tmp_path, bad, now=NOW + timedelta(minutes=2), force=True)
    assert len(bad.calls) == 1
    assert cached.status is Status.OK and cached.reason is None
    assert cached.source == claude_probe.CACHE_SOURCE and cached.observed_at == NOW
    assert probe(tmp_path, bad, now=NOW + timedelta(minutes=3)) == cached
    assert len(bad.calls) == 1


def test_missing_binary(tmp_path):
    r = probe(tmp_path, FakeRunner(OK_RUN), binary=None)
    assert r.status is Status.UNKNOWN and "claude binary not found" in r.reason


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(version=True),  # B4: bool is not the version
        lambda d: d.update(version=1),  # a pre-fingerprint cache
        lambda d: d.pop("fingerprint"),
        lambda d: d.update(fingerprint=123),
        lambda d: d["event"].update(type="unrelated"),  # B4
        lambda d: d.update(observed_at=int((NOW + timedelta(days=1)).timestamp())),  # B4: future cache
        lambda d: d.update(event="nope"),
    ],
)
def test_invalid_cache_is_ignored_and_does_not_block_a_probe(tmp_path, mutate):
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    state = cache_file(tmp_path)
    data = json.loads(state.read_text())
    mutate(data)
    state.write_text(json.dumps(data))
    state.with_suffix(".json.attempt").unlink()
    r = probe(tmp_path, run, now=NOW + timedelta(seconds=5))
    assert len(run.calls) == 2 and r.source == claude_probe.SOURCE


def make_cfg(tmp_path, **kw):
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    base = {
        "claude_binary": str(exe),
        "claude_probe_state_file": tmp_path / "probe.json",
    }
    return Config(**{**base, **kw})


def test_cooldown_starts_after_delayed_binary_lookup(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, claude_probe_min_interval_seconds=0.25)
    current = NOW
    launches = []
    real_resolve = sensors.resolve_binary

    def clock():
        return current

    def delayed_lookup(name):
        nonlocal current
        if not launches:
            current += timedelta(milliseconds=350)
        return real_resolve(name)

    def failing_probe(argv, timeout, *, cwd, env):
        launches.append(current)
        return RunResult(1, b"", b"")

    monkeypatch.setattr(sensors, "resolve_binary", delayed_lookup)
    monkeypatch.setattr(claude_probe, "_clock", clock)
    monkeypatch.setattr(claude_probe, "run_command", failing_probe)

    (first,), _ = sensors.collect_at(cfg, providers=["claude"], clock=clock)
    assert first.status is Status.UNKNOWN and "claude probe exited 1" in first.reason
    assert launches == [NOW + timedelta(milliseconds=350)]

    current += timedelta(milliseconds=4)
    (second,), _ = sensors.collect_at(cfg, providers=["claude"], clock=clock)
    assert second.status is Status.UNKNOWN and "within the 0.25s cooldown" in second.reason
    assert len(launches) == 1

    current = launches[0] + timedelta(milliseconds=250)
    sensors.collect_at(cfg, providers=["claude"], clock=clock)
    assert len(launches) == 2


def test_delayed_probe_retains_newer_exhausted_cache(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, claude_probe_min_interval_seconds=60, max_age_seconds=60)
    current = NOW
    observed_at = NOW + timedelta(seconds=61)
    resumed_at = observed_at + timedelta(seconds=61)
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    run = FakeRunner(RunResult(0, live_stream(exhausted), b""))
    real_resolve = sensors.resolve_binary
    samples = []

    def clock():
        return current

    def probe_clock():
        samples.append(current)
        return current

    def delayed_lookup(name):
        nonlocal current
        if current == NOW:
            current = observed_at
            sensors.collect_at(cfg, providers=["claude"], clock=clock)
            run.result = RunResult(1, b"", b"")
            current = resumed_at
        return real_resolve(name)

    monkeypatch.setattr(sensors, "resolve_binary", delayed_lookup)
    monkeypatch.setattr(claude_probe, "_clock", probe_clock)
    monkeypatch.setattr(claude_probe, "run_command", run)

    (report,), _ = sensors.collect_at(cfg, providers=["claude"], clock=clock)

    assert len(run.calls) == 1
    assert samples == [observed_at, resumed_at]
    assert report.status is Status.STALE and "five_hour was at 100%" in report.reason
    assert report.observed_at == observed_at and report.source == claude_probe.CACHE_SOURCE
    cached = json.loads(cfg.claude_probe_state_file.read_text())
    assert cached["observed_at"] == observed_at.timestamp()
    assert cached["event"]["rate_limit_info"]["unifiedWindows"]["five_hour"]["utilization"] == 1.0


def test_read_claude_uses_probe_and_cache_by_default(tmp_path, monkeypatch):
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path)

    fresh = read_claude(cfg, NOW)
    assert fresh.status is Status.OK and fresh.source == claude_probe.SOURCE
    assert {w.name: w.used_percent for w in fresh.windows} == {"five_hour": 89, "seven_day": 82}

    cached = read_claude(cfg, NOW + timedelta(minutes=10))
    assert cached.status is Status.OK and cached.source == claude_probe.CACHE_SOURCE
    assert cached.observed_at == NOW and len(run.calls) == 1


def test_read_claude_disabled_ignores_cache_and_refresh(tmp_path, monkeypatch):
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path)
    assert read_claude(cfg, NOW).status is Status.OK
    assert cfg.claude_probe_state_file.is_file()

    def unexpected_read(*args, **kwargs):
        pytest.fail("disabled Claude sensor read the probe cache")

    monkeypatch.setattr(claude_probe, "load_cache", unexpected_read)
    disabled = replace(cfg, claude_probe=False, claude_probe_force=True)
    report = read_claude(disabled, NOW + timedelta(minutes=10))
    assert report.status is Status.UNKNOWN and report.windows == ()
    assert "[claude] probe = false" in report.reason and len(run.calls) == 1


@pytest.mark.parametrize(
    ("record", "needle"),
    [
        ("{not json", "malformed"),
        ('{"attempted_at": 1, "attempted_at": 1}', "malformed"),
        ("future", "in the future"),
    ],
)
def test_unusable_attempt_record_means_no_probe(tmp_path, record, needle):  # F2
    attempt = cache_file(tmp_path).with_suffix(".json.attempt")
    attempt.parent.mkdir()
    if record == "future":
        record = json.dumps({"attempted_at": int((NOW + timedelta(hours=1)).timestamp())})
    attempt.write_text(record)
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run)
    assert run.calls == [] and needle in r.reason


def test_billing_state_is_reread_under_the_lock(tmp_path, monkeypatch):  # F2
    vetoed = {
        "version": claude_probe.CACHE_VERSION,
        "fingerprint": claude_probe._fingerprint(claude_probe.probe_env(os.environ)),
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
    state = cache_file(tmp_path)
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
    import stat

    old = os.umask(0o022)
    try:
        probe(tmp_path, FakeRunner(OK_RUN))
    finally:
        os.umask(old)
    state = cache_file(tmp_path)
    for path in (state, state.with_suffix(".json.attempt")):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = state.read_text()
    assert "session" not in text and "uuid" not in text and str(tmp_path) not in text
    assert json.loads(text)["event"]["rate_limit_info"]["isUsingOverage"] is False


def test_predictable_temp_name_fifo_does_not_block(tmp_path):  # F8
    import time

    state = cache_file(tmp_path)
    state.parent.mkdir()
    os.mkfifo(state.parent / f".{state.name}.attempt.{os.getpid()}.tmp")
    start = time.monotonic()
    assert probe(tmp_path, FakeRunner(OK_RUN)).status is Status.OK
    assert time.monotonic() - start < 2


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


def claude_plan(report, now=NOW):
    return plan(Role("r", (Candidate("claude", "opus", "high"),)), {"claude": report}, {}, [], {}, now)


def test_last_event_decides_and_a_stream_overage_veto_survives(tmp_path, monkeypatch):  # #9 r3
    # The last event supplies the windows and their resets. The stale cache still guards probe spending.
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

    cfg = make_cfg(tmp_path)
    fresh = read_claude(cfg, NOW)
    assert len(run.calls) == 1 and fresh.status is Status.OK
    assert {w.name for w in fresh.windows} == {"five_hour", "seven_day"}
    decision = claude_plan(fresh)
    assert decision.decision is Decision.VETO
    assert decision.reasons == ("claude/opus: vendor reports usage is drawing on overage credits",)

    later = NOW + timedelta(seconds=901)
    forced = read_claude(replace(cfg, claude_probe_force=True), later)
    assert len(run.calls) == 1
    assert forced.status is Status.STALE and forced.details["is_using_overage"] is True
    assert "overage was in use" in forced.reason
    assert claude_plan(forced, later).decision is Decision.HOLD


HEALTHY = {
    "five_hour": {"utilization": 0.1, "resetsAt": at(1)},
    "seven_day": {"utilization": 0.2, "resetsAt": at(1)},
}


def test_failed_refresh_cache_replace_cannot_revive_previous_plan(tmp_path, monkeypatch):
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path)
    state = cfg.claude_probe_state_file

    initial = read_claude(cfg, NOW)
    assert initial.windows[0].used_percent == 89 and state.is_file()
    assert claude_plan(initial).decision is Decision.RUN

    replace_file = os.replace
    failed_replaces = []

    def out_of_space(source, destination):
        if Path(destination) == state:
            failed_replaces.append(destination)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return replace_file(source, destination)

    monkeypatch.setattr(os, "replace", out_of_space)
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    run.result = RunResult(0, live_stream(exhausted), b"")
    refresh_time = NOW + timedelta(seconds=120)
    refreshed = read_claude(replace(cfg, claude_probe_force=True), refresh_time)
    assert claude_plan(refreshed, refresh_time).decision is Decision.VETO
    assert failed_replaces == [state]

    next_time = refresh_time + timedelta(seconds=1)
    following = read_claude(cfg, next_time)
    assert following.status is Status.UNKNOWN and len(run.calls) == 2
    assert "cooldown" in following.reason
    assert claude_plan(following, next_time).decision is Decision.HOLD


def test_probe_skips_when_prior_cache_cannot_be_invalidated(tmp_path, monkeypatch):
    run = FakeRunner(OK_RUN)
    assert probe(tmp_path, run).status is Status.OK
    state = cache_file(tmp_path)
    unlink = Path.unlink

    def deny_cache_unlink(path, *args, **kwargs):
        if path == state:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_cache_unlink)
    stale = probe(tmp_path, run, now=NOW + timedelta(minutes=20))
    assert stale.status is Status.STALE and len(run.calls) == 1
    assert "cannot invalidate the prior probe reading" in stale.reason
    assert state.is_file()


@pytest.mark.parametrize(
    ("key", "original", "new"),
    [
        ("CLAUDE_CONFIG_DIR", "~/profile", "~/profile/"),
        ("CLAUDE_CONFIG_DIR", "./profile", ""),
        ("HOME", "alias/..", "."),
        ("HOME", None, ""),
    ],
    ids=["raw-config-dir", "explicit-to-empty", "raw-home", "unset-vs-empty-home"],
)
def test_changed_environment_holds_until_probe_replaces_cache(tmp_path, monkeypatch, key, original, new):
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path, max_age_seconds=1800)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "./profile")
    if original is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, original)

    initial = read_claude(cfg, NOW)
    assert claude_plan(initial).decision is Decision.RUN
    assert len(run.calls) == 1 and run.calls[0][2].get(key) == original

    monkeypatch.setenv(key, new)
    switched_at = NOW + timedelta(seconds=1)
    switched = read_claude(cfg, switched_at)
    assert switched.status is Status.UNKNOWN and "different Claude environment" in switched.reason
    assert "900s cooldown" in switched.reason and claude_plan(switched, switched_at).decision is Decision.HOLD
    assert len(run.calls) == 1

    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    run.result = RunResult(0, live_stream(exhausted), b"")
    deadline = NOW + timedelta(seconds=cfg.claude_probe_min_interval_seconds)
    updated = read_claude(cfg, deadline)
    assert claude_plan(updated, deadline).decision is Decision.VETO
    assert len(run.calls) == 2
    assert run.calls[1][2].get(key) == (None if key == "CLAUDE_CONFIG_DIR" and new == "" else new)
    assert {path.name for path in tmp_path.glob("probe*")} == {
        "probe.json",
        "probe.json.attempt",
        "probe.json.lock",
    }

    later = deadline + timedelta(seconds=1)
    cached = read_claude(cfg, later)
    assert cached.source == claude_probe.CACHE_SOURCE and cached.observed_at == deadline
    assert claude_plan(cached, later).decision is Decision.VETO

    if original is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, original)
    returned = read_claude(cfg, later)
    assert returned.status is Status.UNKNOWN and "different Claude environment" in returned.reason
    assert claude_plan(returned, later).decision is Decision.HOLD and len(run.calls) == 2


def test_empty_and_unset_profile_reuse_one_reading(tmp_path, monkeypatch):
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path)

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    assert read_claude(cfg, NOW).status is Status.OK
    assert len(run.calls) == 1 and "CLAUDE_CONFIG_DIR" not in run.calls[0][2]

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    cached = read_claude(cfg, NOW + timedelta(seconds=1))
    assert cached.source == claude_probe.CACHE_SOURCE and cached.observed_at == NOW
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    assert read_claude(cfg, NOW + timedelta(seconds=2)) == cached
    assert len(run.calls) == 1


def test_last_event_missing_a_required_window_keeps_reading_stale(tmp_path):
    run = FakeRunner(RunResult(0, fixture_bytes("claude", "probe_partial_windows.jsonl"), b""))
    partial = probe(tmp_path, run)
    assert partial.status is Status.STALE and partial.reason == "no fresh seven_day window"
    assert [window.name for window in partial.windows] == ["five_hour"]
    assert claude_plan(partial).decision is Decision.HOLD

    cached = probe(tmp_path, run, now=NOW + timedelta(minutes=5))
    assert len(run.calls) == 1 and cached.status is Status.STALE
    assert cached.source == claude_probe.CACHE_SOURCE and "no fresh seven_day window" in cached.reason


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
    assert not cache_file(tmp_path).exists()  # nothing cached
    assert claude_plan(report).decision is Decision.HOLD


# --- expired or missing sign-in ------------------------------------------------------------------------------

# Claude Code 2.1.352 stdout after its stored login expired (exit 1, empty stderr). The capture is abridged: fields
# were dropped for brevity and none were added.
SIGNIN_EXPIRED = fixture_bytes("claude", "probe_signin_expired_abridged.jsonl")
_SIGNIN_LINES = [json.loads(line) for line in SIGNIN_EXPIRED.splitlines()]
SIGNIN = "Claude sign-in expired or missing; run `claude auth login`"
EXITED_1 = "claude probe exited 1; run `claude -p hi` to see details"
PLAIN_SKIP = "no cached probe reading; probe skipped: last attempt at 19:13:17Z is within the 900s cooldown"
LATER_SKIP = "probe skipped: last attempt at 19:28:17Z is within the 900s cooldown"
SIGNIN_RUN = RunResult(1, SIGNIN_EXPIRED, b"")


def signin_stream(mutate) -> bytes:
    """The abridged sign-in capture, its parsed lines (0-1 system, 2 assistant, 3 result) changed by `mutate`."""
    lines = copy.deepcopy(_SIGNIN_LINES)
    mutate(lines)
    return b"\n".join(json.dumps(m).encode() for m in lines)


def attempt_file(tmp_path):
    return cache_file(tmp_path).with_suffix(".json.attempt")


def current_fingerprint():
    return claude_probe._fingerprint(claude_probe.probe_env(os.environ))


@pytest.mark.parametrize("returncode", [1, 0])
def test_signin_expired_capture_gets_a_fixed_reason(returncode):
    report, event = claude_probe.parse_run(
        RunResult(returncode, SIGNIN_EXPIRED, b""), now=NOW, max_age_seconds=MAX_AGE
    )
    assert report.status is Status.UNKNOWN and report.windows == () and event is None
    assert report.reason == SIGNIN


@pytest.mark.parametrize(
    "stdout",
    [
        signin_stream(lambda m: m[2].update(error="authentication_failed ")),
        signin_stream(lambda m: m[2].update(error="AUTHENTICATION_FAILED")),
        signin_stream(lambda m: m[2].update(error="rate_limit")),
        signin_stream(lambda m: m[2].update(error=["authentication_failed"])),
        signin_stream(lambda m: m[2].update(error={"authentication_failed": True})),
        signin_stream(lambda m: (m[2].pop("error"), m[2]["message"].update(error="authentication_failed"))),
        signin_stream(lambda m: m[2].update(type="user")),
        signin_stream(lambda m: (m[3].update(error="authentication_failed"), m.pop(2))),  # code on the result
        signin_stream(lambda m: m[3].update(is_error=False)),
        signin_stream(lambda m: m[3].pop("is_error")),
        signin_stream(lambda m: m.pop()),  # no result
        signin_stream(lambda m: m.append({"type": "system"})),  # does not end with the result
        SIGNIN_EXPIRED + b"{not json\n",
        SIGNIN_EXPIRED + b"[1]\n",
        SIGNIN_EXPIRED.replace(b'"error":', b'"error":"x","error":'),  # duplicate key
        SIGNIN_EXPIRED[:-40],  # truncated
        b"",
    ],
)
def test_unrecognised_or_garbled_failure_keeps_the_exit_reason(stdout):
    report, _ = claude_probe.parse_run(RunResult(1, stdout, b""), now=NOW, max_age_seconds=MAX_AGE)
    assert report.status is Status.UNKNOWN and report.reason == EXITED_1


def test_signin_failure_without_a_cached_reading(tmp_path):
    run = FakeRunner(SIGNIN_RUN)
    first = probe(tmp_path, run)
    assert first.status is Status.UNKNOWN and first.reason == SIGNIN
    assert claude_plan(first).decision is Decision.HOLD

    later = NOW + timedelta(seconds=899)
    skipped = probe(tmp_path, run, now=later)
    assert len(run.calls) == 1 and skipped.status is Status.UNKNOWN
    assert skipped.reason == f"{PLAIN_SKIP}; last probe failed: {SIGNIN}"
    assert claude_plan(skipped, later).decision is Decision.HOLD

    probe(tmp_path, run, now=NOW + timedelta(seconds=900))  # the cooldown is unchanged
    assert len(run.calls) == 2


def test_signin_failure_with_a_stale_cached_reading(tmp_path):
    probe(tmp_path, FakeRunner(OK_RUN))
    run = FakeRunner(SIGNIN_RUN)
    failed_at = NOW + timedelta(minutes=20)
    stale = probe(tmp_path, run, now=failed_at)
    assert stale.status is Status.STALE and stale.observed_at == NOW
    assert stale.reason.endswith(f"; new probe failed: {SIGNIN}")

    for later, force in ((failed_at + timedelta(minutes=5), False), (failed_at + timedelta(seconds=30), True)):
        skipped = probe(tmp_path, run, now=later, force=force)
        assert len(run.calls) == 1 and skipped.status is Status.STALE and skipped.observed_at == NOW
        assert skipped.reason.endswith(f"s cooldown; last probe failed: {SIGNIN}")
        assert claude_plan(skipped, later).decision is Decision.HOLD


def test_signin_reason_clears_after_a_successful_probe(tmp_path):
    run = FakeRunner(SIGNIN_RUN)
    probe(tmp_path, run)
    run.result = RunResult(0, fixture_bytes("claude", "probe_partial_windows.jsonl"), b"")
    after = NOW + timedelta(seconds=900)
    assert probe(tmp_path, run, now=after).status is Status.STALE
    skipped = probe(tmp_path, run, now=after + timedelta(seconds=1))
    assert len(run.calls) == 2 and skipped.status is Status.STALE
    assert skipped.reason == f"no fresh seven_day window; {LATER_SKIP}"


@pytest.mark.parametrize(
    "different",
    [
        RunResult(1, b"", b""),
        RunResult(None, b"", b"", "timed out after 60s"),
        RunResult(1, signin_stream(lambda m: m[2].update(error="rate_limit")), b""),
    ],
    ids=["exit", "timeout", "other-code"],
)
def test_signin_reason_clears_after_a_different_failure(tmp_path, different):
    run = FakeRunner(SIGNIN_RUN)
    probe(tmp_path, run)
    run.result = different
    after = NOW + timedelta(seconds=900)
    assert "sign-in" not in probe(tmp_path, run, now=after).reason
    skipped = probe(tmp_path, run, now=after + timedelta(seconds=1))
    assert len(run.calls) == 2 and skipped.reason == f"no cached probe reading; {LATER_SKIP}"


@pytest.mark.parametrize(
    "extra",
    [
        {},  # a record written before failure codes existed
        {"failure": "signin"},  # no fingerprint
        {"failure": "signin", "fingerprint": 123},
        {"failure": "signin", "fingerprint": "0" * 64},
        {"failure": "SIGNIN", "fingerprint": "FP"},
        {"failure": "authentication_failed", "fingerprint": "FP"},
        {"failure": "", "fingerprint": "FP"},
        {"failure": 1, "fingerprint": "FP"},
        {"failure": True, "fingerprint": "FP"},
        {"failure": None, "fingerprint": "FP"},
        {"failure": ["signin"], "fingerprint": "FP"},
        {"failure": {"signin": 1}, "fingerprint": "FP"},
    ],
)
def test_old_or_unrecognised_failure_codes_behave_as_before(tmp_path, extra):
    record = {"attempted_at": NOW.timestamp()}
    record.update({k: current_fingerprint() if v == "FP" else v for k, v in extra.items()})
    attempt_file(tmp_path).parent.mkdir()
    attempt_file(tmp_path).write_text(json.dumps(record))
    run = FakeRunner(OK_RUN)
    skipped = probe(tmp_path, run, now=NOW + timedelta(seconds=899))
    assert not run.calls and skipped.status is Status.UNKNOWN and skipped.reason == PLAIN_SKIP
    assert probe(tmp_path, run, now=NOW + timedelta(seconds=900)).status is Status.OK
    assert len(run.calls) == 1


def test_a_failure_code_does_not_rescue_an_unusable_attempt_record(tmp_path):
    future = (NOW + timedelta(hours=1)).timestamp()
    attempt_file(tmp_path).parent.mkdir()
    attempt_file(tmp_path).write_text(
        json.dumps({"attempted_at": future, "failure": "signin", "fingerprint": current_fingerprint()})
    )
    run = FakeRunner(OK_RUN)
    r = probe(tmp_path, run)
    assert not run.calls and "in the future" in r.reason and "sign-in" not in r.reason


@pytest.mark.parametrize(("key", "value"), [("CLAUDE_CONFIG_DIR", "./other-profile"), ("HOME", "/elsewhere")])
def test_signin_failure_is_not_reported_for_another_environment(tmp_path, monkeypatch, key, value):
    run = FakeRunner(SIGNIN_RUN)
    assert probe(tmp_path, run).reason == SIGNIN
    original = os.environ.get(key)

    monkeypatch.setenv(key, value)
    other = probe(tmp_path, run, now=NOW + timedelta(seconds=1))
    assert len(run.calls) == 1 and other.reason == PLAIN_SKIP

    if original is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, original)
    back = probe(tmp_path, run, now=NOW + timedelta(seconds=2))
    assert len(run.calls) == 1 and back.reason == f"{PLAIN_SKIP}; last probe failed: {SIGNIN}"


def test_signin_reason_and_record_carry_no_vendor_text(tmp_path):
    def secret(m):
        m[2]["message"]["content"][0]["text"] = "sk-SECRET-123 owner@example.com"
        m[3]["result"] = "sk-SECRET-123 owner@example.com"

    run = FakeRunner(RunResult(1, signin_stream(secret), b"sk-SECRET-stderr"))
    first = probe(tmp_path, run)
    again = probe(tmp_path, run, now=NOW + timedelta(seconds=1))
    assert first.reason == SIGNIN and again.reason.endswith(SIGNIN)
    record = attempt_file(tmp_path).read_text()
    for text in (first.reason, again.reason, record):
        assert "SECRET" not in text and "example" not in text and "authentication_failed" not in text
    assert set(json.loads(record)) == {"attempted_at", "failure", "fingerprint"}


class Crash(BaseException):
    pass


@pytest.mark.parametrize("where", ["run", "failure-record"])
def test_a_crash_before_the_failure_is_recorded_keeps_the_cooldown(tmp_path, monkeypatch, where):
    real_write = claude_probe._write_json

    def write(path, payload):
        if "failure" in payload:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return real_write(path, payload)

    def crashing_run(argv, timeout, *, cwd=None, env=None):
        raise Crash

    if where == "run":
        with pytest.raises(Crash):
            probe(tmp_path, crashing_run)
    else:
        monkeypatch.setattr(claude_probe, "_write_json", write)
        assert probe(tmp_path, FakeRunner(SIGNIN_RUN)).reason == SIGNIN
    run = FakeRunner(OK_RUN)
    skipped = probe(tmp_path, run, now=NOW + timedelta(seconds=1))
    assert not run.calls and skipped.reason == PLAIN_SKIP
