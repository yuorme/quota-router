import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import cli
from quota_router.commands import Paths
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


def test_live_picture_coder_holds(capsys, paths, project):
    code, doc = plan_json(capsys, ["--role", "coder"], paths)
    assert code == cli.EXIT_NOT_OK == 3
    assert doc["schema_version"] == 1 and doc["decision"] == "hold" and doc["provider"] is None
    by_model = {c["model"]: c for c in doc["considered"]}
    assert by_model["gpt-6.2-sol"]["decision"] == "veto"
    assert by_model["gpt-6.2-astra"]["decision"] == "veto"
    assert by_model["gemini-4-neon"]["decision"] == "wait"
    assert by_model["gemini-4-neon"]["wait_until"] == "2026-12-14T06:40:50Z"
    assert by_model["opus"]["decision"] == "hold"


def test_plan_runs_when_claude_is_fresh(capsys, paths, project):
    code, doc = plan_json(capsys, ["--role", "reviewer"], paths, {**LIVE, "claude": claude_ok})
    assert code == 0
    assert (doc["decision"], doc["provider"], doc["model"], doc["effort"]) == ("run", "claude", "opus", "high")


def test_plan_wait_exit_4(capsys, paths, project):
    code, doc = plan_json(
        capsys, ["--role", "reviewer", "--exclude", "opus"], paths, {**LIVE, "claude": claude_ok}
    )
    # Opus excluded, Codex vetoed, Gemini waits: wait until Gemini's weekly reset.
    assert code == 4
    assert (doc["decision"], doc["wait_until"]) == ("wait", "2026-12-14T06:40:50Z")


def test_plan_all_vetoed_exit_5(capsys, paths, tmp_path):
    (tmp_path / ".quota-router.toml").write_text(
        '[roles.c]\ncandidates = [{ provider = "codex", model = "sol", effort = "high" }]\n'
    )
    code, out = run(capsys, ["plan", "--role", "c"], paths)
    assert code == 5
    assert out.out.startswith("plan for role c: VETO")


def test_plan_text_output(capsys, paths, project):
    code, out = run(capsys, ["--config", "config.toml", "plan", "--role", "coder"], paths)
    assert code == 3
    assert out.out.startswith("plan for role coder: HOLD\n  claude/opus: claude is stale: old")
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
    assert doc["considered"][1]["urgency"]["budget"] == 160.0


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
