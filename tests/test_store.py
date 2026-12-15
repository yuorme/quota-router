import json
import multiprocessing
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from quota_router import ledger, store
from quota_router.config import Price
from quota_router.model import Credits, ProviderReport, Status, Window, report_to_dict, unknown

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def report(now, used=10.0, provider="codex", credits=None, status=Status.OK):
    windows = (Window("weekly", used, now + timedelta(days=2), "src", now, group="codex", window_minutes=10080),)
    return ProviderReport(provider, status, "src", observed_at=now, windows=windows, credits=credits)


def test_db_time_is_fixed_width_on_every_platform():
    # glibc's strftime("%Y") gives "1" for year 1, which fromisoformat then rejects.
    first = datetime(1, 1, 1, tzinfo=UTC)
    assert store.db_time(first).startswith("0001-")
    assert store.db_time(first) == "0001-01-01T00:00:00.000000Z"
    assert store.db_time(T0) == "2026-12-10T12:00:00.000000Z"
    top = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
    assert store.db_time(top) == store.DB_TIME_CEILING
    for dt in (first, T0, top):
        assert store.parse_db_time(store.db_time(dt)) == dt


def test_creates_private_file_and_directory(tmp_path):
    path = tmp_path / "new" / "quota.db"
    with store.opened(path) as conn:
        assert store.schema_version(conn) == store.SCHEMA_VERSION == 3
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


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-0.01", "100.000000000000001"])
def test_invalid_decimal_snapshot_is_unknown(tmp_path, value):
    doc = report_to_dict(report(T0))
    doc["windows"][0]["used_percent"] = value
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0)], T0)
        with store.transaction(conn):
            conn.execute("UPDATE snapshots SET report_json = ?", (json.dumps(doc),))
        latest = store.latest_reports(conn, ("codex",))
    assert latest["codex"].report.status is Status.UNKNOWN


def test_numeric_snapshot_preserves_literal_percentage(tmp_path):
    # Older snapshots used JSON numbers. Keep all digits present in the original recording.
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, 10.5)], T0)
        with store.transaction(conn):
            conn.execute("UPDATE snapshots SET report_json = replace(report_json, '10.5', '10.4999999999999999')")
        saved = store.latest_reports(conn, ("codex",))["codex"].report
    assert saved.windows[0].usage == Decimal("10.4999999999999999")
    json.dumps(report_to_dict(saved))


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
        assert store.schema_version(conn) == store.SCHEMA_VERSION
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


def test_record_prunes_snapshots_older_than_keep_days(tmp_path):
    days = lambda n: T0 + timedelta(days=n)  # noqa: E731
    with store.opened(tmp_path / "q.db") as conn:
        for n in (0, 50):
            store.record(conn, [report(days(n), n)], days(n))
        store.record(conn, [report(days(100), 100)], days(100))  # no keep_days: nothing is pruned
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 3
        store.record(conn, [report(days(101), 101)], days(101), keep_days=90)
        kept = [r[0] for r in conn.execute("SELECT used_percent FROM snapshot_windows ORDER BY rowid")]
        # Day 0 is more than 90 days before day 101; its windows go with it (ON DELETE CASCADE).
        assert kept == [50, 100, 101]
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 3
        # The cutoff is exclusive: a snapshot exactly keep_days old stays.
        store.record(conn, [report(days(140), 140)], days(140), keep_days=90)
        assert [r[0] for r in conn.execute("SELECT used_percent FROM snapshot_windows ORDER BY rowid")] == [
            50,
            100,
            101,
            140,
        ]
        # A tiny retention still keeps the batch just recorded.
        store.record(conn, [report(days(142), 142)], days(142), keep_days=1)
        assert [r[0] for r in conn.execute("SELECT used_percent FROM snapshot_windows")] == [142]


def _plan(conn, statement: str) -> str:
    return " | ".join(r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN {statement}"))


def test_latest_reports_steps_down_the_index_instead_of_scanning(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        for i in range(5):
            at = T0 + timedelta(minutes=i)
            store.record(conn, [report(at, i), report(at, i, provider="gemini")], at)
        statements = []
        conn.set_trace_callback(statements.append)
        latest = store.latest_reports(conn, ("codex", "gemini", "claude"))
        conn.set_trace_callback(None)
        (select,) = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        plan = _plan(conn, select)
    assert {p: r.report.windows[0].used_percent for p, r in latest.items()} == {"codex": 4, "gemini": 4}
    assert "SCAN snapshots" not in plan and "TEMP B-TREE" not in plan, plan
    assert plan.count("USING INDEX snapshots_provider_recorded") == 3, plan


def test_latest_reports_with_no_providers(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0)], T0)
        assert store.latest_reports(conn, ()) == {}


def test_nearest_windows_match_each_window_on_its_own_time(tmp_path):
    """Claude-style readings: each window has its own observation time, and the snapshot's is the oldest."""

    def snap(recorded, five_at, five, week_at, week):
        windows = (
            Window("five_hour", five, T0 + timedelta(hours=3), "s", five_at),
            Window("seven_day", week, T0 + timedelta(days=3), "s", week_at),
        )
        r = ProviderReport("claude", Status.OK, "s", observed_at=min(five_at, week_at), windows=windows)
        store.record(conn, [r], recorded)

    with store.opened(tmp_path / "q.db") as conn:
        m = lambda n: T0 + timedelta(minutes=n)  # noqa: E731
        snap(m(-20), m(-20), 10, m(-20), 40)
        # Newer five-hour reading, but an older seven-day one, so the snapshot's own time is older than the
        # first snapshot's: matching on it would pick the first snapshot's five-hour reading (10).
        snap(m(-1), m(-1), 12, m(-25), 39)
        before = store.nearest_windows(conn, "claude", T0, before=True, max_gap_seconds=1800)
        assert [(w["name"], w["used_percent"]) for w in before] == [("five_hour", 12), ("seven_day", 40)]
        # A window with no reading inside the gap is left out; none at all is None.
        before = store.nearest_windows(conn, "claude", T0, before=True, max_gap_seconds=600)
        assert [(w["name"], w["used_percent"]) for w in before] == [("five_hour", 12)]
        assert store.nearest_windows(conn, "claude", T0, before=False, max_gap_seconds=1800) is None


def test_nearest_windows_compare_at_full_precision(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        at = T0 + timedelta(milliseconds=500)
        store.record(conn, [report(at, 7)], at)
        early, late = T0 + timedelta(milliseconds=400), T0 + timedelta(milliseconds=600)

        def near(t, before):
            return store.nearest_windows(conn, "codex", t, before=before, max_gap_seconds=60)

        assert near(early, True) is None and near(late, False) is None
        assert near(late, True)[0]["used_percent"] == near(early, False)[0]["used_percent"] == 7


def test_nearest_windows_walk_the_window_time_index(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, 5)], T0)
        statements = []
        conn.set_trace_callback(statements.append)
        store.nearest_windows(conn, "codex", T0, before=True, max_gap_seconds=1800)
        conn.set_trace_callback(None)
        (select,) = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        plan = _plan(conn, select)
    # The window-time range drives the loop; each snapshot is found by id. No scan of the provider's history.
    assert "SCAN" not in plan, plan
    assert "USING INDEX snapshot_windows_observed (observed_at>? AND observed_at<?)" in plan, plan
    assert "USING INTEGER PRIMARY KEY" in plan and "snapshots_provider" not in plan, plan


def _steps(conn, fn) -> int:
    """SQLite virtual machine steps taken by fn(): a measure of work that doesn't depend on timing."""
    count = [0]

    def tick():
        count[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        fn()
    finally:
        conn.set_progress_handler(None, 1)
    return count[0]


def test_nearest_windows_cost_does_not_grow_with_history(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:

        def history(days_back: int, count: int) -> None:
            start = T0 - timedelta(days=days_back)
            store.record(conn, [report(start + timedelta(minutes=10 * i), 1) for i in range(count)], start)

        def lookup():
            found = store.nearest_windows(conn, "codex", T0, before=True, max_gap_seconds=1800)
            assert found[0]["used_percent"] == 5

        store.record(conn, [report(T0, 5)], T0)
        history(40, 2000)
        lookup()  # compile and cache the statement first
        small = _steps(conn, lookup)
        history(80, 4000)  # three times the history, all outside the searched interval
        lookup()
        big = _steps(conn, lookup)
        # A scan of the provider's history would cost thousands of steps more; allow only page-level noise.
        assert small < 200 and big <= small + 20, (small, big)


def test_nearest_windows_saturate_at_the_representable_times(tmp_path):
    with store.opened(tmp_path / "q.db") as conn:
        store.record(conn, [report(T0, 5)], T0)
        far = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
        assert store.nearest_windows(conn, "codex", far, before=False, max_gap_seconds=1800) is None
        assert store.nearest_windows(conn, "codex", far, before=True, max_gap_seconds=1800) is None
        first = datetime(1, 1, 1, 0, 10, tzinfo=UTC)
        assert store.nearest_windows(conn, "codex", first, before=True, max_gap_seconds=1800) is None
        # A gap that itself runs past the range still finds the readings inside it.
        found = store.nearest_windows(conn, "codex", far, before=True, max_gap_seconds=10**12)
        assert found[0]["used_percent"] == 5


def test_latest_window_keys_come_from_the_latest_snapshot(tmp_path):
    def two(at):
        windows = (
            Window("five_hour", 1, at + timedelta(hours=2), "s", at, group="codex"),
            Window("weekly", 2, at + timedelta(days=2), "s", at, group="codex"),
        )
        return ProviderReport("codex", Status.OK, "s", observed_at=at, windows=windows)

    both = frozenset({("codex", "five_hour"), ("codex", "weekly")})
    with store.opened(tmp_path / "q.db") as conn:
        assert store.latest_window_keys(conn, ("codex",)) == {}
        store.record(conn, [two(T0), report(T0, provider="gemini")], T0)
        assert store.latest_window_keys(conn, ("codex", "gemini", "claude")) == {
            "codex": both,
            "gemini": frozenset({("codex", "weekly")}),  # report() names its group "codex"
        }
        # A later credits-only report (no windows) is the latest: nothing is present.
        later = T0 + timedelta(minutes=10)
        credits_only = ProviderReport(
            "codex", Status.OK, "s", observed_at=later, credits=Credits(True, False, "5")
        )
        store.record(conn, [credits_only], later)
        assert store.latest_window_keys(conn, ("codex",)) == {"codex": frozenset()}
        # Same recorded_at: the higher id is the latest, whatever its status.
        store.record(conn, [two(later)], later)
        assert store.latest_window_keys(conn, ("codex",)) == {"codex": both}
        store.record(conn, [unknown("codex", "x", "y")], later)
        assert store.latest_window_keys(conn, ("codex",)) == {"codex": frozenset()}
        assert store.latest_window_keys(conn, ()) == {}


def test_read_view_reads_one_snapshot(tmp_path):
    path = tmp_path / "q.db"
    with store.opened(path) as conn, store.opened(path) as writer:
        store.record(conn, [report(T0, 5)], T0)
        later = T0 + timedelta(minutes=10)
        selects: list[str] = []

        def commit_before_the_second_read(statement: str) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)
                if len(selects) == 2:
                    store.record(writer, [unknown("codex", "x", "y")], later)

        conn.set_trace_callback(commit_before_the_second_read)
        with store.read_view(conn):
            points = store.window_points(conn, T0, later)
            keys = store.latest_window_keys(conn, ("codex",))
        conn.set_trace_callback(None)
        assert len(selects) == 2
        # The second read still sees the snapshot of the first: the codex window is the latest one.
        assert [p.used_percent for p in points] == [5] and keys == {"codex": frozenset({("codex", "weekly")})}
        assert store.latest_window_keys(conn, ("codex",)) == {"codex": frozenset()}  # visible afterwards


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
