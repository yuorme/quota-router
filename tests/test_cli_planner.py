import errno
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import cli, store
from quota_router.commands import Paths
from quota_router.jobs import log_start
from quota_router.model import ProviderReport, Status, Window
from quota_router.sensors import codex, gemini
from quota_router.sensors._proc import RunResult

EXAMPLES = Path(__file__).parent.parent / "examples"


def codex_live(cfg, now):
    return codex.parse_run(
        RunResult(0, fixture_bytes("codex", "live_stdout.jsonl"), b""), now=now, max_age_seconds=MAX_AGE
    )


def gemini_live(cfg, now):
    return gemini.parse_usage(fixture_bytes("gemini", "live.json"), now=now, max_age_seconds=MAX_AGE)


def claude_stale(cfg, now):
    return ProviderReport(provider="claude", status=Status.STALE, source="file:test", reason="old")


def claude_ok(cfg, now):
    windows = (
        Window("five_hour", 10, now + timedelta(hours=3), "file:test", now),
        Window("seven_day", 40, now + timedelta(days=4), "file:test", now),
    )
    return ProviderReport("claude", Status.OK, "file:test", observed_at=now, windows=windows)


LIVE = {"claude": claude_stale, "codex": codex_live, "gemini": gemini_live}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr("quota_router.config.DEFAULT_CONFIG_PATH", tmp_path / "absent.toml")
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def paths(tmp_path) -> Paths:
    return Paths(free_resets=tmp_path / "state" / "free-resets.toml", jobs=tmp_path / "state" / "jobs.jsonl")


@pytest.fixture
def project(tmp_path) -> Path:
    shutil.copy(EXAMPLES / ".quota-router.toml", tmp_path / ".quota-router.toml")
    shutil.copy(EXAMPLES / "config.toml", tmp_path / "config.toml")
    return tmp_path


def run(capsys, argv, paths, sensors=LIVE, now=NOW):
    code = cli.main(argv, now=now, sensors=sensors, paths=paths)
    return code, capsys.readouterr()


def plan_json(capsys, argv, paths, sensors=LIVE):
    code, out = run(capsys, ["--config", "config.toml", "plan", "--json", *argv], paths, sensors)
    return code, json.loads(out.out)


def test_project_literal_tilde_uses_cwd(capsys, paths, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for model in ("home", "local"):
        directory = tmp_path / ("~" if model == "local" else "home")
        directory.mkdir()
        (directory / "x.toml").write_text(
            f'roles.coder.candidates = [{{ provider = "claude", model = "{model}", effort = "high" }}]'
        )
    code, out = run(
        capsys,
        ["plan", "--role", "coder", "--project", "./~/x.toml", "--json"],
        paths,
        {"claude": claude_ok},
    )
    assert code == 0, out.err
    assert json.loads(out.out)["model"] == "local"


def test_live_picture_coder_holds(capsys, paths, project):
    code, doc = plan_json(capsys, ["--role", "coder"], paths)
    assert code == cli.EXIT_NOT_OK == 3
    assert doc["schema_version"] == 4 and doc["decision"] == "hold" and doc["provider"] is None
    assert doc["wait_until"] is None and doc["next_check_at"] == "2026-12-14T06:40:50Z"
    assert [c["tier"] for c in doc["considered"]] == [1, 1, 1, 2]
    by_model = {c["model"]: c for c in doc["considered"]}
    assert by_model["gpt-6.2-sol"]["decision"] == "veto"
    assert by_model["gpt-6.2-astra"]["decision"] == "veto"
    assert by_model["gemini-4-neon"]["decision"] == "wait"
    assert by_model["gemini-4-neon"]["wait_until"] == "2026-12-14T06:40:50Z"
    assert by_model["opus"]["decision"] == "hold"


def test_plan_json_schema_version_4_preserves_urgency_and_pace(capsys, paths, project):
    # Version 2 renamed version 1's urgency.budget to at_risk; version 3 added `pace` (null without history);
    # status --json stays at version 1.
    _, doc = plan_json(capsys, ["--role", "reviewer"], paths, {**LIVE, "claude": claude_ok})
    assert doc["schema_version"] == 4
    assert set(doc["considered"][0]["urgency"]) == {"per_hour", "at_risk", "deadline"}
    assert [c["pace"] for c in doc["considered"]] == [None] * len(doc["considered"])
    _, out = run(capsys, ["status", "--json"], paths, {**LIVE, "claude": claude_ok})
    assert json.loads(out.out)["schema_version"] == 1


def test_plan_runs_when_claude_is_fresh(capsys, paths, project):
    code, doc = plan_json(capsys, ["--role", "reviewer"], paths, {**LIVE, "claude": claude_ok})
    assert code == 0
    assert (doc["decision"], doc["provider"], doc["model"], doc["effort"]) == ("run", "claude", "opus", "high")
    assert doc["wait_until"] is None and doc["next_check_at"] == "2026-12-14T06:40:50Z"


def test_plan_wait_exit_4(capsys, paths, project):
    code, doc = plan_json(
        capsys, ["--role", "reviewer", "--exclude", "opus"], paths, {**LIVE, "claude": claude_ok}
    )
    # Opus excluded, Codex vetoed, Gemini waits: wait until Gemini's weekly reset.
    assert code == 4
    assert (doc["decision"], doc["wait_until"]) == ("wait", "2026-12-14T06:40:50Z")
    assert doc["next_check_at"] == doc["wait_until"]


def test_plan_all_vetoed_exit_5(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(
        '[roles.c]\ncandidates = [{ provider = "codex", model = "sol", effort = "high", group = "codex" }]\n'
    )
    code, out = run(capsys, ["plan", "--role", "c"], paths)
    assert code == 5
    assert out.out.startswith("plan for role c: VETO")
    assert "next_check_at: null" in out.out
    code, out = run(capsys, ["plan", "--role", "c", "--json"], paths)
    assert code == 5 and json.loads(out.out)["next_check_at"] is None


def gemini_idle(weekly_remaining=None):
    """A Gemini sensor reading the real 2026-12-11 shape: the five-hour bucket has no reset time (issue #15)."""

    def sensor(cfg, now):
        doc = json.loads(fixture_bytes("gemini", "idle_five_hour_no_reset.json"))
        if weekly_remaining is not None:
            doc["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = weekly_remaining
        return gemini.parse_usage(json.dumps(doc).encode(), now=now, max_age_seconds=MAX_AGE)

    return sensor


GEMINI_ROLE = (
    '[roles.g]\nallow_wait = true\ncandidates = [{ provider = "gemini", model = "gemini-4-neon", effort = "high",'
    ' group = "Gemini Models" }]\n'
)


def test_status_json_serialises_the_missing_reset_as_null(capsys, paths):
    code, out = run(capsys, ["status", "--json", "--provider", "gemini"], paths, {**LIVE, "gemini": gemini_idle()})
    assert code == 0
    (provider,) = json.loads(out.out)["providers"]
    assert provider["status"] == "ok"
    five = next(w for w in provider["windows"] if w["group"] == "Gemini Models" and w["name"] == "five_hour")
    assert five["resets_at"] is None and five["used_percent"] == pytest.approx(0.374287, abs=1e-6)
    weekly = next(w for w in provider["windows"] if w["group"] == "Gemini Models" and w["name"] == "weekly")
    assert weekly["resets_at"] == "2026-12-14T06:40:50Z"
    _, text = run(capsys, ["status", "--provider", "gemini"], paths, {**LIVE, "gemini": gemini_idle()})
    five_line = next(line for line in text.out.splitlines() if "five_hour" in line and "Gemini Models" in line)
    assert five_line.split() == ["gemini", "ok", "Gemini", "Models", "five_hour", "0.4%", "-", "-"]


def test_plan_json_with_an_idle_gemini_five_hour_is_gated_by_the_weekly_window(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(GEMINI_ROLE)
    (tmp_path / "config.toml").write_text("")
    sensors = {**LIVE, "gemini": gemini_idle()}
    # Weekly 99.92% used: the weekly gate waits for its reset; the reset-less five-hour window does not block.
    code, doc = plan_json(capsys, ["--role", "g"], paths, sensors)
    assert code == 4
    assert (doc["decision"], doc["wait_until"]) == ("wait", "2026-12-14T06:40:50Z")
    (item,) = doc["considered"]
    assert item["decision"] == "wait" and "five_hour" not in " ".join(item["reasons"])
    # Weekly 20% used: nothing blocks, so the job runs; urgency comes from the weekly window alone.
    code, doc = plan_json(capsys, ["--role", "g"], paths, {**LIVE, "gemini": gemini_idle(0.8)})
    assert code == 0
    assert (doc["decision"], doc["provider"], doc["model"]) == ("run", "gemini", "gemini-4-neon")
    assert doc["considered"][0]["urgency"]["deadline"] == "2026-12-14T06:40:50Z"


def test_plan_holds_when_five_hour_alias_replaces_raw_5h(capsys, paths, tmp_path):
    def sensor(cfg, now):
        return gemini.parse_usage(
            fixture_bytes("gemini", "five_hour_alias.json"), now=now, max_age_seconds=MAX_AGE
        )

    (tmp_path / ".quota-router.toml").write_text(GEMINI_ROLE)
    (tmp_path / "config.toml").write_text("")
    code, doc = plan_json(capsys, ["--role", "g"], paths, {**LIVE, "gemini": sensor})
    assert code == 3 and doc["decision"] == "hold"
    assert any("missing its five_hour bucket" in reason for reason in doc["reasons"])


def test_plan_holds_when_the_idle_five_hour_is_configured_to_stop_below_its_usage(capsys, paths, tmp_path):
    # A user stop_at at or below the window's 0.37% blocks it; without a reset time the plan holds, not crashes.
    (tmp_path / ".quota-router.toml").write_text(GEMINI_ROLE)
    (tmp_path / "config.toml").write_text("[providers.gemini]\nstop_at = { five_hour = 0.2 }\n")
    code, doc = plan_json(capsys, ["--role", "g"], paths, {**LIVE, "gemini": gemini_idle(0.8)})
    assert code == 3 and doc["decision"] == "hold"
    assert any("no reset time reported" in r for r in doc["reasons"])


def test_advise_gives_no_pace_to_the_reset_less_window(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(GEMINI_ROLE)
    sensors = {**LIVE, "gemini": gemini_idle(0.8)}
    paths.db.parent.mkdir(parents=True, exist_ok=True)
    with store.opened(paths.db) as conn:  # a recorded history, so pace is not skipped for want of any
        for i in range(8):
            at = NOW - timedelta(minutes=30 * (7 - i))
            store.record(conn, [sensors["gemini"](None, at)], at)
    code, out = run(capsys, ["advise", "--json"], paths, sensors)
    assert code == 0
    rows = [a for a in json.loads(out.out)["windows"] if a["provider"] == "gemini" and a["window"] == "five_hour"]
    assert rows and all(r["resets_at"] is None and r["state"] is None for r in rows)
    assert all(r["note"] == "no future reset time" for r in rows)


def test_plan_text_output(capsys, paths, project):
    code, out = run(capsys, ["--config", "config.toml", "plan", "--role", "coder"], paths)
    assert code == 3
    assert out.out.startswith("plan for role coder: HOLD\n  claude/opus: claude is stale: old")
    assert "next_check_at: 2026-12-14T06:40:50Z" in out.out
    assert "TIER  CANDIDATE" in out.out and "2     claude/opus" in out.out
    assert "gemini/gemini-4-neon [Gemini Models]  high    wait      2026-12-14 06:40 (3.5d)" in out.out


def test_plan_counts_running_jobs(capsys, paths, project, tmp_path):
    sensors = {**LIVE, "claude": claude_ok}
    for _ in range(2):
        assert (
            run(
                capsys,
                ["log-job", "start", "--provider", "claude", "--model", "opus", "--role", "r"],
                paths,
                sensors,
            )[0]
            == 0
        )
    code, doc = plan_json(capsys, ["--role", "reviewer"], paths, sensors)
    assert code == 4  # max_concurrent = 2 for claude; Codex vetoed; Gemini waits
    assert doc["considered"][0]["reasons"] == ["2 of 2 jobs running; re-plan when one ends"]
    assert doc["wait_until"] is None
    assert doc["next_check_at"] == "2026-12-14T06:40:50Z"


def test_plan_uses_free_resets(capsys, paths, tmp_path):
    (tmp_path / "config.toml").write_text("")
    (tmp_path / ".quota-router.toml").write_text(
        "[roles.c]\ncandidates = [\n"
        '  { provider = "gemini", model = "n", effort = "high", group = "Claude and GPT models" },\n'
        '  { provider = "claude", model = "opus", effort = "high" },\n]\n'
    )
    sensors = {**LIVE, "claude": claude_ok}
    # The 3p Gemini pool has no reset time, so it ranks after Claude, which has a weekly window.
    assert plan_json(capsys, ["--role", "c"], paths, sensors)[1]["model"] == "opus"
    run(capsys, ["free-resets", "add", "--provider", "claude", "--expires", "2026-12-12T00:00:00Z"], paths)
    _, doc = plan_json(capsys, ["--role", "c"], paths, sensors)
    assert doc["considered"][1]["urgency"]["at_risk"] == 100.0


def test_plan_unknown_role_and_missing_project(capsys, paths, project, tmp_path):
    code, out = run(capsys, ["plan", "--role", "nope"], paths)
    assert code == 2 and "no role 'nope'" in out.err and "reviewer" in out.err
    code, out = run(capsys, ["plan", "--role", "x", "--project", str(tmp_path / "missing.toml")], paths)
    assert code == 2 and "not found" in out.err


def test_no_project_found(capsys, paths, tmp_path):
    code, out = run(capsys, ["plan", "--role", "coder"], paths)
    assert code == 2 and "no .quota-router.toml" in out.err


def test_project_toml_error_exit_2(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text("[roles.c\n")
    code, out = run(capsys, ["plan", "--role", "c"], paths)
    assert code == 2 and ".quota-router.toml" in out.err


def test_empty_role_is_a_configuration_error(capsys, paths, tmp_path):
    # README: an empty `candidates` list is a configuration error (exit 2), not a hold.
    (tmp_path / ".quota-router.toml").write_text("[roles.c]\ncandidates = []\n")
    code, out = run(capsys, ["plan", "--role", "c"], paths)
    assert code == 2 and ".quota-router.toml" in out.err
    assert "roles.c.candidates must be a non-empty list" in out.err and out.out == ""


def test_user_config_policy_error_exit_2(capsys, paths, project):
    (project / "bad.toml").write_text("[providers.codex]\nallow_credits = 1\n")
    code, out = run(capsys, ["--config", "bad.toml", "plan", "--role", "coder"], paths)
    assert code == 2 and "providers.codex.allow_credits must be true or false" in out.err


def test_free_resets_toml_error_exit_2(capsys, paths, project):
    paths.free_resets.parent.mkdir(parents=True)
    paths.free_resets.write_text("[[free_reset]]\nprovider = 'claude'\n")
    code, out = run(capsys, ["plan", "--role", "coder"], paths)
    assert code == 2 and "expires_at must be" in out.err


def test_job_log_error_exit_2(capsys, paths, project):
    paths.jobs.parent.mkdir(parents=True)
    paths.jobs.write_text("garbage\n")
    code, out = run(capsys, ["plan", "--role", "coder"], paths)
    assert code == 2 and "not JSON" in out.err


def test_log_job_start_end_and_jobs(capsys, paths):
    code, out = run(
        capsys, ["log-job", "start", "--provider", "codex", "--model", "sol", "--role", "coder"], paths
    )
    assert code == 0
    job_id = out.out.strip()
    code, out = run(capsys, ["log-job", "end", job_id, "--tokens", "5000"], paths, now=NOW + timedelta(hours=1))
    assert code == 0 and out.out.strip() == f"{job_id} ended on codex: codex/weekly +0 pts"
    code, out = run(capsys, ["jobs", "--json"], paths)
    (job,) = json.loads(out.out)["jobs"]
    assert (job["id"], job["tokens"], job["running"]) == (job_id, 5000, False)
    code, out = run(capsys, ["jobs"], paths)
    assert job_id in out.out and "ended" in out.out and "weekly +0" in out.out


def test_log_job_start_warns_when_not_ok(capsys, paths):
    code, out = run(
        capsys, ["log-job", "start", "--provider", "claude", "--model", "o", "--role", "r", "--id", "x"], paths
    )
    assert code == 0 and out.out.strip() == "x" and "claude is stale" in out.err


def test_log_job_errors(capsys, paths):
    code, out = run(capsys, ["log-job", "end", "nope"], paths)
    assert code == 2 and "no job nope" in out.err
    run(capsys, ["log-job", "start", "--provider", "codex", "--model", "m", "--role", "r", "--id", "a"], paths)
    code, out = run(
        capsys, ["log-job", "start", "--provider", "codex", "--model", "m", "--role", "r", "--id", "a"], paths
    )
    assert code == 2 and "already in the log" in out.err
    code, out = run(capsys, ["log-job", "end", "a", "--tokens", "-1"], paths)
    assert code == 2 and "negative" in out.err


def test_jobs_empty(capsys, paths):
    code, out = run(capsys, ["jobs"], paths)
    assert code == 0 and "no jobs logged" in out.out


def test_free_resets_add_list_use(capsys, paths):
    assert run(capsys, ["free-resets", "list"], paths)[1].out.startswith("no free resets recorded")
    args = ["free-resets", "add", "--provider", "claude", "--note", "promo"]
    assert run(capsys, [*args, "--expires", "2026-12-20T00:00:00Z"], paths)[0] == 0
    assert run(capsys, [*args, "--expires", "2026-12-15T00:00:00+00:00"], paths)[0] == 0
    code, out = run(capsys, ["free-resets", "list"], paths)
    assert out.out.splitlines()[0] == "free reset: claude expires 2026-12-15 00:00 (4.2d) - promo"
    code, out = run(capsys, ["free-resets", "use", "--provider", "claude"], paths)
    assert code == 0 and "2026-12-15T00:00:00Z" in out.out
    code, out = run(capsys, ["free-resets", "list", "--json"], paths)
    (entry,) = json.loads(out.out)["free_resets"]
    assert entry == {"provider": "claude", "expires_at": "2026-12-20T00:00:00Z", "note": "promo", "expired": False}


def test_free_resets_errors(capsys, paths):
    code, out = run(capsys, ["free-resets", "add", "--provider", "codex", "--expires", "2026-12-15"], paths)
    assert code == 2 and "no UTC offset" in out.err
    code, out = run(
        capsys, ["free-resets", "add", "--provider", "codex", "--expires", "2026-12-01T00:00:00Z"], paths
    )
    assert code == 2 and "already past" in out.err
    code, out = run(capsys, ["free-resets", "use", "--provider", "codex"], paths)
    assert code == 2 and "no unexpired free reset recorded for codex" in out.err


def test_status_shows_free_resets_and_roles(capsys, paths, project):
    run(capsys, ["free-resets", "add", "--provider", "claude", "--expires", "2026-12-15T00:00:00Z"], paths)
    code, out = run(capsys, ["--config", "config.toml", "status"], paths)
    assert code == 3  # claude is stale
    assert "free reset: claude expires 2026-12-15 00:00 (4.2d)" in out.out
    assert "roles from " in out.out
    assert "coder           hold  codex/gpt-6.2-sol     xhigh   veto" in out.out


def test_status_outside_project_has_no_role_table(capsys, paths):
    _, out = run(capsys, ["status"], paths)
    assert "roles from" not in out.out and "free reset" not in out.out


def test_status_with_provider_filter_skips_roles(capsys, paths, project):
    code, out = run(capsys, ["status", "--provider", "codex"], paths)
    assert code == 0 and "roles from" not in out.out


def test_status_json_unchanged_in_a_project(capsys, paths, project):
    _, out = run(capsys, ["status", "--json"], paths)
    assert set(json.loads(out.out)) == {"schema_version", "generated_at", "providers"}


# Fix round 1 -------------------------------------------------------------------------------------------------


def test_multi_pool_candidate_without_group_is_a_config_error(capsys, paths, tmp_path):
    # B2: the Gemini reading names two pools, so the candidate must say which one it uses.
    (tmp_path / ".quota-router.toml").write_text(
        '[roles.c]\ncandidates = [{ provider = "gemini", model = "gemini-4-neon", effort = "high" }]\n'
    )
    code, out = run(capsys, ["plan", "--role", "c"], paths)
    assert code == 2
    assert ".quota-router.toml: roles.c.candidates[0].group is required" in out.err
    assert "has 2 group(s)" in out.err and "Gemini Models" not in out.err


def test_plan_rechecks_freshness_at_decision_time(capsys, paths, tmp_path, monkeypatch):
    # B5: the reading was fine during collection, but its window reset before the decision.
    real = datetime.now(UTC)

    def codex_soon_reset(cfg, now):
        w = Window("weekly", 10, real + timedelta(hours=1), "test", real, group="codex")
        return ProviderReport(
            "codex", Status.OK, "test", observed_at=real, windows=(w,), details={"ordinary_usage_allowed": True}
        )

    (tmp_path / ".quota-router.toml").write_text(
        '[roles.c]\ncandidates = [{ provider = "codex", model = "sol", effort = "high", group = "codex" }]\n'
    )
    monkeypatch.setattr("quota_router.commands.clock", lambda: real + timedelta(hours=2))
    code = cli.main(["plan", "--role", "c"], sensors={**LIVE, "codex": codex_soon_reset}, paths=paths)
    out = capsys.readouterr().out
    assert code == 3 and "codex is stale" in out


def test_plan_counts_jobs_started_during_collection(capsys, paths, tmp_path):
    # B5: a job logged while the sensors ran must count against max_concurrent.
    def codex_while_a_job_starts(cfg, now):
        report = codex_ok_fresh(now)
        log_start(paths.jobs, report=report, model="other", role="r", now=now, job_id="raced")
        return report

    (tmp_path / "config.toml").write_text("[providers.codex]\nmax_concurrent = 1\n")
    (tmp_path / ".quota-router.toml").write_text(
        "[roles.c]\nallow_wait = true\n"
        'candidates = [{ provider = "codex", model = "sol", effort = "high", group = "codex" }]\n'
    )
    sensors = {**LIVE, "codex": codex_while_a_job_starts}
    code, doc = plan_json(capsys, ["--role", "c"], paths, sensors)
    assert code == 4 and doc["considered"][0]["reasons"] == ["1 of 1 jobs running; re-plan when one ends"]


def codex_ok_fresh(now):
    w = Window("weekly", 10, now + timedelta(days=2), "test", now, group="codex")
    return ProviderReport(
        "codex", Status.OK, "test", observed_at=now, windows=(w,), details={"ordinary_usage_allowed": True}
    )


@pytest.mark.parametrize(
    ("toml", "key"),
    [
        ("[providers.claude]\nstop_at = { five_hour = nan }\n", "providers.claude.stop_at.five_hour"),
        ("[providers.claude]\nstop_at = { five_hour = inf }\n", "providers.claude.stop_at.five_hour"),
        (
            "[providers.claude]\norchestrator = true\n"
            'orchestrator_floor = { window = "five_hour", reserve = nan }\n',
            "providers.claude.orchestrator_floor.reserve",
        ),
        ("max_age_seconds = nan\n", "max_age_seconds"),
    ],
)
def test_non_finite_config_numbers_exit_2(capsys, paths, project, toml, key):
    # B7: NaN and infinity would silently disable a gate.
    (project / "bad.toml").write_text(toml)
    code, out = run(capsys, ["--config", "bad.toml", "plan", "--role", "coder"], paths)
    assert code == 2 and "bad.toml" in out.err and key in out.err and "finite" in out.err


def test_log_job_start_rejects_empty_model(capsys, paths):
    # B9: the CLI can't write a record the reader would reject.
    code, out = run(capsys, ["log-job", "start", "--provider", "codex", "--model", "", "--role", "r"], paths)
    assert code == 2 and "model must be a non-empty string" in out.err
    assert run(capsys, ["jobs"], paths)[0] == 0


def test_malformed_job_log_line_exits_2_naming_the_line(capsys, paths, project):
    paths.jobs.parent.mkdir(parents=True)
    paths.jobs.write_text('{"event": "start", "id": "a", "provider": "codeX"}\n')
    code, out = run(capsys, ["plan", "--role", "coder"], paths)
    assert code == 2 and "jobs.jsonl:1:" in out.err


def test_duplicate_json_key_in_job_log_exits_2(capsys, paths, project):
    paths.jobs.parent.mkdir(parents=True)
    paths.jobs.write_text('{"event": "start", "event": "end", "id": "a"}\n')
    code, out = run(capsys, ["plan", "--role", "coder"], paths)
    assert code == 2 and "jobs.jsonl:1: not JSON" in out.err


def test_duplicate_toml_key_in_free_resets_exits_2(capsys, paths, project):
    paths.free_resets.parent.mkdir(parents=True)
    paths.free_resets.write_text(
        '[[free_reset]]\nprovider = "claude"\nprovider = "codex"\nexpires_at = 2026-12-15T00:00:00Z\n'
    )
    code, out = run(capsys, ["plan", "--role", "coder"], paths)
    assert code == 2 and "free-resets.toml" in out.err


def test_state_files_are_private(capsys, paths):
    run(capsys, ["log-job", "start", "--provider", "codex", "--model", "m", "--role", "r"], paths)
    run(capsys, ["free-resets", "add", "--provider", "claude", "--expires", "2026-12-15T00:00:00Z"], paths)
    for path in (paths.jobs, paths.free_resets, paths.db, *paths.jobs.parent.glob("*.lock")):
        assert path.stat().st_mode & 0o777 == 0o600, path
    # jobs, free resets, and the audit database's first-time setup lock
    assert len(list(paths.jobs.parent.glob("*.lock"))) == 3


def test_failed_job_append_exits_2(capsys, paths, monkeypatch):
    def write(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("quota_router.jobs.os.write", write)
    code, out = run(capsys, ["log-job", "start", "--provider", "codex", "--model", "m", "--role", "r"], paths)
    assert code == 2 and "append failed (ENOSPC); the log is unchanged" in out.err
    assert paths.jobs.read_bytes() == b""


def test_group_check_ignores_excluded_candidates(capsys, paths, tmp_path):
    # An excluded candidate can't run, so its missing group is not a config error.
    (tmp_path / ".quota-router.toml").write_text(
        "[roles.c]\nexclude_authors = true\nallow_wait = true\ncandidates = [\n"
        '  { provider = "gemini", model = "author", effort = "high" },\n'
        '  { provider = "gemini", model = "neon", effort = "high", group = "Gemini Models" },\n]\n'
    )
    code, doc = plan_json_noconfig(capsys, ["--role", "c", "--exclude", "author"], paths)
    assert code == 4 and [c["decision"] for c in doc["considered"]] == ["excluded", "wait"]
    code, out = run(capsys, ["plan", "--role", "c"], paths)
    assert code == 2 and "roles.c.candidates[0].group is required" in out.err


def plan_json_noconfig(capsys, argv, paths):
    code, out = run(capsys, ["plan", "--json", *argv], paths)
    return code, json.loads(out.out)


def test_single_pool_reading_still_needs_a_group(capsys, paths, tmp_path):
    # A Gemini reading that holds only agy's other pool must not be used for an ungrouped Neon candidate.
    def gemini_other_pool_only(cfg, now):
        windows = tuple(
            Window(name, 0, None, "test", now, group="Claude and GPT models") for name in ("weekly", "five_hour")
        )
        return ProviderReport("gemini", Status.OK, "test", observed_at=now, windows=windows)

    (tmp_path / ".quota-router.toml").write_text(
        '[roles.c]\ncandidates = [{ provider = "gemini", model = "gemini-4-neon", effort = "high" }]\n'
    )
    code, out = run(capsys, ["plan", "--role", "c"], paths, {**LIVE, "gemini": gemini_other_pool_only})
    assert code == 2 and "roles.c.candidates[0].group is required" in out.err and "has 1 group(s)" in out.err


def test_status_and_plan_json_show_daily_schedule_and_override_replaces_it(capsys, paths, tmp_path):
    (tmp_path / "config.toml").write_text(
        "[providers.claude]\nstop_at = { seven_day = { per_day = 13, max = 99 } }\n"
    )
    (tmp_path / ".quota-router.toml").write_text(
        '[roles.c]\nallow_wait = true\ncandidates = [{ provider = "claude", model = "opus", effort = "high" }]\n'
    )

    def claude_day2(used: float):
        def sensor(cfg, now):
            windows = (
                Window("five_hour", 10.0, now + timedelta(hours=3), "file:test", now),
                Window("seven_day", used, now + timedelta(days=5, hours=12), "file:test", now),
            )
            return ProviderReport("claude", Status.OK, "file:test", observed_at=now, windows=windows)

        return sensor

    # Status shows effective limit and schedule on day 2 (26%).
    code, out = run(
        capsys, ["--config", "config.toml", "status", "--provider", "claude"], paths, {"claude": claude_day2(20.0)}
    )
    assert code == 0
    assert "stop_at: claude seven_day = 26% (13%/day, day 2 of 7, max 99%)" in out.out

    # Status with stale reading shows schedule without guessing a day.
    code, out = run(
        capsys, ["--config", "config.toml", "status", "--provider", "claude"], paths, {"claude": claude_stale}
    )
    assert code == 3
    assert "stop_at: claude seven_day = 13%/day, max 99% (effective limit unknown: reading is stale)" in out.out

    # Plan JSON shows effective limit & schedule when runnable (20% < 26%) and when waiting (30% >= 26%).
    code, doc = plan_json(capsys, ["--role", "c"], paths, {"claude": claude_day2(20.0)})
    assert code == 0 and doc["decision"] == "run"
    assert doc["considered"][0]["stop_at"] == {
        "seven_day": {
            "effective": 26.0,
            "per_day": 13.0,
            "max": 99.0,
            "day": 2,
            "days": 7,
            "label": "13%/day, day 2 of 7",
        }
    }
    code, doc = plan_json(capsys, ["--role", "c"], paths, {"claude": claude_day2(30.0)})
    assert code == 4 and doc["decision"] == "wait"
    assert doc["wait_until"] == "2026-12-11T07:03:24Z"  # day 3 boundary (+12h), before reset (+5d 12h)
    reason = doc["considered"][0]["reasons"][0]
    assert "stop_at 26% (13%/day, day 2 of 7), limit rises to 39% at 2026-12-11T07:03:24Z" in reason

    # Override replaces the schedule with a fixed 50% limit.
    (tmp_path / "overrides.json").write_text(
        json.dumps({"version": 1, "values": {"providers.claude.stop_at.seven_day": 50}})
    )
    code, out = run(
        capsys, ["--config", "config.toml", "status", "--provider", "claude"], paths, {"claude": claude_day2(30.0)}
    )
    assert code == 0
    assert "stop_at: claude seven_day" not in out.out
    assert "override: providers.claude.stop_at.seven_day = 50 (overrides.json)" in out.out
    code, doc = plan_json(capsys, ["--role", "c"], paths, {"claude": claude_day2(30.0)})
    assert code == 0 and doc["decision"] == "run"
    assert "stop_at" not in doc["considered"][0]
