import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conftest import MAX_AGE, fixture_bytes
from quota_router.model import Status, finalize
from quota_router.sensors import claude

FRESH_NOW = datetime.fromtimestamp(1796929000 + 60, UTC)
SNIPPET = Path(__file__).parent.parent / "contrib" / "claude-statusline-snippet.sh"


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
    assert "over 900s ago" in r.reason and "five_hour reset" in r.reason
    assert len(r.windows) == 2


def test_fresh_file_uses_each_windows_own_time():
    r = parse("fresh.json")
    assert r.status is Status.OK
    assert all(w.observed_at == datetime.fromtimestamp(1796928990, UTC) for w in r.windows)
    assert [w.name for w in r.windows] == ["five_hour", "seven_day"]


def test_stale_file_past_max_age():
    r = parse("fresh.json", FRESH_NOW + timedelta(seconds=MAX_AGE))
    assert r.status is Status.STALE
    assert "over 900s ago" in r.reason


def test_one_old_window_makes_the_reading_stale():
    r = parse("per_window_source.json")
    assert r.status is Status.STALE
    assert "seven_day observed at" in r.reason


def test_a_future_window_is_unknown_even_when_another_is_current():  # B7
    r = parse("future_window.json")
    assert r.status is Status.UNKNOWN
    assert "seven_day observation is in the future" in r.reason


def test_expired_reset_is_stale():
    r = parse("expired_reset.json")
    assert r.status is Status.STALE
    assert "five_hour reset at" in r.reason


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("missing_field.json", "used_percentage: missing"),
        ("wrong_type.json", "expected a number, got str"),
        ("wrong_type_reset.json", "expected an integer, got str"),
        ("no_source_at.json", "seven_day.source_at: missing, so the observation time is unverified"),  # B3
        ("source_at_zero.json", "seven_day.source_at: missing"),  # B3
        ("empty_windows.json", "no rate-limit windows"),
        ("garbage.txt", "not valid JSON"),
        ("huge_number.json", "number out of range"),  # B8
        ("duplicate_key.json", "duplicate key"),  # F5
        ("secret_window_key.json", "file.window[2].used_percentage"),  # F9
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


def test_fifo_is_refused_without_blocking(tmp_path):  # B9
    fifo = tmp_path / "rl.json"
    os.mkfifo(fifo)
    start = time.monotonic()
    r = claude.read(fifo, now=FRESH_NOW, max_age_seconds=MAX_AGE)
    assert time.monotonic() - start < 1
    assert r.status is Status.UNKNOWN and "not a regular file" in r.reason


def test_oversized_file_is_refused(tmp_path):  # B9
    path = tmp_path / "rl.json"
    path.write_bytes(b" " * (2 << 20))
    assert "larger than" in claude.read(path, now=FRESH_NOW, max_age_seconds=MAX_AGE).reason


def test_select_requires_both_windows():  # B4
    r = claude.select([parse("only_five_hour.json")], FRESH_NOW, MAX_AGE)
    assert r.status is Status.STALE
    assert r.reason.startswith("no fresh seven_day window")
    assert [w.name for w in r.windows] == ["five_hour"]


def windows_file(source: str, observed_ago: float, **extra: dict):
    """A status line file with fresh-looking five_hour and seven_day windows read `observed_ago` seconds ago."""
    now = int(FRESH_NOW.timestamp())
    at = now - observed_ago
    data = {
        "five_hour": {"used_percentage": 10, "resets_at": now + 3600, "source_at": at},
        "seven_day": {"used_percentage": 20, "resets_at": now + 86400, "source_at": at},
    }
    data.update({name: {"source_at": at, **w} for name, w in extra.items()})  # an extra may set its own time
    raw = json.dumps(data).encode()
    return claude.parse_rate_limits_file(raw, source=source, now=FRESH_NOW, max_age_seconds=MAX_AGE)


def test_extra_window_at_100_that_just_reset_does_not_merge_into_ok():
    # Fresh five_hour and seven_day, plus an extra limit at 100% whose reset passed one second ago: the file
    # predates that reset, so the reading is stale, both parsed alone and after select() merges it.
    now = int(FRESH_NOW.timestamp())
    parsed = windows_file("file:test", 10, secret_extra={"used_percentage": 100, "resets_at": now - 1})
    assert parsed.status is Status.STALE
    r = claude.select([parsed], FRESH_NOW, MAX_AGE)
    assert r.status is Status.STALE, r
    assert r.reason.startswith("1 extra window(s) reset after the last reading, with no fresh reading since")
    assert "secret_extra" not in r.reason  # a vendor-chosen key never reaches the reason
    assert [w.name for w in r.windows] == ["five_hour", "seven_day"]


def test_extra_window_read_exactly_max_age_ago_still_counts():  # #9 r1: pins `<= max_age`
    # Fresh required windows; the extra window at 100% was read exactly max_age_seconds ago and has since reset.
    # That reading is still within the bound, so the merge is stale; one second older and it is ignored.
    now = int(FRESH_NOW.timestamp())
    lapsed = {"used_percentage": 100, "resets_at": now - 1}
    at_bound = windows_file("file:test", 10, secret_extra={**lapsed, "source_at": now - int(MAX_AGE)})
    r = claude.select([at_bound], FRESH_NOW, MAX_AGE)
    assert r.status is Status.STALE and r.reason.startswith("1 extra window(s) reset after the last reading")
    past = windows_file("file:test", 10, secret_extra={**lapsed, "source_at": now - int(MAX_AGE) - 1})
    assert claude.select([past], FRESH_NOW, MAX_AGE).status is Status.OK


def test_extra_window_that_reset_is_covered_by_a_fresh_reading_of_it():
    now = int(FRESH_NOW.timestamp())
    lapsed = windows_file("file:test", 10, secret_extra={"used_percentage": 100, "resets_at": now - 1})
    renewed = windows_file("probe:test", 5, secret_extra={"used_percentage": 0, "resets_at": now + 600})
    r = claude.select([lapsed, renewed], FRESH_NOW, MAX_AGE)
    assert r.status is Status.OK, r.reason
    assert {w.name: w.used_percent for w in r.windows}["secret_extra"] == 0


def test_old_file_with_a_lapsed_extra_window_does_not_block_a_fresh_source():
    # A status line file that is no longer written keeps its windows; a fresh probe still makes the reading ok.
    now = int(FRESH_NOW.timestamp())
    old = windows_file("file:test", MAX_AGE + 60, secret_extra={"used_percentage": 100, "resets_at": now - 1})
    assert claude.select([old, windows_file("probe:test", 5)], FRESH_NOW, MAX_AGE).status is Status.OK


@pytest.mark.skipif(shutil.which("jq") is None, reason="the snippet needs jq")
def test_snippet_partial_update_keeps_the_other_windows_time(tmp_path):  # B3, end to end
    now = int(time.time())
    target = tmp_path / "rl.json"
    target.write_text(
        json.dumps(
            {
                "five_hour": {"used_percentage": 10, "resets_at": now + 3600, "source_at": now - 1800},
                "seven_day": {"used_percentage": 5, "resets_at": now + 86400, "source_at": now - 1800},
                "updated": now - 1800,
            }
        )
    )
    transcript = tmp_path / "t.jsonl"
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    transcript.write_text(json.dumps({"type": "assistant", "message": {"usage": {}}, "timestamp": stamp}) + "\n")

    def feed(payload):
        subprocess.run(
            ["bash", str(SNIPPET)],
            input=json.dumps(payload).encode(),
            env={**os.environ, "QUOTA_ROUTER_CLAUDE_FILE": str(target)},
            capture_output=True,
            check=True,
            timeout=20,
        )

    feed(
        {
            "transcript_path": str(transcript),
            "rate_limits": {"five_hour": {"used_percentage": 40, "resets_at": now + 3600}},
        }
    )
    data = json.loads(target.read_text())
    assert data["five_hour"] == {"used_percentage": 40, "resets_at": now + 3600, "source_at": now}
    assert data["seven_day"]["source_at"] == now - 1800  # retained window keeps its own time
    r = claude.read(target, now=datetime.fromtimestamp(now, UTC), max_age_seconds=MAX_AGE)
    assert r.status is Status.STALE and "seven_day observed at" in r.reason

    # A present but malformed window removes the stored copy instead of keeping it (F4).
    feed({"transcript_path": str(transcript), "rate_limits": {"seven_day": {"used_percentage": "lots"}}})
    data = json.loads(target.read_text())
    assert "seven_day" not in data and data["five_hour"]["used_percentage"] == 40
    assert not list(tmp_path.glob("rl.json.*"))  # mktemp temp file was renamed away

    # Without a verifiable transcript time the snippet writes nothing.
    before = target.read_text()
    feed({"rate_limits": {"five_hour": {"used_percentage": 1, "resets_at": now + 86400}}})
    assert target.read_text() == before


def test_finalize_is_idempotent():
    r = parse("per_window_source.json")
    assert finalize(r, FRESH_NOW, MAX_AGE) == r


def test_secret_window_key_never_reaches_the_reason():  # F9
    r = parse("secret_window_key.json")
    assert r.status is Status.UNKNOWN and "SECRET" not in r.reason
