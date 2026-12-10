from datetime import UTC, datetime

import pytest

from conftest import NOW
from quota_router.free_resets import (
    FreeReset,
    FreeResetError,
    dump_free_resets,
    load_free_resets,
    parse_free_resets,
    parse_time,
    save_free_resets,
    take_soonest,
)

T1 = datetime(2026, 12, 15, tzinfo=UTC)
T2 = datetime(2026, 12, 20, tzinfo=UTC)


def test_missing_file_is_empty(tmp_path):
    assert load_free_resets(tmp_path / "none.toml") == []


def test_round_trip_sorted_with_awkward_note(tmp_path):
    path = tmp_path / "sub" / "fr.toml"
    resets = [FreeReset("codex", T2), FreeReset("claude", T1, 'promo "Dec" \\ é\nline')]
    save_free_resets(path, resets)
    assert load_free_resets(path) == sorted(resets, key=lambda r: r.expires_at)
    assert "expires_at = 2026-12-15T00:00:00Z" in path.read_text()


def test_string_and_offset_times_are_accepted():
    data = {"free_reset": [{"provider": "claude", "expires_at": "2026-12-15T02:00:00+02:00"}]}
    assert parse_free_resets(data) == [FreeReset("claude", T1)]


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ({"reset": []}, "unknown key 'reset'"),
        ({"free_reset": {}}, "array of tables"),
        ({"free_reset": [{"provider": "nope", "expires_at": T1}]}, "provider must be one of"),
        ({"free_reset": [{"provider": "claude"}]}, "expires_at must be"),
        ({"free_reset": [{"provider": "claude", "expires_at": datetime(2026, 12, 15)}]}, "no UTC offset"),
        ({"free_reset": [{"provider": "claude", "expires_at": "2026-12-15"}]}, "no UTC offset"),
        ({"free_reset": [{"provider": "claude", "expires_at": "soon"}]}, "not an ISO 8601"),
        ({"free_reset": [{"provider": "claude", "expires_at": T1, "count": 2}]}, "unknown key"),
        ({"free_reset": [{"provider": "claude", "expires_at": T1, "note": 3}]}, "note must be a string"),
    ],
)
def test_invalid_entries(data, needle):
    with pytest.raises(FreeResetError, match=needle):
        parse_free_resets(data)


def test_bad_toml_names_the_file(tmp_path):
    path = tmp_path / "fr.toml"
    path.write_text("[[free_reset]\n")
    with pytest.raises(FreeResetError, match=r"fr\.toml"):
        load_free_resets(path)


def test_take_soonest_skips_expired_and_other_providers():
    expired = FreeReset("claude", datetime(2026, 12, 1, tzinfo=UTC))
    resets = [expired, FreeReset("codex", T1), FreeReset("claude", T2), FreeReset("claude", T1)]
    used, remaining = take_soonest(resets, "claude", NOW)
    assert used == FreeReset("claude", T1)
    assert remaining == [expired, FreeReset("codex", T1), FreeReset("claude", T2)]


def test_take_soonest_none_left():
    with pytest.raises(FreeResetError, match="no unexpired free reset recorded for gemini"):
        take_soonest([FreeReset("claude", T1)], "gemini", NOW)


def test_parse_time_requires_offset():
    assert parse_time("2026-12-15T00:00:00Z") == T1
    with pytest.raises(FreeResetError):
        parse_time("2026-12-15T00:00:00")


def test_dump_empty_has_header_only():
    assert dump_free_resets([]).startswith("# quota-router free-reset inventory")
