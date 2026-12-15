import json

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import cli
from quota_router.model import ProviderReport, Status, unknown
from quota_router.sensors import claude_probe, codex, gemini
from quota_router.sensors._proc import RunResult


def codex_ok(cfg, now):
    return codex.parse_run(
        RunResult(0, fixture_bytes("codex", "live_stdout.jsonl"), b""), now=now, max_age_seconds=MAX_AGE
    )


def gemini_ok(cfg, now):
    return gemini.parse_usage(fixture_bytes("gemini", "live.json"), now=now, max_age_seconds=MAX_AGE)


def claude_ok(cfg, now):
    report, _ = claude_probe.parse_stream(
        fixture_bytes("claude", "probe_live.jsonl"), now=now, max_age_seconds=MAX_AGE
    )
    return report


def claude_unknown(cfg, now):
    return unknown("claude", claude_probe.SOURCE, "no rate_limit_event")


def claude_stale(cfg, now):
    return ProviderReport(provider="claude", status=Status.STALE, source=claude_probe.CACHE_SOURCE, reason="old")


ALL_OK = {"claude": claude_ok, "codex": codex_ok, "gemini": gemini_ok}
MIXED = {"claude": claude_unknown, "codex": codex_ok, "gemini": gemini_ok}


@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    monkeypatch.setattr("quota_router.config.DEFAULT_CONFIG_PATH", tmp_path / "absent.toml")


def run(capsys, argv, sensors, **kw):
    code = cli.main(argv, now=NOW, sensors=sensors, **kw)
    return code, capsys.readouterr()


def test_status_exit_0_when_all_ok(capsys):
    code, out = run(capsys, ["status"], ALL_OK)
    assert code == 0
    assert "codex" in out.out and "weekly" in out.out and "100%" in out.out


def test_status_exit_3_when_any_unknown(capsys):
    code, out = run(capsys, ["status"], MIXED)
    assert code == cli.EXIT_NOT_OK == 3
    assert "claude unknown: no rate_limit_event" in out.out


def test_status_exit_3_when_stale(capsys):
    code, _ = run(capsys, ["status", "--provider", "claude"], {**ALL_OK, "claude": claude_stale})
    assert code == 3


def test_provider_filter_limits_sensors_and_exit_code(capsys):
    code, out = run(capsys, ["status", "--json", "--provider", "codex"], MIXED)
    assert code == 0
    doc = json.loads(out.out)
    assert [p["provider"] for p in doc["providers"]] == ["codex"]


def test_unknown_provider_is_usage_error(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["status", "--provider", "nope"], now=NOW, sensors=ALL_OK)
    assert e.value.code == 2


def test_json_schema_is_stable(capsys):
    code, out = run(capsys, ["status", "--json"], MIXED)
    assert code == 3
    doc = json.loads(out.out)
    assert set(doc) == {"schema_version", "generated_at", "providers"}
    assert doc["schema_version"] == 1
    assert doc["generated_at"] == "2026-12-10T19:03:24Z"
    assert [p["provider"] for p in doc["providers"]] == ["claude", "codex", "gemini"]
    provider_keys = {"provider", "status", "reason", "source", "observed_at", "windows", "credits", "details"}
    for p in doc["providers"]:
        assert set(p) == provider_keys
    claude, cdx, _ = doc["providers"]
    assert claude == {
        "provider": "claude",
        "status": "unknown",
        "reason": "no rate_limit_event",
        "source": "claude -p rate_limit_event",
        "observed_at": None,
        "windows": [],
        "credits": None,
        "details": {},
    }
    assert cdx["windows"] == [
        {
            "name": "weekly",
            "group": "codex",
            "used_percent": 100.0,
            "resets_at": "2026-12-12T16:16:53Z",
            "window_minutes": 10080,
            "source": "codex app-server account/rateLimits/read",
            "observed_at": "2026-12-10T19:03:24Z",
        }
    ]
    assert cdx["credits"] == {"has_credits": True, "unlimited": False, "balance": "1336.5136950000"}


def test_config_error_exits_2(capsys, tmp_path):
    bad = tmp_path / "c.toml"
    bad.write_text("max_age_seconds = -1\n")
    code, out = run(capsys, ["--config", str(bad), "status"], ALL_OK)
    assert code == 2
    assert "max_age_seconds must be a finite positive number" in out.err


@pytest.mark.parametrize(
    ("source", "command"),
    [
        ("--config", ["status"]),
        ("XDG_STATE_HOME", ["status"]),
        ("web.project", ["status"]),
        ("claude.probe_state_file", ["status"]),
        ("claude.binary", ["doctor", "--provider", "claude"]),
        ("codex.binary", ["doctor", "--provider", "codex"]),
        ("gemini.binary", ["doctor", "--provider", "gemini"]),
        ("codex.binary", ["status", "--provider", "codex"]),
        ("--project", ["status"]),
        ("--dir", ["agent", "status", "--no-launchctl"]),
    ],
)
@pytest.mark.parametrize("value", ["~qr-missing-user-7391/private", "~qr-bad\0user/private"])
def test_invalid_user_path_exits_2(capsys, tmp_path, monkeypatch, source, command, value):
    if source == "XDG_STATE_HOME":
        # A real process environment cannot contain NUL.
        monkeypatch.setattr("quota_router.config.os.environ", {source: value})
        argv = command
    elif source == "--config":
        argv = [source, value, *command]
    elif source.startswith("--"):
        argv = [*command, source, value]
    else:
        cfg = tmp_path / "c.toml"
        cfg.write_text(f"{source} = {json.dumps(value)}\n")
        argv = ["--config", str(cfg), *command]
    code, out = run(capsys, argv, ALL_OK)
    assert code == 2
    assert f"{source}: cannot expand home directory" in out.err
    assert "Traceback" not in out.err
    assert "~qr-" not in out.err


def test_removed_claude_file_key_is_a_config_error(capsys, tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[claude]\nrate_limits_file = "~/.claude/rate-limits.json"\n')
    code, out = run(capsys, ["--config", str(cfg), "status", "--provider", "claude"], ALL_OK)
    assert code == 2
    assert f"{cfg}: unknown key claude.rate_limits_file" in out.err


def test_doctor_passes_when_everything_is_ok(capsys):
    code, out = run(capsys, ["doctor"], ALL_OK, resolve=lambda name: f"/bin/{name}")
    assert code == 0, out.out
    assert "FAIL" not in out.out
    assert "[PASS] claude: binary: /bin/claude" in out.out
    assert "[PASS] claude: probe rate limits: ok (2 windows)" in out.out
    assert "[PASS] codex: binary: /bin/codex" in out.out


def test_doctor_fails_with_fixes(capsys):
    resolve = {"codex": "/bin/codex", "agy": None}.get
    sensors = {**ALL_OK, "codex": lambda c, n: unknown("codex", "x", "not logged in")}
    code, out = run(capsys, ["doctor"], sensors, resolve=resolve)
    assert code == cli.EXIT_DOCTOR_FAILED == 1
    assert "[FAIL] claude: binary: 'claude' not found" in out.out
    assert "Install Claude Code" in out.out
    assert "[FAIL] codex: app-server rate limits: unknown: not logged in" in out.out
    assert "codex login" in out.out
    assert "[FAIL] gemini: binary: 'agy' not found" in out.out


def test_doctor_stale_claude_gets_refresh_advice(capsys):
    code, out = run(
        capsys, ["doctor", "--provider", "claude"], {"claude": claude_stale}, resolve=lambda n: f"/bin/{n}"
    )
    assert code == 1
    assert "[FAIL] claude: probe rate limits: stale: old" in out.out
    assert "quota-router status --refresh --provider claude" in out.out


def test_refresh_sets_probe_force(capsys):
    seen = []

    def spy(cfg, now):
        seen.append(cfg.claude_probe_force)
        return claude_ok(cfg, now)

    run(capsys, ["status", "--provider", "claude"], {**ALL_OK, "claude": spy})
    run(capsys, ["status", "--refresh", "--provider", "claude"], {**ALL_OK, "claude": spy})
    assert seen == [False, True]


def test_doctor_disabled_claude_suggests_enabling_probe(capsys, tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[claude]\nprobe = false\n")

    def unexpected_call(*args):
        pytest.fail("doctor touched the disabled probe")

    code, out = run(
        capsys,
        ["--config", str(cfg), "doctor", "--provider", "claude"],
        {"claude": unexpected_call},
        resolve=unexpected_call,
    )
    assert code == 1
    assert "[FAIL] claude: probe: disabled by configuration" in out.out
    assert "[claude] probe = true" in out.out


def test_freshness_is_rechecked_after_the_sensor_returns():  # B7
    from datetime import timedelta

    from quota_router.config import Config
    from quota_router.sensors import collect

    times = iter([NOW, NOW + timedelta(days=3)])  # before and after a slow subprocess
    (report,) = collect(Config(), providers=["codex"], sensors={"codex": codex_ok}, clock=lambda: next(times))
    assert report.status is Status.STALE and "windows[0] weekly reset at" in report.reason


def test_sensors_overlap_and_return_in_provider_order(caplog):
    from threading import Barrier

    from quota_router.config import Config
    from quota_router.sensors import PROVIDERS, collect_at

    # No sensor can finish until all three are running. A serial reader times out at the barrier.
    ready = Barrier(3, timeout=5)

    def together(sensor):
        def read(cfg, now):
            ready.wait()
            return sensor(cfg, now)

        return read

    sensors = {name: together(sensor) for name, sensor in ALL_OK.items()}
    with caplog.at_level("DEBUG", logger="quota_router.sensors"):
        reports, at = collect_at(Config(), NOW, ["gemini", "codex", "claude", "codex"], sensors)
    assert at == NOW
    assert [r.provider for r in reports] == list(PROVIDERS)
    assert all(r.status is Status.OK for r in reports)
    for name in PROVIDERS:
        assert caplog.text.count(f"{name} sensor took") == 1


def test_every_report_is_finalized_at_the_end_of_collection():  # F6
    from datetime import timedelta
    from threading import Event

    from quota_router.config import Config
    from quota_router.sensors import collect_at

    codex_done = Event()
    gemini_done = Event()
    times = []

    def fast_codex(cfg, now):
        report = codex_ok(cfg, now)
        codex_done.set()
        return report

    def slow_gemini(cfg, now):
        assert codex_done.wait(timeout=5)
        report = gemini_ok(cfg, now)
        gemini_done.set()
        return report

    def clock():
        at = NOW + timedelta(days=3) if gemini_done.is_set() else NOW
        times.append(at)
        return at

    reports, at = collect_at(
        Config(),
        providers=["codex", "gemini"],
        sensors={"codex": fast_codex, "gemini": slow_gemini},
        clock=clock,
    )
    assert at == NOW + timedelta(days=3)
    assert times == [NOW, NOW, at]
    assert [r.status for r in reports] == [Status.STALE, Status.STALE]


def test_a_crashing_sensor_becomes_unknown(capsys):  # B8
    def boom(cfg, now):
        raise OverflowError("huge")

    code, out = run(capsys, ["status", "--json"], {**ALL_OK, "codex": boom})
    assert code == 3
    providers = json.loads(out.out)["providers"]
    assert [p["status"] for p in providers] == ["ok", "unknown", "ok"]
    assert providers[1]["reason"] == "sensor failed (OverflowError)"


def test_bare_binary_with_nul_is_rejected_before_lookup(capsys, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(r'codex.binary = "private-marker\u0000"')
    code, out = run(capsys, ["--config", str(cfg), "doctor", "--provider", "codex"], ALL_OK, resolve=pytest.fail)
    assert code == 2
    assert "codex.binary: cannot expand home directory" in out.err
    assert "private-marker" not in out.err + out.out
