from pathlib import Path
from unittest.mock import patch

import pytest

from quota_router import cli
from quota_router.config import Config, ConfigError, expand_path, load_config, parse_config, resolve_binary


def test_defaults_when_default_file_absent(monkeypatch, tmp_path):
    monkeypatch.setattr("quota_router.config.DEFAULT_CONFIG_PATH", tmp_path / "none.toml")
    assert load_config() == Config()


def test_explicit_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "none.toml")


def test_full_config(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        "max_age_seconds = 60\n"
        "[claude]\nprobe = false\n"
        '[codex]\nbinary = "/usr/bin/codex"\ntimeout_seconds = 5\n'
        '[gemini]\nbinary = "agy2"\ntimeout_seconds = 7.5\n'
    )
    cfg = load_config(path)
    assert cfg.max_age_seconds == 60
    assert cfg.claude_probe is False
    assert (cfg.codex_binary, cfg.codex_timeout_seconds) == ("/usr/bin/codex", 5)
    assert (cfg.gemini_binary, cfg.gemini_timeout_seconds) == ("agy2", 7.5)


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"max_age": 1}, "unknown key 'max_age'"),
        ({"codex": {"bin": "x"}}, "unknown key codex.bin"),
        ({"codex": "x"}, "must be a table"),
        ({"gemini": {"timeout_seconds": 0}}, "positive"),
        ({"max_age_seconds": True}, "positive"),
        ({"max_age_seconds": float("nan")}, "finite positive"),  # B7
        ({"codex": {"timeout_seconds": float("inf")}}, "finite positive"),  # B7
        ({"max_age_seconds": 10**400}, "finite positive"),
    ],
)
def test_invalid_config(data, needle):
    with pytest.raises(ConfigError, match=needle):
        parse_config(data)


def test_bad_toml(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("max_age_seconds = = 1")
    with pytest.raises(ConfigError):
        load_config(path)


def test_resolve_binary_paths(tmp_path):
    exe = tmp_path / "tool"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert resolve_binary(str(exe)) == str(exe)
    assert resolve_binary(str(tmp_path / "missing")) is None
    assert resolve_binary("definitely-not-a-real-binary-xyz") is None


def test_claude_probe_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert Config().claude_probe is True
    assert Config().claude_probe_state_file == tmp_path / "xdg" / "quota-router" / "claude-probe.json"
    cfg = parse_config(
        {
            "claude": {
                "probe": True,
                "probe_model": "sonnet",
                "probe_min_interval_seconds": 300,
                "binary": "/x/claude",
                "timeout_seconds": 30,
                "probe_state_file": "~/p.json",
            }
        }
    )
    assert cfg.claude_probe is True and cfg.claude_probe_model == "sonnet"
    assert (cfg.claude_probe_min_interval_seconds, cfg.claude_timeout_seconds) == (300, 30)
    assert cfg.claude_binary == "/x/claude" and cfg.claude_probe_state_file == Path("~/p.json").expanduser()
    assert cfg.claude_probe_force is False


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"claude": {"probe": "yes"}}, "true or false"),
        ({"claude": {"probe_force": True}}, "unknown key claude.probe_force"),
        ({"claude": {"probe_min_interval_seconds": 0}}, "positive"),
    ],
)
def test_invalid_claude_probe_config(data, needle):
    with pytest.raises(ConfigError, match=needle):
        parse_config(data)


def test_binary_preserves_relative_path_and_expands_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = parse_config({"codex": {"binary": "./codex"}, "claude": {"binary": "~/bin/claude"}})
    assert cfg.codex_binary == "./codex"
    assert cfg.claude_binary == str(tmp_path / "bin/claude")


def test_config_expansion_os_error_is_redacted(monkeypatch):
    def fail(path):
        raise OSError("private error")

    monkeypatch.setattr("os.path.expanduser", fail)
    with pytest.raises(ConfigError, match=r"^--config: cannot expand home directory$"):
        load_config(Path("~/private"))


@pytest.mark.parametrize("value", ["./~/x.toml", "a/~b", "./~user//file/", "a/./b"])
def test_expand_path_preserves_literal_spelling(value):
    assert expand_path(value, "path") == value


def test_web_project_literal_tilde_uses_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cfg = parse_config({"web": {"project": "./~/x.toml"}})
    assert not cfg.web_project.is_absolute()
    assert cfg.web_project.resolve() == tmp_path / "~" / "x.toml"


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini"])
def test_bare_tilde_binary_uses_path(monkeypatch, tmp_path, provider):
    exe = tmp_path / "~tool"
    exe.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    cfg = parse_config({provider: {"binary": exe.name}})
    assert resolve_binary(getattr(cfg, f"{provider}_binary")) == str(exe)


def test_relative_config_keeps_overrides_beside_literal_tilde(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "~").mkdir()
    (tmp_path / "~" / "config.toml").touch()
    (tmp_path / "~" / "overrides.json").write_text('{"version": 1, "values": {"claude.probe": false}}')
    assert load_config("./~/config.toml").claude_probe is False


def test_unresolved_home_rejects_default_config_before_reading_cwd(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", "~/nested")
    fixture = tmp_path / "~/nested/.config/quota-router/config.toml"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("max_age_seconds = 123.0")

    with patch.object(Path, "read_text", side_effect=AssertionError("unexpected config read")):
        with pytest.raises(ConfigError, match=r"^default config: cannot expand home directory$"):
            load_config()
        assert cli.main(["status"], sensors={}) == 2
    assert capsys.readouterr().err == "quota-router: config error: default config: cannot expand home directory\n"
