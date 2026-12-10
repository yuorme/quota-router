import json

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import cli
from quota_router.model import ProviderReport, Status, unknown
from quota_router.sensors import codex, gemini
from quota_router.sensors._proc import RunResult


def codex_ok(cfg, now):
    return codex.parse_run(
        RunResult(0, fixture_bytes("codex", "live_stdout.jsonl"), b""), now=now, max_age_seconds=MAX_AGE
    )


def gemini_ok(cfg, now):
    return gemini.parse_usage(fixture_bytes("gemini", "live.json"), now=now, max_age_seconds=MAX_AGE)


def claude_unknown(cfg, now):
    return unknown("claude", "file:test", "file not found")


def claude_stale(cfg, now):
    return ProviderReport(provider="claude", status=Status.STALE, source="file:test", reason="old")


ALL_OK = {"claude": gemini_ok, "codex": codex_ok, "gemini": gemini_ok}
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
    assert "claude unknown: file not found" in out.out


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
        "reason": "file not found",
        "source": "file:test",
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


def test_doctor_passes_when_everything_is_ok(capsys, tmp_path):
    rl = tmp_path / "rl.json"
    rl.write_text("{}")
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[claude]\nrate_limits_file = "{rl}"\n')
    code, out = run(capsys, ["--config", str(cfg), "doctor"], ALL_OK, resolve=lambda name: f"/bin/{name}")
    assert code == 0, out.out
    assert "FAIL" not in out.out
    assert "[PASS] codex: binary: /bin/codex" in out.out


def test_doctor_fails_with_fixes(capsys, tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[claude]\nrate_limits_file = "{tmp_path / "missing.json"}"\n')
    resolve = {"codex": "/bin/codex", "agy": None}.get
    sensors = {**ALL_OK, "codex": lambda c, n: unknown("codex", "x", "not logged in")}
    code, out = run(capsys, ["--config", str(cfg), "doctor"], sensors, resolve=resolve)
    assert code == cli.EXIT_DOCTOR_FAILED == 1
    assert "[FAIL] claude: rate-limits file" in out.out
    assert "claude-statusline-snippet.sh" in out.out
    assert "[FAIL] codex: app-server rate limits: unknown: not logged in" in out.out
    assert "codex login" in out.out
    assert "[FAIL] gemini: binary: 'agy' not found" in out.out


def test_doctor_stale_claude_gets_refresh_advice(capsys, tmp_path):
    rl = tmp_path / "rl.json"
    rl.write_text("{}")
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[claude]\nrate_limits_file = "{rl}"\n')
    code, out = run(capsys, ["--config", str(cfg), "doctor", "--provider", "claude"], {"claude": claude_stale})
    assert code == 1
    assert "stale: old" in out.out and "only updates after an API reply" in out.out


def test_refresh_sets_probe_force(capsys):
    seen = []

    def spy(cfg, now):
        seen.append(cfg.claude_probe_force)
        return gemini_ok(cfg, now)

    run(capsys, ["status", "--provider", "claude"], {**ALL_OK, "claude": spy})
    run(capsys, ["status", "--refresh", "--provider", "claude"], {**ALL_OK, "claude": spy})
    assert seen == [False, True]


def test_doctor_stale_file_suggests_probe(capsys, tmp_path):
    rl = tmp_path / "rl.json"
    rl.write_text("{}")
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[claude]\nrate_limits_file = "{rl}"\n')
    code, out = run(capsys, ["--config", str(cfg), "doctor", "--provider", "claude"], {"claude": claude_stale})
    assert code == 1
    assert "probe = true" in out.out


def test_doctor_with_probe_enabled(capsys, tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[claude]\nrate_limits_file = "{tmp_path / "absent.json"}"\nprobe = true\n')
    code, out = run(
        capsys,
        ["--config", str(cfg), "doctor", "--provider", "claude"],
        {"claude": gemini_ok},
        resolve=lambda name: f"/bin/{name}",
    )
    assert code == 0, out.out
    assert "[PASS] claude: binary: /bin/claude" in out.out
    assert "absent (optional with the probe)" in out.out
    assert "[PASS] claude: rate limits (file or probe)" in out.out
    code, out = run(
        capsys,
        ["--config", str(cfg), "doctor", "--provider", "claude"],
        {"claude": claude_unknown},
        resolve=lambda n: None,
    )
    assert code == 1
    assert "[FAIL] claude: binary: 'claude' not found" in out.out
    assert "status --refresh" in out.out


def test_freshness_is_rechecked_after_the_sensor_returns():  # B7
    from datetime import timedelta

    from quota_router.config import Config
    from quota_router.sensors import collect

    times = iter([NOW, NOW + timedelta(days=3)])  # before and after a slow subprocess
    (report,) = collect(Config(), providers=["codex"], sensors={"codex": codex_ok}, clock=lambda: next(times))
    assert report.status is Status.STALE and "windows[0] weekly reset at" in report.reason


def test_every_report_is_finalized_at_the_end_of_collection():  # F6
    from datetime import timedelta

    from quota_router.config import Config
    from quota_router.sensors import collect_at

    times = iter([NOW, NOW, NOW + timedelta(days=3)])  # codex read, gemini read (slow), end
    reports, at = collect_at(
        Config(),
        providers=["codex", "gemini"],
        sensors={"codex": codex_ok, "gemini": gemini_ok},
        clock=lambda: next(times),
    )
    assert at == NOW + timedelta(days=3)
    assert [r.status for r in reports] == [Status.STALE, Status.STALE]


def test_a_crashing_sensor_becomes_unknown(capsys):  # B8
    def boom(cfg, now):
        raise OverflowError("huge")

    code, out = run(capsys, ["status", "--json", "--provider", "gemini"], {**ALL_OK, "gemini": boom})
    assert code == 3
    assert json.loads(out.out)["providers"][0]["reason"] == "sensor failed (OverflowError)"
