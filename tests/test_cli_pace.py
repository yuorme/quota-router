"""Pace through the CLI: `plan` reads the history read-only, `status` shows a pace line, `advise` suggests."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import NOW
from quota_router import cli, store
from quota_router.commands import Paths
from quota_router.model import ProviderReport, Status, Window, unknown


def h(hours: float):
    return NOW + timedelta(hours=hours)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr("quota_router.config.DEFAULT_CONFIG_PATH", tmp_path / "absent.toml")
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def paths(tmp_path) -> Paths:
    return Paths(free_resets=tmp_path / "state" / "free-resets.toml", jobs=tmp_path / "state" / "jobs.jsonl")


def claude(used, reset_in, at=NOW):
    w = Window("seven_day", used, h(reset_in), "test", at)
    return ProviderReport("claude", Status.OK, "test", observed_at=at, windows=(w,))


def codex(used, reset_in, at=NOW):
    w = Window("weekly", used, h(reset_in), "test", at, group="codex")
    details = {"ordinary_usage_allowed": True}
    return ProviderReport("codex", Status.OK, "test", observed_at=at, windows=(w,), details=details)


def gemini_unknown(cfg, now):
    return unknown("gemini", "test", "not signed in")


def record(paths: Paths, make, used_now, hours_in, reset_in, every=2.0):
    """Readings rising linearly from 0% `hours_in` ago to `used_now` at NOW, saved as `record` would."""
    paths.db.parent.mkdir(parents=True, exist_ok=True)
    n = int(hours_in / every)
    with store.opened(paths.db) as conn:
        for i in range(n + 1):
            at = h(-hours_in + i * every)
            report = make(used_now * i / n, reset_in, at)
            store.record(conn, [report], at)


def run(capsys, argv, paths, sensors):
    code = cli.main(argv, now=NOW, sensors=sensors, paths=paths)
    return code, capsys.readouterr()


# A role whose most urgent candidate has no pace, and whose other candidate's pool is cold.
# Claude: 40% used, resets in 30 h -> urgency 2.0 pts/h, no history. Codex: 10% used 24 h into its week,
# resets in 144 h -> urgency 0.625 pts/h; projected 10 + (10 / 24) * 144 = 70% vs 99: cold.
FLIP = (
    '[roles.c]\ncandidates = [\n  { provider = "claude", model = "opus", effort = "high" },\n'
    '  { provider = "codex", model = "sol", effort = "high", group = "codex" },\n]\n'
)
SENSORS = {"claude": lambda c, n: claude(40, 30), "codex": lambda c, n: codex(10, 144), "gemini": gemini_unknown}


def plan_doc(capsys, paths, *extra):
    code, out = run(capsys, [*extra, "plan", "--role", "c", "--json"], paths, SENSORS)
    return code, json.loads(out.out)


def test_plan_ranks_a_cold_pool_first_from_recorded_history(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(FLIP)
    code, doc = plan_doc(capsys, paths)
    assert code == 0 and doc["model"] == "opus"  # no history yet: urgency alone
    assert not paths.db.exists()  # plan never creates the history database
    record(paths, codex, 10, 24, 144)
    code, doc = plan_doc(capsys, paths)
    assert code == 0 and doc["schema_version"] == 4 and doc["model"] == "sol"
    opus, sol = doc["considered"]
    assert opus["decision"] == "outranked" and opus["pace"] is None
    assert opus["reasons"] == ["can run now, but pace ranks codex/sol (cold) before it (no pace)"]
    assert sol["pace"]["state"] == "cold" and sol["pace"]["windows"][0]["projected"] == pytest.approx(70.0)
    assert doc["reasons"][1] == "pace cold: windows[0] weekly projects 70% at reset vs target 99%, ~29 pts unused"


def test_hot_start_warns_and_ranks_after_a_cooler_runnable_candidate(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(FLIP)
    sensors = {"claude": lambda c, n: claude(80, 48), "codex": lambda c, n: codex(30, 155)}
    record(paths, claude, 80, 120, 48)
    argv = ["plan", "--role", "c", "--json"]
    code, out = run(capsys, argv, paths, sensors)
    assert code == 0 and json.loads(out.out)["model"] == "sol"  # higher urgency

    record(paths, codex, 30, 11, 155, every=1)
    code, out = run(capsys, argv, paths, sensors)
    doc = json.loads(out.out)
    assert code == 0 and doc["model"] == "opus"
    opus, sol = doc["considered"]
    assert opus["pace"]["state"] == "on_pace" and sol["pace"]["state"] == "hot"
    assert "low confidence" in sol["reasons"][1]

    code, out = run(capsys, ["advise", "--json"], paths, sensors)
    doc = json.loads(out.out)
    assert code == 0 and doc["schema_version"] == 1
    weekly = doc["windows"][1]
    assert weekly["state"] == "hot" and weekly["basis_hours"] == 11
    assert weekly["note"] is None and weekly["projected"] is not None
    assert "low confidence" in weekly["confidence_note"]
    for command in ("advise", "status"):
        _, out = run(capsys, [command], paths, sensors)
        assert "low confidence" in out.out

    # When the cooler candidate hits its stop, the warning cannot make the role wait.
    sensors["claude"] = lambda c, n: claude(99, 48)
    code, out = run(capsys, argv, paths, sensors)
    doc = json.loads(out.out)
    assert code == 0 and doc["model"] == "sol" and doc["considered"][0]["decision"] == "wait"
    assert "hot" in doc["reasons"][0] and "unused" not in " ".join(doc["reasons"])


def test_pace_disabled_ignores_the_history(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(FLIP)
    (tmp_path / "config.toml").write_text("[pace]\nenabled = false\n")
    record(paths, codex, 10, 24, 144)
    code, doc = plan_doc(capsys, paths, "--config", "config.toml")
    assert code == 0 and doc["model"] == "opus" and [c["pace"] for c in doc["considered"]] == [None, None]


def disabled_doc(capsys, paths, tmp_path):
    (tmp_path / "off.toml").write_text("[pace]\nenabled = false\n")
    return plan_doc(capsys, paths, "--config", "off.toml")


def test_a_store_error_is_the_plan_without_pace(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(FLIP)
    paths.db.parent.mkdir(parents=True)
    paths.db.write_bytes(b"garbage" * 1000)
    code, doc = plan_doc(capsys, paths)
    assert (code, doc) == disabled_doc(capsys, paths, tmp_path)
    assert paths.db.read_bytes() == b"garbage" * 1000


def test_thin_history_is_the_plan_without_pace(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(FLIP)
    record(paths, codex, 10, 11, 144)  # under 12 h of readings, only 10% used a day into the week
    code, doc = plan_doc(capsys, paths)
    assert (code, doc) == disabled_doc(capsys, paths, tmp_path)


def test_an_early_free_reset_is_the_plan_without_pace(capsys, paths, tmp_path):
    # Sol's scenario: Claude's old week (reset NOW + 48 h) read 10% and 20%; a free reset at NOW - 2 h started a
    # new week (reset NOW + 166 h) read once, at 25%. Live: Claude 26% (urgency 0.44 pts/h), Codex 35% resetting
    # in 160 h (0.40 pts/h). Fitting the old readings made Claude hot (~130%) and routed to Codex.
    (tmp_path / ".quota-router.toml").write_text(FLIP)
    paths.db.parent.mkdir(parents=True)
    with store.opened(paths.db) as conn:
        for at, used, reset_in in [(-25, 10, 48), (-13, 20, 48), (-1, 25, 166)]:
            store.record(conn, [claude(used, reset_in, h(at))], h(at))
    sensors = {
        "claude": lambda c, n: claude(26, 166),
        "codex": lambda c, n: codex(35, 160),
        "gemini": gemini_unknown,
    }
    code, out = run(capsys, ["plan", "--role", "c", "--json"], paths, sensors)
    doc = json.loads(out.out)
    assert code == 0 and doc["model"] == "opus" and [c["pace"] for c in doc["considered"]] == [None, None]
    (tmp_path / "off.toml").write_text("[pace]\nenabled = false\n")
    off_code, off = run(capsys, ["--config", "off.toml", "plan", "--role", "c", "--json"], paths, sensors)
    assert (code, doc) == (off_code, json.loads(off.out))


def test_status_shows_a_pace_line_per_provider(capsys, paths, tmp_path):
    record(paths, codex, 10, 24, 144)
    code, out = run(capsys, ["status"], paths, SENSORS)
    assert code == 3  # gemini is unknown
    lines = [line for line in out.out.splitlines() if line.startswith("pace: ")]
    assert lines == [
        "pace: claude: seven_day none (no recorded readings)",
        "pace: codex: codex/weekly cold (70% at reset vs target 99%, ~29 pts unused)",
        "pace: gemini: none (the reading is unknown)",
    ]


def test_status_without_history_says_so_once(capsys, paths):
    _, out = run(capsys, ["status"], paths, SENSORS)
    assert [line for line in out.out.splitlines() if line.startswith("pace")] == [
        "pace: none (no history recorded (run `quota-router record`))"
    ]


def test_status_has_no_pace_line_when_disabled(capsys, paths, tmp_path):
    (tmp_path / "off.toml").write_text("[pace]\nenabled = false\n")
    _, out = run(capsys, ["--config", "off.toml", "status"], paths, SENSORS)
    assert "pace" not in out.out


# advise --------------------------------------------------------------------------------------------------------

# Claude burns fast: 60% 72 h into its week, resets in 96 h -> 140% projected, hot, 49 h early.
# Codex is cold as above. `reviewer` lists Claude first and Codex second; `solo` has only Claude.
ADVISE_PROJECT = (
    "[roles.reviewer]\ncandidates = [\n"
    '  { provider = "claude", model = "opus", effort = "high" },\n'
    '  { provider = "codex", model = "sol", effort = "high", group = "codex" },\n]\n'
    '[roles.solo]\ncandidates = [{ provider = "claude", model = "sonnet", effort = "low" }]\n'
)
ADVISE_SENSORS = {
    "claude": lambda c, n: claude(60, 96),
    "codex": lambda c, n: codex(10, 144),
    "gemini": gemini_unknown,
}


def advise_history(paths):
    record(paths, claude, 60, 72, 96, every=6)
    record(paths, codex, 10, 24, 144)


def test_hot_start_confidence_in_suggestions_and_gated_plan(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(ADVISE_PROJECT)
    record(paths, claude, 30, 11, 155, every=1)
    record(paths, codex, 10, 24, 144)
    sensors = {**ADVISE_SENSORS, "claude": lambda c, n: claude(30, 155)}
    code, out = run(capsys, ["advise", "--json"], paths, sensors)
    doc = json.loads(out.out)
    assert code == 0
    hot, cold = doc["windows"]
    qualifier = hot["confidence_note"]
    assert "low confidence" in qualifier and "confidence_note" not in cold
    suggestions = {s["kind"]: s["text"] for s in doc["suggestions"]}
    assert qualifier in suggestions["route"] and qualifier in suggestions["warning"]

    sensors["claude"] = lambda c, n: claude(99, 155)
    code, out = run(capsys, ["plan", "--role", "reviewer", "--json"], paths, sensors)
    doc = json.loads(out.out)
    assert code == 0 and doc["schema_version"] == 4
    gated = doc["considered"][0]
    assert gated["decision"] == "wait" and "stop_at" in gated["reasons"][0]
    assert gated["pace"]["windows"][0]["confidence_note"] == qualifier


def test_advise_suggests_route_warning_and_promote(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(ADVISE_PROJECT)
    advise_history(paths)
    code, out = run(capsys, ["advise", "--json"], paths, ADVISE_SENSORS)
    assert code == 0
    doc = json.loads(out.out)
    assert doc["schema_version"] == 1 and doc["note"] is None and doc["margin_points"] == 15
    claude_w, codex_w = doc["windows"]
    assert (claude_w["state"], claude_w["projected"], claude_w["hours_early"]) == ("hot", 140.0, 49.2)
    assert (codex_w["state"], codex_w["points_unused"], codex_w["group"]) == ("cold", 29.0, "codex")
    assert [(s["kind"], s["role"], s["candidate"], s["to"]) for s in doc["suggestions"]] == [
        ("route", "reviewer", "claude/opus", "codex/sol"),
        ("warning", "solo", "claude/sonnet", None),
        ("promote", "reviewer", "codex/sol", None),
    ]
    texts = [s["text"] for s in doc["suggestions"]]
    assert texts == [
        "route reviewer to codex/sol until the next reset: at this pace claude hits its seven_day stop ~49h "
        "before the reset (codex/sol is cold)",
        "solo: claude/sonnet is hot and the role lists no cold or on-pace candidate that can run now: at this "
        "pace claude hits its seven_day stop ~49h before the reset",
        "promote codex/sol in role reviewer (it is a listed candidate): ~29 points of codex's weekly will expire "
        "unused",
    ]


def test_advise_text(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(ADVISE_PROJECT)
    advise_history(paths)
    code, out = run(capsys, ["advise"], paths, ADVISE_SENSORS)
    assert code == 0
    lines = out.out.splitlines()
    assert lines[0] == "pace (advisory; hot or cold beyond 15 points of the target):"
    assert lines[2].split() == [
        "claude", "-", "seven_day", "60%", "140%", "99%", "hot", "0.83", "2026-12-14", "19:03", "(4.0d)", "~49h",
        "early",
    ]  # fmt: skip
    (gemini,) = [line.split() for line in lines if line.startswith("gemini")]
    assert gemini == ["gemini", *["-"] * 8, "the", "reading", "is", "unknown"]
    assert f"suggestions for {tmp_path / '.quota-router.toml'}:" in lines
    assert "  - route reviewer to codex/sol until the next reset" in out.out


def test_advise_is_advisory_without_history_or_project(capsys, paths):
    code, out = run(capsys, ["advise"], paths, ADVISE_SENSORS)
    assert code == 0
    assert "note: no history recorded (run `quota-router record`)" in out.out
    assert "suggestions: none (no .quota-router.toml found; pass --project PATH)" in out.out
    assert not paths.db.exists()


def test_advise_counts_free_resets_in_the_target(capsys, paths, tmp_path):
    advise_history(paths)
    argv = ["free-resets", "add", "--provider", "claude", "--expires", "2026-12-12T00:00:00Z"]
    assert run(capsys, argv, paths, ADVISE_SENSORS)[0] == 0
    _, out = run(capsys, ["advise", "--json"], paths, ADVISE_SENSORS)
    claude_w = json.loads(out.out)["windows"][0]
    # 140% projected against 99 + 100: the free reset is the quota to spend, so Claude is cold, not hot.
    assert (claude_w["target"], claude_w["free_resets"], claude_w["state"]) == (199.0, 1, "cold")
    assert claude_w["points_unused"] == pytest.approx(59.0)


@pytest.mark.parametrize(
    ("argv", "files", "message"),
    [
        (["--config", "bad.toml", "advise"], {"bad.toml": "[pace]\nmargin_points = -1\n"}, "pace.margin_points"),
        (["advise", "--project", "missing.toml"], {}, "missing.toml: not found"),
        (["advise"], {".quota-router.toml": "[roles.c\n"}, ".quota-router.toml"),
    ],
)
def test_advise_configuration_errors_exit_2(capsys, paths, tmp_path, argv, files, message):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    code, out = run(capsys, argv, paths, ADVISE_SENSORS)
    assert code == 2 and message in out.err and out.out == ""


def test_advise_fails_like_plan_on_a_missing_group(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(
        '[roles.g]\ncandidates = [{ provider = "gemini", model = "pro", effort = "high" }]\n'
    )
    pooled = Window("daily", 10, h(20), "test", NOW, group="pro")
    sensors = {
        **ADVISE_SENSORS,
        "gemini": lambda c, n: ProviderReport("gemini", Status.OK, "test", observed_at=NOW, windows=(pooled,)),
    }
    plan_code, plan_out = run(capsys, ["plan", "--role", "g"], paths, sensors)
    code, out = run(capsys, ["advise"], paths, sensors)
    assert plan_code == code == 2 and out.out == ""
    assert "roles.g.candidates[0].group is required" in out.err and out.err == plan_out.err


def test_advise_with_pace_disabled(capsys, paths, tmp_path):
    (tmp_path / "off.toml").write_text("[pace]\nenabled = false\n")
    advise_history(paths)
    code, out = run(capsys, ["--config", "off.toml", "advise", "--json"], paths, ADVISE_SENSORS)
    doc = json.loads(out.out)
    assert code == 0 and doc["enabled"] is False and doc["note"] == "pace is disabled ([pace] enabled = false)"
    assert [w["state"] for w in doc["windows"]] == [None, None]


def test_examples_config_documents_the_pace_defaults():
    from quota_router.config import PaceSettings, load_config

    examples = Path(__file__).parent.parent / "examples" / "config.toml"
    assert "[pace]" in examples.read_text() and load_config(examples).pace == PaceSettings()
