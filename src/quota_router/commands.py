"""Planner commands: `plan`, `log-job`, `jobs`, `free-resets`, and the planner part of `status`.

Exit codes for `plan`: 0 run, 4 wait, 3 hold, 5 every candidate vetoed, 2 usage or configuration error.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .config import Config
from .free_resets import (
    DEFAULT_FREE_RESETS_PATH,
    FreeReset,
    FreeResetError,
    add_free_reset,
    load_free_resets,
    parse_time,
    use_free_reset,
)
from .jobs import JobLogError, default_jobs_path, job_to_dict, log_end, log_start, read_jobs, running_counts
from .model import ProviderReport, Status, iso
from .planner import PLAN_SCHEMA_VERSION, Decision, Plan, plan, plan_to_dict, report_groups
from .project import PROJECT_FILE, Project, ProjectError, Role, find_project, load_project
from .sensors import PROVIDERS, Sensor, collect_at

EXIT_RUN = 0
EXIT_USAGE = 2
EXIT_HOLD = 3
EXIT_WAIT = 4
EXIT_VETO = 5
PLAN_EXIT = {Decision.RUN: EXIT_RUN, Decision.WAIT: EXIT_WAIT, Decision.HOLD: EXIT_HOLD, Decision.VETO: EXIT_VETO}

PLANNER_ERRORS = (ProjectError, FreeResetError, JobLogError)


class UsageError(ValueError):
    pass


@dataclass(frozen=True)
class Paths:
    free_resets: Path
    jobs: Path

    @classmethod
    def default(cls) -> Paths:
        return cls(free_resets=DEFAULT_FREE_RESETS_PATH.expanduser(), jobs=default_jobs_path())

    @property
    def db(self) -> Path:
        """The history database (audit trail) lives beside the job log, in the state directory."""
        return self.jobs.parent / "quota.db"


def cli_audit(paths: Paths, now: datetime, action: str, target: str, old: object, new: object) -> None:
    """Audit a CLI change already saved to its file. A failure is a warning: the file is the source of truth."""
    from . import store  # the store is only needed for audited changes

    try:
        with store.opened(paths.db) as conn, store.transaction(conn):
            store.add_audit(conn, at=now, actor="cli", action=action, target=target, old=old, new=new)
    except Exception as e:
        print(f"quota-router: warning: {action} saved, but its audit entry was not written: {e}", file=sys.stderr)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("plan", help="pick a candidate of a project role, or say when to wait")
    p.add_argument("--role", required=True, help="role name from .quota-router.toml")
    p.add_argument("--exclude", action="append", default=[], metavar="MODEL", help="drop a model (repeatable)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--project", type=Path, help=f"project config (default: nearest {PROJECT_FILE})")

    log = sub.add_parser("log-job", help="record a job's start or end in the job log")
    log_sub = log.add_subparsers(dest="log_command", required=True)
    start = log_sub.add_parser("start", help="record a start; prints the job id")
    start.add_argument("--provider", required=True, choices=PROVIDERS)
    start.add_argument("--model", required=True)
    start.add_argument("--role", required=True)
    start.add_argument("--id", dest="job_id")
    end = log_sub.add_parser("end", help="record an end and the change in each window")
    end.add_argument("job_id", metavar="ID")
    end.add_argument("--tokens", type=int)

    jobs = sub.add_parser("jobs", help="list the job log")
    jobs.add_argument("--json", action="store_true")

    fr = sub.add_parser("free-resets", help="list or edit the free-reset inventory")
    fr_sub = fr.add_subparsers(dest="fr_command", required=True)
    fr_list = fr_sub.add_parser("list")
    fr_list.add_argument("--json", action="store_true")
    add = fr_sub.add_parser("add")
    add.add_argument("--provider", required=True, choices=PROVIDERS)
    add.add_argument("--expires", required=True, help="ISO 8601 with a UTC offset, e.g. 2026-12-15T00:00:00Z")
    add.add_argument("--note")
    use = fr_sub.add_parser("use", help="remove the soonest-expiring entry (after resetting in the vendor UI)")
    use.add_argument("--provider", required=True, choices=PROVIDERS)


def _until(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return "-"
    hours = (dt - now).total_seconds() / 3600
    rel = "passed" if hours <= 0 else (f"{hours:.1f}h" if hours < 48 else f"{hours / 24:.1f}d")
    return f"{dt.strftime('%Y-%m-%d %H:%M')} ({rel})"


def _table(rows: list[tuple[str, ...]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]


def _project(path: Path | None) -> Project:
    if path is None:
        path = find_project(Path.cwd())
        if path is None:
            raise UsageError(f"no {PROJECT_FILE} in this directory or its parents; pass --project PATH")
    elif not path.is_file():
        raise UsageError(f"{path}: not found")
    return load_project(path)


def _check_groups(project: Project, role: Role, reports: dict[str, ProviderReport], skip: set[str]) -> None:
    """A candidate of a provider whose reading names any pool must name its pool (a config error), so it is
    never judged on another pool's windows.
    Excluded candidates are not checked: they can't run either way."""
    for i, c in enumerate(role.candidates):
        if c.model.casefold() in skip:
            continue
        report = reports.get(c.provider)
        groups = report_groups(report) if report is not None else []
        if c.group is None and groups:
            raise ProjectError(
                f"{project.path}: roles.{role.name}.candidates[{i}].group is required: the {c.provider} reading "
                f"has {len(groups)} group(s); name this candidate's pool "
                "(the GROUP column of `quota-router status`)"
            )


def _plan_role(
    project: Project,
    role_name: str,
    exclude: list[str],
    cfg: Config,
    now: datetime | None,
    sensors: dict[str, Sensor] | None,
    paths: Paths,
    reports: dict[str, ProviderReport] | None = None,
    check_groups: bool = True,
) -> tuple[Plan, datetime]:
    """Plan one role. The decision time is collect_at's single clock reading, taken after every sensor returned
    and used to finalize every report; the free resets and the job log are read after it."""
    role = project.roles.get(role_name)
    if role is None:
        known = ", ".join(sorted(project.roles)) or "none"
        raise UsageError(f"no role {role_name!r} in {project.path} (roles: {known})")
    skip = {m.casefold() for m in exclude} if role.exclude_authors else set()
    if reports is None:
        wanted = sorted({c.provider for c in role.candidates if c.model.casefold() not in skip})
        if wanted:
            collected, now = collect_at(cfg, now, wanted, sensors, clock=None if now else _clock)
            reports = {r.provider: r for r in collected}
        else:
            reports = {}
    now = now or clock()
    if check_groups:
        _check_groups(project, role, reports, skip)
    free = load_free_resets(paths.free_resets)
    running = running_counts(read_jobs(paths.jobs), now)  # after collection: jobs may start meanwhile
    return plan(role, reports, cfg.providers, free, running, now, exclude), now


def clock() -> datetime:
    """The decision-time clock when no `now` is pinned; tests replace it."""
    return datetime.now(UTC)


def _clock() -> datetime:
    return clock()  # looked up at call time, so a replaced `clock` is honoured


def format_plan(p: Plan, now: datetime) -> str:
    head = f"plan for role {p.role}: {str(p.decision).upper()}"
    if p.candidate:
        head += f" {p.candidate.label} (effort {p.candidate.effort})"
    if p.decision is Decision.WAIT:
        head += f" until {_until(p.wait_until, now)}" if p.wait_until else " (re-plan when a running job ends)"
    lines = [head, *(f"  {r}" for r in p.reasons), ""]
    rows = [("CANDIDATE", "EFFORT", "DECISION", "UNTIL (UTC)", "WHY")]
    for item in p.considered:
        rows.append(
            (
                item.candidate.label + (f" [{item.candidate.group}]" if item.candidate.group else ""),
                item.candidate.effort,
                str(item.verdict),
                _until(item.wait_until, now),
                "; ".join(item.reasons),
            )
        )
    return "\n".join(lines + _table(rows))


def cmd_plan(args, cfg: Config, now: datetime | None, sensors, paths: Paths) -> int:
    p, now = _plan_role(_project(args.project), args.role, args.exclude, cfg, now, sensors, paths)
    if args.json:
        doc = {"schema_version": PLAN_SCHEMA_VERSION, "generated_at": iso(now), **plan_to_dict(p)}
        print(json.dumps(doc, indent=2))
    else:
        print(format_plan(p, now))
    return PLAN_EXIT[p.decision]


def cmd_log_job(args, cfg: Config, now: datetime | None, sensors, paths: Paths) -> int:
    if args.log_command == "start":
        (report,), now = collect_at(cfg, now, [args.provider], sensors, clock=None if now else _clock)
        rec = log_start(paths.jobs, report=report, model=args.model, role=args.role, now=now, job_id=args.job_id)
        if report.status is not Status.OK:
            print(f"quota-router: warning: {report.provider} is {report.status}: {report.reason}", file=sys.stderr)
        print(rec["id"])
        return 0
    if args.tokens is not None and args.tokens < 0:
        raise UsageError("--tokens must not be negative")
    job = {j.id: j for j in read_jobs(paths.jobs)}.get(args.job_id)
    if job is None:
        raise UsageError(f"no job {args.job_id} in {paths.jobs}")
    (report,), now = collect_at(cfg, now, [job.provider], sensors, clock=None if now else _clock)
    rec = log_end(paths.jobs, args.job_id, report=report, now=now, tokens=args.tokens)
    deltas = [
        f"{d['group'] + '/' if d['group'] else ''}{d['name']} "
        + ("reset/unknown" if d["delta"] is None else f"{d['delta']:+g} pts")
        for d in rec["deltas"]
    ]
    print(f"{args.job_id} ended on {job.provider}: " + (", ".join(deltas) or "no windows read"))
    if report.status is not Status.OK:
        print(f"quota-router: warning: {report.provider} is {report.status}: {report.reason}", file=sys.stderr)
    return 0


def cmd_jobs(args, now: datetime, paths: Paths) -> int:
    jobs = read_jobs(paths.jobs)
    if args.json:
        print(json.dumps({"generated_at": iso(now), "jobs": [job_to_dict(j, now) for j in jobs]}, indent=2))
        return 0
    if not jobs:
        print(f"no jobs logged in {paths.jobs}")
        return 0
    rows = [("ID", "PROVIDER", "MODEL", "ROLE", "STARTED (UTC)", "STATE", "TOKENS", "CHANGE")]
    for j in jobs:
        state = "running" if j.running(now) else ("ended" if j.ended_at else "stale start")
        change = ", ".join(
            f"{d['name']} {'?' if d['delta'] is None else format(d['delta'], '+g')}" for d in j.deltas
        )
        rows.append(
            (
                j.id,
                j.provider,
                j.model,
                j.role,
                j.started_at.strftime("%Y-%m-%d %H:%M"),
                state,
                "-" if j.tokens is None else str(j.tokens),
                change or "-",
            )
        )
    print("\n".join(_table(rows)))
    return 0


def format_free_resets(resets: list[FreeReset], now: datetime) -> list[str]:
    lines = []
    for r in resets:
        state = "EXPIRED" if r.expires_at <= now else f"expires {_until(r.expires_at, now)}"
        note = f" - {r.note}" if r.note else ""
        lines.append(f"free reset: {r.provider} {state}{note}")
    return lines


def cmd_free_resets(args, now: datetime, paths: Paths) -> int:
    resets = load_free_resets(paths.free_resets)
    if args.fr_command == "list":
        if args.json:
            doc = [
                {
                    "provider": r.provider,
                    "expires_at": iso(r.expires_at),
                    "note": r.note,
                    "expired": r.expires_at <= now,
                }
                for r in resets
            ]
            print(json.dumps({"generated_at": iso(now), "free_resets": doc}, indent=2))
        else:
            print("\n".join(format_free_resets(resets, now)) or f"no free resets recorded in {paths.free_resets}")
        return 0
    if args.fr_command == "add":
        expires = parse_time(args.expires, "--expires")
        if expires <= now:
            raise UsageError(f"--expires {iso(expires)} is already past")
        add_free_reset(
            paths.free_resets,
            FreeReset(args.provider, expires, args.note),
            then=lambda e: cli_audit(paths, now, "free_resets.add", f"free_resets/{e.provider}", None, _fr(e)),
        )
        print(f"added: {args.provider} free reset expiring {iso(expires)}")
        return 0
    used = use_free_reset(
        paths.free_resets,
        args.provider,
        now,
        then=lambda u: cli_audit(paths, now, "free_resets.use", f"free_resets/{u.provider}", _fr(u), None),
    )
    print(f"used: {used.provider} free reset expiring {iso(used.expires_at)}")
    return 0


def _fr(r: FreeReset) -> dict:
    return {"provider": r.provider, "expires_at": iso(r.expires_at), "note": r.note}


def status_extras(
    reports: list[ProviderReport],
    cfg: Config,
    now: datetime,
    paths: Paths,
    project_path: Path | None,
    all_providers: bool,
) -> list[str]:
    """Free-reset lines and, inside a project, each role's candidates with their current decision."""
    lines = format_free_resets(load_free_resets(paths.free_resets), now)
    path = project_path or find_project(Path.cwd())
    if path is None or not all_providers:
        return lines
    project = _project(path)
    by_provider = {r.provider: r for r in reports}
    rows = [("ROLE", "PLAN", "CANDIDATE", "EFFORT", "DECISION", "UNTIL (UTC)")]
    for name in project.roles:
        # status shows a missing group as a hold rather than failing; `plan` reports it as a config error.
        p, _ = _plan_role(project, name, [], cfg, now, None, paths, reports=by_provider, check_groups=False)
        verdict = str(p.decision) + (f" {p.candidate.label}" if p.candidate else "")
        for i, item in enumerate(p.considered):
            rows.append(
                (
                    name if i == 0 else "",
                    verdict if i == 0 else "",
                    item.candidate.label,
                    item.candidate.effort,
                    str(item.verdict),
                    _until(item.wait_until, now),
                )
            )
    return [*lines, *([""] if lines else []), f"roles from {project.path}:", *_table(rows)]
