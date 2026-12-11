import json
from datetime import UTC, datetime, timedelta

import pytest

from quota_router import ledger, store
from quota_router.config import Price
from quota_router.model import ProviderReport, Status, Window

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
PRICES = {"gpt-6.2-sol": Price(4.0), "opus": Price(20.0)}


@pytest.fixture
def conn(tmp_path):
    with store.opened(tmp_path / "q.db") as c:
        yield c


def entry(**kw):
    base = {"repo": "o/r", "pr": 7, "kind": "code", "provider": "codex", "model": "gpt-6.2-sol", "tokens": 500_000}
    return {**base, **kw}


def test_add_prices_from_table(conn):
    e = ledger.add(conn, entry(), prices=PRICES, now=T0, actor="cli")
    assert e["usd_estimate"] == 2.0 and e["id"] == 1 and e["created_at"] == "2026-12-10T12:00:00Z"
    assert e["quota_delta"] is None
    explicit = ledger.add(conn, entry(usd_estimate=9.5), prices=PRICES, now=T0, actor="cli")
    assert explicit["usd_estimate"] == 9.5
    unpriced = ledger.add(conn, entry(model="mystery"), prices=PRICES, now=T0, actor="cli")
    assert unpriced["usd_estimate"] is None


@pytest.mark.parametrize(
    ("fields", "needle"),
    [
        ({"kind": "lunch"}, "kind"),
        ({"verdict": "maybe"}, "verdict"),
        ({"tokens": -1}, "tokens"),
        ({"tokens": True}, "tokens"),
        ({"provider": "openai"}, "provider"),
        ({"started_at": "2026-12-10T12:00:00"}, "UTC offset"),
        ({"started_at": "yesterday"}, "ISO 8601"),
        ({"usd_estimate": float("inf")}, "usd_estimate"),
        ({"bogus": 1}, "unknown field"),
        ({"repo": ""}, "repo"),
        ({"started_at": "2026-12-10T12:00:00Z", "ended_at": "2026-12-10T11:00:00Z"}, "before started_at"),
    ],
)
def test_add_validation(conn, fields, needle):
    with pytest.raises(ledger.LedgerError, match=needle):
        ledger.add(conn, entry(**fields), prices=PRICES, now=T0, actor="web")


@pytest.mark.parametrize("name", ["pr", "issue"])
def test_pr_and_issue_start_at_one(conn, name):
    with pytest.raises(ledger.LedgerError, match=f"{name} must be a whole number of at least 1"):
        ledger.add(conn, entry(**{name: 0}), prices=PRICES, now=T0, actor="web")
    e = ledger.add(conn, entry(**{name: 1}), prices=PRICES, now=T0, actor="web")
    assert e[name] == 1
    with pytest.raises(ledger.LedgerError, match=f"{name} must be a whole number of at least 1"):
        ledger.edit(conn, e["id"], {name: 0}, prices=PRICES, now=T0, actor="web")
    # Other counts still start at 0.
    assert ledger.add(conn, entry(tokens=0, blockers=0, round=0), prices=PRICES, now=T0, actor="web")["round"] == 0


def test_add_requires_fields(conn):
    with pytest.raises(ledger.LedgerError, match="model is required"):
        ledger.add(conn, {"repo": "o/r", "kind": "code", "provider": "codex"}, prices=PRICES, now=T0, actor="web")


def test_edit_delete_and_audit(conn):
    e = ledger.add(conn, entry(), prices=PRICES, now=T0, actor="cli")
    later = T0 + timedelta(minutes=5)
    edited = ledger.edit(
        conn, e["id"], {"tokens": 1_000_000, "note": "fixed"}, prices=PRICES, now=later, actor="web"
    )
    assert (
        edited["usd_estimate"] == 4.0
        and edited["note"] == "fixed"
        and edited["updated_at"] == "2026-12-10T12:05:00Z"
    )
    cleared = ledger.edit(conn, e["id"], {"note": None}, prices=PRICES, now=later, actor="web")
    assert cleared["note"] is None
    with pytest.raises(ledger.LedgerError, match="nothing"):
        ledger.edit(conn, e["id"], {}, prices=PRICES, now=later, actor="web")
    with pytest.raises(ledger.LedgerError, match="repo is required"):
        ledger.edit(conn, e["id"], {"repo": None}, prices=PRICES, now=later, actor="web")
    ledger.delete(conn, e["id"], now=later, actor="web")
    assert ledger.entries(conn) == []
    with pytest.raises(LookupError):
        ledger.get(conn, e["id"])
    with pytest.raises(LookupError):
        ledger.edit(conn, 99, {"note": "x"}, prices=PRICES, now=later, actor="web")
    audit = store.list_audit(conn, 10)
    assert [a["action"] for a in audit] == ["ledger.delete", "ledger.edit", "ledger.edit", "ledger.add"]
    assert [a["actor"] for a in audit] == ["web", "web", "web", "cli"]
    assert audit[0]["target"] == "ledger/1" and audit[0]["new_json"] is None
    assert json.loads(audit[0]["old_json"])["note"] is None
    assert json.loads(audit[2]["old_json"])["tokens"] == 500_000
    assert json.loads(audit[2]["new_json"])["tokens"] == 1_000_000


def test_entries_filter_and_order(conn):
    ledger.add(conn, entry(started_at="2026-12-10T10:00:00Z"), prices=PRICES, now=T0, actor="cli")
    ledger.add(conn, entry(pr=8, started_at="2026-12-10T11:00:00Z"), prices=PRICES, now=T0, actor="cli")
    ledger.add(conn, entry(repo="o/other"), prices=PRICES, now=T0, actor="cli")
    assert [e["pr"] for e in ledger.entries(conn, repo="o/r")] == [8, 7]
    assert [e["pr"] for e in ledger.entries(conn, pr=7)] == [7, 7]
    assert len(ledger.entries(conn, limit=1)) == 1


def test_quota_delta_from_nearest_snapshots(conn):
    def snap(at, used5, usedw):
        windows = (
            Window("five_hour", used5, at + timedelta(hours=2), "s", at, group="codex"),
            Window("weekly", usedw, at + timedelta(days=2), "s", at, group="codex"),
        )
        store.record(conn, [ProviderReport("codex", Status.OK, "s", observed_at=at, windows=windows)], at)

    snap(T0 - timedelta(minutes=5), 10, 50)
    snap(T0 + timedelta(minutes=65), 30, 52)
    e = ledger.add(
        conn,
        entry(started_at="2026-12-10T12:00:00Z", ended_at="2026-12-10T13:00:00Z"),
        prices=PRICES,
        now=T0,
        actor="cli",
    )
    assert e["quota_delta"] == [
        {"provider": "codex", "group": "codex", "window": "five_hour", "before": 10, "after": 30},
        {"provider": "codex", "group": "codex", "window": "weekly", "before": 50, "after": 52},
    ]
    far = ledger.add(
        conn,
        entry(started_at="2026-12-10T08:00:00Z", ended_at="2026-12-10T09:00:00Z"),
        prices=PRICES,
        now=T0,
        actor="cli",
    )
    assert far["quota_delta"] is None  # no snapshot within 30 minutes


def test_quota_delta_uses_the_jobs_full_precision_times(conn):
    def snap(at, used):
        w = Window("weekly", used, T0 + timedelta(days=2), "s", at, group="codex")
        store.record(conn, [ProviderReport("codex", Status.OK, "s", observed_at=at, windows=(w,))], at)

    half = timedelta(milliseconds=500)
    snap(T0 - timedelta(minutes=1), 9)
    snap(T0 + half, 10)  # after 12:00:00 but before the job's 12:00:00.7 start
    snap(T0 + timedelta(hours=1) + half, 20)  # after 13:00:00 but before the job's 13:00:00.9 end
    e = ledger.add(
        conn,
        entry(started_at="2026-12-10T12:00:00.700Z", ended_at="2026-12-10T13:00:00.900Z"),
        prices=PRICES,
        now=T0,
        actor="cli",
    )
    # The 13:00:00.5 reading is before the end, and nothing follows it yet. Truncated to whole seconds, the
    # job would run 12:00:00-13:00:00 and read 9 -> 20 instead.
    assert e["started_at"] == "2026-12-10T12:00:00Z"  # shown rounded
    assert e["quota_delta"] is None
    snap(T0 + timedelta(hours=1, seconds=5), 21)
    # Before: the 12:00:00.5 reading (10) is at or before the 12:00:00.7 start, and nearer than 11:59 (9).
    assert ledger.get(conn, e["id"])["quota_delta"] == [
        {"provider": "codex", "group": "codex", "window": "weekly", "before": 10, "after": 21}
    ]
    listed = ledger.entries(conn)[0]["quota_delta"]
    edited = ledger.edit(conn, e["id"], {"note": "x"}, prices=PRICES, now=T0, actor="cli")["quota_delta"]
    assert listed == edited == ledger.get(conn, e["id"])["quota_delta"]


def test_job_times_at_the_ends_of_the_time_range_stay_readable(conn):
    """Times at the edges of the ISO range were always accepted; their 30-minute search must not overflow."""
    w = Window("weekly", 4, T0 + timedelta(days=2), "s", T0, group="codex")
    store.record(conn, [ProviderReport("codex", Status.OK, "s", observed_at=T0, windows=(w,))], T0)
    e = ledger.add(
        conn,
        entry(started_at="2026-12-10T12:00:00Z", ended_at="9999-12-31T23:59:59Z"),
        prices=PRICES,
        now=T0,
        actor="cli",
    )
    assert e["ended_at"] == "9999-12-31T23:59:59Z" and e["quota_delta"] is None
    assert ledger.get(conn, e["id"])["quota_delta"] is None
    early = entry(started_at="0001-01-01T00:10:00Z", ended_at="0001-01-01T00:20:00Z")
    assert ledger.add(conn, early, prices=PRICES, now=T0, actor="cli")["quota_delta"] is None
    assert len(ledger.entries(conn)) == 2


def test_rollup(conn):
    add = lambda **kw: ledger.add(conn, entry(**kw), prices=PRICES, now=T0, actor="cli")  # noqa: E731
    add(round=1, started_at="2026-12-10T10:00:00Z", ended_at="2026-12-10T11:00:00Z")  # $2 coder
    add(kind="review", model="opus", round=1, tokens=100_000, blockers=2, verdict="request_changes")  # $2
    add(kind="fix", round=2, tokens=250_000, ended_at="2026-12-10T13:00:00Z", started_at="2026-12-10T12:30:00Z")
    add(kind="review", model="opus", round=2, tokens=50_000, blockers=0, verdict="approve")  # $1
    add(pr=9, tokens=None)
    add(pr=None)  # not in the rollup
    gone = add(pr=9, tokens=1_000_000)
    ledger.delete(conn, gone["id"], now=T0, actor="cli")
    prs = ledger.rollup(conn, repo="o/r")
    assert [p["pr"] for p in prs] == [7, 9]
    p7 = prs[0]
    assert p7 == {
        "repo": "o/r",
        "pr": 7,
        "rounds": 2,
        "jobs": 4,
        "tokens": 900_000,
        "usd_estimate": 6.0,
        "coder_usd": 3.0,
        "review_usd": 3.0,
        "blockers": 2,
        "usd_per_blocker": 1.5,  # review $3 / 2 blockers
        "models": ["gpt-6.2-sol", "opus"],
        "first_at": "2026-12-10T10:00:00Z",
        "last_at": "2026-12-10T13:00:00Z",
    }
    p9 = prs[1]
    assert p9["tokens"] is None and p9["usd_estimate"] is None and p9["usd_per_blocker"] is None


def test_unpriced_model_clears_a_computed_estimate_only(conn):
    computed = ledger.add(conn, entry(), prices=PRICES, now=T0, actor="cli")
    given = ledger.add(conn, entry(usd_estimate=7.5), prices=PRICES, now=T0, actor="cli")
    assert computed["usd_estimate"] == 2.0 and "usd_explicit" not in computed
    # A computed estimate follows the model: cleared for an unpriced model, recomputed for a priced one.
    assert (
        ledger.edit(conn, computed["id"], {"model": "mystery"}, prices=PRICES, now=T0, actor="web")["usd_estimate"]
        is None
    )
    assert (
        ledger.edit(conn, computed["id"], {"model": "opus"}, prices=PRICES, now=T0, actor="web")["usd_estimate"]
        == 10.0
    )
    # A given estimate is kept through model and token changes.
    kept = ledger.edit(conn, given["id"], {"model": "mystery", "tokens": 1}, prices=PRICES, now=T0, actor="web")
    assert kept["usd_estimate"] == 7.5
    # Clearing it goes back to the computed price (none for an unpriced model; then recomputed once priced).
    assert (
        ledger.edit(conn, given["id"], {"usd_estimate": None}, prices=PRICES, now=T0, actor="web")["usd_estimate"]
        is None
    )
    back = ledger.edit(
        conn, given["id"], {"model": "gpt-6.2-sol", "tokens": 1_000_000}, prices=PRICES, now=T0, actor="web"
    )
    assert back["usd_estimate"] == 4.0
