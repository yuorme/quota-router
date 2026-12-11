from datetime import UTC, datetime, timedelta

import pytest

from quota_router import history
from quota_router.store import Point

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
RESET1 = T0 + timedelta(hours=1)
RESET2 = T0 + timedelta(hours=6)


def pt(minutes, used, reset, window="five_hour", provider="claude", group=None):
    return Point(provider, group, window, T0 + timedelta(minutes=minutes), used, reset)


def test_reset_detected_on_drop_with_later_reset_time():
    pts = [pt(0, 50, RESET1), pt(50, 80, RESET1), pt(70, 2, RESET2), pt(80, 5, RESET2)]
    assert history.resets(pts) == [(2, RESET1)]


def test_reset_instant_falls_back_to_reading_time():
    pts = [pt(0, 50, RESET1), pt(70, 2, RESET2)]
    # RESET1 (60 min) lies between the readings (0 and 70 min): it is the instant.
    assert history.resets(pts) == [(1, RESET1)]
    late = [pt(0, 50, T0 + timedelta(hours=3)), pt(70, 2, RESET2)]
    assert history.resets(late) == [(1, T0 + timedelta(minutes=70))]


@pytest.mark.parametrize(
    "pts",
    [
        [pt(0, 50, RESET1), pt(10, 40, RESET1)],  # drop without a later reset: a vendor correction
        [pt(0, 50, RESET1), pt(10, 60, RESET2)],  # later reset without a drop
        [pt(0, 50, None), pt(10, 0, RESET2)],  # unknown reset time
    ],
)
def test_not_a_reset(pts):
    assert history.resets(pts) == []


def test_projection_least_squares_to_reset():
    now = T0 + timedelta(hours=1)
    reset = T0 + timedelta(hours=5)
    pts = [pt(0, 10, reset), pt(30, 15, reset), pt(60, 20, reset)]  # 10 points per hour
    proj = history.projection(pts, now)
    assert proj == {"from": ["2026-12-10T13:00:00Z", 20], "to": ["2026-12-10T17:00:00Z", 60.0], "basis_hours": 1.0}


def test_projection_is_clamped():
    reset = T0 + timedelta(hours=10)
    pts = [pt(0, 10, reset), pt(30, 30, reset), pt(60, 50, reset)]
    assert history.projection(pts, T0 + timedelta(hours=1))["to"][1] == 100.0
    falling = [pt(0, 50, reset), pt(30, 30, reset), pt(60, 10, reset)]
    assert history.projection(falling, T0 + timedelta(hours=1))["to"][1] == 0.0


@pytest.mark.parametrize(
    ("pts", "now"),
    [
        ([pt(0, 10, RESET2), pt(60, 20, RESET2)], T0 + timedelta(hours=1)),  # two readings
        ([pt(0, 10, RESET2), pt(10, 12, RESET2), pt(20, 14, RESET2)], T0 + timedelta(hours=1)),  # 20 min span
        ([pt(0, 10, None), pt(30, 12, None), pt(60, 14, None)], T0 + timedelta(hours=1)),  # no reset time
        ([pt(0, 10, RESET1), pt(30, 12, RESET1), pt(50, 14, RESET1)], T0 + timedelta(hours=2)),  # reset passed
    ],
)
def test_projection_null(pts, now):
    assert history.projection(pts, now) is None


def test_series_uses_readings_since_last_reset_and_range():
    now = T0 + timedelta(hours=3)
    pts = [
        pt(0, 70, RESET1),
        pt(30, 80, RESET1),
        pt(70, 1, RESET2),
        pt(100, 4, RESET2),
        pt(130, 7, RESET2),
        pt(130, 7, RESET2),  # the same reading recorded twice
    ]
    (s,) = history.series(pts, T0 + timedelta(minutes=20), now)
    assert s["provider"] == "claude" and s["window"] == "five_hour" and s["group"] is None
    assert [p[1] for p in s["points"]] == [80, 1, 4, 7]
    assert s["resets"] == ["2026-12-10T13:00:00Z"]
    assert s["current_reset"] == "2026-12-10T18:00:00Z"
    # Since the reset: 1 -> 7 over one hour (6 per hour); 14:10 to 18:00 is 23/6 h, so 7 + 23 = 30.
    assert s["projection"]["to"] == ["2026-12-10T18:00:00Z", 30.0]


def test_series_omits_windows_without_points_in_range():
    now = T0 + timedelta(days=2)
    assert history.series([pt(0, 1, RESET2)], now - timedelta(hours=5), now) == []


def test_credit_series():
    rows = [("codex", T0, "100.5"), ("codex", T0 + timedelta(minutes=10), "bad"), ("codex", T0, "99")]
    assert history.credit_series(rows, T0) == [{"provider": "codex", "points": [["2026-12-10T12:00:00Z", 99.0]]}]


def test_dedupe_at_one_second_resolution():
    a = pt(0, 5, RESET1)
    b = Point("claude", None, "five_hour", a.at + timedelta(microseconds=500), 6, RESET1)
    assert history.dedupe([a, b]) == [b]
