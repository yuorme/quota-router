"""The advisory pace signal (pace.py): worked examples, thresholds, targets, thin data and the read-only store."""

import sqlite3
from datetime import timedelta

import pytest

from conftest import NOW
from quota_router import history, pace, planner, store
from quota_router.config import ConfigError, PaceSettings, parse_config
from quota_router.free_resets import FreeReset
from quota_router.model import ProviderReport, Status, Window
from quota_router.pace import PaceState
from quota_router.policy import DailySchedule, Floor, ProviderPolicy
from quota_router.store import Point

SETTINGS = PaceSettings()


def h(hours: float):
    return NOW + timedelta(hours=hours)


def readings(used_now, hours_in, reset_in, *, window="seven_day", provider="claude", group=None, every=1.0):
    """Readings rising linearly from 0% at the window's start (`hours_in` ago) to `used_now` at NOW."""
    n = int(hours_in / every)
    return [
        Point(provider, group, window, h(-hours_in + i * every), used_now * i / n, h(reset_in))
        for i in range(n + 1)
    ]


def report(used, reset_in, *, window="seven_day", provider="claude", group=None, status=Status.OK):
    w = Window(window, used, h(reset_in), "test", NOW, group=group)
    return ProviderReport(provider, status, "test", reason=None if status is Status.OK else "old", windows=(w,))


def assess_one(points, rep, policies=None, free=(), settings=SETTINGS):
    (a,) = pace.assess(points, [rep], policies or {}, list(free), settings, NOW)
    return a


# README worked examples (a 7-day window) --------------------------------------------------------------------


def test_example_on_pace_40_percent_at_day_3():
    # slope 40 / 72 h; 96 h left: 40 + 0.556 * 96 = 93.3% vs target 99 (within 15 points): on pace.
    a = assess_one(readings(40, 72, 96), report(40, 96))
    p = a.pace
    assert p.state is PaceState.ON_PACE and a.note is None
    assert p.projected == pytest.approx(93.333, abs=1e-3) and p.target == 99
    assert p.per_hour == pytest.approx(40 / 72) and p.hours_early is None and p.points_unused is None


def test_example_hot_60_percent_at_day_3():
    # 60 + 0.833 * 96 = 140%: hot. 99% is reached after (99 - 60) / 0.833 = 46.8 h, so 49.2 h early.
    p = assess_one(readings(60, 72, 96), report(60, 96)).pace
    assert p.state is PaceState.HOT
    assert p.projected == pytest.approx(140.0)
    assert p.hours_early == pytest.approx(96 - 39 / (60 / 72))


def test_hot_start_before_twelve_hours_of_weekly_history():
    # The recorder missed the start of the week. At hour 13 we have 11.7 h of matching readings.
    pool = dict(provider="codex", group="codex", window="weekly")
    pts = readings(30, 11.7, 155, every=5.85, **pool)
    a = assess_one(pts, report(30, 155, **pool))
    assert a.pace.state is PaceState.HOT
    assert a.pace.per_hour == pytest.approx(30 / 11.7)
    assert a.pace.projected == pytest.approx(30 + 30 / 11.7 * 155)
    assert a.pace.basis_hours == 11.7 and "low confidence" in a.pace.confidence_note


def test_example_cold_10_percent_at_day_4_with_a_free_reset():
    # 10 + (10 / 96) * 72 = 17.5%; target 99 + 100 (one free reset expiring before the reset) = 199: cold,
    # 199 - 17.5 = 181.5 points unused.
    free = [FreeReset("claude", h(24))]
    p = assess_one(readings(10, 96, 72), report(10, 72), free=free).pace
    assert p.state is PaceState.COLD and p.target == 199 and p.free_resets == 1
    assert p.projected == pytest.approx(17.5) and p.points_unused == pytest.approx(181.5)


# Thresholds and targets ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("margin", "state"), [(40.99, PaceState.HOT), (41.01, PaceState.ON_PACE)])
def test_hot_needs_target_plus_margin(margin, state):
    # 60% at day 3 projects 140 = 99 + 41.
    p = assess_one(readings(60, 72, 96), report(60, 96), settings=PaceSettings(margin_points=margin)).pace
    assert p.state is state


@pytest.mark.parametrize(("margin", "state"), [(63.99, PaceState.COLD), (64.01, PaceState.ON_PACE)])
def test_cold_needs_target_minus_margin(margin, state):
    # 20% at day 4: 20 + (20 / 96) * 72 = 35% vs 99, 64 below.
    p = assess_one(readings(20, 96, 72), report(20, 72), settings=PaceSettings(margin_points=margin)).pace
    assert p.state is state


def exact(used, reset_in):
    """Readings 0, 1, ..., 48% an hour apart: the fitted slope is exactly 1 pt/h, so used + reset_in is exact."""
    return readings(48, 48, reset_in), report(used, reset_in)


def test_projection_exactly_at_target_plus_margin_is_hot():
    pts, rep = exact(48, 66)  # 48 + 66 = 114 = 99 + 15
    p = assess_one(pts, rep).pace
    assert (p.projected, p.state) == (114.0, PaceState.HOT)


def test_projection_exactly_at_target_minus_margin_is_cold():
    pts, rep = exact(48, 36)  # 48 + 36 = 84 = 99 - 15
    p = assess_one(pts, rep).pace
    assert (p.projected, p.state, p.points_unused) == (84.0, PaceState.COLD, 15.0)


@pytest.mark.parametrize(
    ("used", "interval", "target", "margin"),
    [(0.2, 1, 0.6, 0.1), (2.5, 0.75, 8, 0.5), (0.12, 1, 0.7, 0.4)],
)
def test_growth_at_cold_boundary(used, interval, target, margin):
    pts = readings(used, 2 * interval, 3, window="five_hour", every=interval)
    rep = report(used, 3, window="five_hour")
    policies = {"claude": ProviderPolicy(stop_at={"five_hour": target})}
    p = assess_one(pts, rep, policies, settings=PaceSettings(margin_points=margin)).pace
    assert p.projected == pytest.approx(target - margin)
    assert p.state is PaceState.COLD


def test_flat_usage_at_fractional_floor_is_hot_with_zero_margin():
    pts = [Point("claude", None, "seven_day", h(t), 33.4, h(96)) for t in (-24, -12, 0)]
    policy = ProviderPolicy(orchestrator=True, orchestrator_floor=Floor("seven_day", 66.6))
    p = assess_one(pts, report(33.4, 96), {"claude": policy}, settings=PaceSettings(margin_points=0)).pace
    assert (p.state, p.hours_early) == (PaceState.HOT, 96)


def test_margin_zero_is_inclusive_on_both_sides():
    # With no margin a projection is hot at or above the target and cold at or below it: never on pace.
    p = assess_one(readings(60, 72, 96), report(60, 96), settings=PaceSettings(margin_points=0)).pace
    assert p.state is PaceState.HOT


def test_projection_is_unclamped_and_from_the_live_reading():
    # History says 60% at day 3, but the live reading is 70%: projected = 70 + slope * 96.
    p = assess_one(readings(60, 72, 96), report(70, 96)).pace
    assert p.projected == pytest.approx(70 + 60 / 72 * 96) and p.projected > 100


def falling():
    """Readings falling from 100% to 80% over the last 24 h (a vendor correction, say)."""
    return [Point("claude", None, "seven_day", h(-24 + i * 12), 100 - 10 * i, h(96)) for i in range(3)]


def test_a_live_reading_at_or_above_target_is_never_cold():
    # Unclamped, 100 - (20 / 24) * 96 = 20% would be cold with 99 - 100 = -1 point unused.
    p = assess_one(falling(), report(100, 96)).pace
    assert p.per_hour < 0 and p.projected == 100 and p.state is PaceState.ON_PACE and p.points_unused is None
    p = assess_one(falling(), report(100, 96), settings=PaceSettings(margin_points=0)).pace
    assert p.state is PaceState.HOT and p.hours_early == 96


def test_a_falling_fit_projects_the_live_reading():
    p = assess_one(falling(), report(10, 96)).pace
    assert (p.projected, p.state, p.points_unused) == (10, PaceState.COLD, 89)


def test_target_is_the_lower_of_stop_at_and_the_orchestrator_floor():
    policy = ProviderPolicy(
        stop_at={"five_hour": 90}, orchestrator=True, orchestrator_floor=Floor("five_hour", reserve=20)
    )
    pts = readings(20, 2, 3, window="five_hour")
    p = assess_one(pts, report(20, 3, window="five_hour"), {"claude": policy}).pace
    assert p.target == 80


@pytest.mark.parametrize(
    ("schedule", "expected_target"),
    [
        (DailySchedule(per_day=13, max=99), 91.0),
        (DailySchedule(per_day=15, max=99), 99.0),
        (DailySchedule(per_day=13, max=80), 80.0),
    ],
)
def test_pace_target_uses_daily_schedule_end_of_window(schedule, expected_target):
    policy = ProviderPolicy(stop_at={"seven_day": schedule})
    p = assess_one(readings(40, 72, 96), report(40, 96), {"claude": policy}).pace
    assert p.target == expected_target


def test_pace_target_for_daily_schedule_classifies_hot_cold_and_free_resets():
    policy = ProviderPolicy(stop_at={"seven_day": DailySchedule(per_day=13, max=99)})
    # Exact 1 pt/h: 48% + 58h = 106% == 91 + 15 -> HOT against 91 (would be ON_PACE against 99).
    pts, rep = exact(48, 58)
    hot = assess_one(pts, rep, {"claude": policy}).pace
    assert (hot.target, hot.projected, hot.state) == (91.0, 106.0, PaceState.HOT)
    # Exact 1 pt/h: 48% + 28h = 76% == 91 - 15 -> COLD against 91 (15 pts unused).
    pts, rep = exact(48, 28)
    cold = assess_one(pts, rep, {"claude": policy}).pace
    assert (cold.target, cold.projected, cold.state, cold.points_unused) == (91.0, 76.0, PaceState.COLD, 15.0)
    # Free reset adds 100 on top of the 91 end-of-window target -> 191.
    with_free = assess_one(
        readings(10, 96, 72), report(10, 72), {"claude": policy}, free=[FreeReset("claude", h(24))]
    ).pace
    assert (with_free.target, with_free.free_resets, with_free.state) == (191.0, 1, PaceState.COLD)


def test_free_resets_count_only_for_weekly_windows_and_before_the_reset():
    free = [FreeReset("claude", h(1)), FreeReset("claude", h(200)), FreeReset("codex", h(1))]
    five = assess_one(readings(20, 2, 3, window="five_hour"), report(20, 3, window="five_hour"), free=free).pace
    assert (five.target, five.free_resets) == (95, 0)
    weekly = assess_one(readings(10, 96, 72), report(10, 72), free=free).pace
    assert (weekly.target, weekly.free_resets) == (199, 1)  # the +200 h one expires after the weekly reset


def test_weekly_names_match_the_planner():
    assert pace.WEEKLY_NAMES == planner.WEEKLY_NAMES


# Thin data: no pace, with a note ----------------------------------------------------------------------------


def test_fewer_than_three_readings_is_no_pace():
    pts = readings(40, 72, 96, every=36)[-2:]
    a = assess_one(pts, report(40, 96))
    assert a.pace is None and "pace needs 3" in a.note


def test_non_hot_weekly_fit_still_needs_twelve_hours():
    pts = [p for p in readings(40, 72, 96) if p.at >= h(-11)]
    a = assess_one(pts, report(40, 96))
    assert a.pace is None and "span 11.0h; pace needs 12h" in a.note
    a = assess_one([p for p in readings(40, 72, 96) if p.at >= h(-12)], report(40, 96))
    assert a.pace is not None and a.note is None


def test_early_warning_needs_three_current_readings_spanning_an_hour():
    pts = readings(3, 1, 167, every=0.5)
    rep = report(3, 167)
    assert assess_one(pts[1:], rep).pace is None
    assert assess_one(readings(3, 0.9, 167, every=0.45), rep).pace is None
    a = assess_one(pts, rep)
    assert a.pace.state is PaceState.HOT and "low confidence" in a.pace.confidence_note


def test_short_hot_fit_needs_usage_ahead_of_elapsed_time_at_the_same_target_and_margin():
    # Seven hours into the week, the hot threshold is (99 + 15) * 7 / 168 = 4.75 points.
    pts = readings(4, 2, 161)
    assert assess_one(pts, report(4.74, 161)).pace is None
    assert assess_one(pts, report(4.75 - 5e-10, 161)).pace.state is PaceState.HOT
    assert assess_one(pts, report(4.75, 161)).pace.state is PaceState.HOT
    assert assess_one(pts, report(4.75, 161), free=[FreeReset("claude", h(1))]).pace is None


def test_a_short_fit_cannot_warn_before_the_week_has_started():
    assert assess_one(readings(5, 2, 169), report(5, 169)).pace is None


def test_five_hour_needs_one_hour_by_default():
    pts = readings(20, 0.9, 3, window="five_hour", every=0.1)
    assert "pace needs 1h" in assess_one(pts, report(20, 3, window="five_hour")).note
    pts = readings(20, 1, 3, window="five_hour", every=0.1)
    assert assess_one(pts, report(20, 3, window="five_hour")).pace is not None


def test_short_hot_fit_cannot_override_the_five_hour_minimum():
    # Even the elapsed-week check would pass if the weekly-only guard were removed.
    pts = readings(59, 1, 4, window="five_hour", every=0.5)
    policy = ProviderPolicy(stop_at={"five_hour": 60})
    slow = PaceSettings(min_hours_five_hour=2, margin_points=0)
    a = assess_one(pts, report(59, 4, window="five_hour"), {"claude": policy}, settings=slow)
    assert a.pace is None and "pace needs 2h" in a.note


def test_readings_of_a_passed_window_are_no_pace():
    # The history holds the previous week (reset at NOW - 1 h); the live window resets in 167 h.
    old = readings(80, 72, -1)
    a = assess_one(old, report(2, 167))
    assert a.pace is None and a.note == "no recorded readings of the current window"


def early_reset_history():
    """Sol's scenario: the old week (reset at NOW + 48 h) read 10% and 20%; a free reset at NOW - 2 h started a
    new week (reset at NOW + 166 h) that read 25% at NOW - 1 h. Usage dropped and rose again between records,
    so no reset marker shows it."""
    old, new = h(48), h(166)
    return [
        Point("claude", None, "seven_day", h(-25), 10, old),
        Point("claude", None, "seven_day", h(-13), 20, old),
        Point("claude", None, "seven_day", h(-1), 25, new),
    ]


def test_an_early_free_reset_keeps_the_old_window_out_of_the_fit():
    a = assess_one(early_reset_history(), report(26, 166))
    assert a.pace is None and a.note == "1 recorded reading(s) since the last reset; pace needs 3"


def test_count_and_span_apply_to_the_live_window_only():
    # Three readings of the new window spanning 10 h, after two of the old one: the 12 h span is not met.
    new = [Point("claude", None, "seven_day", h(-11 + 5 * i), 20 + i, h(150)) for i in range(3)]
    a = assess_one(early_reset_history()[:2] + new, report(23, 150))
    assert a.pace is None and a.note == "readings since the last reset span 10.0h; pace needs 12h"
    a = assess_one(early_reset_history()[:2] + new, report(23, 150), settings=PaceSettings(min_hours_weekly=10))
    assert a.pace.readings == 3 and a.pace.basis_hours == 10


@pytest.mark.parametrize("shift", [timedelta(minutes=30), timedelta(seconds=1)], ids=["free_reset", "correction"])
def test_pace_uses_only_the_suffix_with_the_exact_live_reset(shift):
    live_reset = h(156)
    points = [
        Point("claude", None, "seven_day", h(-12) - timedelta(minutes=10), 1, live_reset - shift),
        Point("claude", None, "seven_day", h(-12), 2, live_reset - shift),
        Point("claude", None, "seven_day", NOW, 3, live_reset),
    ]
    a = assess_one(points, report(3, 156))
    assert a.pace is None and a.note == "1 recorded reading(s) since the last reset; pace needs 3"


def test_a_configured_min_hours_below_the_web_floor_applies():
    # Three readings over 15 minutes: the web projection's 30-minute floor refuses them, [pace] min_hours does not.
    pts = readings(20, 0.25, 3, window="five_hour", every=0.125)
    assert history.fit(pts, NOW) is None
    a = assess_one(pts, report(20, 3, window="five_hour"), settings=PaceSettings(min_hours_five_hour=0.1))
    assert a.pace is not None and a.pace.basis_hours == 0.25


def test_no_readings_and_non_ok_readings_are_no_pace():
    assert assess_one([], report(40, 96)).note == "no recorded readings"
    a = assess_one(readings(40, 72, 96), report(40, 96, status=Status.STALE))
    assert a.pace is None and a.note == "the reading is stale"


def test_only_weekly_and_five_hour_windows_are_paced():
    w = Window("odd", 10, h(5), "test", NOW)
    rep = ProviderReport("claude", Status.OK, "test", windows=(w,))
    assert pace.assess(readings(10, 72, 96, window="odd"), [rep], {}, [], SETTINGS, NOW) == []


def test_each_window_is_fitted_on_its_own_provider_group_and_name():
    # Pool A burns fast; pool B's live window has no readings of its own, so it gets no pace.
    pts = readings(60, 72, 96, provider="codex", group="A", window="weekly")
    rep = ProviderReport(
        "codex",
        Status.OK,
        "test",
        windows=(
            Window("weekly", 60, h(96), "test", NOW, group="A"),
            Window("weekly", 60, h(96), "test", NOW, group="B"),
        ),
    )
    a, b = pace.assess(pts, [rep], {}, [], SETTINGS, NOW)
    assert a.pace.state is PaceState.HOT and b.pace is None and b.note == "no recorded readings"
    other = report(60, 96, provider="gemini", window="weekly")
    (g,) = pace.assess(pts, [other], {}, [], SETTINGS, NOW)
    assert g.pace is None


def test_pace_map_keys_only_paced_windows():
    good = assess_one(readings(60, 72, 96), report(60, 96))
    thin = assess_one([], report(1, 3, window="five_hour"))
    assert pace.pace_map([good, thin]) == {("claude", None, "seven_day"): good.pace}


# The store, read-only ----------------------------------------------------------------------------------------


def record_history(db, points_by_time):
    with store.opened(db) as conn:
        for at, rep in points_by_time:
            store.record(conn, [rep], at)


def history_reports(used_now=60, hours_in=72, reset_in=96):
    out = []
    for p in readings(used_now, hours_in, reset_in, every=6):
        w = Window(p.window, p.used_percent, p.resets_at, "test", p.at)
        out.append((p.at, ProviderReport("claude", Status.OK, "test", observed_at=p.at, windows=(w,))))
    return out


def test_read_points_reads_recorded_history_without_writing(tmp_path):
    db = tmp_path / "quota.db"
    record_history(db, history_reports())
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    points = pace.read_points(db, NOW)
    assert len(points) == 13 and points[-1].used_percent == 60
    after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    # The database and its lock are untouched. A read-only WAL reader may leave SQLite's own coordination
    # files (an empty -wal and the -shm index), as every `record` run does; they hold no data.
    assert {k: v for k, v in after.items() if k in before} == before
    assert set(after) - set(before) <= {"quota.db-wal", "quota.db-shm"}
    assert after.get("quota.db-wal", (b"",))[0] == b""
    for name in set(after) - set(before):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o600, name


def test_read_points_never_creates_the_database(tmp_path):
    with pytest.raises(pace.HistoryUnavailable, match="no history recorded"):
        pace.read_points(tmp_path / "quota.db", NOW)
    assert list(tmp_path.iterdir()) == []


def test_read_points_refuses_another_schema_version(tmp_path):
    db = tmp_path / "quota.db"
    record_history(db, history_reports())
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(pace.HistoryUnavailable, match="another schema version"):
        pace.read_points(db, NOW)


def test_collect_turns_every_failure_into_no_pace(tmp_path, monkeypatch):
    rep = report(60, 96)
    db = tmp_path / "quota.db"
    assessed, note = pace.collect(db, [rep], {}, [], SETTINGS, NOW)
    assert note.startswith("no history recorded") and [a.pace for a in assessed] == [None]
    db.write_bytes(b"not a database" * 100)
    assessed, note = pace.collect(db, [rep], {}, [], SETTINGS, NOW)
    assert note == "the history could not be read (DatabaseError)" and [a.pace for a in assessed] == [None]
    record_history(tmp_path / "ok.db", history_reports())

    def boom(*args, **kwargs):
        raise ZeroDivisionError

    monkeypatch.setattr(pace, "assess", boom)
    assessed, note = pace.collect(tmp_path / "ok.db", [rep], {}, [], SETTINGS, NOW)
    assert note == "the history could not be read (ZeroDivisionError)" and assessed[0].pace is None


def test_collect_disabled_reads_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(pace, "read_points", lambda *a: pytest.fail("read while disabled"))
    assessed, note = pace.collect(tmp_path / "x.db", [report(60, 96)], {}, [], PaceSettings(enabled=False), NOW)
    assert note == "pace is disabled ([pace] enabled = false)" and assessed[0].pace is None


def test_collect_paces_recorded_history(tmp_path):
    db = tmp_path / "quota.db"
    record_history(db, history_reports())
    (a,), note = pace.collect(db, [report(60, 96)], {}, [], SETTINGS, NOW)
    assert note is None and a.pace.state is PaceState.HOT


# [pace] configuration -------------------------------------------------------------------------------------------


def test_pace_config_defaults_and_values():
    assert parse_config({}).pace == PaceSettings(True, 15.0, 12.0, 1.0)
    cfg = parse_config({"pace": {"enabled": False, "margin_points": 0, "min_hours": {"weekly": 24}}})
    assert cfg.pace == PaceSettings(enabled=False, margin_points=0.0, min_hours_weekly=24.0)


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ({"enabled": 1}, "pace.enabled must be true or false"),
        ({"margin_points": -1}, "pace.margin_points must be a finite number of at least 0"),
        ({"margin_points": float("nan")}, "pace.margin_points must be a finite number"),
        ({"min_hours": 12}, "pace.min_hours must be a table"),
        ({"min_hours": {"seven_day": 12}}, "unknown key pace.min_hours.seven_day"),
        ({"min_hours": {"weekly": 0}}, "pace.min_hours.weekly must be a finite positive number"),
        ({"slope": 1}, "unknown key pace.slope"),
    ],
)
def test_pace_config_errors(section, message):
    with pytest.raises(ConfigError, match=message.replace(".", r"\.")):
        parse_config({"pace": section})


def test_pace_section_must_be_a_table():
    with pytest.raises(ConfigError, match=r"\[pace\] must be a table"):
        parse_config({"pace": 1})
