from datetime import UTC, datetime, timedelta

import pytest

from conftest import NOW
from quota_router.free_resets import FreeReset
from quota_router.model import Credits, ProviderReport, Status, Window, unknown
from quota_router.planner import Decision, Verdict, plan, plan_to_dict, urgency
from quota_router.policy import Floor, ProviderPolicy
from quota_router.project import Candidate, Role


def h(hours: float) -> datetime:
    return NOW + timedelta(hours=hours)


def win(name: str, used: float, reset_hours: float | None, group: str | None = None) -> Window:
    return Window(name, used, None if reset_hours is None else h(reset_hours), "test", NOW, group=group)


def rep(provider: str, *windows: Window, status=Status.OK, details=None, credits=None) -> ProviderReport:
    return ProviderReport(
        provider,
        status,
        "test",
        reason=None if status is Status.OK else "old",
        observed_at=NOW,
        windows=windows,
        credits=credits,
        details=details or {},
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


@pytest.mark.parametrize("key", ["spend_control_reached", "codex_other.spend_control_reached"])
def test_spend_control_reached_on_any_bucket_vetoes(key):
    p = run_plan(role(CODEX), {"codex": rep("codex", win("weekly", 10, 45), details={key: True})})
    assert p.decision is Decision.VETO and f"vendor reports {key}" in p.reasons[0]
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
    assert p.decision is Decision.VETO and "ordinary usage not allowed" in p.reasons[0]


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
    assert p.decision is Decision.HOLD and "no reset time reported for five_hour" in p.reasons[0]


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
    assert p.decision is Decision.HOLD and "floor window five_hour not reported" in p.reasons[0]


def test_max_concurrent_reached_waits_without_time():
    policies = {"codex": ProviderPolicy(max_concurrent=2)}
    reports = {"codex": rep("codex", win("weekly", 40, 50))}
    p = run_plan(role(CODEX), reports, policies, running={"codex": 2})
    assert (p.decision, p.wait_until) == (Decision.WAIT, None)
    assert "2 of 2 jobs running" in p.reasons[0]
    assert run_plan(role(CODEX), reports, policies, running={"codex": 1}).decision is Decision.RUN


def test_group_limits_the_windows_that_count():
    report = rep(
        "gemini",
        win("weekly", 99.92, 80, group="Gemini Models"),
        win("weekly", 0, None, group="Claude and GPT models"),
    )
    neon = Candidate("gemini", "neon", "high", group="Gemini Models")
    agy_claude = Candidate("gemini", "opus", "high", group="Claude and GPT models")
    policies = {"gemini": ProviderPolicy(stop_at={"weekly": 99})}
    assert run_plan(role(neon), {"gemini": report}, policies).decision is Decision.WAIT
    assert run_plan(role(agy_claude), {"gemini": report}, policies).decision is Decision.RUN
    # Without a group every window counts.
    assert run_plan(role(GEMINI), {"gemini": report}, policies).decision is Decision.WAIT


def test_group_with_no_windows_holds():
    neon = Candidate("gemini", "neon", "high", group="Nope")
    p = run_plan(role(neon), {"gemini": rep("gemini", win("weekly", 1, 80, group="Gemini Models"))})
    assert p.decision is Decision.HOLD and "no windows in group 'Nope'" in p.reasons[0]


# Rule 2: urgency ----------------------------------------------------------------------------------------------


def test_urgency_formula_and_worked_example():
    # README's worked example.
    claude = urgency([win("seven_day", 40, 100)], [FreeReset("claude", h(60))], "claude", NOW)
    assert (claude.budget, claude.deadline, claude.per_hour) == (160, h(60), pytest.approx(160 / 60))
    codex = urgency([win("weekly", 55, 45)], [], "codex", NOW)
    assert codex.per_hour == pytest.approx(1.0)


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
        "codex": rep("codex", win("weekly", 0, 50)),
    }
    without = run_plan(role(CODEX, CLAUDE), reports)
    assert without.candidate == CODEX  # 100/50 = 2 > 60/100 = 0.6
    with_reset = run_plan(role(CODEX, CLAUDE), reports, free_resets=[FreeReset("claude", h(60))])
    assert with_reset.candidate == CLAUDE  # 160/60 = 2.67
    assert with_reset.considered[1].urgency.deadline == h(60)


def test_free_reset_expiring_after_weekly_reset_is_not_counted():
    u = urgency([win("weekly", 40, 50)], [FreeReset("codex", h(51))], "codex", NOW)
    assert (u.budget, u.deadline) == (60, h(50))


def test_free_reset_expiring_exactly_at_weekly_reset_is_not_counted():
    u = urgency([win("weekly", 40, 50)], [FreeReset("codex", h(50))], "codex", NOW)
    assert u.budget == 60


def test_expired_or_other_provider_free_resets_are_not_counted():
    resets = [FreeReset("codex", h(-1)), FreeReset("claude", h(10))]
    u = urgency([win("weekly", 40, 50)], resets, "codex", NOW)
    assert (u.budget, u.deadline) == (60, h(50))


def test_two_free_resets_add_two_windows_and_take_the_first_deadline():
    resets = [FreeReset("claude", h(30)), FreeReset("claude", h(20))]
    u = urgency([win("seven_day", 50, 100)], resets, "claude", NOW)
    assert (u.budget, u.deadline) == (250, h(20))


def test_fullest_weekly_window_binds():
    windows = [win("weekly", 10, 20, group="a"), win("weekly", 70, 100, group="b")]
    u = urgency(windows, [], "codex", NOW)
    assert (u.budget, u.deadline) == (30, h(100))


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


def test_wait_without_time_hides_other_times():
    reports = {"claude": rep("claude", win("five_hour", 99, 2)), "codex": rep("codex", win("weekly", 1, 50))}
    policies = {"codex": ProviderPolicy(max_concurrent=1)}
    p = run_plan(role(CLAUDE, CODEX), reports, policies, running={"codex": 1})
    assert (p.decision, p.wait_until) == (Decision.WAIT, None)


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


def test_empty_role_holds():
    p = run_plan(role(), {})
    assert p.decision is Decision.HOLD and p.reasons == ("role r has no candidates",)


def test_plan_to_dict_shape():
    reports = {"codex": rep("codex", win("weekly", 100, 45)), "gemini": rep("gemini", win("weekly", 20, 80))}
    doc = plan_to_dict(run_plan(role(CODEX, GEMINI), reports))
    assert set(doc) == {"role", "decision", "provider", "model", "effort", "wait_until", "reasons", "considered"}
    assert (doc["decision"], doc["provider"], doc["model"], doc["effort"]) == ("run", "gemini", "neon", "high")
    assert doc["considered"][0]["decision"] == "veto"
    assert doc["considered"][1]["urgency"] == {"per_hour": 1.0, "budget": 80.0, "deadline": "2026-12-14T03:03:24Z"}


def test_planning_is_deterministic():
    reports = {"codex": rep("codex", win("weekly", 55, 45)), "gemini": rep("gemini", win("weekly", 20, 80))}
    assert run_plan(role(CODEX, GEMINI), reports) == run_plan(role(CODEX, GEMINI), reports)


def test_now_is_respected():
    later = NOW + timedelta(hours=3)
    p = plan(role(CLAUDE), {"claude": rep("claude", win("five_hour", 99, 2))}, {}, [], {}, later)
    assert p.decision is Decision.HOLD  # the five-hour window reset before `later`
    assert datetime(2026, 12, 10, 21, 3, 24, tzinfo=UTC) < later
    assert Verdict.HOLD in [c.verdict for c in p.considered]
