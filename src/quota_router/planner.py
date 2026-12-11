"""The planner: which candidate of a role should run a job now, or when to wait. Pure and deterministic.

`plan()` takes provider reports, per-provider policies, the free-reset inventory, running-job counts and `now`,
and returns a Plan. It reads nothing and estimates nothing; the rule is documented in README.md ("Decision rule")
and every branch is tested in tests/test_planner.py.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from .free_resets import FreeReset
from .model import NORMALIZED_NAMES, ProviderReport, Status, Window, iso
from .policy import ProviderPolicy
from .project import Candidate, Role

WEEKLY_NAMES = ("weekly", "seven_day")

# `plan --json` has its own schema version (`status --json` stays at model.SCHEMA_VERSION). Version 2 replaced
# version 1's `urgency.budget` (weekly remainder plus every counted free reset) with `urgency.at_risk` (the quota
# expiring unused by the highest-scoring deadline).
PLAN_SCHEMA_VERSION = 2


class Decision(StrEnum):
    RUN = "run"
    WAIT = "wait"
    HOLD = "hold"
    VETO = "veto"


class Verdict(StrEnum):
    """Per-candidate outcome, as listed in `considered`."""

    RUN = "run"  # chosen
    OUTRANKED = "outranked"  # could run now, but another candidate ranked higher
    WAIT = "wait"
    HOLD = "hold"
    VETO = "veto"
    EXCLUDED = "excluded"


@dataclass(frozen=True)
class Urgency:
    at_risk: float  # percentage points that expire unused by `deadline` if nothing more runs
    deadline: datetime  # the deadline with the highest score
    per_hour: float  # at_risk / hours until deadline: the highest score over all deadlines


@dataclass(frozen=True)
class Considered:
    candidate: Candidate
    verdict: Verdict
    reasons: tuple[str, ...]
    wait_until: datetime | None = None
    urgency: Urgency | None = None


@dataclass(frozen=True)
class Plan:
    role: str
    decision: Decision
    candidate: Candidate | None
    wait_until: datetime | None
    reasons: tuple[str, ...]
    considered: tuple[Considered, ...] = field(default=())


def _label(report: ProviderReport, w: Window) -> str:
    """Name a window by position plus our own normalized name. Vendor text (group names, unrecognized window
    names, bucket ids) never appears in a reason; `status` shows it in its table."""
    i = report.windows.index(w)
    return f"windows[{i}] {w.name}" if w.name in NORMALIZED_NAMES else f"windows[{i}]"


def _pct(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".") + "%"


def report_groups(report: ProviderReport) -> list[str]:
    """The vendor pools a reading names (the GROUP column of `status`)."""
    return sorted({w.group for w in report.windows if w.group is not None})


def relevant_windows(report: ProviderReport, candidate: Candidate) -> list[Window]:
    """The windows that limit this candidate: all of them, or only the named pool's."""
    if candidate.group is None:
        return list(report.windows)
    return [w for w in report.windows if w.group == candidate.group]


# Vendor flags that must be exactly true before a job may use included quota. Missing or null means the vendor
# hasn't said, so the job holds unless credits are allowed.
REQUIRED_TRUE = {"codex": ("ordinary_usage_allowed",)}


def credit_draw(report: ProviderReport, windows: list[Window]) -> list[str]:
    """Reasons the vendor says, or the numbers show, that the next job would draw on purchased credits."""
    reasons = [
        f"{_label(report, w)} at {_pct(w.used_percent)}: further use draws on credits"
        for w in windows
        if w.used_percent >= 100
    ]
    for key in REQUIRED_TRUE.get(report.provider, ()):
        if report.details.get(key) is False:
            reasons.append(f"vendor reports {key} = false (credits only)")
    if report.details.get("is_using_overage") is True:
        reasons.append("vendor reports usage is drawing on overage credits")
    for key, value in sorted(report.details.items()):
        # Codex reports this for its selected bucket, and as `<limit id>.spend_control_reached` for the others.
        if value is not True:
            continue
        if key == "spend_control_reached":
            reasons.append("vendor reports spend_control_reached (credit spend control reached)")
        elif key.endswith(".spend_control_reached"):  # the prefix is a vendor bucket id: not echoed
            reasons.append("vendor reports spend_control_reached on another bucket")
    return reasons


def urgency(
    windows: list[Window], free_resets: Sequence[FreeReset], provider: str, now: datetime
) -> Urgency | None:
    """The highest rate at which quota expires unused. None without a weekly window that has a reset time.

    Deadlines are each free-reset expiry strictly between now and the weekly reset, and the weekly reset.
    At a deadline d, the quota that expires unused if nothing more runs is 100 per free reset expiring at or
    before d, plus the weekly remainder when d is the weekly reset. Each deadline scores that quota divided
    by the hours until d; urgency is the highest score.
    """
    weekly = [w for w in windows if w.name in WEEKLY_NAMES and w.resets_at is not None]
    if not weekly:
        return None
    # The fullest weekly window binds; ties go to the earliest reset, then the name, so the pick is stable.
    w = min(weekly, key=lambda w: (-w.used_percent, w.resets_at, windows.index(w)))
    expiries = sorted(
        r.expires_at for r in free_resets if r.provider == provider and now < r.expires_at < w.resets_at
    )
    best: Urgency | None = None
    for d in [*expiries, w.resets_at]:
        at_risk = 100.0 * sum(1 for e in expiries if e <= d)
        if d == w.resets_at:
            at_risk += max(0.0, 100.0 - w.used_percent)
        score = at_risk / ((d - now).total_seconds() / 3600)
        if best is None or score > best.per_hour:
            best = Urgency(at_risk=at_risk, deadline=d, per_hour=score)
    return best


def evaluate(
    candidate: Candidate,
    report: ProviderReport | None,
    policy: ProviderPolicy,
    running: int,
    now: datetime,
) -> Considered:
    """Rule 1 for one candidate: hold, veto, wait, or (provisionally) run."""
    c = candidate

    def done(verdict: Verdict, reasons: list[str], until: datetime | None = None) -> Considered:
        return Considered(c, verdict, tuple(reasons), until)

    if report is None:
        return done(Verdict.HOLD, [f"{c.provider}: no reading"])
    if report.status is not Status.OK:
        return done(Verdict.HOLD, [f"{c.provider} is {report.status}: {report.reason or 'no reason given'}"])
    groups = report_groups(report)
    if c.group is None and groups:
        # Without a named pool, a candidate is judged only on ungrouped windows, never on some pool's.
        return done(Verdict.HOLD, [f"{c.provider} reports {len(groups)} group(s); the candidate must name one"])
    windows = relevant_windows(report, c)
    if not windows:
        pool = f" in group {c.group!r}" if c.group else ""
        return done(Verdict.HOLD, [f"{c.provider} reports no windows{pool}"])
    passed = [w for w in windows if w.resets_at is not None and w.resets_at <= now]
    if passed:
        return done(
            Verdict.HOLD,
            [f"{_label(report, w)} reset at {iso(w.resets_at)}; the reading predates it" for w in passed],
        )
    # Every window the user configured must be readable; defaults apply only to windows present.
    present = {w.name for w in windows}
    configured = [name for name in policy.stop_at if name not in present]
    floor = policy.orchestrator_floor
    if floor is not None and floor.window not in present:
        configured.append(f"{floor.window} (orchestrator floor)")
    if configured:
        return done(Verdict.HOLD, [f"configured window {name} is not in the reading" for name in configured])

    if not policy.allow_credits:
        draws = credit_draw(report, windows)
        if draws:
            return done(Verdict.VETO, draws)
        missing = [key for key in REQUIRED_TRUE.get(report.provider, ()) if report.details.get(key) is not True]
        if missing:
            return done(Verdict.HOLD, [f"vendor did not report {key} = true" for key in missing])

    blocking: list[tuple[Window, str]] = []
    for w in windows:
        stop = policy.stop_for(w.name)
        if w.used_percent >= stop:
            blocking.append((w, f"{_label(report, w)} at {_pct(w.used_percent)} >= stop_at {_pct(stop)}"))
    if floor is not None:
        limit = 100 - floor.reserve
        for w in windows:
            if w.name == floor.window and w.used_percent >= limit:
                blocking.append(
                    (
                        w,
                        f"{_label(report, w)} at {_pct(w.used_percent)} reached the orchestrator floor "
                        f"({_pct(limit)})",
                    )
                )
    reasons = [f"{text} until {iso(w.resets_at)}" if w.resets_at else text for w, text in blocking]
    unknown_reset = [_label(report, w) for w, _ in blocking if w.resets_at is None]
    if unknown_reset:
        return done(Verdict.HOLD, [*reasons, f"no reset time reported for {', '.join(unknown_reset)}"])
    full = policy.max_concurrent is not None and running >= policy.max_concurrent
    if full:
        # A running job can outlast any reset, so there is no time at which every blocker surely clears.
        reasons.append(f"{running} of {policy.max_concurrent} jobs running; re-plan when one ends")
        return done(Verdict.WAIT, reasons)
    if blocking:
        # Every blocking window must reset before a job may start.
        return done(Verdict.WAIT, reasons, max(w.resets_at for w, _ in blocking))
    return done(Verdict.RUN, [])


def plan(
    role: Role,
    reports: Mapping[str, ProviderReport],
    policies: Mapping[str, ProviderPolicy],
    free_resets: Sequence[FreeReset],
    running: Mapping[str, int],
    now: datetime,
    exclude: Iterable[str] = (),
) -> Plan:
    notes: list[str] = []
    excluded = {m.casefold() for m in exclude}
    if excluded and not role.exclude_authors:
        notes.append(f"--exclude ignored: role {role.name} does not set exclude_authors = true")
        excluded = set()

    considered: list[Considered] = []
    runnable: list[int] = []  # positions in `considered`, which follows the role's candidate order
    for c in role.candidates:
        if c.model.casefold() in excluded:
            considered.append(Considered(c, Verdict.EXCLUDED, (f"{c.model} is excluded",)))
            continue
        policy = policies.get(c.provider, ProviderPolicy())
        result = evaluate(c, reports.get(c.provider), policy, running.get(c.provider, 0), now)
        if result.verdict is Verdict.RUN:
            u = urgency(relevant_windows(reports[c.provider], c), free_resets, c.provider, now)
            result = Considered(c, Verdict.RUN, (), None, u)
            runnable.append(len(considered))
        considered.append(result)

    def finish(decision: Decision, chosen: Candidate | None, until: datetime | None, reasons: list[str]) -> Plan:
        return Plan(role.name, decision, chosen, until, tuple(notes + reasons), tuple(considered))

    if runnable:
        # Rule 2: highest urgency first; no urgency ranks after every provider that has one; ties keep order.
        def rank(pos: int) -> tuple[bool, float, int]:
            u = considered[pos].urgency
            return (u is None, -u.per_hour if u else 0.0, pos)

        best_pos, *others = sorted(runnable, key=rank)
        best = considered[best_pos]
        for pos in others:
            item = considered[pos]
            reason = _outranked_reason(item, best)
            considered[pos] = Considered(item.candidate, Verdict.OUTRANKED, (reason,), None, item.urgency)
        chosen = _chosen_reason(best)
        considered[best_pos] = Considered(best.candidate, Verdict.RUN, (chosen,), None, best.urgency)
        return finish(Decision.RUN, best.candidate, None, [chosen])

    if all(item.verdict is Verdict.EXCLUDED for item in considered):
        return finish(Decision.HOLD, None, None, ["every candidate is excluded"])

    def lines(verdict: Verdict) -> list[str]:
        return [
            f"{item.candidate.label}: {'; '.join(item.reasons)}" for item in considered if item.verdict is verdict
        ]

    holds = lines(Verdict.HOLD)
    if holds:
        return finish(Decision.HOLD, None, None, holds)
    waits = [item for item in considered if item.verdict is Verdict.WAIT]
    if waits:
        times = [item.wait_until for item in waits]
        until = None if any(t is None for t in times) else min(times)
        if not role.allow_wait:
            when = f"earliest start {iso(until)}" if until else "re-plan when a running job ends"
            return finish(
                Decision.HOLD,
                None,
                None,
                [f"role {role.name} does not allow waiting (allow_wait = false); {when}", *lines(Verdict.WAIT)],
            )
        return finish(Decision.WAIT, None, until, lines(Verdict.WAIT))
    return finish(Decision.VETO, None, None, lines(Verdict.VETO))


def _chosen_reason(item: Considered) -> str:
    u = item.urgency
    if u is None:
        return "can run now; no weekly window, so ranked by candidate order"
    return f"can run now; urgency {u.per_hour:.3g} pts/h ({u.at_risk:.4g} pts expire unused by {iso(u.deadline)})"


def _outranked_reason(item: Considered, best: Considered) -> str:
    u, b = item.urgency, best.urgency
    if u is not None and b is not None and u.per_hour < b.per_hour:
        return f"can run now, but urgency {u.per_hour:.3g} < {b.per_hour:.3g} pts/h of {best.candidate.label}"
    if u is None and b is not None:
        return f"can run now, but has no weekly window; {best.candidate.label} has urgency {b.per_hour:.3g} pts/h"
    return f"can run now, but {best.candidate.label} comes first in the role's order"


def considered_to_dict(item: Considered) -> dict:
    c = item.candidate
    u = item.urgency
    return {
        "provider": c.provider,
        "model": c.model,
        "effort": c.effort,
        "group": c.group,
        "decision": str(item.verdict),
        "wait_until": iso(item.wait_until),
        "reasons": list(item.reasons),
        "urgency": None
        if u is None
        else {"per_hour": round(u.per_hour, 4), "at_risk": round(u.at_risk, 4), "deadline": iso(u.deadline)},
    }


def plan_to_dict(p: Plan) -> dict:
    c = p.candidate
    return {
        "role": p.role,
        "decision": str(p.decision),
        "provider": c.provider if c else None,
        "model": c.model if c else None,
        "effort": c.effort if c else None,
        "wait_until": iso(p.wait_until),
        "reasons": list(p.reasons),
        "considered": [considered_to_dict(item) for item in p.considered],
    }
