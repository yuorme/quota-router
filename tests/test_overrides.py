import json
import stat
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import NOW
from quota_router import cli
from quota_router.commands import Paths
from quota_router.config import ConfigError, Price, load_config, load_layers, parse_config
from quota_router.model import ProviderReport, Status, Window
from quota_router.overrides import OverrideError, editable_keys, set_override, settings
from quota_router.policy import DailySchedule

CONFIG = """
[claude]
probe = false

[providers.claude]
orchestrator = true
orchestrator_floor = { window = "five_hour", reserve = 20 }
stop_at = { five_hour = 90 }

[providers.codex]
max_concurrent = 5

[web]
port = 9000
allowed_hosts = ["Mac.tail1234.ts.net"]

[prices."gpt-6.2-sol"]
usd_per_mtok = 4.5
source = "estimate"
"""


@pytest.fixture
def config(tmp_path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return path


def write(config: Path, values: dict, version=1) -> None:
    (config.parent / "overrides.json").write_text(json.dumps({"version": version, "values": values}))


def test_web_and_prices_config(config):
    cfg = load_config(config)
    assert cfg.web_port == 9000 and cfg.web_allowed_hosts == ("mac.tail1234.ts.net",) and cfg.web_project is None
    assert cfg.prices == {"gpt-6.2-sol": Price(4.5, True, "estimate")}
    assert cfg.web_keep_days == 90  # the default
    assert parse_config({"web": {"keep_days": 7}}).web_keep_days == 7


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"web": {"port": 0}}, "web.port"),
        ({"web": {"port": True}}, "web.port"),
        ({"web": {"allowed_hosts": ["a b"]}}, r"allowed_hosts\[0\]"),
        ({"web": {"allowed_hosts": "x"}}, "list"),
        ({"web": {"x": 1}}, "unknown key web.x"),
        ({"web": {"keep_days": 0}}, "web.keep_days"),
        ({"web": {"keep_days": 1.5}}, "web.keep_days"),
        ({"web": {"keep_days": True}}, "web.keep_days"),
        ({"web": {"keep_days": 36501}}, "web.keep_days"),
        ({"prices": {"m": {"usd_per_mtok": float("nan")}}}, "usd_per_mtok"),
        ({"prices": {"m": {"usd_per_mtok": -1}}}, "usd_per_mtok"),
        ({"prices": {"m": {}}}, "missing usd_per_mtok"),
        ({"prices": {"m": {"usd_per_mtok": 1, "estimated": "yes"}}}, "estimated"),
        ({"prices": {"m": {"usd_per_mtok": 1, "x": 1}}}, "unknown key"),
    ],
)
def test_invalid_web_and_prices(data, needle):
    with pytest.raises(ConfigError, match=needle):
        parse_config(data)


def test_override_precedence(config):
    write(
        config,
        {"providers.codex.allow_credits": True, "providers.claude.stop_at.five_hour": 80, "claude.probe": True},
    )
    layers = load_layers(config)
    cfg = layers.config
    assert cfg.providers["codex"].allow_credits is True
    assert cfg.providers["codex"].max_concurrent == 5  # untouched config value kept
    assert cfg.providers["claude"].stop_at == {"five_hour": 80}
    assert cfg.claude_probe is True
    assert cfg.overrides == {
        "providers.codex.allow_credits": True,
        "providers.claude.stop_at.five_hour": 80,
        "claude.probe": True,
    }
    by_key = {s["key"]: s for s in settings(layers.raw, layers.overrides, cfg)}
    assert by_key["providers.codex.allow_credits"] == {
        "key": "providers.codex.allow_credits",
        "value": True,
        "source": "override",
        "type": "bool",
    }
    assert by_key["providers.codex.max_concurrent"]["source"] == "config"
    assert by_key["providers.gemini.max_concurrent"] == {
        "key": "providers.gemini.max_concurrent",
        "value": None,
        "source": "default",
        "type": "int",
    }
    assert by_key["providers.codex.stop_at.weekly"]["value"] == 99.0
    assert by_key["providers.claude.orchestrator_floor.reserve"]["value"] == 20
    assert "providers.codex.orchestrator_floor.reserve" not in by_key


def test_editable_keys_follow_config():
    keys = editable_keys({"providers": {"claude": {"stop_at": {"odd": 50}}}})
    assert keys["providers.claude.stop_at.odd"] == "percent"
    assert "providers.claude.orchestrator_floor.reserve" not in keys


@pytest.mark.parametrize(
    ("values", "needle"),
    [
        ({"providers.codex.allow_credits": "yes"}, "providers.codex.allow_credits"),
        ({"providers.claude.stop_at.five_hour": -5}, "providers.claude.stop_at.five_hour"),
        ({"providers.claude.orchestrator_floor.reserve": 100}, "orchestrator_floor.reserve"),
        ({"providers.codex.max_concurrent": 0}, "providers.codex.max_concurrent"),
        ({"providers.codex.max_concurrent": 1.5}, "providers.codex.max_concurrent"),
        ({"providers.codex.orchestrator_floor.reserve": 10}, "not an editable key"),
        ({"max_age_seconds": 5}, "not an editable key"),
    ],
)
def test_invalid_override_names_file_and_key(config, values, needle):
    write(config, values)
    with pytest.raises(ConfigError, match=needle) as info:
        load_config(config)
    assert "overrides.json" in str(info.value)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"version": 2, "values": {}}',
        '{"version": 1}',
        '{"version": 1, "values": [], "x": 1}',
        '{"version": 1, "values": {"claude.probe": true, "claude.probe": false}}',
        '{"version": 1, "values": {"providers.claude.stop_at.five_hour": NaN}}',
    ],
)
def test_malformed_overrides_file(config, text):
    (config.parent / "overrides.json").write_text(text)
    with pytest.raises(ConfigError, match=r"overrides\.json"):
        load_config(config)


def test_invalid_override_exits_2(config, capsys):
    write(config, {"providers.codex.allow_credits": 1})
    code = cli.main(["--config", str(config), "status", "--provider", "codex"], sensors={})
    assert code == 2
    err = capsys.readouterr().err
    assert "overrides.json" in err and "providers.codex.allow_credits" in err


def test_set_override_writes_privately_and_validates(config):
    layers = load_layers(config)
    path = layers.overrides_path
    assert set_override(path, layers.raw, "providers.codex.allow_credits", True, parse_config) == (None, True)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"version": 1, "values": {"providers.codex.allow_credits": True}}
    with pytest.raises(OverrideError, match="stop_at"):
        set_override(path, layers.raw, "providers.claude.stop_at.five_hour", 0, parse_config)
    with pytest.raises(OverrideError, match="not an editable key"):
        set_override(path, layers.raw, "web.port", 1, parse_config)
    assert set_override(path, layers.raw, "providers.codex.allow_credits", None, parse_config) == (True, None)
    assert json.loads(path.read_text())["values"] == {}
    assert load_layers(config).config.providers["codex"].allow_credits is False


def test_status_marks_overrides(config, capsys, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    write(config, {"providers.codex.allow_credits": True})
    paths = Paths(free_resets=tmp_path / "fr.toml", jobs=tmp_path / "jobs.jsonl")
    sensors = {"codex": lambda c, n: 1 / 0}
    cli.main(["--config", str(config), "status", "--provider", "codex"], sensors=sensors, paths=paths)
    assert "override: providers.codex.allow_credits = true (overrides.json)" in capsys.readouterr().out


def test_override_replaces_daily_schedule_with_fixed_number_and_clear_restores_it(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("[providers.claude]\nstop_at = { seven_day = { per_day = 13, max = 99 } }\n")

    # Without override: schedule is active; settings() exposes effective limit & schedule when reading is ok.
    layers = load_layers(cfg_path)
    assert layers.config.providers["claude"].stop_at["seven_day"] == DailySchedule(13.0, 99.0)
    resets_day2 = NOW + timedelta(days=5, hours=12)
    claude_rep = ProviderReport(
        "claude",
        Status.OK,
        "test",
        observed_at=NOW,
        windows=(Window("seven_day", 10.0, resets_day2, "test", NOW),),
    )
    by_key = {
        s["key"]: s
        for s in settings(layers.raw, layers.overrides, layers.config, reports={"claude": claude_rep}, now=NOW)
    }
    assert by_key["providers.claude.stop_at.seven_day"] == {
        "key": "providers.claude.stop_at.seven_day",
        "value": 26.0,
        "source": "config",
        "type": "percent",
        "schedule": {
            "per_day": 13.0,
            "max": 99.0,
            "pace_target": 91.0,
            "effective": 26.0,
            "day": 2,
            "days": 7,
            "label": "13%/day, day 2 of 7",
        },
    }
    # Without a fresh reading, value/effective/day are None.
    no_rep = {s["key"]: s for s in settings(layers.raw, layers.overrides, layers.config)}
    assert no_rep["providers.claude.stop_at.seven_day"]["value"] is None
    assert no_rep["providers.claude.stop_at.seven_day"]["schedule"]["effective"] is None
    assert no_rep["providers.claude.stop_at.seven_day"]["schedule"]["day"] is None

    # Setting a fixed override replaces the schedule.
    set_override(layers.overrides_path, layers.raw, "providers.claude.stop_at.seven_day", 50, parse_config)
    overridden = load_layers(cfg_path)
    assert overridden.config.providers["claude"].stop_at["seven_day"] == 50.0
    assert overridden.config.providers["claude"].schedule_for("seven_day") is None
    by_key2 = {
        s["key"]: s
        for s in settings(
            overridden.raw, overridden.overrides, overridden.config, reports={"claude": claude_rep}, now=NOW
        )
    }
    assert by_key2["providers.claude.stop_at.seven_day"] == {
        "key": "providers.claude.stop_at.seven_day",
        "value": 50.0,
        "source": "override",
        "type": "percent",
    }

    # A schedule table is rejected in overrides.json (overrides only set fixed numbers).
    with pytest.raises(OverrideError, match="must be a finite number"):
        set_override(
            layers.overrides_path, layers.raw, "providers.claude.stop_at.seven_day", {"per_day": 10}, parse_config
        )

    # Clearing the override restores the schedule from config.toml.
    set_override(layers.overrides_path, layers.raw, "providers.claude.stop_at.seven_day", None, parse_config)
    restored = load_layers(cfg_path)
    assert restored.config.providers["claude"].stop_at["seven_day"] == DailySchedule(13.0, 99.0)
