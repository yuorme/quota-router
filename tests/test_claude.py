from datetime import UTC, datetime, timedelta

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router.model import Status
from quota_router.sensors import claude

FRESH_NOW = datetime.fromtimestamp(1796929000 + 60, UTC)


def parse(name: str, now: datetime = FRESH_NOW):
    raw = fixture_bytes("claude", name)
    return claude.parse_rate_limits_file(raw, source="file:test", now=now, max_age_seconds=MAX_AGE)


def test_live_capture_is_ok_right_after_it_was_written():
    now = datetime.fromtimestamp(1796459123 + 60, UTC)
    r = parse("live.json", now)
    assert r.status is Status.OK, r.reason
    by_name = {w.name: w for w in r.windows}
    assert by_name["five_hour"].used_percent == 99
    assert by_name["five_hour"].window_minutes == 300
    assert by_name["seven_day"].used_percent == 65
    assert by_name["seven_day"].resets_at == datetime(2026, 12, 9, 1, 0, tzinfo=UTC)


def test_live_capture_days_later_is_stale_with_numbers_kept():
    r = parse("live.json", datetime(2026, 12, 10, 19, 0, tzinfo=UTC))
    assert r.status is Status.STALE
    assert "old" in r.reason and "five_hour reset" in r.reason
    assert len(r.windows) == 2


def test_fresh_file():
    r = parse("fresh.json")
    assert r.status is Status.OK
    assert r.observed_at == datetime.fromtimestamp(1796928990, UTC)  # source_at wins over updated
    assert [w.name for w in r.windows] == ["five_hour", "seven_day"]
    assert r.windows[1].used_percent == 65.5


def test_stale_file_past_max_age():
    r = parse("fresh.json", FRESH_NOW + timedelta(seconds=MAX_AGE))
    assert r.status is Status.STALE
    assert "max 900s" in r.reason


def test_source_at_zero_falls_back_to_updated():
    r = parse("source_at_zero.json")
    assert r.status is Status.OK
    assert r.observed_at == datetime.fromtimestamp(1796929000, UTC)


def test_per_window_source_time_makes_report_as_old_as_its_oldest_window():
    r = parse("per_window_source.json")
    assert r.observed_at == datetime.fromtimestamp(1796920000, UTC)
    assert r.status is Status.STALE


def test_expired_reset_is_stale():
    r = parse("expired_reset.json")
    assert r.status is Status.STALE
    assert "five_hour reset at" in r.reason


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("missing_field.json", "used_percentage: missing"),
        ("wrong_type.json", "expected a number"),
        ("wrong_type_reset.json", "expected an integer"),
        ("no_updated.json", "updated: missing"),
        ("empty_windows.json", "no rate-limit windows"),
        ("garbage.txt", "not valid JSON"),
    ],
)
def test_malformed_files_are_unknown_without_numbers(name, needle):
    r = parse(name)
    assert r.status is Status.UNKNOWN
    assert needle in r.reason
    assert r.windows == ()


def test_read_missing_file_points_at_the_snippet(tmp_path):
    r = claude.read(tmp_path / "nope.json", now=FRESH_NOW, max_age_seconds=MAX_AGE)
    assert r.status is Status.UNKNOWN
    assert "claude-statusline-snippet.sh" in r.reason


def test_read_existing_file(tmp_path):
    path = tmp_path / "rl.json"
    path.write_bytes(fixture_bytes("claude", "fresh.json"))
    assert claude.read(path, now=FRESH_NOW, max_age_seconds=MAX_AGE).status is Status.OK
