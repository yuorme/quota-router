"""History store: $XDG_STATE_HOME/quota-router/quota.db (SQLite, WAL), written by `quota-router record`.

Each `record` saves every provider's reading as one `snapshots` row (the full status object in `report_json`,
so `/api/status` can rebuild it) and one `snapshot_windows` row per window (for history queries). The ledger and
the audit trail live in the same file.

`record` can prune snapshots older than `[web] keep_days` (default 90) in the same transaction.

Every write runs in a `BEGIN IMMEDIATE` transaction with a busy timeout, so concurrent `record` runs, the web
server and the ledger CLI serialize instead of failing or corrupting the file. Migrations are forward-only and
run inside the same kind of transaction, re-reading the schema version once the write lock is held. The
database file and its directory are created with modes 0600 and 0700. First-time setup (WAL mode and
migrations) runs under an exclusive lock on the sibling `quota.db.lock`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ._lock import locked
from .config import default_state_dir
from .model import Credits, ProviderReport, Status, Window, report_to_dict, unknown
from .sensors._validate import loads

DB_FILE = "quota.db"
BUSY_TIMEOUT_MS = 30_000

MIGRATIONS: tuple[str, ...] = (
    # 1: snapshots, windows, ledger, audit.
    """
    CREATE TABLE snapshots (
        id INTEGER PRIMARY KEY,
        observed_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        provider TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ok', 'stale', 'unknown')),
        reason TEXT,
        source TEXT NOT NULL,
        credits_json TEXT,
        details_json TEXT,
        report_json TEXT NOT NULL
    );
    CREATE INDEX snapshots_provider_observed ON snapshots (provider, observed_at);
    CREATE INDEX snapshots_provider_recorded ON snapshots (provider, recorded_at);
    CREATE TABLE snapshot_windows (
        snapshot_id INTEGER NOT NULL REFERENCES snapshots (id) ON DELETE CASCADE,
        grp TEXT,
        name TEXT NOT NULL,
        used_percent REAL NOT NULL,
        resets_at TEXT,
        observed_at TEXT NOT NULL
    );
    CREATE INDEX snapshot_windows_snapshot ON snapshot_windows (snapshot_id);
    CREATE TABLE ledger (
        id INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        repo TEXT NOT NULL,
        pr INTEGER,
        issue INTEGER,
        kind TEXT NOT NULL CHECK (kind IN ('code', 'fix', 'review', 'plan', 'data', 'other')),
        round INTEGER,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        effort TEXT,
        tokens INTEGER,
        started_at TEXT,
        ended_at TEXT,
        usd_estimate REAL,
        verdict TEXT CHECK (verdict IS NULL OR verdict IN ('approve', 'request_changes')),
        blockers INTEGER,
        note TEXT,
        deleted INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX ledger_repo_pr ON ledger (repo, pr);
    CREATE TABLE audit (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        actor TEXT NOT NULL CHECK (actor IN ('web', 'cli')),
        action TEXT NOT NULL,
        target TEXT,
        old_json TEXT,
        new_json TEXT
    );
    """,
    # 2: whether a ledger entry's usd_estimate was given (kept) or computed from [prices] (recomputed on edit).
    # Older rows don't say where their amount came from, so an existing amount is kept as given.
    """
    ALTER TABLE ledger ADD COLUMN usd_explicit INTEGER NOT NULL DEFAULT 0;
    UPDATE ledger SET usd_explicit = 1 WHERE usd_estimate IS NOT NULL;
    """,
    # 3: retention prunes by recorded_at; history and the ledger's per-window lookup search window times.
    """
    CREATE INDEX snapshots_recorded ON snapshots (recorded_at);
    CREATE INDEX snapshot_windows_observed ON snapshot_windows (observed_at);
    """,
)
SCHEMA_VERSION = len(MIGRATIONS)


class StoreError(RuntimeError):
    pass


def default_db_path() -> Path:
    return default_state_dir() / DB_FILE


def db_time(dt: datetime) -> str:
    """Fixed-width UTC text, so string order is time order in SQL comparisons."""
    # isoformat always pads the year to four digits; strftime("%Y") doesn't under glibc (year 1 is "1").
    return dt.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


# Bounds for a search interval that runs past datetime's range: every stored time sorts inside them.
DB_TIME_FLOOR = ""
DB_TIME_CEILING = "9999-12-31T23:59:59.999999Z"


def _shifted(at: datetime, seconds: float) -> str:
    """db_time(at + seconds), saturated at the representable range."""
    try:
        return db_time(at + timedelta(seconds=seconds))
    except OverflowError:
        return DB_TIME_CEILING if seconds > 0 else DB_TIME_FLOOR


def parse_db_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


def _private_file(path: Path) -> None:
    """Create the directory (0700) and the database file (0600) before SQLite opens it; its -wal and -shm
    files take the database file's mode."""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.close(fd)


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open (creating if needed) and migrate the store. Autocommit mode: writes go through `transaction`."""
    path = (path or default_db_path()).expanduser()
    _private_file(path)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        # Switching to WAL returns "database is locked" without waiting when another connection is setting up
        # at the same moment, so first-time setup is serialized by a file lock. WAL mode persists in the file.
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal" or schema_version(conn) != SCHEMA_VERSION:
            with locked(path):
                conn.execute("PRAGMA journal_mode = WAL")
                _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def opened(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, rolled back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


@contextmanager
def read_view(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A read transaction: every statement inside sees the same database snapshot (WAL readers don't block
    writers, and a batch committed meanwhile stays invisible until the view ends)."""
    conn.execute("BEGIN DEFERRED")
    try:
        yield conn
    finally:
        conn.execute("ROLLBACK")


def _migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current == SCHEMA_VERSION:
        return
    with transaction(conn):
        current = conn.execute("PRAGMA user_version").fetchone()[0]  # re-read under the write lock
        if current > SCHEMA_VERSION:
            raise StoreError(
                f"database schema version {current} is newer than this quota-router ({SCHEMA_VERSION})"
            )
        for version in range(current, SCHEMA_VERSION):
            for statement in MIGRATIONS[version].split(";"):
                if statement.strip():
                    conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


# --- snapshots -------------------------------------------------------------------------------------------


def record(
    conn: sqlite3.Connection, reports: list[ProviderReport], recorded_at: datetime, *, keep_days: int | None = None
) -> list[int]:
    """Save one collection (every report) in one transaction. Returns the snapshot ids. With `keep_days`, the
    same transaction deletes snapshots (and their windows) recorded more than that many days before
    `recorded_at`; the rows just saved are always kept."""
    ids = []
    with transaction(conn):
        if keep_days is not None:
            cutoff = recorded_at - timedelta(days=keep_days)
            conn.execute("DELETE FROM snapshots WHERE recorded_at < ?", (db_time(cutoff),))
        for r in reports:
            doc = report_to_dict(r)
            # The dashboard replans from this private snapshot. Keep the exact decimal there,
            # while the chart table and the public status document retain numeric percentages.
            for saved, window in zip(doc["windows"], r.windows, strict=True):
                if window.exact_percent is not None:
                    saved["used_percent"] = str(window.exact_percent)
            cur = conn.execute(
                "INSERT INTO snapshots (observed_at, recorded_at, provider, status, reason, source, credits_json,"
                " details_json, report_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    db_time(r.observed_at or recorded_at),
                    db_time(recorded_at),
                    r.provider,
                    str(r.status),
                    r.reason,
                    r.source,
                    None if doc["credits"] is None else json.dumps(doc["credits"]),
                    json.dumps(doc["details"]) if doc["details"] else None,
                    json.dumps(doc),
                ),
            )
            ids.append(cur.lastrowid)
            conn.executemany(
                "INSERT INTO snapshot_windows (snapshot_id, grp, name, used_percent, resets_at, observed_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        cur.lastrowid,
                        w.group,
                        w.name,
                        w.used_percent,
                        None if w.resets_at is None else db_time(w.resets_at),
                        db_time(w.observed_at),
                    )
                    for w in r.windows
                ],
            )
    return ids


def _time(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("time must be a string")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("time has no offset")
    return dt.astimezone(UTC)


def _stored_percent(value: object) -> Decimal | None:
    if not isinstance(value, str | Decimal):  # integer or already-decoded float
        return None
    try:
        used = value if isinstance(value, Decimal) else Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid stored percentage") from None
    if not used.is_finite() or not 0 <= used <= 100:
        raise ValueError("invalid stored percentage")
    return used


def report_from_dict(doc: dict) -> ProviderReport:
    """Rebuild a report saved by `record` (our own report_to_dict output). Raises on any malformed field."""
    windows = tuple(
        Window(
            name=str(w["name"]),
            used_percent=float(w["used_percent"]),
            exact_percent=_stored_percent(w["used_percent"]),
            resets_at=_time(w["resets_at"]),
            source=str(w["source"]),
            observed_at=_time(w["observed_at"]),
            group=w["group"],
            window_minutes=w["window_minutes"],
        )
        for w in doc["windows"]
    )
    credits = doc["credits"]
    return ProviderReport(
        provider=str(doc["provider"]),
        status=Status(doc["status"]),
        source=str(doc["source"]),
        reason=doc["reason"],
        observed_at=_time(doc["observed_at"]),
        windows=windows,
        credits=None
        if credits is None
        else Credits(bool(credits["has_credits"]), bool(credits["unlimited"]), credits["balance"]),
        details=dict(doc["details"]),
    )


@dataclass(frozen=True)
class Recorded:
    report: ProviderReport
    recorded_at: datetime


def latest_reports(conn: sqlite3.Connection, providers: tuple[str, ...]) -> dict[str, Recorded]:
    """Each provider's most recently recorded report, as recorded (callers re-finalize it against now).
    An unreadable row becomes an `unknown` report rather than an error."""
    if not providers:
        return {}
    # One statement, so one SQLite snapshot: a `record` batch committed meanwhile can't be half-seen. Each
    # provider's newest row is one step down the (provider, recorded_at) index, never a scan of the table.
    one = (
        "SELECT * FROM (SELECT provider, report_json, recorded_at FROM snapshots WHERE provider = ?"
        " ORDER BY recorded_at DESC, id DESC LIMIT 1)"
    )
    rows = conn.execute(" UNION ALL ".join([one] * len(providers)), providers).fetchall()
    out = {}
    for row in rows:
        provider = row["provider"]
        try:
            report = report_from_dict(loads(row["report_json"], decimal_floats=True))
        except ValueError, KeyError, TypeError, AttributeError:
            report = unknown(provider, "store", "recorded snapshot is unreadable")
        out[provider] = Recorded(report, parse_db_time(row["recorded_at"]))
    return out


@dataclass(frozen=True)
class Point:
    provider: str
    group: str | None
    window: str
    at: datetime
    used_percent: float
    resets_at: datetime | None


def latest_window_keys(
    conn: sqlite3.Connection, providers: tuple[str, ...]
) -> dict[str, frozenset[tuple[str | None, str]]]:
    """The (group, name) of every window in each provider's latest snapshot, by (recorded_at, id), whatever its
    status: an unknown or credits-only latest report has none. Providers never recorded are absent."""
    if not providers:
        return {}
    one = (
        "SELECT * FROM (SELECT id, provider FROM snapshots WHERE provider = ?"
        " ORDER BY recorded_at DESC, id DESC LIMIT 1)"
    )
    rows = conn.execute(
        f"SELECT l.provider, w.grp, w.name FROM ({' UNION ALL '.join([one] * len(providers))}) AS l"
        " LEFT JOIN snapshot_windows w ON w.snapshot_id = l.id",
        providers,
    ).fetchall()
    keys: dict[str, set[tuple[str | None, str]]] = {}
    for r in rows:
        found = keys.setdefault(r["provider"], set())
        if r["name"] is not None:
            found.add((r["grp"], r["name"]))
    return {p: frozenset(k) for p, k in keys.items()}


def window_points(conn: sqlite3.Connection, since: datetime, until: datetime) -> list[Point]:
    """Every recorded window reading (from non-unknown snapshots) observed in [since, until], oldest first."""
    rows = conn.execute(
        "SELECT s.provider, w.grp, w.name, w.observed_at, w.used_percent, w.resets_at"
        " FROM snapshot_windows w JOIN snapshots s ON s.id = w.snapshot_id"
        " WHERE s.status != 'unknown' AND w.observed_at >= ? AND w.observed_at <= ?"
        " ORDER BY w.observed_at, s.id",
        (db_time(since), db_time(until)),
    ).fetchall()
    return [
        Point(
            r["provider"],
            r["grp"],
            r["name"],
            parse_db_time(r["observed_at"]),
            r["used_percent"],
            parse_db_time(r["resets_at"]),
        )
        for r in rows
    ]


def credit_points(conn: sqlite3.Connection, since: datetime, until: datetime) -> list[tuple[str, datetime, str]]:
    """(provider, observed_at, balance string) for every recorded credit balance in [since, until]."""
    rows = conn.execute(
        "SELECT provider, observed_at, credits_json FROM snapshots WHERE credits_json IS NOT NULL"
        " AND status != 'unknown' AND observed_at >= ? AND observed_at <= ? ORDER BY observed_at, id",
        (db_time(since), db_time(until)),
    ).fetchall()
    out = []
    for r in rows:
        try:
            balance = loads(r["credits_json"]).get("balance")
        except ValueError, AttributeError:
            continue
        if isinstance(balance, str):
            out.append((r["provider"], parse_db_time(r["observed_at"]), balance))
    return out


def nearest_windows(
    conn: sqlite3.Connection, provider: str, at: datetime, *, before: bool, max_gap_seconds: float
) -> list[sqlite3.Row] | None:
    """For each of the provider's windows (group and name), its reading nearest `at` by that window's own
    observation time: at or before `at`, or at or after it, and within `max_gap_seconds`, from non-unknown
    snapshots. Ordered by group and name; None when no window has such a reading. Times compare at full
    precision. An interval reaching past the representable times is cut at them, so any stored job time works.

    The search walks the window-time index over the interval only (CROSS JOIN fixes the loop order), then looks
    each reading's snapshot up by id: its cost follows the readings in the interval, not the provider's history.
    """
    at_text = db_time(at)
    low, high = (_shifted(at, -max_gap_seconds), at_text) if before else (at_text, _shifted(at, max_gap_seconds))
    rows = conn.execute(
        "SELECT w.grp, w.name, w.used_percent, w.resets_at, w.observed_at, s.id AS sid"
        " FROM snapshot_windows AS w INDEXED BY snapshot_windows_observed"
        " CROSS JOIN snapshots AS s ON s.id = w.snapshot_id"
        " WHERE w.observed_at >= ? AND w.observed_at <= ? AND s.provider = ? AND s.status != 'unknown'",
        (low, high, provider),
    ).fetchall()
    nearest: dict[tuple[str | None, str], sqlite3.Row] = {}
    for r in rows:
        key, rank = (r["grp"], r["name"]), (r["observed_at"], r["sid"])
        best = nearest.get(key)
        if best is None or (rank > (best["observed_at"], best["sid"])) == before:
            nearest[key] = r
    if not nearest:
        return None
    return [nearest[k] for k in sorted(nearest, key=lambda k: (k[0] is not None, k[0] or "", k[1]))]


# --- audit -----------------------------------------------------------------------------------------------


def add_audit(
    conn: sqlite3.Connection,
    *,
    at: datetime,
    actor: str,
    action: str,
    target: str | None,
    old: object,
    new: object,
) -> None:
    """Append one audit row. Call inside the transaction that makes the change when there is one."""
    conn.execute(
        "INSERT INTO audit (at, actor, action, target, old_json, new_json) VALUES (?, ?, ?, ?, ?, ?)",
        (
            db_time(at),
            actor,
            action,
            target,
            None if old is None else json.dumps(old),
            None if new is None else json.dumps(new),
        ),
    )


def list_audit(conn: sqlite3.Connection, limit: int) -> list[dict]:
    from .model import iso

    rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [
        {
            "id": r["id"],
            "at": iso(parse_db_time(r["at"]).replace(microsecond=0)),
            "actor": r["actor"],
            "action": r["action"],
            "target": r["target"],
            "old_json": r["old_json"],  # JSON text, as stored
            "new_json": r["new_json"],
        }
        for r in rows
    ]
