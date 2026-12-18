from datetime import UTC, datetime, timedelta

import pytest

from conftest import NOW
from quota_router.free_resets import FreeReset
from quota_router.model import Credits, ProviderReport, Status, Window, unknown
from quota_router.planner import Decision, Verdict, plan, plan_to_dict, urgency
from quota_router.policy import DailySchedule, Floor, ProviderPolicy
from quota_router.project import Candidate, ProjectError, Role


def h(hours: float) -> datetime:
    return NOW + timedelta(hours=hours)


def win(name: str, used: float, reset_hours: float | None, group: str | None = None) -> Window:
    return Window(name, used, None if reset_hours is None else h(reset_hours), "test", NOW, group=group)


def rep(provider: str, *windows: Window, status=Status.OK, details=None, credits=None) -> ProviderReport:
    # Codex readings say whether included usage is allowed; the default here is the normal "yes".
    details = {**({"ordinary_usage_allowed": True} if provider == "codex" else {}), **(details or {})}
    return ProviderReport(
        provider,
        status,
        "test",
        reason=None if status is Status.OK else "old",
        observed_at=NOW,
        windows=windows,
        credits=credits,
        details=details,
    )


CLAUDE = Candidate("claude", "opus", "high")
CODEX = Candidate("codex", "sol", "xhigh")
GEMINI = Candidate("gemini", "neon", "high")


def role(*candidates: Candidate, exclude_authors=False, allow_wait=True) -> Role:
    return Role("r", candidates, exclude_authors=exclude_authors, allow_wait=allow_wait)


def run_plan(r: Role, reports, policies=None, free_resets=(), running=None, exclude=()):
    return plan(r, reports, policies or {}, list(free_resets), running or {}, NOW, exclude)


def verdicts(p) -> list[str]:
    return [str(c.verdict) for c in p.considered]


# Rule 1: per-candidate gates ---------------------------------------------------------------------------------


def test_runs_when_everything_is_fine():
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 40, 50))})
    assert (p.decision, p.candidate, p.wait_until) == (Decision.RUN, CODEX, None)
    assert verdicts(p) == ["run"]


@pytest.mark.parametrize("status", [Status.UNKNOWN, Status.STALE])
def test_unknown_or_stale_holds(status):
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 10, 2), status=status)})
    assert p.decision is Decision.HOLD
    assert f"claude is {status}: old" in p.reasons[0]


def test_unknown_provider_without_reading_holds():
    p = run_plan(role(CLAUDE), {})
    assert p.decision is Decision.HOLD and "claude: no reading" in p.reasons[0]


def test_unknown_report_holds():
    p = run_plan(role(CODEX), {"codex": unknown("codex", "x", "not logged in")})
    assert p.decision is Decision.HOLD and "not logged in" in p.reasons[0]


def test_reset_in_the_past_holds():
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 40, -0.01))})
    assert p.decision is Decision.HOLD and "the reading predates it" in p.reasons[0]


def test_reset_exactly_now_holds():
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 40, 0))})
    assert p.decision is Decision.HOLD


def test_window_at_exactly_100_vetoes():
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 100, 45))})
    assert p.decision is Decision.VETO and "draws on credits" in p.reasons[0]


def test_weekly_default_stop_is_99():
    assert run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 98.99, 45))}).decision is Decision.RUN
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 99, 45))})
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(45))
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("seven_day", 99.92, 45))})
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(45))


def test_window_just_below_100_with_stop_disabled_runs():
    policies = {"codex": ProviderPolicy(stop_at={"weekly": 100})}
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 99.99, 45))}, policies)
    assert p.decision is Decision.RUN


@pytest.mark.parametrize(
    ("key", "reason"),
    [
        ("spend_control_reached", "vendor reports spend_control_reached (credit spend control reached)"),
        ("codex_other.spend_control_reached", "vendor reports spend_control_reached on another bucket"),
    ],
)
def test_spend_control_reached_on_any_bucket_vetoes(key, reason):
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 10, 45), details={key: True})})
    assert p.decision is Decision.VETO and p.reasons == (f"codex/sol: {reason}",)
    ok = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 10, 45), details={key: False})})
    assert ok.decision is Decision.RUN


def test_vendor_credit_flag_vetoes_below_100():
    report = rep(
        "codex",
        win("weekly", 50, 45),
        details={"ordinary_usage_allowed": False},
        credits=Credits(True, False, "1336.5"),
    )
    p = run_plan(role(CODEX), {"codex": report})
    assert p.decision is Decision.VETO and "ordinary_usage_allowed = false" in p.reasons[0]


@pytest.mark.parametrize("details", [{}, {"ordinary_usage_allowed": None}])
def test_codex_without_included_usage_permission_holds(details):
    # B1: null or missing means the vendor hasn't said; percentages can't rule out a credit draw.
    report = ProviderReport(
        "codex", Status.OK, "test", observed_at=NOW, windows=(win("weekly", 40, 45),), details=details
    )
    p = run_plan(role(CODEX), {"codex": report})
    assert p.decision is Decision.HOLD
    assert p.reasons == ("codex/sol: vendor did not report ordinary_usage_allowed = true",)
    allowed = run_plan(role(CODEX), {"codex": report}, {"codex": ProviderPolicy(allow_credits=True)})
    assert allowed.decision is Decision.RUN


def test_overage_flag_vetoes():
    p = run_plan(
        role(CLAUDE), {"claude": rep("claude", win("five_hour", 10, 2), details={"is_using_overage": True})}
    )
    assert p.decision is Decision.VETO


def test_allow_credits_lifts_the_veto_but_stop_at_still_applies():
    reports = {"codex": rep("codex", win("weekly", 100, 45), details={"ordinary_usage_allowed": False})}
    allowed = {"codex": ProviderPolicy(allow_credits=True)}
    p = run_plan(role(CODEX), reports, allowed)
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(45))
    no_stop = {"codex": ProviderPolicy(allow_credits=True, stop_at={"weekly": 101})}
    assert run_plan(role(CODEX), reports, no_stop).decision is Decision.RUN


def test_five_hour_exactly_at_default_stop_waits():
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 95, 2), win("seven_day", 10, 100))})
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(2))
    assert "five_hour at 95% >= stop_at 95%" in p.reasons[0]


def test_five_hour_just_below_stop_runs():
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 94.99, 2), win("seven_day", 10, 100))})
    assert p.decision is Decision.RUN


def test_configured_stop_at_exactly_reached_waits():
    policies = {"gemini": ProviderPolicy(stop_at={"weekly": 99})}
    p = run_plan(role(GEMINI), {"gemini": rep("gemini", win("weekly", 99, 80))}, policies)
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(80))


def test_wait_until_is_the_latest_blocking_reset():
    report = rep("claude", win("five_hour", 96, 2), win("seven_day", 99.5, 30))
    policies = {"claude": ProviderPolicy(stop_at={"seven_day": 99})}
    p = run_plan(role(CLAUDE), {"claude": report}, policies)
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(30))


def test_blocking_window_without_reset_holds():
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 96, None))})
    assert p.decision is Decision.HOLD and "no reset time reported for windows[0] five_hour" in p.reasons[0]


FLOOR = {"claude": ProviderPolicy(orchestrator=True, orchestrator_floor=Floor("five_hour", 20))}


def test_orchestrator_floor_exactly_reached_waits():
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 80, 3), win("seven_day", 10, 90))}, FLOOR)
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(3))
    assert "orchestrator floor (80%)" in p.reasons[0]


def test_orchestrator_floor_just_below_runs():
    p = run_plan(
        role(CLAUDE), {"claude": rep("claude", win("five_hour", 79.9, 3), win("seven_day", 10, 90))}, FLOOR
    )
    assert p.decision is Decision.RUN


def test_orchestrator_floor_window_missing_holds():
    p = run_plan(role(CLAUDE), {"claude": rep("claude", win("seven_day", 10, 90))}, FLOOR)
    assert p.decision is Decision.HOLD
    assert "configured window five_hour (orchestrator floor) is not in the reading" in p.reasons[0]


@pytest.mark.parametrize("name", ["weekly", "wekly"])
def test_configured_stop_window_missing_holds(name):
    # B3: an explicit cap that can't be checked (absent or misspelled window) holds, naming the window.
    policies = {"codex": ProviderPolicy(stop_at={name: 80})}
    p = run_plan(role(CODEX), {"codex": rep("codex", win("five_hour", 10, 3))}, policies)
    assert p.decision is Decision.HOLD
    assert p.reasons == (f"codex/sol: configured window {name} is not in the reading",)


def test_default_stops_apply_only_to_windows_present():
    p = run_plan(role(CODEX), {"codex": rep("codex", win("five_hour", 10, 3))})
    assert p.decision is Decision.RUN


def test_zero_reserve_floor_is_the_full_window():
    floor = {"claude": ProviderPolicy(orchestrator=True, orchestrator_floor=Floor("five_hour", 0), stop_at={})}
    windows = (win("five_hour", 99.9, 3), win("seven_day", 10, 90))
    p = run_plan(role(CLAUDE), {"claude": rep("claude", *windows)}, floor)
    assert p.decision is Decision.WAIT  # the default five_hour stop (95) still applies


def test_max_concurrent_reached_waits_without_time():
    policies = {"codex": ProviderPolicy(max_concurrent=2)}
    reports = {"codex": rep("codex", win("weekly", 40, 50))}
    p = run_plan(role(CODEX), reports, policies, running={"codex": 2})
    assert (p.decision, p.wait_until) == (Decision.WAIT, None)
    assert "2 of 2 jobs running" in p.reasons[0]
    assert run_plan(role(CODEX), reports, policies, running={"codex": 1}).decision is Decision.RUN


def test_concurrency_and_a_window_block_together_wait_without_time():
    # B4: the running job can outlast the reset, so no time is given; the reset stays in the reasons.
    policies = {"claude": ProviderPolicy(max_concurrent=1)}
    reports = {"claude": rep("claude", win("five_hour", 96, 2), win("seven_day", 10, 90))}
    p = run_plan(role(CLAUDE), reports, policies, running={"claude": 1})
    assert (p.decision, p.wait_until) == (Decision.WAIT, None)
    (item,) = p.considered
    assert item.wait_until is None
    assert item.reasons == (
        "windows[0] five_hour at 96% >= stop_at 95% until 2026-12-10T21:03:24Z",
        "1 of 1 jobs running; re-plan when one ends",
    )


def test_one_of_two_blocking_windows_without_reset_holds():
    report = rep("claude", win("five_hour", 96, 2), win("seven_day", 99.5, None))
    p = run_plan(role(CLAUDE), {"claude": report})
    assert p.decision is Decision.HOLD and "no reset time reported for windows[1] seven_day" in p.reasons[0]


@pytest.mark.parametrize("running", [0, 1])
@pytest.mark.parametrize("unknown_first", [False, True])
def test_any_blocking_window_without_reset_holds(unknown_first, running):
    # Boundary for `if unknown_reset:` (#2 r1 mutant): one blocking window lacking a reset is enough to hold, in
    # either position, and even when max_concurrent is reached (a wait with no time would hide the gap).
    timed, untimed = win("five_hour", 96, 2), win("seven_day", 99.5, None)
    windows = (untimed, timed) if unknown_first else (timed, untimed)
    policies = {"claude": ProviderPolicy(max_concurrent=1)}
    p = run_plan(role(CLAUDE), {"claude": rep("claude", *windows)}, policies, running={"claude": running})
    assert (p.decision, p.wait_until) == (Decision.HOLD, None)
    (item,) = p.considered
    assert item.verdict is Verdict.HOLD and item.wait_until is None
    i = 0 if unknown_first else 1
    assert item.reasons[-1] == f"no reset time reported for windows[{i}] seven_day"


def test_group_limits_the_windows_that_count():
    report = rep(
        "gemini",
        win("weekly", 99.92, 80, group="Gemini Models"),
        win("weekly", 0, None, group="Claude and GPT models"),
    )
    neon = Candidate("gemini", "neon", "high", group="Gemini Models")
    agy_claude = Candidate("gemini", "opus", "high", group="Claude and GPT models")
    assert run_plan(role(neon), {"gemini": report}).decision is Decision.WAIT
    assert run_plan(role(agy_claude), {"gemini": report}).decision is Decision.RUN


def test_candidate_without_group_on_a_multi_pool_reading_holds():
    # B2: with several pools the planner never guesses which one a model uses.
    report = rep("gemini", win("weekly", 10, 80, group="Gemini Models"), win("weekly", 0, None, group="3p"))
    p = run_plan(role(GEMINI), {"gemini": report})
    assert p.decision is Decision.HOLD
    assert p.reasons == ("gemini/neon: gemini reports 2 group(s); the candidate must name one",)


def test_ungrouped_candidate_is_never_judged_on_a_pool():
    # Even a reading with a single pool may be the wrong pool for the model: an ungrouped candidate holds.
    other_pool = rep(
        "gemini",
        win("weekly", 0, None, group="Claude and GPT models"),
        win("five_hour", 0, None, group="Claude and GPT models"),
    )
    p = run_plan(role(GEMINI), {"gemini": other_pool})
    assert p.decision is Decision.HOLD
    assert p.reasons == ("gemini/neon: gemini reports 1 group(s); the candidate must name one",)
    # Ungrouped windows (Claude's) are still judged without a group.
    claude = rep("claude", win("five_hour", 10, 2), win("seven_day", 10, 50))
    assert run_plan(role(CLAUDE), {"claude": claude}).decision is Decision.RUN


def test_group_urgency_uses_only_that_pool():
    # B2: Sol's ranking case. Neon's own pool (10% used, due in 1h) scores 90 and beats Codex (2.5).
    report = rep("gemini", win("weekly", 10, 1, group="Gemini Models"), win("weekly", 80, 100, group="3p"))
    neon = Candidate("gemini", "neon", "high", group="Gemini Models")
    reports = {"gemini": report, "codex": rep("codex", win("weekly", 50, 20))}
    p = run_plan(role(CODEX, neon), reports)
    assert p.candidate == neon and p.considered[1].urgency.per_hour == pytest.approx(90)


def test_group_without_ungrouped_windows():
    # Ungrouped windows don't belong to a named pool, so a named group sees only its own windows.
    report = rep("claude", win("five_hour", 10, 2), win("seven_day", 10, 50))
    named = Candidate("claude", "opus", "high", group="Gemini Models")
    assert run_plan(role(named), {"claude": report}).decision is Decision.HOLD


def test_group_with_no_windows_holds():
    neon = Candidate("gemini", "neon", "high", group="Nope")
    p = run_plan(role(neon), {"gemini": rep("gemini", win("weekly", 1, 80, group="Gemini Models"))})
    assert p.decision is Decision.HOLD and "no windows in group 'Nope'" in p.reasons[0]


# Rule 2: urgency ----------------------------------------------------------------------------------------------


def test_urgency_formula_and_worked_example():
    # README's worked example: deadlines at the free reset (100 / 60h) and the weekly reset (160 / 100h).
    claude = urgency([win("seven_day", 40, 100)], [FreeReset("claude", h(60))], "claude", NOW)
    assert (claude.at_risk, claude.deadline) == (100, h(60))
    assert claude.per_hour == pytest.approx(100 / 60)
    codex = urgency([win("weekly", 55, 45)], [], "codex", NOW)
    assert (codex.at_risk, codex.deadline, codex.per_hour) == (45, h(45), pytest.approx(1.0))
    assert urgency([win("seven_day", 40, 100)], [], "claude", NOW).per_hour == pytest.approx(0.6)


@pytest.mark.parametrize("later_reset", [True, False])
def test_later_free_reset_does_not_inflate_an_earlier_deadline(later_reset):
    # B6, Sol's scenario: Claude has 30 weekly points through +6h and free resets at +1h (and +5h); Codex has
    # 90 points expiring at +30m. The old formula scored Claude 230/h (130/h without the +5h reset).
    resets = [FreeReset("claude", h(1))] + ([FreeReset("claude", h(5))] if later_reset else [])
    reports = {
        "claude": rep("claude", win("seven_day", 70, 6), win("five_hour", 0, 5)),
        "codex": rep("codex", win("weekly", 10, 0.5)),
    }
    p = run_plan(role(CLAUDE, CODEX), reports, free_resets=resets)
    assert p.candidate == CODEX
    claude, codex = (item.urgency for item in p.considered)
    assert (claude.per_hour, claude.deadline, claude.at_risk) == (pytest.approx(100), h(1), 100)
    assert codex.per_hour == pytest.approx(180)


def test_higher_urgency_wins_over_candidate_order():
    reports = {"codex": rep("codex", win("weekly", 90, 100)), "gemini": rep("gemini", win("weekly", 10, 10))}
    p = run_plan(role(CODEX, GEMINI), reports)
    assert p.candidate == GEMINI
    assert verdicts(p) == ["outranked", "run"]
    assert "urgency 0.1 < 9 pts/h of gemini/neon" in p.considered[0].reasons[0]


def test_equal_urgency_keeps_candidate_order():
    reports = {"codex": rep("codex", win("weekly", 55, 45)), "gemini": rep("gemini", win("weekly", 20, 80))}
    p = run_plan(role(GEMINI, CODEX), reports)
    assert p.candidate == GEMINI and verdicts(p) == ["run", "outranked"]
    assert "comes first in the role's order" in p.considered[1].reasons[0]
    assert run_plan(role(CODEX, GEMINI), reports).candidate == CODEX


def test_same_provider_candidates_keep_order():
    astra = Candidate("codex", "astra", "high")
    p = run_plan(role(CODEX, astra), {"codex": rep("codex", win("weekly", 10, 50))})
    assert p.candidate == CODEX and verdicts(p) == ["run", "outranked"]


def test_free_reset_before_weekly_reset_counts():
    reports = {
        "claude": rep("claude", win("seven_day", 40, 100), win("five_hour", 0, 5)),
        "codex": rep("codex", win("weekly", 0, 100)),
    }
    without = run_plan(role(CODEX, CLAUDE), reports)
    assert without.candidate == CODEX  # 100/100 = 1 > 60/100 = 0.6
    with_reset = run_plan(role(CODEX, CLAUDE), reports, free_resets=[FreeReset("claude", h(60))])
    assert with_reset.candidate == CLAUDE  # 100/60 = 1.67
    assert with_reset.considered[1].urgency.deadline == h(60)


def test_free_reset_expiring_after_weekly_reset_is_not_counted():
    u = urgency([win("weekly", 40, 50)], [FreeReset("codex", h(51))], "codex", NOW)
    assert (u.at_risk, u.deadline) == (60, h(50))


def test_free_reset_expiring_exactly_at_weekly_reset_is_not_counted():
    u = urgency([win("weekly", 40, 50)], [FreeReset("codex", h(50))], "codex", NOW)
    assert u.at_risk == 60


def test_free_reset_expiring_exactly_now_is_not_counted():
    u = urgency([win("weekly", 40, 50)], [FreeReset("codex", NOW)], "codex", NOW)
    assert (u.at_risk, u.deadline) == (60, h(50))


def test_plan_with_a_free_reset_expiring_exactly_now():
    # Boundary for `now < r.expires_at` (#2 r1 mutant): a reset expiring at the decision time is not a deadline
    # (it would score at_risk / 0 hours), so plan() still runs and ranks on the weekly reset alone.
    reports = {"codex": rep("codex", win("weekly", 40, 50)), "gemini": rep("gemini", win("weekly", 10, 100))}
    p = run_plan(role(GEMINI, CODEX), reports, free_resets=[FreeReset("codex", NOW)])
    assert p.candidate == CODEX  # 60 / 50 = 1.2 beats 90 / 100 = 0.9
    codex = p.considered[1].urgency
    assert (codex.at_risk, codex.deadline, codex.per_hour) == (60, h(50), pytest.approx(1.2))


def test_expired_or_other_provider_free_resets_are_not_counted():
    resets = [FreeReset("codex", h(-1)), FreeReset("claude", h(10))]
    u = urgency([win("weekly", 40, 50)], resets, "codex", NOW)
    assert (u.at_risk, u.deadline) == (60, h(50))


def test_each_deadline_counts_resets_expiring_by_it():
    # Deadlines: +20h (100 / 20 = 5), +30h (200 / 30 = 6.67), weekly +100h (250 / 100 = 2.5).
    resets = [FreeReset("claude", h(30)), FreeReset("claude", h(20))]
    u = urgency([win("seven_day", 50, 100)], resets, "claude", NOW)
    assert (u.at_risk, u.deadline, u.per_hour) == (200, h(30), pytest.approx(200 / 30))


def test_fullest_weekly_window_binds():
    windows = [win("weekly", 10, 20, group="a"), win("weekly", 70, 100, group="b")]
    u = urgency(windows, [], "codex", NOW)
    assert (u.at_risk, u.deadline) == (30, h(100))


def test_no_weekly_window_ranks_after_providers_with_one():
    reports = {"claude": rep("claude", win("five_hour", 10, 2)), "codex": rep("codex", win("weekly", 98, 100))}
    p = run_plan(role(CLAUDE, CODEX), reports)
    assert p.candidate == CODEX
    assert "has no weekly window" in p.considered[0].reasons[0]
    assert urgency([win("weekly", 10, None)], [], "codex", NOW) is None


def test_no_weekly_windows_anywhere_ranks_by_order():
    reports = {"claude": rep("claude", win("five_hour", 10, 2)), "gemini": rep("gemini", win("five_hour", 1, 2))}
    p = run_plan(role(GEMINI, CLAUDE), reports)
    assert p.candidate == GEMINI and "ranked by candidate order" in p.reasons[0]


# Rule 3 and role options --------------------------------------------------------------------------------------


def test_runnable_candidate_beats_waiting_and_vetoed_ones():
    reports = {
        "codex": rep("codex", win("weekly", 100, 45)),
        "claude": rep("claude", win("five_hour", 99, 2)),
        "gemini": rep("gemini", win("weekly", 10, 80)),
    }
    p = run_plan(role(CODEX, CLAUDE, GEMINI), reports)
    assert p.candidate == GEMINI and verdicts(p) == ["veto", "wait", "run"]


def test_earliest_wait_among_candidates():
    reports = {"claude": rep("claude", win("five_hour", 99, 2)), "gemini": rep("gemini", win("five_hour", 99, 1))}
    p = run_plan(role(CLAUDE, GEMINI), reports)
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(1))
    assert p.next_check_at == h(1)


def test_untimed_wait_leaves_next_check_at_intact():
    reports = {"claude": rep("claude", win("five_hour", 99, 2)), "codex": rep("codex", win("weekly", 1, 50))}
    policies = {"codex": ProviderPolicy(max_concurrent=1)}
    p = run_plan(role(CLAUDE, CODEX), reports, policies, running={"codex": 1})
    assert (p.decision, p.wait_until) == (Decision.WAIT, None)
    assert p.next_check_at == h(2)


def test_any_hold_beats_waits_and_vetoes():
    reports = {
        "codex": rep("codex", win("weekly", 100, 45)),
        "claude": rep("claude", status=Status.STALE),
        "gemini": rep("gemini", win("weekly", 99.92, 80)),
    }
    policies = {"gemini": ProviderPolicy(stop_at={"weekly": 99})}
    p = run_plan(role(CODEX, CLAUDE, GEMINI), reports, policies)
    assert (p.decision, p.wait_until) == (Decision.HOLD, None)
    assert verdicts(p) == ["veto", "hold", "wait"]
    assert p.considered[2].wait_until == h(80)


def test_all_vetoed():
    reports = {"codex": rep("codex", win("weekly", 100, 45)), "gemini": rep("gemini", win("weekly", 100, 80))}
    p = run_plan(role(CODEX, GEMINI), reports)
    assert p.decision is Decision.VETO and len(p.reasons) == 2


def test_veto_and_wait_gives_wait():
    reports = {"codex": rep("codex", win("weekly", 100, 45)), "claude": rep("claude", win("five_hour", 99, 2))}
    p = run_plan(role(CODEX, CLAUDE), reports)
    assert (p.decision, p.wait_until) == (Decision.WAIT, h(2))


def test_role_without_allow_wait_holds_instead():
    p = run_plan(role(CLAUDE, allow_wait=False), {"claude": rep("claude", win("five_hour", 99, 2))})
    assert (p.decision, p.wait_until) == (Decision.HOLD, None)
    assert p.next_check_at == h(2)
    assert "does not allow waiting" in p.reasons[0] and "earliest start 2026-12-10T21:03:24Z" in p.reasons[0]


def test_exclude_drops_models_case_insensitively():
    reports = {"codex": rep("codex", win("weekly", 1, 50)), "claude": rep("claude", win("seven_day", 1, 50))}
    p = run_plan(role(CODEX, CLAUDE, exclude_authors=True), reports, exclude=["SOL"])
    assert p.candidate == CLAUDE and verdicts(p) == ["excluded", "run"]


def test_exclude_ignored_without_exclude_authors():
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 1, 50))}, exclude=["sol"])
    assert p.candidate == CODEX
    assert p.reasons[0] == "--exclude ignored: role r does not set exclude_authors = true"


def test_all_excluded_holds():
    p = run_plan(role(CODEX, exclude_authors=True), {"codex": rep("codex", win("weekly", 1, 50))}, exclude=["sol"])
    assert p.decision is Decision.HOLD and p.reasons == ("every candidate is excluded",)


def test_empty_role_is_a_configuration_error():
    # One behaviour, as README and the parser state: an empty role is a configuration error, never a hold.
    with pytest.raises(ProjectError, match=r"roles\.r\.candidates must be a non-empty list"):
        role()


def test_plan_to_dict_shape():
    reports = {"codex": rep("codex", win("weekly", 100, 45)), "gemini": rep("gemini", win("weekly", 20, 80))}
    doc = plan_to_dict(run_plan(role(CODEX, GEMINI), reports))
    assert set(doc) == {
        "role",
        "decision",
        "provider",
        "model",
        "effort",
        "wait_until",
        "next_check_at",
        "reasons",
        "considered",
    }
    assert doc["next_check_at"] is None
    assert (doc["decision"], doc["provider"], doc["model"], doc["effort"]) == ("run", "gemini", "neon", "high")
    assert doc["considered"][0]["decision"] == "veto"
    assert doc["considered"][1]["urgency"] == {
        "per_hour": 1.0,
        "at_risk": 80.0,
        "deadline": "2026-12-14T03:03:24Z",
    }


def test_planning_is_deterministic():
    reports = {"codex": rep("codex", win("weekly", 55, 45)), "gemini": rep("gemini", win("weekly", 20, 80))}
    assert run_plan(role(CODEX, GEMINI), reports) == run_plan(role(CODEX, GEMINI), reports)


def test_now_is_respected():
    later = NOW + timedelta(hours=3)
    p = plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 99, 2))}, {}, [], {}, later)
    assert p.decision is Decision.HOLD  # the five-hour window reset before `later`
    assert datetime(2026, 12, 10, 21, 3, 24, tzinfo=UTC) < later
    assert Verdict.HOLD in [c.verdict for c in p.considered]


def test_reasons_carry_no_vendor_text():
    # Threat model: reasons use positions and our normalized names, never vendor group names, window names or
    # bucket ids. "Pool X" and "odd_window" stand in for vendor-chosen text.
    secret = "Pool X"
    report = rep(
        "codex",
        win("weekly", 100, 45, group=secret),
        win("odd_window", 100, 45, group=secret),
        win("five_hour", 99, None, group=secret),
        details={f"{secret}.spend_control_reached": True},
    )
    cands = (Candidate("codex", "a", "high", group=secret), Candidate("codex", "b", "high"))
    vetoed = run_plan(role(*cands), {"codex": report})
    assert vetoed.considered[0].reasons == (
        "windows[0] weekly at 100%: further use draws on credits",
        "windows[1] at 100%: further use draws on credits",
        "vendor reports spend_control_reached on another bucket",
    )
    allowed = {"codex": ProviderPolicy(allow_credits=True, stop_at={"weekly": 101, "odd_window": 101})}
    held = run_plan(role(cands[0]), {"codex": report}, allowed)
    two_pools = rep("codex", win("weekly", 1, 45, group=secret), win("weekly", 1, 45, group="Pool Y"))
    for p in (vetoed, held, run_plan(role(cands[1]), {"codex": two_pools})):
        text = " ".join([*p.reasons, *(r for item in p.considered for r in item.reasons)])
        assert "Pool" not in text and "odd_window" not in text, text


# Daily-step stop_at schedule (issue #49) ----------------------------------------------------------------------


SCHEDULE = DailySchedule(per_day=13.0, max=99.0)
SCHED_POLICIES = {"claude": ProviderPolicy(stop_at={"seven_day": SCHEDULE})}


@pytest.mark.parametrize(
    ("elapsed", "expected_day", "expected_limit"),
    [
        (timedelta(hours=-2), 1, 13.0),  # resets_at > 7d away: clamped to day 1
        (timedelta(0), 1, 13.0),  # exact start of day 1
        (timedelta(hours=23, minutes=59, seconds=59), 1, 13.0),  # 1s before day 2 boundary
        (timedelta(days=1), 2, 26.0),  # exact day 2 boundary
        (timedelta(days=2), 3, 39.0),
        (timedelta(days=3), 4, 52.0),
        (timedelta(days=4), 5, 65.0),
        (timedelta(days=5), 6, 78.0),
        (timedelta(days=6), 7, 91.0),  # exact day 7 boundary
        (timedelta(days=6, hours=23, minutes=59, seconds=59), 7, 91.0),  # 1s before reset
    ],
)
def test_daily_schedule_day_boundaries(elapsed, expected_day, expected_limit):
    resets_at = NOW + timedelta(days=7) - elapsed
    limit, day = SCHEDULE.effective_at(resets_at, NOW)
    assert (day, limit) == (expected_day, expected_limit)

    below = Window("seven_day", expected_limit - 0.01, resets_at, "test", NOW)
    assert run_plan(role(CLAUDE), {"claude": rep("claude", below)}, SCHED_POLICIES).decision is Decision.RUN

    at_limit = Window("seven_day", expected_limit, resets_at, "test", NOW)
    p = run_plan(role(CLAUDE), {"claude": rep("claude", at_limit)}, SCHED_POLICIES)
    assert p.decision is Decision.WAIT
    assert f"stop_at {int(expected_limit)}% (13%/day, day {expected_day} of 7)" in p.reasons[0]


def test_daily_schedule_cap():
    sched = DailySchedule(per_day=20.0, max=99.0)
    policies = {"claude": ProviderPolicy(stop_at={"seven_day": sched})}
    # Day 4: 80%; Day 5..7: capped at 99%.
    for day, expected in [(1, 20.0), (4, 80.0), (5, 99.0), (6, 99.0), (7, 99.0)]:
        resets_at = NOW + timedelta(days=7) - timedelta(days=day - 1, hours=1)
        assert sched.effective_at(resets_at, NOW) == (expected, day)
    # Day 5 at 98.9% runs, at 99% waits until resets_at (cap reached: limit does not rise on day 6).
    resets_at = NOW + timedelta(days=2, hours=23)  # elapsed = 4d 1h -> day 5
    w_ok = Window("seven_day", 98.9, resets_at, "test", NOW)
    assert run_plan(role(CLAUDE), {"claude": rep("claude", w_ok)}, policies).decision is Decision.RUN
    w_hit = Window("seven_day", 99.0, resets_at, "test", NOW)
    p = run_plan(role(CLAUDE), {"claude": rep("claude", w_hit)}, policies)
    assert (p.decision, p.wait_until) == (Decision.WAIT, resets_at)


def test_daily_schedule_uses_reached_tolerance():
    # Day 2 (effective limit 26%): within EPS waits, safely below runs.
    resets_at = NOW + timedelta(days=5, hours=12)  # elapsed 1d 12h -> day 2
    near = Window("seven_day", 26.0 - 5e-10, resets_at, "test", NOW)
    assert run_plan(role(CLAUDE), {"claude": rep("claude", near)}, SCHED_POLICIES).decision is Decision.WAIT
    below = Window("seven_day", 26.0 - 1e-6, resets_at, "test", NOW)
    assert run_plan(role(CLAUDE), {"claude": rep("claude", below)}, SCHED_POLICIES).decision is Decision.RUN


def test_daily_schedule_wait_until_boundary_versus_reset():
    # Day 2 (resets in 5d 12h): window_start = NOW - 1d 12h, next day boundary (day 3) = NOW + 12h.
    resets_day2 = NOW + timedelta(days=5, hours=12)
    day3_boundary = NOW + timedelta(hours=12)
    w2 = Window("seven_day", 30.0, resets_day2, "test", NOW)
    p2 = run_plan(role(CLAUDE), {"claude": rep("claude", w2)}, SCHED_POLICIES)
    assert (p2.decision, p2.wait_until) == (Decision.WAIT, day3_boundary)
    assert p2.considered[0].reasons == (
        "windows[0] seven_day at 30% >= stop_at 26% (13%/day, day 2 of 7), "
        f"limit rises to 39% at {day3_boundary.strftime('%Y-%m-%dT%H:%M:%SZ')}",
    )

    # Day 7 (resets in 12h): next boundary is the reset itself.
    resets_day7 = NOW + timedelta(hours=12)
    w7 = Window("seven_day", 95.0, resets_day7, "test", NOW)
    p7 = run_plan(role(CLAUDE), {"claude": rep("claude", w7)}, SCHED_POLICIES)
    assert (p7.decision, p7.wait_until) == (Decision.WAIT, resets_day7)
    assert p7.considered[0].reasons == (
        "windows[0] seven_day at 95% >= stop_at 91% (13%/day, day 7 of 7) "
        f"until {resets_day7.strftime('%Y-%m-%dT%H:%M:%SZ')}",
    )


def test_daily_schedule_next_check_is_not_a_promised_start():
    reports = {"claude": rep("claude", win("seven_day", 80, 5 * 24 + 12))}
    p = run_plan(role(CLAUDE, allow_wait=False), reports, SCHED_POLICIES)
    assert (p.decision, p.next_check_at) == (Decision.HOLD, h(12))
    assert "earliest start" not in " ".join(p.reasons)
    assert "limit rises to 39% at 2026-12-11T07:03:24Z" in p.reasons[1]


def test_daily_schedule_combines_wait_until_with_other_blocking_window():
    # Day 2 next boundary is +10h; five_hour resets at +2h -> max is +10h.
    resets_day2 = NOW + timedelta(days=5, hours=10)
    r1 = rep("claude", win("five_hour", 96, 2), Window("seven_day", 30, resets_day2, "test", NOW))
    p1 = run_plan(role(CLAUDE), {"claude": r1}, SCHED_POLICIES)
    assert (p1.decision, p1.wait_until) == (Decision.WAIT, NOW + timedelta(hours=10))

    # Day 2 next boundary is +1h; five_hour resets at +4h -> max is +4h.
    resets_soon_boundary = NOW + timedelta(days=5, hours=1)
    r2 = rep("claude", win("five_hour", 96, 4), Window("seven_day", 30, resets_soon_boundary, "test", NOW))
    p2 = run_plan(role(CLAUDE), {"claude": r2}, SCHED_POLICIES)
    assert (p2.decision, p2.wait_until) == (Decision.WAIT, NOW + timedelta(hours=4))


def test_daily_schedule_fails_closed_on_missing_stale_or_past_reset():
    # Missing resets_at even at 0% usage must HOLD, never fail open.
    no_reset = Window("seven_day", 0.0, None, "test", NOW)
    p_missing = run_plan(role(CLAUDE), {"claude": rep("claude", no_reset)}, SCHED_POLICIES)
    assert p_missing.decision is Decision.HOLD
    assert "no reset time reported for windows[0] seven_day" in p_missing.reasons[0]

    # Past resets_at keeps existing HOLD.
    past = Window("seven_day", 5.0, NOW - timedelta(seconds=1), "test", NOW)
    p_past = run_plan(role(CLAUDE), {"claude": rep("claude", past)}, SCHED_POLICIES)
    assert p_past.decision is Decision.HOLD and "the reading predates it" in p_past.reasons[0]

    # Stale reading keeps existing HOLD.
    stale = rep("claude", win("seven_day", 5.0, 120), status=Status.STALE)
    p_stale = run_plan(role(CLAUDE), {"claude": stale}, SCHED_POLICIES)
    assert p_stale.decision is Decision.HOLD and "claude is stale" in p_stale.reasons[0]


def test_plan_to_dict_includes_schedule_only_when_configured():
    resets_day2 = NOW + timedelta(days=5, hours=12)
    w = Window("seven_day", 10.0, resets_day2, "test", NOW)
    p_sched = run_plan(role(CLAUDE), {"claude": rep("claude", w)}, SCHED_POLICIES)
    doc_sched = plan_to_dict(p_sched)
    assert doc_sched["considered"][0]["stop_at"] == {
        "seven_day": {
            "effective": 26.0,
            "per_day": 13.0,
            "max": 99.0,
            "day": 2,
            "days": 7,
            "label": "13%/day, day 2 of 7",
        }
    }
    # Stale reading still exposes the schedule with unknown effective/day.
    p_stale = run_plan(role(CLAUDE), {"claude": rep("claude", w, status=Status.STALE)}, SCHED_POLICIES)
    assert plan_to_dict(p_stale)["considered"][0]["stop_at"]["seven_day"] == {
        "effective": None,
        "per_day": 13.0,
        "max": 99.0,
        "day": None,
        "days": 7,
        "label": "13%/day, max 99%",
    }
    # Plain-number stop_at omits `stop_at` completely (byte-for-byte unchanged).
    p_plain = run_plan(
        role(CLAUDE), {"claude": rep("claude", w)}, {"claude": ProviderPolicy(stop_at={"seven_day": 35})}
    )
    assert "stop_at" not in plan_to_dict(p_plain)["considered"][0]
