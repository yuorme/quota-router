"""History and dashboard commands: `record`, `web`, `agent install|uninstall|status`, `ledger ...`."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import agent, ledger, store
from .config import Config
from .ledger import KINDS, VERDICTS
from .model import Status, iso
from .policy import PROVIDER_NAMES
from .sensors import Sensor, collect_at

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_OK = 3


def add_parsers(sub: argparse._SubParsersAction) -> None:
    sub.add_parser("record", help="read every provider once and save the readings to the history database")

    web = sub.add_parser("web", help="serve the local dashboard on 127.0.0.1")
    web.add_argument("--port", type=int, help="port (default [web] port, 8787)")
    web.add_argument("--demo", action="store_true", help="answer the API from built-in demo data")
    web.add_argument("--verbose", action="store_true", help="log requests and sensor timings to stderr")

    ag = sub.add_parser("agent", help="install or remove the launchd agents (macOS)")
    ag_sub = ag.add_subparsers(dest="agent_command", required=True)
    for name in ("install", "uninstall", "status"):
        p = ag_sub.add_parser(name)
        p.add_argument("--dir", default=agent.LAUNCH_AGENTS_DIR, help=argparse.SUPPRESS)
        p.add_argument("--no-launchctl", action="store_true", help="only write or remove the plist files")
        if name == "install":
            p.add_argument("--port", type=int, help="port for the web agent (default [web] port)")
        if name == "status":
            p.add_argument("--json", action="store_true")

    led = sub.add_parser("ledger", help="the cost ledger: one entry per agent job")
    led_sub = led.add_subparsers(dest="ledger_command", required=True)
    add = led_sub.add_parser("add", help="add an entry (usd_estimate from [prices] unless --usd)")
    _entry_flags(add, required=True)
    add.add_argument("--json", action="store_true")
    ls = led_sub.add_parser("list", help="entries, newest first")
    ls.add_argument("--repo")
    ls.add_argument("--pr", type=int)
    ls.add_argument("--limit", type=int, default=50)
    ls.add_argument("--json", action="store_true")
    edit = led_sub.add_parser("edit", help="change fields of an entry")
    edit.add_argument("entry_id", type=int, metavar="ID")
    _entry_flags(edit, required=False)
    edit.add_argument("--clear", action="append", default=[], metavar="FIELD", help="set a field to null")
    edit.add_argument("--json", action="store_true")
    rm = led_sub.add_parser("rm", help="delete an entry (soft: kept in the database and the audit)")
    rm.add_argument("entry_id", type=int, metavar="ID")
    roll = led_sub.add_parser("rollup", help="totals per pull request")
    roll.add_argument("--repo")
    roll.add_argument("--json", action="store_true")


def _entry_flags(p: argparse.ArgumentParser, *, required: bool) -> None:
    p.add_argument("--repo", required=required)
    p.add_argument("--pr", type=int)
    p.add_argument("--issue", type=int)
    p.add_argument("--kind", choices=KINDS, required=required)
    p.add_argument("--round", type=int)
    p.add_argument("--provider", choices=PROVIDER_NAMES, required=required)
    p.add_argument("--model", required=required)
    p.add_argument("--effort")
    p.add_argument("--tokens", type=int)
    p.add_argument("--started", dest="started_at", help="ISO 8601 with a UTC offset")
    p.add_argument("--ended", dest="ended_at", help="ISO 8601 with a UTC offset")
    p.add_argument("--usd", dest="usd_estimate", type=float, help="override the price-table estimate")
    p.add_argument("--verdict", choices=VERDICTS)
    p.add_argument("--blockers", type=int)
    p.add_argument("--note")


def _fields(args: argparse.Namespace) -> dict:
    return {k: getattr(args, k) for k in ledger.FIELDS if getattr(args, k, None) is not None}


def cmd_record(cfg: Config, now: datetime | None, sensors: dict[str, Sensor] | None, db_path: Path | None) -> int:
    reports, at = collect_at(cfg, now, None, sensors)
    with store.opened(db_path) as conn:
        store.record(conn, reports, at, keep_days=cfg.web_keep_days)
    for r in reports:
        print(f"{iso(at.replace(microsecond=0))} {r.provider} {r.status}" + (f": {r.reason}" if r.reason else ""))
    return EXIT_OK if all(r.status is Status.OK for r in reports) else EXIT_NOT_OK


def cmd_web(args, config_path: str | Path | None, cfg: Config, sensors, paths) -> int:
    from .web.server import App, make_server, new_token, save_token

    port = args.port if args.port is not None else cfg.web_port
    if not 0 <= port <= 65535:
        print("quota-router: --port must be from 0 to 65535", file=sys.stderr)
        return EXIT_USAGE
    token = new_token()
    app = App(config_path=config_path, token=token, demo=args.demo, sensors=sensors, paths=paths)
    app.quiet = not args.verbose
    if args.verbose:
        logging.basicConfig(level=logging.DEBUG)
    if not args.demo:
        with store.opened():  # create and migrate the database before the first request
            pass
    # Bind first: a second server that cannot bind must not replace the running server's token. The demo
    # keeps its token in memory (the page gets it from index.html) and never touches the live token file.
    try:
        server = make_server(app, port, cfg.web_allowed_hosts)
    except OSError as e:  # e.g. the port is busy: one line, not a traceback
        reason = e.strerror or type(e).__name__
        print(f"quota-router: web: cannot listen on 127.0.0.1:{port}: {reason}", file=sys.stderr)
        return EXIT_USAGE
    if not args.demo:
        save_token(token)
    bound = server.server_address[1]
    print(f"quota-router web{' (demo)' if args.demo else ''}: http://127.0.0.1:{bound}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def cmd_agent(args, config_path: str | Path | None, cfg: Config) -> int:
    run = None if args.no_launchctl else agent.launchctl
    port = getattr(args, "port", None) or cfg.web_port
    items = agent.agents(args.dir, config_path=config_path, port=port)
    if args.agent_command == "install":
        lines = agent.install(items, run=run)
    elif args.agent_command == "uninstall":
        lines = agent.uninstall(items, run=run)
    else:
        rows = agent.status(items, run=run)
        if args.json:
            print(json.dumps({"agents": rows}, indent=2))
            return EXIT_OK
        lines = [
            f"{r['label']}: {'installed' if r['installed'] else 'not installed'}"
            + ("" if r["loaded"] is None else (", loaded" if r["loaded"] else ", not loaded"))
            + f" ({r['path']})"
            for r in rows
        ]
    print("\n".join(lines))
    return EXIT_OK


def _print_entry(entry: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(entry, indent=2))
        return
    usd = "-" if entry["usd_estimate"] is None else f"${entry['usd_estimate']:.2f}"
    pr = f"#{entry['pr']}" if entry["pr"] is not None else "-"
    print(f"{entry['id']}  {entry['repo']} {pr} {entry['kind']} {entry['provider']}/{entry['model']} {usd}")


def cmd_ledger(args, cfg: Config, now: datetime | None, db_path: Path | None) -> int:
    now = now or datetime.now(UTC).replace(microsecond=0)
    try:
        with store.opened(db_path) as conn:
            return _ledger(args, cfg, now, conn)
    except ledger.LedgerError as e:
        print(f"quota-router: ledger: {e}", file=sys.stderr)
    except LookupError as e:
        print(f"quota-router: ledger: {e.args[0]}", file=sys.stderr)
    return EXIT_USAGE


def _ledger(args, cfg: Config, now: datetime, conn) -> int:
    c = args.ledger_command
    if c == "add":
        _print_entry(ledger.add(conn, _fields(args), prices=cfg.prices, now=now, actor="cli"), args.json)
    elif c == "edit":
        fields = _fields(args)
        for name in args.clear:
            if name not in ledger.FIELDS:
                raise ledger.LedgerError(f"--clear: unknown field {name!r}")
            fields[name] = None
        _print_entry(ledger.edit(conn, args.entry_id, fields, prices=cfg.prices, now=now, actor="cli"), args.json)
    elif c == "rm":
        ledger.delete(conn, args.entry_id, now=now, actor="cli")
        print(f"deleted {args.entry_id}")
    elif c == "list":
        if not 1 <= args.limit <= 10_000:
            raise ledger.LedgerError("--limit must be from 1 to 10000")
        items = ledger.entries(conn, repo=args.repo, pr=args.pr, limit=args.limit)
        if args.json:
            print(json.dumps({"entries": items}, indent=2))
        else:
            for e in items:
                _print_entry(e, False)
            if not items:
                print("no ledger entries")
    else:
        prs = ledger.rollup(conn, repo=args.repo)
        if args.json:
            print(json.dumps({"prs": prs}, indent=2))
        else:
            for p in prs:
                usd = "-" if p["usd_estimate"] is None else f"${p['usd_estimate']:.2f}"
                per = "-" if p["usd_per_blocker"] is None else f"${p['usd_per_blocker']:.2f}"
                print(
                    f"{p['repo']} #{p['pr']}: {p['jobs']} jobs, {p['rounds'] or '-'} rounds, {usd}, "
                    f"{p['blockers'] or 0} blockers, {per}/blocker, models {', '.join(p['models'])}"
                )
            if not prs:
                print("no ledger entries with a pr")
    return EXIT_OK
