"""Pace in the planner: it only reorders candidates that pass every gate (AGENTS.md "Pace")."""

import random
from dataclasses import replace
from datetime import timedelta

from conftest import NOW
from quota_router.free_resets import FreeReset
from quota_router.model import ProviderReport, Status, Window
from quota_router.pace import PaceState, WindowPace
from quota_router.planner import Decision, Verdict, candidate_pace, pace_rank, plan, plan_to_dict
from quota_router.policy import DailySchedule, Floor, ProviderPolicy, reached
from quota_router.project import Candidate, Role


def h(hours: float):
    return NOW + timedelta(hours=hours)


def win(name, used, reset_hours, group=None):
    return Window(name, used, None if reset_hours is None else h(reset_hours), "test", NOW, group=group)


def rep(provider, *windows, status=Status.OK):
    details = {"ordinary_usage_allowed": True} if provider == "codex" else {}
    reason = None if status is Status.OK else "old"
    return ProviderReport(
        provider, status, "test", reason=reason, observed_at=NOW, windows=windows, details=details
    )


def wp(provider, w: Window, state: PaceState, projected=None, target=99.0) -> WindowPace:
    if projected is None:
        projected = {PaceState.HOT: 140.0, PaceState.COLD: 40.0, PaceState.ON_PACE: 95.0}[state]
    return WindowPace(
        provider=provider,
        group=w.group,
        window=w.name,
        resets_at=w.resets_at,
        used=w.used_percent,
        per_hour=0.5,
        projected=projected,
        target=target,
        free_resets=0,
        state=state,
        hours_early=49.0 if state is PaceState.HOT else None,
        points_unused=59.0 if state is PaceState.COLD else None,
        readings=10,
        basis_hours=72.0,
    )


def key(provider, w: Window):
    return (provider, w.group, w.name)


CLAUDE = Candidate("claude", "opus", "high")
CODEX = Candidate("codex", "sol", "xhigh", group="codex")
GEMINI = Candidate("gemini", "neon", "high", group="G")


def role(*candidates, allow_wait=True):
    return Role("r", candidates, allow_wait=allow_wait)


def run(r, reports, pace=None, policies=None, running=None, free=()):
    return plan(r, reports, policies or {}, list(free), running or {}, NOW, (), pace=pace)


# Reordering among candidates that can run ----------------------------------------------------------------------

CODEX_W = win("weekly", 55, 45, "codex")  # urgency 45 / 45 = 1.0 pt/h
GEMINI_W = win("weekly", 80, 80, "G")  # urgency 20 / 80 = 0.25 pt/h
REPORTS = {"codex": rep("codex", CODEX_W), "gemini": rep("gemini", GEMINI_W)}


def test_without_pace_urgency_decides():
    p = run(role(CODEX, GEMINI), REPORTS)
    assert p.candidate == CODEX


def test_tier_beats_pace_urgency_and_list_order():
    fallback = replace(CODEX, tier=3)
    pace = {
        key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.COLD),
        key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.HOT),
    }
    p = run(role(fallback, GEMINI), REPORTS, pace)
    assert p.candidate == GEMINI
    skipped, chosen = p.considered
    assert skipped.verdict is Verdict.OUTRANKED
    assert skipped.reasons[0] == "can run now, but gemini/neon in tier 1 takes priority over tier 3"
    assert skipped.pace.state is PaceState.COLD and "pace is hot" in chosen.reasons[0]


def test_blocked_first_tier_falls_back_to_pace_within_next_runnable_tier():
    sol, neon = replace(CODEX, tier=3), replace(GEMINI, tier=3)
    pace = {key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.COLD)}
    p = run(role(CLAUDE, sol, neon), REPORTS, pace)
    assert p.candidate == neon
    assert [item.verdict for item in p.considered] == [Verdict.HOLD, Verdict.OUTRANKED, Verdict.RUN]
    assert "pace ranks" in p.considered[1].reasons[0]


def test_cold_runs_before_a_higher_urgency_without_pace():
    p = run(role(CODEX, GEMINI), REPORTS, {key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.COLD)})
    assert (p.decision, p.candidate) == (Decision.RUN, GEMINI)
    pace_reason = "pace cold: windows[0] weekly projects 40% at reset vs target 99%, ~59 pts unused"
    assert p.reasons == (
        "can run now; urgency 0.25 pts/h (20 pts expire unused by 2026-12-14T03:03:24Z)",
        pace_reason,
    )
    codex, gemini = p.considered
    assert codex.verdict is Verdict.OUTRANKED
    assert codex.reasons == ("can run now, but pace ranks gemini/neon (cold) before it (no pace)",)
    assert gemini.reasons == p.reasons and gemini.pace.state is PaceState.COLD


def test_hot_ranks_after_on_pace_and_no_pace():
    hot = {key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.HOT)}
    p = run(role(CODEX, GEMINI), REPORTS, hot)
    assert p.candidate == GEMINI
    assert p.considered[0].reasons == (
        "can run now, but pace ranks gemini/neon (no pace) before it (hot)",
        "pace hot: windows[0] weekly projects 140% at reset vs target 99%, reached ~49h early",
    )
    on_pace = {**hot, key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.ON_PACE)}
    p = run(role(CODEX, GEMINI), REPORTS, on_pace)
    assert p.candidate == GEMINI and p.considered[1].reasons[1].startswith("pace on pace: ")


def test_all_hot_still_runs_the_most_urgent_candidate_with_a_warning():
    hot = {
        key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.HOT),
        key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.HOT),
    }
    p = run(role(GEMINI, CODEX), REPORTS, hot)
    assert (p.decision, p.candidate, p.wait_until) == (Decision.RUN, CODEX, None)
    chosen = p.considered[1]
    assert chosen.urgency.per_hour == 1 and chosen.reasons == p.reasons
    assert "hot" in p.reasons[0] and "Slow down" in p.reasons[0]
    assert "unused" not in " ".join(p.reasons)


def test_hot_five_hour_warning_takes_precedence_over_a_cold_week():
    five = win("five_hour", 60, 3)
    week = win("seven_day", 10, 100)
    pace = {
        key("claude", five): wp("claude", five, PaceState.HOT),
        key("claude", week): wp("claude", week, PaceState.COLD),
    }
    p = run(role(CLAUDE), {"claude": rep("claude", week, five)}, pace)
    assert p.decision is Decision.RUN and "hot" in p.reasons[0]
    assert "windows[1] five_hour" in p.reasons[1] and "unused" not in " ".join(p.reasons)
    assert len(p.considered[0].pace.windows) == 2


def test_urgency_decides_inside_a_pace_group():
    both = {
        key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.COLD),
        key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.COLD),
    }
    p = run(role(GEMINI, CODEX), REPORTS, both)
    assert p.candidate == CODEX
    assert p.considered[0].reasons[0] == "can run now, but urgency 0.25 < 1 pts/h of codex/sol"


def test_a_hot_five_hour_window_makes_the_candidate_hot_but_a_cold_one_alone_does_not_promote():
    five = win("five_hour", 10, 3)
    week = win("seven_day", 40, 100)
    claude = rep("claude", five, week)
    reports = {**REPORTS, "claude": claude}
    hot = {key("claude", five): wp("claude", five, PaceState.HOT)}
    assert candidate_pace(claude, CLAUDE, hot).state is PaceState.HOT
    cold_five = {key("claude", five): wp("claude", five, PaceState.COLD)}
    assert candidate_pace(claude, CLAUDE, cold_five).state is PaceState.ON_PACE
    assert run(role(CLAUDE, CODEX), reports, cold_five).candidate == CODEX  # urgency, as without pace
    cold_week = {key("claude", week): wp("claude", week, PaceState.COLD)}
    assert run(role(CODEX, CLAUDE), reports, cold_week).candidate == CLAUDE


# Pace never changes a gate --------------------------------------------------------------------------------------


def test_pace_never_runs_a_waiting_candidate():
    full = win("weekly", 99.5, 45, "codex")
    reports = {"codex": rep("codex", full)}
    pace = {key("codex", full): wp("codex", full, PaceState.COLD)}
    off, on = run(role(CODEX), reports), run(role(CODEX), reports, pace)
    assert on.decision is Decision.WAIT and (on.reasons, on.wait_until) == (off.reasons, off.wait_until)
    assert on.considered[0].reasons == off.considered[0].reasons and on.considered[0].pace is not None


def test_pace_never_runs_a_held_or_vetoed_candidate():
    stale = rep("codex", CODEX_W, status=Status.STALE)
    pace = {key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.COLD)}
    assert run(role(CODEX), {"codex": stale}, pace).decision is Decision.HOLD
    spent = win("weekly", 100, 45, "codex")
    pace = {key("codex", spent): wp("codex", spent, PaceState.COLD)}
    assert run(role(CODEX), {"codex": rep("codex", spent)}, pace).decision is Decision.VETO


def test_no_pace_is_exactly_the_plan_without_pace():
    p = run(role(CODEX, GEMINI), REPORTS)
    assert run(role(CODEX, GEMINI), REPORTS, {}) == p == run(role(CODEX, GEMINI), REPORTS, None)
    assert all(c.pace is None for c in p.considered)


# Pace applies only to the candidate's own windows ---------------------------------------------------------------


def test_another_pools_pace_never_applies():
    a, b = win("weekly", 50, 45, "A"), win("weekly", 50, 45, "B")
    report = rep("codex", a, b)
    cand = Candidate("codex", "sol", "high", group="A")
    assert candidate_pace(report, cand, {key("codex", b): wp("codex", b, PaceState.COLD)}) is None
    assert candidate_pace(report, cand, {key("codex", a): wp("codex", a, PaceState.COLD)}).state is PaceState.COLD
    ungrouped = Candidate("codex", "sol", "high")
    assert candidate_pace(report, ungrouped, {key("codex", a): wp("codex", a, PaceState.COLD)}) is None


def test_another_providers_or_windows_pace_never_applies():
    w = win("seven_day", 40, 100)
    claude = rep("claude", w)
    other = win("weekly", 40, 100)
    weekly_pace = {("claude", None, "weekly"): wp("claude", other, PaceState.COLD)}
    assert candidate_pace(claude, CLAUDE, weekly_pace) is None
    wrong_provider = wp("codex", w, PaceState.COLD)
    assert candidate_pace(claude, CLAUDE, {key("claude", w): wrong_provider}) is None


def test_pace_for_another_reset_time_never_applies():
    w = win("seven_day", 40, 100)
    earlier = wp("claude", win("seven_day", 40, 99), PaceState.HOT)
    assert candidate_pace(rep("claude", w), CLAUDE, {key("claude", w): earlier}) is None


def test_pace_needs_an_ok_reading():
    w = win("seven_day", 40, 100)
    pace = {key("claude", w): wp("claude", w, PaceState.COLD)}
    assert candidate_pace(rep("claude", w, status=Status.STALE), CLAUDE, pace) is None
    assert candidate_pace(None, CLAUDE, pace) is None


def test_pace_reasons_carry_no_vendor_text():
    secret = "Pool X"
    w = win("weekly", 50, 45, secret)
    cand = Candidate("codex", "sol", "high", group=secret)
    p = run(role(cand), {"codex": rep("codex", w)}, {key("codex", w): wp("codex", w, PaceState.HOT)})
    text = " ".join([*p.reasons, *(r for item in p.considered for r in item.reasons)])
    assert "pace hot: windows[0] weekly" in text and "Pool" not in text


def test_plan_to_dict_pace_object():
    p = run(role(CODEX, GEMINI), REPORTS, {key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.COLD)})
    doc = plan_to_dict(p)
    assert doc["considered"][0]["pace"] is None
    assert doc["considered"][1]["pace"] == {
        "state": "cold",
        "windows": [
            {
                "window": "weekly",
                "group": "G",
                "state": "cold",
                "used_percent": 80,
                "projected": 40.0,
                "target": 99.0,
                "free_resets": 0,
                "per_hour": 0.5,
                "hours_early": None,
                "points_unused": 59.0,
                "readings": 10,
                "basis_hours": 72.0,
            }
        ],
    }


# Property: pace never changes which candidates pass the gates, or the plan's decision ---------------------------

GROUPS = {"claude": None, "codex": "codex", "gemini": "G"}
WEEKLY = {"claude": "seven_day", "codex": "weekly", "gemini": "weekly"}
POOL = [
    Candidate("claude", "opus", "high"),
    Candidate("claude", "sonnet", "low"),
    Candidate("codex", "sol", "xhigh", group="codex"),
    Candidate("codex", "astra", "high", group="codex"),
    Candidate("codex", "ungrouped", "high"),
    Candidate("gemini", "neon", "high", group="G"),
    Candidate("gemini", "other-pool", "high", group="H"),
]


def random_case(rng: random.Random):
    reports, pace = {}, {}
    for provider, group in GROUPS.items():
        if rng.random() < 0.1:
            continue  # no reading
        status = rng.choice([Status.OK] * 6 + [Status.STALE, Status.UNKNOWN])
        windows = []
        for name in rng.sample([WEEKLY[provider], "five_hour"], k=rng.randint(0, 2)):
            # Mostly healthy windows, so plans often have several candidates that can run; edges included.
            edge = [0, 13, 26, 39, 52, 65, 78, 79.9, 80, 91, 94.9, 95, 98.9, 99, 99.9, 100]
            used = rng.choice(edge) if rng.random() < 0.35 else round(rng.uniform(0, 90), 2)
            reset = (
                rng.choice([None, -1, 0, 0.5])
                if rng.random() < 0.15
                else rng.choice([3, 12, 24, 45, 48, 72, 120, 144, 160, 168, 170])
            )
            windows.append(win(name, used, reset, group))
        if status is Status.UNKNOWN:
            windows = []
        details = {}
        if provider == "codex":
            details["ordinary_usage_allowed"] = rng.choice([True, True, True, False, None])
            details["spend_control_reached"] = rng.random() < 0.1
        if provider == "claude":
            details["is_using_overage"] = rng.random() < 0.1
        reason = None if status is Status.OK else "x"
        reports[provider] = ProviderReport(
            provider, status, "t", reason=reason, observed_at=NOW, windows=tuple(windows), details=details
        )
        for w in windows:
            if w.resets_at is None or rng.random() < 0.2:
                continue
            state = rng.choice(list(PaceState))
            p = wp(provider, w, state, projected=rng.uniform(-50, 300), target=rng.choice([80.0, 99.0, 199.0]))
            if rng.random() < 0.1:  # a stale pace entry for an earlier window: never applies
                p = wp(provider, win(w.name, 1, 999, w.group), state)
            pace[key(provider, w)] = p
        if rng.random() < 0.2:  # pace for windows no candidate has
            ghost = win("weekly", 1, 50, "elsewhere")
            pace[key(provider, ghost)] = wp(provider, ghost, rng.choice(list(PaceState)))
    policies = {}
    for provider in GROUPS:
        if rng.random() < 0.5:
            with_floor = provider == "claude" and rng.random() < 0.5
            floor = Floor("five_hour", rng.choice([0, 20, 50])) if with_floor else None
            stop_choices = [{}, {"five_hour": 90}, {WEEKLY[provider]: 98}]
            if provider == "claude":
                sched = DailySchedule(rng.choice([10.0, 13.0, 15.0, 20.0]), rng.choice([50.0, 80.0, 99.0, 100.0]))
                stop_choices.extend([{"seven_day": sched}, {"five_hour": 90, "seven_day": sched}])
            policies[provider] = ProviderPolicy(
                stop_at=rng.choice(stop_choices),
                orchestrator=floor is not None,
                orchestrator_floor=floor,
                allow_credits=rng.random() < 0.2,
                max_concurrent=rng.choice([None, 1, 2]),
            )
    running = {p: rng.randint(0, 2) for p in GROUPS}
    free = [FreeReset(rng.choice(list(GROUPS)), h(rng.choice([-1, 2, 30, 200]))) for _ in range(rng.randint(0, 3))]
    candidates = tuple(rng.sample(POOL, k=rng.randint(1, len(POOL))))
    r = Role("r", candidates, exclude_authors=rng.random() < 0.5, allow_wait=rng.random() < 0.7)
    exclude = rng.sample(["opus", "sol", "neon"], k=rng.randint(0, 1))
    return r, reports, policies, free, running, exclude, pace


RUNNABLE = (Verdict.RUN, Verdict.OUTRANKED)


def test_property_pace_and_tiers_only_reorder_candidates_that_pass_the_gates():
    rng = random.Random(12)
    tiers = random.Random(23)
    decisions = set()
    reordered = 0
    for _ in range(3000):
        r, reports, policies, free, running, exclude, pace = random_case(rng)
        off = plan(r, reports, policies, free, running, NOW, exclude)
        on = plan(r, reports, policies, free, running, NOW, exclude, pace=pace)
        assert plan(r, reports, policies, free, running, NOW, exclude, pace={}) == off
        assert on.decision is off.decision and on.wait_until == off.wait_until
        decisions.add(off.decision)
        runnable_off = {i for i, c in enumerate(off.considered) if c.verdict in RUNNABLE}
        runnable_on = {i for i, c in enumerate(on.considered) if c.verdict in RUNNABLE}
        assert runnable_on == runnable_off
        for a, b in zip(off.considered, on.considered, strict=True):
            assert a.candidate == b.candidate and a.urgency == b.urgency
            if a.verdict not in RUNNABLE:  # gated candidates are untouched, reasons included
                assert (b.verdict, b.reasons, b.wait_until) == (a.verdict, a.reasons, a.wait_until)
        if off.decision is Decision.RUN:
            assert on.candidate in {c.candidate for c in off.considered if c.verdict in RUNNABLE}
            ranks = [pace_rank(c) for c in on.considered if c.verdict in RUNNABLE]
            chosen = next(c for c in on.considered if c.verdict is Verdict.RUN)
            assert pace_rank(chosen) == min(ranks)
            reordered += on.candidate != off.candidate
        else:
            assert on.reasons == off.reasons and on.candidate is None

        candidates = tuple(replace(c, tier=tiers.randint(1, 4)) for c in r.candidates)
        tiered = plan(replace(r, candidates=candidates), reports, policies, free, running, NOW, exclude, pace=pace)
        assert tiered.decision is off.decision and tiered.wait_until == off.wait_until
        assert {i for i, c in enumerate(tiered.considered) if c.verdict in RUNNABLE} == runnable_off
        for i, item in enumerate(on.considered):
            if i not in runnable_off:
                assert tiered.considered[i] == replace(item, candidate=candidates[i])
        if runnable_off:
            best_tier = min(candidates[i].tier for i in runnable_off)
            assert tiered.candidate in {candidates[i] for i in runnable_off if candidates[i].tier == best_tier}
        else:
            assert tiered.candidate is None and tiered.reasons == off.reasons
    # The generator reaches every decision and pace really reorders some plans.
    assert decisions == set(Decision) and reordered > 30


def test_property_daily_schedule_never_turns_a_blocked_candidate_into_run():
    """Replacing a fixed cap `max` with DailySchedule(per_day, max) only tightens or equals the gate (since
    min(max, per_day * day) <= max and missing resets_at holds). So a candidate blocked under fixed `max` can
    never become runnable under the schedule, and any scheduled wait_until stays in (NOW, max_reset]."""
    rng = random.Random(49)
    tightened = 0
    for _ in range(3000):
        r, reports, policies, free, running, exclude, pace = random_case(rng)
        per_day = rng.choice([5.0, 13.0, 14.5, 20.0, 50.0, 100.0])
        cap = rng.choice([40.0, 80.0, 99.0, 100.0])
        base_claude = policies.get("claude", ProviderPolicy())
        fixed_stop = {k: v for k, v in base_claude.stop_at.items() if k != "seven_day"}
        fixed_policies = {**policies, "claude": replace(base_claude, stop_at={**fixed_stop, "seven_day": cap})}
        sched = DailySchedule(per_day=per_day, max=cap)
        sched_policies = {**policies, "claude": replace(base_claude, stop_at={**fixed_stop, "seven_day": sched})}

        fixed_plan = plan(r, reports, fixed_policies, free, running, NOW, exclude, pace=pace)
        sched_plan = plan(r, reports, sched_policies, free, running, NOW, exclude, pace=pace)

        for a, b in zip(fixed_plan.considered, sched_plan.considered, strict=True):
            assert a.candidate == b.candidate
            if a.candidate.provider != "claude":
                # Non-Claude candidates keep identical gate verdicts (RUN/OUTRANKED may swap if Claude drops).
                assert (a.verdict in RUNNABLE) == (b.verdict in RUNNABLE)
                continue
            if a.verdict not in RUNNABLE:
                assert b.verdict not in RUNNABLE, f"schedule unblocked {a} -> {b}"
            elif b.verdict not in RUNNABLE:
                tightened += 1
            if b.verdict in RUNNABLE:
                # Whenever Claude runs under a schedule, the reading is OK, seven_day has a future reset, and
                # usage is strictly below today's effective limit (with EPS).
                rep_c = reports["claude"]
                assert rep_c.status is Status.OK
                w7 = next(w for w in rep_c.windows if w.name == "seven_day")
                assert w7.resets_at is not None and w7.resets_at > NOW
                eff_limit, _ = sched.effective_at(w7.resets_at, NOW)
                assert not reached(w7.used_percent, eff_limit)
            if b.verdict is Verdict.WAIT and b.wait_until is not None:
                resets = [w.resets_at for w in reports["claude"].windows if w.resets_at is not None]
                assert NOW < b.wait_until <= max(resets)
    assert tightened > 50


# advise suggestions (commands.suggest) from plans computed with pace ---------------------------------------------

CLAUDE_W = win("seven_day", 60, 96)
SUGGEST_REPORTS = {**REPORTS, "claude": rep("claude", CLAUDE_W)}


def suggestions(roles, pace):
    from quota_router.commands import suggest

    plans = [(r, run(r, SUGGEST_REPORTS, pace)) for r in roles]
    return [(s.kind, s.role, s.candidate, s.to) for s in suggest(plans)]


def test_suggest_routes_to_a_cold_alternative_before_an_on_pace_one():
    pace = {
        key("claude", CLAUDE_W): wp("claude", CLAUDE_W, PaceState.HOT),
        key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.ON_PACE),
        key("gemini", GEMINI_W): wp("gemini", GEMINI_W, PaceState.COLD),
    }
    r = Role("rev", (CLAUDE, CODEX, GEMINI))
    assert suggestions([r], pace)[0] == ("route", "rev", "claude/opus", "gemini/neon")
    pace[key("gemini", GEMINI_W)] = wp("gemini", GEMINI_W, PaceState.HOT)
    assert suggestions([r], pace) == [("route", "rev", "claude/opus", "codex/sol")]


def test_suggest_warns_when_no_alternative_is_cold_or_on_pace():
    # An alternative without pace is not advice: nothing says it has room.
    pace = {key("claude", CLAUDE_W): wp("claude", CLAUDE_W, PaceState.HOT)}
    r = Role("rev", (CLAUDE, CODEX))
    assert suggestions([r], pace) == [("warning", "rev", "claude/opus", None)]


def test_suggest_nothing_when_the_first_runnable_candidate_is_not_hot():
    pace = {key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.HOT)}
    assert suggestions([Role("rev", (CLAUDE, CODEX))], pace) == []


def test_suggest_promotes_a_cold_pool_only_when_no_role_lists_it_first():
    pace = {key("codex", CODEX_W): wp("codex", CODEX_W, PaceState.COLD)}
    second = Role("rev", (CLAUDE, CODEX, Candidate("codex", "astra", "high", group="codex")))
    assert suggestions([second], pace) == [
        ("promote", "rev", "codex/sol", None),
        ("promote", "rev", "codex/astra", None),
    ]
    first = Role("coder", (CODEX,))
    assert suggestions([second, first], pace) == []
