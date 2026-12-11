"""Cost ledger: one row per agent job (coder, fix round, review, ...), in the `ledger` table of quota.db.

The orchestrator logs each job with `quota-router ledger add`; the web page lists, corrects and soft-deletes
entries. `usd_estimate` is an API-equivalent figure for comparison only: unless given, it is `tokens` times the
model's `[prices."<model>"] usd_per_mtok` from the config. `quota_delta` (display only) compares, per window,
the provider's recorded reading nearest before `started_at` with the one nearest after `ended_at`, each by the
window's own observation time and within QUOTA_DELTA_MAX_GAP, at full time precision; it is null when either
side has no reading. Every change is audited.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime

from ._checks import finite_number, utc
from .config import Price
from .model import iso
from .policy import PROVIDER_NAMES
from .store import add_audit, db_time, nearest_windows, parse_db_time, transaction

KINDS = ("code", "fix", "review", "plan", "data", "other")
VERDICTS = ("approve", "request_changes")
QUOTA_DELTA_MAX_GAP = 30 * 60  # seconds; `record` runs every 10 minutes
MAX_TEXT = 2000

FIELDS = {
    "repo": "text",
    "pr": "count",
    "issue": "count",
    "kind": "kind",
    "round": "count",
    "provider": "provider",
    "model": "text",
    "effort": "text",
    "tokens": "count",
    "started_at": "time",
    "ended_at": "time",
    "usd_estimate": "usd",
    "verdict": "verdict",
    "blockers": "count",
    "note": "text",
}
REQUIRED = ("repo", "kind", "provider", "model")


class LedgerError(ValueError):
    pass


def _check(name: str, value: object) -> object:
    """One field's value, validated and normalized (times to fixed-width UTC text). None clears optional ones."""
    kind = FIELDS[name]
    if value is None:
        if name in REQUIRED:
            raise LedgerError(f"{name} is required")
        return None
    if kind == "text":
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
            raise LedgerError(f"{name} must be a non-empty string of at most {MAX_TEXT} characters")
        return value
    if kind == "count":
        low = 1 if name in ("pr", "issue") else 0  # GitHub numbers start at 1 (the page's form agrees)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value < 2**53:
            raise LedgerError(f"{name} must be a whole number of at least {low}, got {value!r}")
        return value
    if kind == "kind":
        if value not in KINDS:
            raise LedgerError(f"kind must be one of {', '.join(KINDS)}, got {value!r}")
        return value
    if kind == "verdict":
        if value not in VERDICTS:
            raise LedgerError(f"verdict must be one of {', '.join(VERDICTS)} or null, got {value!r}")
        return value
    if kind == "provider":
        if value not in PROVIDER_NAMES:
            raise LedgerError(f"provider must be one of {', '.join(PROVIDER_NAMES)}, got {value!r}")
        return value
    if kind == "usd":
        number = finite_number(value)
        if number is None or number < 0:
            raise LedgerError(f"{name} must be a finite number of at least 0, got {value!r}")
        return number
    # time
    if not isinstance(value, str):
        raise LedgerError(f"{name} must be an ISO 8601 time with a UTC offset, got {value!r}")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as e:
        raise LedgerError(f"{name}: {value!r} is not an ISO 8601 time") from e
    converted = utc(dt)
    if converted is None:
        raise LedgerError(f"{name}: {value!r} needs a UTC offset, e.g. 2026-12-10T19:00:00Z")
    return db_time(converted)


def validate(fields: dict, *, partial: bool) -> dict:
    """Check a body of fields. Unknown keys are an error; without `partial`, the required ones must be there."""
    if not isinstance(fields, dict):
        raise LedgerError("body must be a JSON object")
    for key in fields:
        if key not in FIELDS:
            raise LedgerError(f"unknown field {key!r}")
    if not partial:
        for key in REQUIRED:
            if key not in fields:
                raise LedgerError(f"{key} is required")
    return {k: _check(k, v) for k, v in fields.items()}


def _check_times(row: dict) -> None:
    if row.get("started_at") and row.get("ended_at") and row["ended_at"] < row["started_at"]:
        raise LedgerError("ended_at is before started_at")


def price_usd(tokens: int | None, model: str, prices: dict[str, Price]) -> float | None:
    price = prices.get(model)
    if tokens is None or price is None:
        return None
    return round(tokens / 1_000_000 * price.usd_per_mtok, 4)


def _row_dict(row: sqlite3.Row) -> dict:
    out = dict(row)
    for key in ("created_at", "updated_at", "started_at", "ended_at"):
        if out[key] is not None:
            out[key] = iso(parse_db_time(out[key]).replace(microsecond=0))
    out.pop("deleted")
    out.pop("usd_explicit", None)
    return out


def _get(conn: sqlite3.Connection, entry_id: int, *, include_deleted: bool = False) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM ledger WHERE id = ?", (entry_id,)).fetchone()
    if row is None or (row["deleted"] and not include_deleted):
        raise LookupError(f"no ledger entry {entry_id}")
    return row


def add(conn: sqlite3.Connection, fields: dict, *, prices: dict[str, Price], now: datetime, actor: str) -> dict:
    row = validate(fields, partial=False)
    _check_times(row)
    row["usd_explicit"] = int(row.get("usd_estimate") is not None)
    if not row["usd_explicit"]:
        row["usd_estimate"] = price_usd(row.get("tokens"), row["model"], prices)
    row["created_at"] = row["updated_at"] = db_time(now)
    cols = list(row)
    with transaction(conn):
        cur = conn.execute(
            f"INSERT INTO ledger ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
            [row[c] for c in cols],
        )
        saved = _get(conn, cur.lastrowid)
        entry = _row_dict(saved)
        add_audit(
            conn, at=now, actor=actor, action="ledger.add", target=f"ledger/{entry['id']}", old=None, new=entry
        )
    return with_delta(conn, saved)


def edit(
    conn: sqlite3.Connection, entry_id: int, fields: dict, *, prices: dict[str, Price], now: datetime, actor: str
) -> dict:
    """Partial update. A given usd_estimate is kept until changed; a computed one (from [prices]) is recomputed
    when tokens or model change, and cleared when the model has no price. Setting usd_estimate to null goes back
    to the computed price."""
    patch = validate(fields, partial=True)
    if not patch:
        raise LedgerError("nothing to change")
    with transaction(conn):
        old = _row_dict(_get(conn, entry_id))
        current = dict(_get(conn, entry_id))
        merged = {**current, **patch}
        _check_times(merged)
        if "usd_estimate" in patch:
            patch["usd_explicit"] = int(patch["usd_estimate"] is not None)
            if patch["usd_estimate"] is None:
                patch["usd_estimate"] = price_usd(merged["tokens"], merged["model"], prices)
        elif not current["usd_explicit"] and ("tokens" in patch or "model" in patch):
            patch["usd_estimate"] = price_usd(merged["tokens"], merged["model"], prices)
        patch["updated_at"] = db_time(now)
        conn.execute(
            f"UPDATE ledger SET {', '.join(f'{k} = ?' for k in patch)} WHERE id = ?", [*patch.values(), entry_id]
        )
        saved = _get(conn, entry_id)
        entry = _row_dict(saved)
        add_audit(conn, at=now, actor=actor, action="ledger.edit", target=f"ledger/{entry_id}", old=old, new=entry)
    return with_delta(conn, saved)


def delete(conn: sqlite3.Connection, entry_id: int, *, now: datetime, actor: str) -> dict:
    """Soft delete: the row stays (deleted = 1) and the audit keeps its last content."""
    with transaction(conn):
        old = _row_dict(_get(conn, entry_id))
        conn.execute("UPDATE ledger SET deleted = 1, updated_at = ? WHERE id = ?", (db_time(now), entry_id))
        add_audit(
            conn, at=now, actor=actor, action="ledger.delete", target=f"ledger/{entry_id}", old=old, new=None
        )
    return old


def get(conn: sqlite3.Connection, entry_id: int) -> dict:
    return with_delta(conn, _get(conn, entry_id))


def entries(
    conn: sqlite3.Connection, *, repo: str | None = None, pr: int | None = None, limit: int = 100
) -> list[dict]:
    """Non-deleted entries, newest first."""
    where, args = ["deleted = 0"], []
    if repo is not None:
        where.append("repo = ?")
        args.append(repo)
    if pr is not None:
        where.append("pr = ?")
        args.append(pr)
    rows = conn.execute(
        f"SELECT * FROM ledger WHERE {' AND '.join(where)}"
        " ORDER BY COALESCE(started_at, created_at) DESC, id DESC LIMIT ?",
        [*args, limit],
    ).fetchall()
    return [with_delta(conn, r) for r in rows]


def quota_delta(conn: sqlite3.Connection, row: sqlite3.Row) -> list[dict] | None:
    """From the stored row, so job times keep their full precision (the shown entry rounds to seconds). Each
    window is matched on its own observation time."""
    start, end = parse_db_time(row["started_at"]), parse_db_time(row["ended_at"])
    if start is None or end is None:
        return None
    provider = row["provider"]
    before = nearest_windows(conn, provider, start, before=True, max_gap_seconds=QUOTA_DELTA_MAX_GAP)
    after = nearest_windows(conn, provider, end, before=False, max_gap_seconds=QUOTA_DELTA_MAX_GAP)
    if before is None or after is None:
        return None
    b = {(w["grp"], w["name"]): w["used_percent"] for w in before}
    a = {(w["grp"], w["name"]): w["used_percent"] for w in after}
    keys = list(b) + [k for k in a if k not in b]
    return [
        {"provider": provider, "group": g, "window": n, "before": b.get((g, n)), "after": a.get((g, n))}
        for g, n in keys
    ]


def with_delta(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """The shown entry for a stored ledger row, with its quota_delta."""
    return {**_row_dict(row), "quota_delta": quota_delta(conn, row)}


def rollup(conn: sqlite3.Connection, *, repo: str | None = None) -> list[dict]:
    """Per pull request (entries with a `pr`), newest activity first. `coder_usd` covers every job that isn't a
    review; `usd_per_blocker` is review_usd / blockers."""
    where, args = ["deleted = 0", "pr IS NOT NULL"], []
    if repo is not None:
        where.append("repo = ?")
        args.append(repo)
    rows = conn.execute(f"SELECT * FROM ledger WHERE {' AND '.join(where)} ORDER BY id", args).fetchall()
    groups: dict[tuple[str, int], list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        groups[(r["repo"], r["pr"])].append(r)
    out = []
    for (repo_name, pr), items in groups.items():

        def total(key: str, rows: list[sqlite3.Row] = items) -> float | None:
            values = [r[key] for r in rows if r[key] is not None]
            return sum(values) if values else None

        usd = total("usd_estimate")
        review_usd = _usd([r for r in items if r["kind"] == "review"])
        blockers = total("blockers")
        firsts = [r["started_at"] or r["created_at"] for r in items]
        lasts = [r["ended_at"] or r["started_at"] or r["created_at"] for r in items]
        rounds = [r["round"] for r in items if r["round"] is not None]
        out.append(
            {
                "repo": repo_name,
                "pr": pr,
                "rounds": max(rounds) if rounds else None,
                "jobs": len(items),
                "tokens": total("tokens"),
                "usd_estimate": None if usd is None else round(usd, 4),
                "coder_usd": _usd([r for r in items if r["kind"] != "review"]),
                "review_usd": review_usd,
                "blockers": blockers,
                # What review spent per blocker it found; null without blockers or review cost.
                "usd_per_blocker": round(review_usd / blockers, 4)
                if review_usd is not None and blockers
                else None,
                "models": sorted({r["model"] for r in items}),
                "first_at": iso(parse_db_time(min(firsts)).replace(microsecond=0)),
                "last_at": iso(parse_db_time(max(lasts)).replace(microsecond=0)),
            }
        )
    return sorted(out, key=lambda p: (p["last_at"], p["repo"], p["pr"]), reverse=True)


def _usd(rows: list[sqlite3.Row]) -> float | None:
    values = [r["usd_estimate"] for r in rows if r["usd_estimate"] is not None]
    return round(sum(values), 4) if values else None
