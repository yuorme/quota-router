"""Command line: `quota-router status` and `quota-router doctor`.

Exit codes:
    0  every requested provider is ok (status) / every check passed (doctor)
    1  doctor: at least one check failed
    2  usage or configuration error
    3  status: at least one requested provider is stale or unknown
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config
from .doctor import format_checks, run_doctor
from .model import ProviderReport, Status, status_document
from .sensors import PROVIDERS, Sensor, collect

EXIT_OK = 0
EXIT_DOCTOR_FAILED = 1
EXIT_USAGE = 2
EXIT_NOT_OK = 3


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quota-router", description="Read AI coding plans' vendor-reported usage limits."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, help="config file (default ~/.config/quota-router/config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="print each provider's usage windows")
    status.add_argument("--json", action="store_true", help="emit the JSON document (schema_version 1)")
    status.add_argument("--provider", action="append", choices=PROVIDERS, help="only this provider (repeatable)")
    status.add_argument(
        "--refresh", action="store_true", help="run a fresh Claude probe (when [claude] probe is enabled)"
    )
    doctor = sub.add_parser("doctor", help="check each sensor's prerequisites")
    doctor.add_argument("--provider", action="append", choices=PROVIDERS)
    return parser


def _relative(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return "-"
    seconds = (dt - now).total_seconds()
    if seconds <= 0:
        return "passed"
    hours = seconds / 3600
    return f"{hours:.1f}h" if hours < 48 else f"{hours / 24:.1f}d"


def format_table(reports: list[ProviderReport], now: datetime) -> str:
    rows = [("PROVIDER", "STATUS", "GROUP", "WINDOW", "USED", "RESETS (UTC)", "IN")]
    notes = []
    for r in reports:
        if not r.windows:
            rows.append((r.provider, str(r.status), "-", "-", "-", "-", "-"))
        for w in r.windows:
            resets = w.resets_at.strftime("%Y-%m-%d %H:%M") if w.resets_at else "-"
            used = f"{w.used_percent:.1f}%".replace(".0%", "%")
            rows.append(
                (
                    r.provider,
                    str(r.status),
                    w.group or "-",
                    w.name,
                    used,
                    resets,
                    _relative(w.resets_at, now),
                )
            )
        if r.credits is not None:
            c = r.credits
            notes.append(
                f"{r.provider} credits: has_credits={c.has_credits} unlimited={c.unlimited} "
                f"balance={c.balance if c.balance is not None else '-'}"
            )
        flags = {k: v for k, v in r.details.items() if v is not None}
        if flags:
            notes.append(f"{r.provider} details: " + ", ".join(f"{k}={v}" for k, v in flags.items()))
        if r.reason:
            notes.append(f"{r.provider} {r.status}: {r.reason}")
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]
    return "\n".join(lines + (["", *notes] if notes else []))


def main(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    sensors: dict[str, Sensor] | None = None,
    resolve: Callable[[str], str | None] | None = None,
) -> int:
    """Entry point. `now`, `sensors` and `resolve` exist so tests can run without real subprocesses."""
    args = _build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"quota-router: config error: {e}", file=sys.stderr)
        return EXIT_USAGE
    if args.command == "status":
        # With no pinned `now`, collect reads the real clock before and after each sensor.
        reports = collect(cfg, now, args.provider, sensors, refresh=args.refresh)
        now = now or datetime.now(UTC)
        if args.json:
            print(json.dumps(status_document(reports, now), indent=2))
        else:
            print(format_table(reports, now))
        return EXIT_OK if all(r.status is Status.OK for r in reports) else EXIT_NOT_OK

    now = now or datetime.now(UTC)
    kwargs = {"resolve": resolve} if resolve else {}
    checks = run_doctor(cfg, now, args.provider, sensors, **kwargs)
    print(format_checks(checks))
    return EXIT_OK if all(c.ok for c in checks) else EXIT_DOCTOR_FAILED


if __name__ == "__main__":
    sys.exit(main())
