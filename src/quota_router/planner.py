"""The planner: which candidate of a role should run a job now, or when to wait. Pure and deterministic.

`plan()` takes provider reports, per-provider policies, the free-reset inventory, running-job counts, `now` and
an optional advisory pace map (pace.py), and returns a Plan. It reads nothing and estimates no job costs; the rule
is documented in README.md ("Decision rule") and every branch is tested in tests/test_planner.py. Pace only
reorders candidates that already pass every gate (AGENTS.md "Pace").
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum

from . import pace as pacing
from .free_resets import FreeReset
from .model import NORMALIZED_NAMES, ProviderReport, Status, Window, iso
from .pace import PaceKey, PaceState, WindowPace
from .policy import WEEK_DAYS, DailySchedule, ProviderPolicy, fmt_pct, reached
from .project import Candidate, Role

WEEKLY_NAMES = ("weekly", "seven_day")

# `plan --json` has its own schema version (`status --json` stays at model.SCHEMA_VERSION). Version 2 replaced
# version 1's `urgency.budget` (weekly remainder plus every counted free reset) with `urgency.at_risk` (the quota
# expiring unused by the highest-scoring deadline). Version 3 added `considered[].pace`, and pace may reorder
# candidates that can run now. Version 4 adds strict tiers (`considered[].tier`) and `next_check_at`.
PLAN_SCHEMA_VERSION = 4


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
class CandidatePace:
    """The advisory pace of a candidate's windows (only windows of its own pool, at the reading's reset)."""

    state: PaceState
    windows: tuple[tuple[str, WindowPace], ...]  # (positional label, pace)

    @property
    def reason(self) -> str:
        # A cold window's unused quota would contradict the warning about a hot one.
        return f"pace {pacing.state_text(self.state)}: " + "; ".join(
            pacing.describe(label, p)
            for label, p in self.windows
            if self.state is not PaceState.HOT or p.state is PaceState.HOT
        )


@dataclass(frozen=True)
class ActiveSchedule:
    """One configured daily stop_at schedule and its resolved limit/day at decision time (if known)."""

    window: str
    per_day: float
    max: float
    effective: float | None = None
    day: int | None = None

    @property
    def label(self) -> str:
        return DailySchedule(self.per_day, self.max).describe(self.day)


@dataclass(frozen=True)
class Considered:
    candidate: Candidate
    verdict: Verdict
    reasons: tuple[str, ...]
    wait_until: datetime | None = None
    urgency: Urgency | None = None
    pace: CandidatePace | None = None
    stop_schedules: tuple[ActiveSchedule, ...] = ()


@dataclass(frozen=True)
class Plan:
    role: str
    decision: Decision
    candidate: Candidate | None
    wait_until: datetime | None
    reasons: tuple[str, ...]
    considered: tuple[Considered, ...] = field(default=())

    @property
    def next_check_at(self) -> datetime | None:
        """Earliest timed candidate wait, even when the plan itself has no wait time."""
        return min((item.wait_until for item in self.considered if item.wait_until is not None), default=None)


def _label(report: ProviderReport, w: Window) -> str:
    """Name a window by position plus our own normalized name. Vendor text (group names, unrecognized window
    names, bucket ids) never appears in a reason; `status` shows it in its table."""
    i = report.windows.index(w)
    return f"windows[{i}] {w.name}" if w.name in NORMALIZED_NAMES else f"windows[{i}]"


def _pct(value: float) -> str:
    return fmt_pct(value)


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
        if reached(w.used_percent, 100)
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


def _configured_schedules(policy: ProviderPolicy) -> tuple[ActiveSchedule, ...]:
    return tuple(
        ActiveSchedule(window=name, per_day=entry.per_day, max=entry.max)
        for name, entry in policy.stop_at.items()
        if isinstance(entry, DailySchedule)
    )


def _resolved_schedules(
    policy: ProviderPolicy, windows: list[Window], now: datetime
) -> tuple[ActiveSchedule, ...]:
    by_name = {w.name: w for w in windows}
    out: list[ActiveSchedule] = []
    for name, entry in policy.stop_at.items():
        if not isinstance(entry, DailySchedule):
            continue
        w = by_name.get(name)
        if w is not None and w.resets_at is not None and w.resets_at > now:
            limit, day = entry.effective_at(w.resets_at, now)
            out.append(ActiveSchedule(window=name, per_day=entry.per_day, max=entry.max, effective=limit, day=day))
        else:
            out.append(ActiveSchedule(window=name, per_day=entry.per_day, max=entry.max))
    return tuple(out)


def evaluate(
    candidate: Candidate,
    report: ProviderReport | None,
    policy: ProviderPolicy,
    running: int,
    now: datetime,
) -> Considered:
    """Rule 1 for one candidate: hold, veto, wait, or (provisionally) run."""
    c = candidate
    schedules = _configured_schedules(policy)

    def done(verdict: Verdict, reasons: list[str], until: datetime | None = None) -> Considered:
        return Considered(c, verdict, tuple(reasons), until, stop_schedules=schedules)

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

    schedules = _resolved_schedules(policy, windows, now)

    if not policy.allow_credits:
        draws = credit_draw(report, windows)
        if draws:
            return done(Verdict.VETO, draws)
        missing = [key for key in REQUIRED_TRUE.get(report.provider, ()) if report.details.get(key) is not True]
        if missing:
            return done(Verdict.HOLD, [f"vendor did not report {key} = true" for key in missing])

    blocking: list[tuple[Window, str, datetime | None]] = []
    unknown_reset: list[str] = []
    for w in windows:
        eff = policy.effective_stop(w.name, w.resets_at, now)
        if eff.limit is None:
            label = _label(report, w)
            if label not in unknown_reset:
                unknown_reset.append(label)
            continue
        if reached(w.used_percent, eff.limit):
            detail = f"{_pct(eff.limit)} ({eff.schedule.describe(eff.day)})" if eff.schedule else _pct(eff.limit)
            reason = f"{_label(report, w)} at {_pct(w.used_percent)} >= stop_at {detail}"
            if eff.schedule and eff.wait_until != w.resets_at:
                next_limit = eff.schedule.limit_for_day(eff.day + 1)
                reason += f", limit rises to {_pct(next_limit)} at {iso(eff.wait_until)}"
            elif eff.wait_until:
                reason += f" until {iso(eff.wait_until)}"
            blocking.append((w, reason, eff.wait_until))
    if floor is not None:
        limit = 100 - floor.reserve
        for w in windows:
            if w.name == floor.window and reached(w.used_percent, limit):
                reason = (
                    f"{_label(report, w)} at {_pct(w.used_percent)} reached the orchestrator floor ({_pct(limit)})"
                )
                if w.resets_at:
                    reason += f" until {iso(w.resets_at)}"
                blocking.append((w, reason, w.resets_at))
    reasons = [text for _, text, _ in blocking]
    for w, _, until in blocking:
        if until is None:
            label = _label(report, w)
            if label not in unknown_reset:
                unknown_reset.append(label)
    if unknown_reset:
        return done(Verdict.HOLD, [*reasons, f"no reset time reported for {', '.join(unknown_reset)}"])
    full = policy.max_concurrent is not None and running >= policy.max_concurrent
    if full:
        # A running job can outlast any reset, so there is no time at which every blocker surely clears.
        reasons.append(f"{running} of {policy.max_concurrent} jobs running; re-plan when one ends")
        return done(Verdict.WAIT, reasons)
    if blocking:
        # Recheck after every blocker has reset or stepped up. A higher limit can still block.
        return done(Verdict.WAIT, reasons, max(until for _, _, until in blocking))
    return done(Verdict.RUN, [])


def plan(
    role: Role,
    reports: Mapping[str, ProviderReport],
    policies: Mapping[str, ProviderPolicy],
    free_resets: Sequence[FreeReset],
    running: Mapping[str, int],
    now: datetime,
    exclude: Iterable[str] = (),
    pace: Mapping[PaceKey, WindowPace] | None = None,
) -> Plan:
    """Rank runnable candidates by tier, then advisory pace and urgency within that tier.
    Neither tier nor pace affects the gates."""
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
        report = reports.get(c.provider)
        result = evaluate(c, report, policy, running.get(c.provider, 0), now)
        cp = candidate_pace(report, c, pace)
        if result.verdict is Verdict.RUN:
            u = urgency(relevant_windows(reports[c.provider], c), free_resets, c.provider, now)
            result = replace(result, urgency=u, pace=cp)
            runnable.append(len(considered))
        elif cp is not None:
            result = replace(result, pace=cp)
        considered.append(result)

    def finish(decision: Decision, chosen: Candidate | None, until: datetime | None, reasons: list[str]) -> Plan:
        return Plan(role.name, decision, chosen, until, tuple(notes + reasons), tuple(considered))

    if runnable:
        # Rule 2: lowest tier first. Within a pace group, missing urgency ranks last and ties keep order.
        def rank(pos: int) -> tuple[int, int, bool, float, int]:
            item = considered[pos]
            u = item.urgency
            return (item.candidate.tier, pace_rank(item), u is None, -u.per_hour if u else 0.0, pos)

        best_pos, *others = sorted(runnable, key=rank)
        best = considered[best_pos]
        for pos in others:
            item = considered[pos]
            reasons = (_outranked_reason(item, best), *_pace_reasons(item))
            considered[pos] = replace(item, verdict=Verdict.OUTRANKED, reasons=reasons)
        chosen = [_chosen_reason(best), *_pace_reasons(best)]
        considered[best_pos] = replace(best, verdict=Verdict.RUN, reasons=tuple(chosen))
        return finish(Decision.RUN, best.candidate, None, chosen)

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
            if until is None:
                when = "re-plan when a running job ends"
            elif any(item.stop_schedules and item.wait_until == until for item in waits):
                when = f"re-plan at {iso(until)}"
            else:
                when = f"earliest start {iso(until)}"
            return finish(
                Decision.HOLD,
                None,
                None,
                [f"role {role.name} does not allow waiting (allow_wait = false); {when}", *lines(Verdict.WAIT)],
            )
        return finish(Decision.WAIT, None, until, lines(Verdict.WAIT))
    return finish(Decision.VETO, None, None, lines(Verdict.VETO))


def _chosen_reason(item: Considered) -> str:
    if item.pace is not None and item.pace.state is PaceState.HOT:
        return "can run now, but pace is hot. Slow down to avoid running out early"
    u = item.urgency
    if u is None:
        return "can run now; no weekly window, so ranked by candidate order"
    return f"can run now; urgency {u.per_hour:.3g} pts/h ({u.at_risk:.4g} pts expire unused by {iso(u.deadline)})"


def candidate_pace(
    report: ProviderReport | None, candidate: Candidate, pace: Mapping[PaceKey, WindowPace] | None
) -> CandidatePace | None:
    """The pace of the candidate's own windows: an `ok` reading's windows in the candidate's group (or, without
    a group, its ungrouped windows), each matched on provider, group, name and the reading's reset time. So a
    pool's or another window's pace never applies to it."""
    if not pace or report is None or report.status is not Status.OK:
        return None
    found = []
    for w in report.windows:
        if w.group != candidate.group:
            continue
        p = pace.get(pacing.pace_key(candidate.provider, w.group, w.name))
        if p is not None and p.provider == candidate.provider and p.resets_at == w.resets_at:
            found.append((_label(report, w), p))
    state = pacing.combined_state(p for _, p in found)
    return None if state is None else CandidatePace(state, tuple(found))


def pace_rank(item: Considered) -> int:
    return pacing.RANK[None if item.pace is None else item.pace.state]


def _pace_reasons(item: Considered) -> list[str]:
    return [] if item.pace is None else [item.pace.reason]


def _outranked_reason(item: Considered, best: Considered) -> str:
    if best.candidate.tier < item.candidate.tier:
        return (
            f"can run now, but {best.candidate.label} in tier {best.candidate.tier} "
            f"takes priority over tier {item.candidate.tier}"
        )
    u, b = item.urgency, best.urgency
    if pace_rank(best) < pace_rank(item):
        mine = pacing.state_text(None if item.pace is None else item.pace.state)
        theirs = pacing.state_text(None if best.pace is None else best.pace.state)
        return f"can run now, but pace ranks {best.candidate.label} ({theirs}) before it ({mine})"
    if u is not None and b is not None and u.per_hour < b.per_hour:
        return f"can run now, but urgency {u.per_hour:.3g} < {b.per_hour:.3g} pts/h of {best.candidate.label}"
    if u is None and b is not None:
        return f"can run now, but has no weekly window; {best.candidate.label} has urgency {b.per_hour:.3g} pts/h"
    return f"can run now, but {best.candidate.label} comes first in the role's order"


def considered_to_dict(item: Considered) -> dict:
    c = item.candidate
    u = item.urgency
    doc = {
        "provider": c.provider,
        "model": c.model,
        "effort": c.effort,
        "group": c.group,
        "tier": c.tier,
        "decision": str(item.verdict),
        "wait_until": iso(item.wait_until),
        "reasons": list(item.reasons),
        "urgency": None
        if u is None
        else {"per_hour": round(u.per_hour, 4), "at_risk": round(u.at_risk, 4), "deadline": iso(u.deadline)},
        "pace": None
        if item.pace is None
        else {
            "state": str(item.pace.state),
            "windows": [pacing.window_pace_to_dict(p) for _, p in item.pace.windows],
        },
    }
    if item.stop_schedules:
        doc["stop_at"] = {
            s.window: {
                "effective": s.effective,
                "per_day": s.per_day,
                "max": s.max,
                "day": s.day,
                "days": WEEK_DAYS,
                "label": s.label,
            }
            for s in item.stop_schedules
        }
    return doc


def plan_to_dict(p: Plan) -> dict:
    c = p.candidate
    return {
        "role": p.role,
        "decision": str(p.decision),
        "provider": c.provider if c else None,
        "model": c.model if c else None,
        "effort": c.effort if c else None,
        "wait_until": iso(p.wait_until),
        "next_check_at": iso(p.next_check_at),
        "reasons": list(p.reasons),
        "considered": [considered_to_dict(item) for item in p.considered],
    }
