import json
import multiprocessing
import sqlite3
import stat
from datetime import UTC, datetime, timedelta

import pytest

from quota_router import ledger, store
from quota_router.config import Price
from quota_router.model import Credits, ProviderReport, Status, Window, report_to_dict, unknown

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def report(now, used=10.0, provider="codex", credits=None, status=Status.OK):
    windows = (Window("weekly", used, now + timedelta(days=2), "src", now, group="codex", window_minutes=10080),)
    return ProviderReport(provider, status, "src", observed_at=now, windows=windows, credits=credits)


def test_creates_private_file_and_directory(tmp_path):
    path = tmp_path / "new" / "quota.db"
    with store.opened(path) as conn:
        assert store.schema_version(conn) == store.SCHEMA_VERSION == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_migration_is_idempotent_and_rejects_newer_schema(tmp_path):
    path = tmp_path / "q.db"
    store.connect(path).close()
    store.connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(store.StoreError, match="newer"):
        store.connect(path)


def test_record_round_trip(tmp_path):
    credits = Credits(True, False, "12.5")
    r = report(T0, credits=credits)
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [r, unknown("gemini", "agy", "boom")], T0)
        latest = store.latest_reports(conn, ("claude", "codex", "gemini"))
    assert "claude" not in latest
    assert report_to_dict(latest["codex"].report) == report_to_dict(r)
    assert latest["codex"].recorded_at == T0
    assert latest["gemini"].report.status is Status.UNKNOWN


def test_unreadable_snapshot_is_unknown(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0)], T0)
        conn.execute("UPDATE snapshots SET report_json = '{\"provider\": 1}'")
        latest = store.latest_reports(conn, ("codex",))
    assert latest["codex"].report.status is Status.UNKNOWN


def test_window_and_credit_points_skip_unknown(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, 5, credits=Credits(True, False, "10"))], T0)
        store.record(conn, [report(T0 + timedelta(minutes=10), 6)], T0 + timedelta(minutes=10))
        store.record(conn, [unknown("codex", "x", "y")], T0 + timedelta(minutes=20))
        points = store.window_points(conn, T0, T0 + timedelta(hours=1))
        credits = store.credit_points(conn, T0, T0 + timedelta(hours=1))
    assert [p.used_percent for p in points] == [5, 6]
    assert credits == [("codex", T0, "10")]


def test_transaction_rolls_back(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        with pytest.raises(RuntimeError), store.transaction(conn):
            store.add_audit(conn, at=T0, actor="cli", action="x", target=None, old=None, new=1)
            raise RuntimeError
        assert store.list_audit(conn, 10) == []


def _record_many(args):
    path, worker = args
    for i in range(20):
        now = T0 + timedelta(seconds=worker * 100 + i)
        with store.opened(path) as conn:
            store.record(conn, [report(now, i), report(now, i, provider="gemini")], now)
    return worker


def test_concurrent_records_do_not_corrupt(tmp_path):
    path = tmp_path / "state" / "quota.db"
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(4) as pool:
        assert sorted(pool.map(_record_many, [(path, w) for w in range(4)])) == [0, 1, 2, 3]
    with store.opened(path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 4 * 20 * 2
        assert conn.execute("SELECT COUNT(*) FROM snapshot_windows").fetchone()[0] == 4 * 20 * 2
        for row in conn.execute("SELECT report_json FROM snapshots"):
            json.loads(row[0])


def test_nearest_windows_respects_gap(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, 10)], T0)
        store.record(conn, [report(T0 + timedelta(hours=2), 30)], T0 + timedelta(hours=2))
        before = store.nearest_windows(conn, "codex", T0 + timedelta(minutes=5), before=True, max_gap_seconds=1800)
        after = store.nearest_windows(conn, "codex", T0 + timedelta(minutes=5), before=False, max_gap_seconds=1800)
    assert before[0]["used_percent"] == 10
    assert after is None


def test_migrates_a_version_1_database(tmp_path):
    path = tmp_path / "q.db"
    raw = sqlite3.connect(path)
    for statement in store.MIGRATIONS[0].split(";"):
        if statement.strip():
            raw.execute(statement)
    at = store.db_time(T0)
    for usd in (None, 0.0123):
        raw.execute(
            "INSERT INTO ledger (created_at, updated_at, repo, kind, provider, model, tokens, usd_estimate)"
            " VALUES (?, ?, 'r', 'code', 'codex', 'gpt-6.2-sol', 1000, ?)",
            (at, at, usd),
        )
    raw.execute("PRAGMA user_version = 1")
    raw.commit()
    raw.close()
    with store.opened(path) as conn:
        assert store.schema_version(conn) == 2
        # Where the price came from is unknown for old rows, so an amount that exists is kept as given.
        assert [tuple(r) for r in conn.execute("SELECT usd_estimate, usd_explicit FROM ledger ORDER BY id")] == [
            (None, 0),
            (0.0123, 1),
        ]
        unpriced, priced = (r[0] for r in conn.execute("SELECT id FROM ledger ORDER BY id"))
        prices = {"gpt-6.2-sol": Price(4.0)}
        kept = ledger.edit(conn, priced, {"model": "mystery"}, prices=prices, now=T0, actor="cli")
        assert kept["usd_estimate"] == 0.0123
        kept = ledger.edit(
            conn, priced, {"model": "gpt-6.2-sol", "tokens": 2000}, prices=prices, now=T0, actor="cli"
        )
        assert kept["usd_estimate"] == 0.0123
        # A row without an amount is still priced from [prices].
        computed = ledger.edit(conn, unpriced, {"tokens": 1_000_000}, prices=prices, now=T0, actor="cli")
        assert computed["usd_estimate"] == 4.0


def test_latest_reports_is_one_statement(tmp_path):
    """One SELECT is one SQLite snapshot: a batch committed between per-provider reads can't be half-seen."""
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, 20), report(T0, 20, provider="gemini")], T0)
        later = T0 + timedelta(minutes=10)
        store.record(conn, [report(later, 100), report(later, 100, provider="gemini")], later)
        statements = []
        conn.set_trace_callback(statements.append)
        latest = store.latest_reports(conn, ("claude", "codex", "gemini"))
        conn.set_trace_callback(None)
    assert len([s for s in statements if s.lstrip().upper().startswith("SELECT")]) == 1
    assert {p: r.report.windows[0].used_percent for p, r in latest.items()} == {"codex": 100, "gemini": 100}


def test_stored_json_uses_the_strict_decoder(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, credits=Credits(True, False, "5"))], T0)
        assert store.latest_reports(conn, ("codex",))["codex"].report.status is Status.OK
        assert store.credit_points(conn, T0, T0) == [("codex", T0, "5")]
        conn.execute(
            "UPDATE snapshots SET report_json = substr(report_json, 1, length(report_json) - 1)"
            ' || \', "provider": "codex"}\', credits_json = \'{"balance": "5", "balance": "6"}\''
        )
        assert store.latest_reports(conn, ("codex",))["codex"].report.status is Status.UNKNOWN
        assert store.credit_points(conn, T0, T0) == []
