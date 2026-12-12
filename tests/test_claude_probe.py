import errno
import json
import os
import tempfile
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router.config import Config
from quota_router.model import Status
from quota_router.planner import Decision, plan
from quota_router.project import Candidate, Role
from quota_router.sensors import claude_probe, read_claude
from quota_router.sensors._proc import RunResult

# The live probe fixture was captured at this moment.
NOW = datetime(2026, 12, 10, 19, 13, 17, tzinfo=UTC)
LIVE = fixture_bytes("claude", "probe_live.jsonl")


@pytest.fixture(autouse=True)
def default_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


def default_state_files(base):
    env = claude_probe.probe_env(os.environ)
    env.pop("CLAUDE_CONFIG_DIR", None)
    return claude_probe._probe_state_files(base, tempfile.gettempdir(), env)


def directory_state_file(tmp_path):
    directory_state, _ = default_state_files(tmp_path / "state" / "claude-probe.json")
    return directory_state


def cache_file(tmp_path):
    _, cache = default_state_files(tmp_path / "state" / "claude-probe.json")
    return cache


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
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "CLAUDE_CODE_USE_BEDROCK",
        "AWS_SECRET_ACCESS_KEY",
        "SOME_TOKEN",
        "CLAUDECODE",
    ):
        monkeypatch.setenv(key, "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "secret")  # R3-5: the CLI uses its own stored sign-in
    profile = tmp_path / "profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    for key in ("LC_ALL", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, "kept")
    run = FakeRunner(OK_RUN)
    assert probe(tmp_path, run).status is Status.OK
    argv, timeout, env = run.calls[0]
    assert argv[:2] == ["/bin/claude", "-p"] and "--max-turns" in argv and argv[argv.index("--tools") + 1] == ""
    assert timeout == 60
    assert "secret" not in env.values()
    assert {k: env[k] for k in ("LC_ALL", "XDG_CONFIG_HOME")} == {k: "kept" for k in ("LC_ALL", "XDG_CONFIG_HOME")}
    assert env["CLAUDE_CONFIG_DIR"] == str(profile.resolve())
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


def test_refresh_honors_a_60s_floor(tmp_path):  # B2
    run = FakeRunner(OK_RUN)
    probe(tmp_path, run)
    probe(tmp_path, run, now=NOW + timedelta(seconds=30), force=True)
    assert len(run.calls) == 1
    probe(tmp_path, run, now=NOW + timedelta(seconds=61), force=True)
    assert len(run.calls) == 2


@pytest.mark.parametrize("config_dir", [None, "", ".claude"], ids=["unset", "empty", "explicit-default"])
def test_held_lock_means_no_probe(tmp_path, monkeypatch, config_dir):  # B2
    import fcntl

    state = directory_state_file(tmp_path)
    if config_dir is not None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / config_dir) if config_dir else "")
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
    directory_state_file(tmp_path).with_suffix(".json.attempt").unlink()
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
    _, state = default_state_files(cfg.claude_probe_state_file)
    assert state.is_file()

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
    attempt = directory_state_file(tmp_path).with_suffix(".json.attempt")
    attempt.parent.mkdir()
    if record == "future":
        record = json.dumps({"attempted_at": int((NOW + timedelta(hours=1)).timestamp())})
    attempt.write_text(record)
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
    for path in (state, directory_state_file(tmp_path).with_suffix(".json.attempt")):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = state.read_text()
    assert "session" not in text and "uuid" not in text
    assert json.loads(text)["event"]["rate_limit_info"]["isUsingOverage"] is False


def test_predictable_temp_name_fifo_does_not_block(tmp_path):  # F8
    import time

    state = directory_state_file(tmp_path)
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
    _, state = default_state_files(cfg.claude_probe_state_file)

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


def test_file_backed_profile_spellings_share_lock_cooldown_state(tmp_path, monkeypatch):
    profile = tmp_path / "resolved-profile"
    profile.mkdir()
    default_dir = tmp_path / ".claude"
    default_dir.symlink_to(profile)
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path, max_age_seconds=30)

    initial = read_claude(cfg, NOW)
    assert claude_plan(initial).decision is Decision.RUN and len(run.calls) == 1
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    run.result = RunResult(0, live_stream(exhausted), b"")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default_dir))
    switched_at = NOW + timedelta(seconds=1)
    switched = read_claude(cfg, switched_at)
    assert switched.status is Status.UNKNOWN and claude_plan(switched, switched_at).decision is Decision.HOLD
    assert len(run.calls) == 1

    deadline = NOW + timedelta(seconds=cfg.claude_probe_min_interval_seconds)
    early = read_claude(cfg, deadline - timedelta(seconds=1))
    assert early.status is Status.UNKNOWN and "900s cooldown" in early.reason
    assert len(run.calls) == 1

    updated = read_claude(cfg, deadline)
    assert len(run.calls) == 2 and run.calls[1][2]["CLAUDE_CONFIG_DIR"] == str(profile.resolve())
    assert claude_plan(updated, deadline).decision is Decision.VETO

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    returned_at = deadline + timedelta(seconds=1)
    returned = read_claude(cfg, returned_at)
    assert returned.source == claude_probe.CACHE_SOURCE and returned.observed_at == NOW
    assert len(run.calls) == 2
    assert claude_plan(returned, returned_at).decision is Decision.HOLD


def test_same_directory_keychain_logins_reuse_only_their_own_readings(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, max_age_seconds=1800)
    directory_state, default_cache = default_state_files(cfg.claude_probe_state_file)
    default_login = FakeRunner(OK_RUN)
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    configured_login = FakeRunner(RunResult(0, live_stream(exhausted), b""))

    def run_for_login(argv, timeout, *, cwd, env):
        login = configured_login if env.get("CLAUDE_CONFIG_DIR") else default_login
        return login(argv, timeout, cwd=cwd, env=env)

    monkeypatch.setattr(claude_probe, "run_command", run_for_login)
    initial = read_claude(cfg, NOW)
    assert claude_plan(initial).decision is Decision.RUN
    directory_state.write_bytes(default_cache.read_bytes())  # old reading whose login is ambiguous

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    switched_at = NOW + timedelta(seconds=1)
    switched = read_claude(cfg, switched_at)
    assert switched.status is Status.UNKNOWN and "900s cooldown" in switched.reason
    assert claude_plan(switched, switched_at).decision is Decision.HOLD
    assert len(default_login.calls) == 1 and not configured_login.calls

    deadline = NOW + timedelta(seconds=cfg.claude_probe_min_interval_seconds)
    updated = read_claude(cfg, deadline)
    assert claude_plan(updated, deadline).decision is Decision.VETO
    assert len(configured_login.calls) == 1

    # The two identities now have fresh readings with opposite planner verdicts.
    cached_at = deadline + timedelta(seconds=1)
    cached = read_claude(cfg, cached_at)
    assert cached.source == claude_probe.CACHE_SOURCE and cached.observed_at == deadline
    assert claude_plan(cached, cached_at).decision is Decision.VETO
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    cached = read_claude(cfg, cached_at)
    assert cached.source == claude_probe.CACHE_SOURCE and cached.observed_at == NOW
    assert claude_plan(cached, cached_at).decision is Decision.RUN
    assert len(default_login.calls) == len(configured_login.calls) == 1


def test_empty_profile_during_explicit_profile_cooldown_holds(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    configured_login = FakeRunner(OK_RUN)
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    default_login = FakeRunner(RunResult(0, live_stream(exhausted), b""))

    def run_for_login(argv, timeout, *, cwd, env):
        login = configured_login if env.get("CLAUDE_CONFIG_DIR") else default_login
        return login(argv, timeout, cwd=cwd, env=env)

    monkeypatch.setattr(claude_probe, "run_command", run_for_login)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    initial = read_claude(cfg, NOW)
    assert claude_plan(initial).decision is Decision.RUN

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    switched_at = NOW + timedelta(seconds=1)
    switched = read_claude(cfg, switched_at)
    assert switched.status is Status.UNKNOWN and "900s cooldown" in switched.reason
    assert claude_plan(switched, switched_at).decision is Decision.HOLD
    assert len(configured_login.calls) == 1 and not default_login.calls

    deadline = NOW + timedelta(seconds=cfg.claude_probe_min_interval_seconds)
    default = read_claude(cfg, deadline)
    assert claude_plan(default, deadline).decision is Decision.VETO
    assert len(default_login.calls) == 1 and "CLAUDE_CONFIG_DIR" not in default_login.calls[0][2]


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


@pytest.mark.parametrize("spelling", ["../café", "~/café", "~/café/", "~/cafe\u0301"])
def test_config_path_matches_child_environment(tmp_path, monkeypatch, spelling):
    child_cwd = tmp_path / "child"
    child_cwd.mkdir()
    profile = tmp_path / "café"
    profile.mkdir()
    monkeypatch.setattr(claude_probe.tempfile, "gettempdir", lambda: str(child_cwd))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", spelling)
    run = FakeRunner(OK_RUN)

    assert probe(tmp_path, run).status is Status.OK
    assert run.calls[0][2]["CLAUDE_CONFIG_DIR"] == unicodedata.normalize("NFC", str(profile.resolve()))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    cached = probe(tmp_path, run, now=NOW + timedelta(seconds=1))
    assert cached.source == claude_probe.CACHE_SOURCE and len(run.calls) == 1


@pytest.mark.parametrize("home", ["relative-home", ""])
def test_relative_or_empty_home_uses_child_cwd_for_default_directory(tmp_path, monkeypatch, home):
    child_cwd = tmp_path / "child"
    child_cwd.mkdir()
    monkeypatch.setattr(claude_probe.tempfile, "gettempdir", lambda: str(child_cwd))
    monkeypatch.setenv("HOME", home)
    run = FakeRunner(OK_RUN)

    assert probe(tmp_path, run).status is Status.OK
    assert run.calls[0][2]["HOME"] == home
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(child_cwd / home / ".claude"))
    switched = probe(tmp_path, run, now=NOW + timedelta(seconds=1))
    assert switched.status is Status.UNKNOWN and "900s cooldown" in switched.reason
    assert len(run.calls) == 1


def test_keychain_account_scopes_readings_but_shares_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_probe, "USES_KEYCHAIN", True)
    monkeypatch.setenv("USER", "first-login")
    run = FakeRunner(OK_RUN)
    assert probe(tmp_path, run).status is Status.OK
    assert run.calls[0][2]["USER"] == "first-login"

    monkeypatch.setenv("USER", "second-login")
    switched = probe(tmp_path, run, now=NOW + timedelta(seconds=1))
    assert switched.status is Status.UNKNOWN and "900s cooldown" in switched.reason
    assert len(run.calls) == 1

    monkeypatch.setenv("USER", "first-login")
    cached = probe(tmp_path, run, now=NOW + timedelta(seconds=2))
    assert cached.source == claude_probe.CACHE_SOURCE and len(run.calls) == 1


def test_shared_state_uses_only_active_profile_readings(tmp_path, monkeypatch):
    run = FakeRunner(OK_RUN)
    monkeypatch.setattr(claude_probe, "run_command", run)
    cfg = make_cfg(tmp_path)

    initial = read_claude(cfg, NOW)
    assert claude_plan(initial).decision is Decision.RUN
    assert "CLAUDE_CONFIG_DIR" not in run.calls[0][2]
    _, default_cache = default_state_files(cfg.claude_probe_state_file)
    cfg.claude_probe_state_file.write_bytes(default_cache.read_bytes())  # old, unscoped cache

    profile = tmp_path / "other-profile"
    profile.mkdir()
    alias = tmp_path / "profile-alias"
    alias.symlink_to(profile)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(alias))
    exhausted = live_event({**HEALTHY, "five_hour": {"utilization": 1.0, "resetsAt": at(1)}})
    exhausted["rate_limit_info"]["isUsingOverage"] = True
    run.result = RunResult(0, live_stream(exhausted), b"")

    switched_at = NOW + timedelta(minutes=1)
    switched = read_claude(cfg, switched_at)
    assert claude_plan(switched, switched_at).decision is Decision.VETO
    assert switched.source == claude_probe.SOURCE and len(run.calls) == 2
    assert run.calls[1][2]["CLAUDE_CONFIG_DIR"] == str(profile.resolve())

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    returned = read_claude(cfg, switched_at)
    assert returned.source == claude_probe.CACHE_SOURCE and returned.observed_at == NOW
    assert claude_plan(returned, switched_at).decision is Decision.RUN

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    same_profile = read_claude(cfg, switched_at)
    assert same_profile.source == claude_probe.CACHE_SOURCE and len(run.calls) == 2
    assert claude_plan(same_profile, switched_at).decision is Decision.VETO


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
