import json
import os
import plistlib
import socket
import stat
import sys
from datetime import timedelta

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import agent, cli, store
from quota_router.commands import Paths
from quota_router.model import ProviderReport, Status, Window
from quota_router.sensors import gemini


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


def test_record_stores_an_idle_gemini_five_hour_window_without_a_reset(tmp_path, capsys):  # issue #15
    raw = fixture_bytes("gemini", "idle_five_hour_no_reset.json")
    sensors = {**ALL_OK, "gemini": lambda cfg, now: gemini.parse_usage(raw, now=now, max_age_seconds=MAX_AGE)}
    db = tmp_path / "q.db"
    assert cli.main(["record"], now=NOW, sensors=sensors, db_path=db) == 0
    assert "gemini ok" in capsys.readouterr().out
    with store.opened(db) as conn:
        rows = conn.execute(
            "SELECT w.grp, w.name, w.used_percent, w.resets_at FROM snapshot_windows w"
            " JOIN snapshots s ON s.id = w.snapshot_id WHERE s.provider = 'gemini' ORDER BY w.rowid"
        ).fetchall()
        latest = store.latest_reports(conn, ("gemini",))["gemini"].report
    five = next(r for r in rows if (r["grp"], r["name"]) == ("Gemini Models", "five_hour"))
    assert five["resets_at"] is None and five["used_percent"] == pytest.approx(0.374287, abs=1e-6)
    assert next(r for r in rows if r["name"] == "weekly" and r["grp"] == "Gemini Models")["resets_at"] is not None
    # The stored report reads back ok and stays ok when re-finalized (as the web server does on every read).
    assert latest.status is Status.OK
    assert [w.resets_at for w in latest.windows if (w.group, w.name) == ("Gemini Models", "five_hour")] == [None]


def test_record_lone_surrogate_makes_only_that_provider_unknown(tmp_path, capsys):
    raw = fixture_bytes("gemini", "live.json")
    bad = raw.replace(b'"Gemini Models"', b'"\\ud800 Models"', 1)
    assert bad != raw

    def gemini_sensor(cfg, now):
        return gemini.parse_usage(bad, now=now, max_age_seconds=MAX_AGE)

    db = tmp_path / "q.db"
    assert cli.main(["record"], now=NOW, sensors={**ALL_OK, "gemini": gemini_sensor}, db_path=db) == 3
    with store.opened(db) as conn:
        rows = conn.execute("SELECT provider, status FROM snapshots ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("claude", "ok"), ("codex", "ok"), ("gemini", "unknown")]
    # The same fixture with its name intact records as ok.
    good = {**ALL_OK, "gemini": lambda cfg, now: gemini.parse_usage(raw, now=now, max_age_seconds=MAX_AGE)}
    assert cli.main(["record"], now=NOW, sensors=good, db_path=db) == 0


def test_record_prunes_history_by_keep_days(tmp_path, capsys):
    db = tmp_path / "q.db"
    old = NOW - timedelta(days=2)
    with store.opened(db) as conn:
        store.record(conn, [ok("codex")(None, old)], old)
    count = "SELECT COUNT(*) FROM snapshots WHERE recorded_at < ?"
    assert cli.main(["record"], now=NOW, sensors=ALL_OK, db_path=db) == 0  # default: 90 days
    with store.opened(db) as conn:
        assert conn.execute(count, (store.db_time(NOW),)).fetchone()[0] == 1
    (tmp_path / "config.toml").write_text("[web]\nkeep_days = 1\n")
    assert cli.main(["--config", "config.toml", "record"], now=NOW, sensors=ALL_OK, db_path=db) == 0
    with store.opened(db) as conn:
        assert conn.execute(count, (store.db_time(NOW),)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 6  # both runs' batches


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
    code, out = run("add", "--repo", "o/r", "--kind", "code", "--provider", "codex", "--model", "m", "--pr", "0")
    assert code == 2 and "pr must be a whole number of at least 1" in out.err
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


def test_agent_install_creates_the_state_dir_private(tmp_path):
    state = tmp_path / "state" / "quota-router"
    items = agent.agents(tmp_path / "LA", config_path=None, port=8787)
    old = os.umask(0o022)  # a fresh directory would otherwise be 0755
    try:
        agent.install(items, run=None)
    finally:
        os.umask(old)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / "logs").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "state").stat().st_mode) == 0o755  # only quota-router's own directory


def test_agent_install_keeps_an_existing_state_dir(tmp_path):
    state = tmp_path / "state" / "quota-router"
    state.mkdir(parents=True)
    (state / "quota.db").write_bytes(b"keep")
    agent.install(agent.agents(tmp_path / "LA", config_path=None, port=8787), run=None)
    assert (state / "quota.db").read_bytes() == b"keep" and (state / "logs").is_dir()


class StopServing(KeyboardInterrupt):
    pass


@pytest.fixture
def served(monkeypatch):
    """Run `quota-router web` up to serve_forever, then stop; records the app the server was given."""
    from quota_router.web import server

    seen = {}

    def serve_forever(self, poll_interval=0.5):
        seen["app"] = self.app
        raise StopServing

    monkeypatch.setattr(server.Server, "serve_forever", serve_forever)
    return seen


def test_web_writes_its_token_after_binding(tmp_path, served):
    assert cli.main(["web", "--port", "0"]) == 0
    token_file = tmp_path / "state" / "quota-router" / "web-token"
    assert token_file.read_text() == served["app"].token + "\n"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600


def test_web_that_cannot_bind_keeps_the_live_token(tmp_path, served, capsys):
    token_file = tmp_path / "state" / "quota-router" / "web-token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("live-token\n")
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        assert cli.main(["web", "--port", str(port)]) == 2
    assert token_file.read_text() == "live-token\n" and "app" not in served
    # One line naming the address, not a traceback.
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.startswith(f"quota-router: web: cannot listen on 127.0.0.1:{port}: ")
    assert "Traceback" not in err


def test_demo_web_keeps_its_token_in_memory(tmp_path, served):
    token_file = tmp_path / "state" / "quota-router" / "web-token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("live-token\n")
    assert cli.main(["web", "--demo", "--port", "0"]) == 0
    assert served["app"].demo and served["app"].token not in ("", "live-token")
    assert token_file.read_text() == "live-token\n"
    token_file.unlink()
    assert cli.main(["web", "--demo", "--port", "0"]) == 0
    assert not token_file.exists()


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
    # The same target form as the web page's (test_web.test_resets_and_free_resets).
    assert [e["target"] for e in entries] == ["free_resets/claude", "free_resets/claude"]
    assert json.loads(entries[1]["new_json"]) == {
        "provider": "claude",
        "expires_at": "2026-12-15T00:00:00Z",
        "note": "promo",
    }
    assert entries[0]["new_json"] is None
