import json
import plistlib
import sys
from datetime import timedelta

import pytest

from conftest import NOW
from quota_router import agent, cli, store
from quota_router.commands import Paths
from quota_router.model import ProviderReport, Status, Window


def ok(provider):
    def sensor(cfg, now):
        w = Window(
            "weekly", 20, now + timedelta(days=2), "s", now, group=provider if provider != "claude" else None
        )
        return ProviderReport(provider, Status.OK, "s", observed_at=now, windows=(w,))

    return sensor


ALL_OK = {p: ok(p) for p in ("claude", "codex", "gemini")}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr("quota_router.config.DEFAULT_CONFIG_PATH", tmp_path / "absent.toml")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)


def test_record_saves_every_provider(tmp_path, capsys):
    db = tmp_path / "q.db"
    assert cli.main(["record"], now=NOW, sensors=ALL_OK, db_path=db) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-12-10T19:03:24Z claude ok",
        "2026-12-10T19:03:24Z codex ok",
        "2026-12-10T19:03:24Z gemini ok",
    ]
    failing = {**ALL_OK, "gemini": lambda c, n: 1 / 0}
    assert cli.main(["record"], now=NOW + timedelta(minutes=10), sensors=failing, db_path=db) == 3
    with store.opened(db) as conn:
        rows = conn.execute("SELECT provider, status FROM snapshots ORDER BY id").fetchall()
    assert [tuple(r) for r in rows][-3:] == [("claude", "ok"), ("codex", "ok"), ("gemini", "unknown")]


def test_record_default_db_is_in_state_dir(tmp_path):
    assert cli.main(["record"], now=NOW, sensors=ALL_OK) == 0
    assert (tmp_path / "state" / "quota-router" / "quota.db").is_file()


def test_ledger_cli(tmp_path, capsys):
    (tmp_path / "config.toml").write_text('[prices."opus"]\nusd_per_mtok = 20\nsource = "est"\n')
    db = tmp_path / "q.db"

    def run(*argv):
        code = cli.main(["--config", "config.toml", "ledger", *argv], now=NOW, db_path=db)
        return code, capsys.readouterr()

    code, out = run(
        "add", "--repo", "o/r", "--pr", "4", "--kind", "review", "--provider", "claude", "--model", "opus",
        "--tokens", "100000", "--blockers", "2", "--verdict", "request_changes", "--json",
    )  # fmt: skip
    assert code == 0
    entry = json.loads(out.out)
    assert entry["usd_estimate"] == 2.0 and entry["round"] is None
    code, out = run("edit", str(entry["id"]), "--note", "two blockers", "--round", "1", "--json")
    assert code == 0 and json.loads(out.out)["note"] == "two blockers"
    code, out = run("edit", str(entry["id"]), "--clear", "note", "--json")
    assert json.loads(out.out)["note"] is None
    code, out = run("list", "--json")
    assert [e["id"] for e in json.loads(out.out)["entries"]] == [entry["id"]]
    code, out = run("rollup", "--json")
    assert json.loads(out.out)["prs"][0]["usd_per_blocker"] == 1.0
    code, out = run("rollup")
    assert "o/r #4: 1 jobs" in out.out
    code, out = run(
        "add", "--repo", "o/r", "--kind", "code", "--provider", "codex", "--model", "m", "--tokens", "-1"
    )
    assert code == 2 and "tokens" in out.err
    code, out = run("edit", "99", "--note", "x")
    assert code == 2 and "no ledger entry 99" in out.err
    code, out = run("rm", str(entry["id"]))
    assert code == 0
    code, out = run("list")
    assert out.out.strip() == "no ledger entries"
    with store.opened(db) as conn:
        actors = {a["actor"] for a in store.list_audit(conn, 10)}
    assert actors == {"cli"}


class FakeLaunchctl:
    def __init__(self, codes=None):
        self.calls = []
        self.codes = codes or {}

    def __call__(self, args):
        self.calls.append(args)
        return self.codes.get(args[0], 0), ""


def test_agent_plists(tmp_path):
    items = agent.agents(tmp_path / "LaunchAgents", config_path=tmp_path / "c.toml", port=8899)
    record, web = (a.plist for a in items)
    assert record["Label"] == "dev.quota-router.record" and record["StartInterval"] == 600
    assert record["ProgramArguments"] == [
        sys.executable,
        "-m",
        "quota_router",
        "--config",
        str(tmp_path / "c.toml"),
        "record",
    ]
    assert web["ProgramArguments"][-3:] == ["web", "--port", "8899"] and web["KeepAlive"] is True
    assert record["EnvironmentVariables"]["XDG_STATE_HOME"] == str(tmp_path / "state")
    assert record["StandardOutPath"] == str(tmp_path / "state" / "quota-router" / "logs" / "record.log")


def test_agent_install_status_uninstall(tmp_path, capsys):
    run = FakeLaunchctl()
    items = agent.agents(tmp_path / "LA", config_path=None, port=8787)
    lines = agent.install(items, run=run)
    assert lines[1] == "loaded dev.quota-router.record"
    for a in items:
        assert plistlib.loads(a.path.read_bytes())["Label"] == a.label
    assert [c[0] for c in run.calls] == ["bootout", "bootstrap", "bootout", "bootstrap"]
    assert [s["installed"] and s["loaded"] for s in agent.status(items, run=run)] == [True, True]
    agent.uninstall(items, run=run)
    assert not any(a.path.exists() for a in items)
    failing = FakeLaunchctl({"bootstrap": 5, "print": 113})
    assert "failed (exit 5)" in agent.install(items, run=failing)[1]
    assert [s["loaded"] for s in agent.status(items, run=failing)] == [False, False]


def test_agent_cli_without_launchctl_writes_only_the_temp_dir(tmp_path, capsys):
    target = tmp_path / "LA"
    assert cli.main(["agent", "install", "--dir", str(target), "--no-launchctl", "--port", "9001"]) == 0
    assert sorted(p.name for p in target.iterdir()) == [
        "dev.quota-router.record.plist",
        "dev.quota-router.web.plist",
    ]
    capsys.readouterr()
    assert cli.main(["agent", "status", "--dir", str(target), "--no-launchctl", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert [a["installed"] for a in doc["agents"]] == [True, True] and doc["agents"][0]["loaded"] is None
    assert cli.main(["agent", "uninstall", "--dir", str(target), "--no-launchctl"]) == 0
    assert list(target.iterdir()) == []


def test_cli_free_resets_are_audited(tmp_path, capsys):
    paths = Paths(free_resets=tmp_path / "fr.toml", jobs=tmp_path / "state2" / "jobs.jsonl")
    argv = ["free-resets", "add", "--provider", "claude", "--expires", "2026-12-15T00:00:00Z", "--note", "promo"]
    assert cli.main(argv, now=NOW, paths=paths) == 0
    assert cli.main(["free-resets", "use", "--provider", "claude"], now=NOW, paths=paths) == 0
    assert cli.main(["free-resets", "use", "--provider", "claude"], now=NOW, paths=paths) == 2  # none left
    with store.opened(paths.db) as conn:
        entries = store.list_audit(conn, 10)
    assert [(e["actor"], e["action"]) for e in entries] == [("cli", "free_resets.use"), ("cli", "free_resets.add")]
    assert json.loads(entries[1]["new_json"]) == {
        "provider": "claude",
        "expires_at": "2026-12-15T00:00:00Z",
        "note": "promo",
    }
    assert entries[0]["new_json"] is None
