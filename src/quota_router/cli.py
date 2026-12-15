"""Command line: `quota-router status` and `quota-router doctor`; planner commands live in commands.py.

Exit codes:
    0  every requested provider is ok (status) / every check passed (doctor) / plan: run / advise: always
    1  doctor: at least one check failed
    2  usage or configuration error
    3  status: at least one requested provider is stale or unknown / plan: hold
    4  plan: wait
    5  plan: every candidate vetoed
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, localcontext
from pathlib import Path

from . import __version__, commands, commands_web
from .config import ConfigError, load_config
from .doctor import format_checks, run_doctor
from .model import PERCENT_CONTEXT, ProviderReport, Status, status_document
from .sensors import PROVIDERS, Sensor, collect_at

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
    status.add_argument("--project", type=Path, help="project config for the role table (default: nearest)")
    doctor = sub.add_parser("doctor", help="check each sensor's prerequisites")
    doctor.add_argument("--provider", action="append", choices=PROVIDERS)
    commands.add_parsers(sub)
    commands_web.add_parsers(sub)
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
            with localcontext(PERCENT_CONTEXT, rounding=ROUND_HALF_UP):
                used = f"{w.usage:.1f}%".replace(".0%", "%")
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
    paths: commands.Paths | None = None,
    db_path: Path | None = None,
) -> int:
    """Entry point. `now`, `sensors`, `resolve`, `paths` and `db_path` exist so tests run without real
    subprocesses or the user's files."""
    args = _build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"quota-router: config error: {e}", file=sys.stderr)
        return EXIT_USAGE
    paths = paths or commands.Paths.default()
    try:
        if args.command == "record":
            return commands_web.cmd_record(cfg, now, sensors, db_path)
        if args.command == "web":
            return commands_web.cmd_web(args, args.config, cfg, sensors, paths)
        if args.command == "agent":
            return commands_web.cmd_agent(args, args.config, cfg)
        if args.command == "ledger":
            return commands_web.cmd_ledger(args, cfg, now, db_path)
        return _dispatch(args, cfg, now, sensors, resolve, paths)
    except (commands.UsageError, *commands.PLANNER_ERRORS) as e:
        print(f"quota-router: {e}", file=sys.stderr)
        return EXIT_USAGE


def _dispatch(args, cfg, now: datetime | None, sensors, resolve, paths) -> int:
    """`now` stays None unless a test pins it, so sensors read the real clock around each reading."""
    if args.command == "plan":
        return commands.cmd_plan(args, cfg, now, sensors, paths)
    if args.command == "advise":
        return commands.cmd_advise(args, cfg, now, sensors, paths)
    if args.command == "log-job":
        return commands.cmd_log_job(args, cfg, now, sensors, paths)
    if args.command == "jobs":
        return commands.cmd_jobs(args, now or datetime.now(UTC), paths)
    if args.command == "free-resets":
        return commands.cmd_free_resets(args, now or datetime.now(UTC), paths)

    if args.command == "status":
        # With no pinned `now`, collect_at reads the real clock; `now` is the time every report holds at.
        reports, now = collect_at(cfg, now, args.provider, sensors, refresh=args.refresh)
        if args.json:
            print(json.dumps(status_document(reports, now), indent=2))
        else:
            extras = commands.status_extras(reports, cfg, now, paths, args.project, not args.provider)
            extras += [
                f"override: {key} = {json.dumps(value)} (overrides.json)" for key, value in cfg.overrides.items()
            ]
            print("\n".join([format_table(reports, now), *(["", *extras] if extras else [])]))
        return EXIT_OK if all(r.status is Status.OK for r in reports) else EXIT_NOT_OK

    now = now or datetime.now(UTC)
    kwargs = {"resolve": resolve} if resolve else {}
    checks = run_doctor(cfg, now, args.provider, sensors, **kwargs)
    print(format_checks(checks))
    return EXIT_OK if all(c.ok for c in checks) else EXIT_DOCTOR_FAILED


if __name__ == "__main__":
    sys.exit(main())
