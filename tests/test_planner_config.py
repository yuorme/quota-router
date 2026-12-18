from pathlib import Path

import pytest

from quota_router import sensors
from quota_router.config import ConfigError, load_config, parse_config
from quota_router.policy import PROVIDER_NAMES, DailySchedule, Floor, ProviderPolicy, parse_providers
from quota_router.project import PROJECT_FILE, Candidate, ProjectError, find_project, load_project, parse_project

EXAMPLES = Path(__file__).parent.parent / "examples"


def test_provider_names_match_sensors():
    assert PROVIDER_NAMES == sensors.PROVIDERS


def test_policy_defaults():
    p = ProviderPolicy()
    assert (p.stop_for("five_hour"), p.stop_for("weekly"), p.stop_for("seven_day"), p.stop_for("60m")) == (
        95,
        99,
        99,
        100,
    )
    assert (p.allow_credits, p.orchestrator, p.orchestrator_floor, p.max_concurrent) == (False, False, None, None)


def test_full_provider_policy():
    cfg = parse_config(
        {
            "providers": {
                "claude": {
                    "stop_at": {"five_hour": 90, "seven_day": 99.5},
                    "orchestrator": True,
                    "orchestrator_floor": {"window": "five_hour", "reserve": 20},
                    "max_concurrent": 2,
                },
                "codex": {"allow_credits": True, "stop_at": {"weekly": 101}},
            }
        }
    )
    claude = cfg.providers["claude"]
    assert claude.stop_for("five_hour") == 90 and claude.stop_for("seven_day") == 99.5
    assert claude.orchestrator_floor == Floor("five_hour", 20)
    assert claude.max_concurrent == 2
    assert cfg.providers["codex"].allow_credits is True
    assert cfg.providers["codex"].stop_for("weekly") == 101
    assert "gemini" not in cfg.providers


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"nope": {}}, "unknown provider providers.nope"),
        ({"claude": []}, r"\[providers.claude\] must be a table"),
        ({"claude": {"stopat": {}}}, "unknown key providers.claude.stopat"),
        ({"claude": {"stop_at": {"five_hour": 0}}}, "above 0"),
        ({"claude": {"stop_at": {"five_hour": True}}}, "above 0"),
        ({"claude": {"stop_at": 95}}, "table of window"),
        ({"claude": {"allow_credits": "no"}}, "true or false"),
        ({"claude": {"max_concurrent": 0}}, "at least 1"),
        ({"claude": {"max_concurrent": 1.5}}, "whole number"),
        ({"claude": {"orchestrator_floor": {"window": "five_hour", "reserve": 20}}}, "needs"),
        ({"claude": {"orchestrator": True, "orchestrator_floor": {"window": "five_hour"}}}, "must be"),
        ({"claude": {"orchestrator": True, "orchestrator_floor": {"window": "x", "reserve": 100}}}, "below 100"),
        ({"claude": {"orchestrator": True, "orchestrator_floor": {"window": "x", "reserve": -1}}}, "at least 0"),
        ({"claude": {"stop_at": {"five_hour": float("nan")}}}, "finite"),
        ({"claude": {"stop_at": {"five_hour": float("inf")}}}, "finite"),
        ({"claude": {"stop_at": {"five_hour": 10**400}}}, "finite"),
        (
            {"claude": {"orchestrator": True, "orchestrator_floor": {"window": "x", "reserve": float("nan")}}},
            "finite",
        ),
        ({"claude": {"orchestrator": True}, "codex": {"orchestrator": True}}, "only one provider"),
    ],
)
def test_invalid_provider_policy(data, needle):
    with pytest.raises(ValueError, match=needle):
        parse_providers(data)


def test_zero_reserve_is_allowed():
    floor = {"window": "w", "reserve": 0}
    policy = parse_providers({"claude": {"orchestrator": True, "orchestrator_floor": floor}})
    assert policy["claude"].orchestrator_floor == Floor("w", 0)


def test_claude_seven_day_daily_schedule_parses():
    policy = parse_providers({"claude": {"stop_at": {"five_hour": 90, "seven_day": {"per_day": 13, "max": 99}}}})
    claude = policy["claude"]
    assert claude.stop_at["five_hour"] == 90.0
    assert claude.stop_at["seven_day"] == DailySchedule(per_day=13.0, max=99.0)
    assert claude.schedule_for("seven_day") == DailySchedule(per_day=13.0, max=99.0)
    assert claude.schedule_for("five_hour") is None
    assert claude.stop_for("seven_day") == 91.0

    default_max = parse_providers({"claude": {"stop_at": {"seven_day": {"per_day": 13}}}})["claude"]
    assert default_max.stop_at["seven_day"] == DailySchedule(per_day=13.0, max=99.0)

    at_100 = parse_providers({"claude": {"stop_at": {"seven_day": {"per_day": 100, "max": 100}}}})["claude"]
    assert at_100.stop_at["seven_day"] == DailySchedule(per_day=100.0, max=100.0)
    assert at_100.stop_for("seven_day") == 100.0


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        (
            {"claude": {"stop_at": {"five_hour": {"per_day": 13, "max": 99}}}},
            "only providers.claude.stop_at.seven_day",
        ),
        (
            {"codex": {"stop_at": {"weekly": {"per_day": 13, "max": 99}}}},
            "only providers.claude.stop_at.seven_day",
        ),
        (
            {"codex": {"stop_at": {"seven_day": {"per_day": 13, "max": 99}}}},
            "only providers.claude.stop_at.seven_day",
        ),
        (
            {"gemini": {"stop_at": {"weekly": {"per_day": 13, "max": 99}}}},
            "only providers.claude.stop_at.seven_day",
        ),
        ({"claude": {"stop_at": {"seven_day": {}}}}, "missing per_day"),
        ({"claude": {"stop_at": {"seven_day": {"max": 99}}}}, "missing per_day"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "extra": 1}}}}, "unknown key.*extra"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 0, "max": 99}}}}, "per_day.*above 0"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": -5, "max": 99}}}}, "per_day.*above 0"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 100.1}}}}, "per_day.*at most 100"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 1000, "max": 99}}}}, "per_day.*at most 100"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": True, "max": 99}}}}, "per_day.*above 0"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": float("nan"), "max": 99}}}}, "per_day.*finite"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": float("inf"), "max": 99}}}}, "per_day.*finite"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": 0}}}}, "max.*above 0"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": -1}}}}, "max.*above 0"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": 100.1}}}}, "max.*at most 100"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": 101}}}}, "max.*at most 100"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": True}}}}, "max.*above 0"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": float("nan")}}}}, "max.*finite"),
        ({"claude": {"stop_at": {"seven_day": {"per_day": 13, "max": float("inf")}}}}, "max.*finite"),
    ],
)
def test_invalid_daily_schedule_policy(data, needle):
    with pytest.raises(ValueError, match=needle):
        parse_providers(data)


def test_daily_schedule_toml_loads_and_errors(tmp_path):
    ok = tmp_path / "ok.toml"
    ok.write_text("[providers.claude]\nstop_at = { seven_day = { per_day = 13, max = 99 } }\n")
    cfg = load_config(ok)
    assert cfg.providers["claude"].stop_at["seven_day"] == DailySchedule(13.0, 99.0)

    bad = tmp_path / "bad.toml"
    bad.write_text("[providers.codex]\nstop_at = { weekly = { per_day = 13, max = 99 } }\n")
    with pytest.raises(ConfigError, match=r"bad.toml: providers.codex.stop_at.weekly"):
        load_config(bad)


def test_provider_policy_errors_are_config_errors(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[providers.claude]\nmax_concurrent = -1\n")
    with pytest.raises(ConfigError, match=r"c.toml: providers.claude.max_concurrent"):
        load_config(path)


def test_example_user_config_parses():
    cfg = load_config(EXAMPLES / "config.toml")
    assert cfg.providers["claude"].orchestrator_floor == Floor("five_hour", 20)


def test_project_parse():
    project = parse_project(
        {
            "roles": {
                "reviewer": {
                    "description": "review",
                    "exclude_authors": True,
                    "allow_wait": True,
                    "candidates": [
                        {"provider": "claude", "model": "opus", "effort": "high"},
                        {"provider": "gemini", "model": "neon", "effort": "high", "group": "Gemini Models"},
                    ],
                }
            }
        },
        Path("p.toml"),
    )
    role = project.roles["reviewer"]
    assert role.exclude_authors and role.allow_wait
    assert role.candidates[1] == Candidate("gemini", "neon", "high", "Gemini Models")
    assert role.candidates[0].label == "claude/opus"


def test_project_role_defaults():
    role = parse_project(
        {"roles": {"r": {"candidates": [{"provider": "codex", "model": "m", "effort": "high"}]}}}, Path("p")
    ).roles["r"]
    assert (role.exclude_authors, role.allow_wait, role.description) == (False, False, None)
    assert role.candidates[0].tier == 1


@pytest.mark.parametrize("tier", [0, -1, True, False, 1.0, "2", None])
def test_invalid_candidate_tier(tier):
    candidate = {"provider": "claude", "model": "opus", "effort": "high", "tier": tier}
    with pytest.raises(ProjectError, match=r"roles\.r\.candidates\[0\]\.tier must be a positive integer"):
        parse_project({"roles": {"r": {"candidates": [candidate]}}}, Path("p"))


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"role": {}}, "unknown key 'role'"),
        ({"roles": {"r": {"candidates": []}}}, "non-empty list"),
        ({"roles": {"r": {}}}, "non-empty list"),
        ({"roles": {"r": {"candidates": [{"provider": "codex", "model": "m"}]}}}, "missing effort"),
        (
            {"roles": {"r": {"candidates": [{"provider": "codx", "model": "m", "effort": "e"}]}}},
            "unknown provider",
        ),
        (
            {"roles": {"r": {"candidates": [{"provider": "codex", "model": "m", "effort": "e", "x": 1}]}}},
            "unknown key roles.r.candidates",
        ),
        ({"roles": {"r": {"candidates": ["codex"]}}}, "must be a table"),
        (
            {
                "roles": {
                    "r": {"allow_wait": 1, "candidates": [{"provider": "codex", "model": "m", "effort": "e"}]}
                }
            },
            "true or false",
        ),
    ],
)
def test_invalid_project(data, needle):
    with pytest.raises(ProjectError, match=needle):
        parse_project(data, Path("p"))


def test_find_project_walks_up(tmp_path):
    (tmp_path / PROJECT_FILE).write_text("")
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    assert find_project(deep) == (tmp_path / PROJECT_FILE).resolve()


def test_find_project_none(tmp_path):
    assert find_project(tmp_path) is None


def test_bad_project_toml(tmp_path):
    path = tmp_path / PROJECT_FILE
    path.write_text("[roles\n")
    with pytest.raises(ProjectError, match=PROJECT_FILE):
        load_project(path)


def test_example_project_parses():
    project = load_project(EXAMPLES / ".quota-router.toml")
    assert {"coder", "reviewer", "data-collector", "planner"} <= set(project.roles)
    assert project.roles["reviewer"].exclude_authors
