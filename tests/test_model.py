from datetime import timedelta

import pytest

from conftest import MAX_AGE, NOW
from quota_router.model import GEMINI_IDLE_FIVE_HOUR_PERCENT, ProviderReport, Status, Window, finalize


def report(provider: str, name: str, used: float, resets_at=None) -> ProviderReport:
    w = Window(name, used, resets_at, "s", NOW)
    return ProviderReport(provider, Status.OK, "s", observed_at=NOW, windows=(w,))


def test_threshold_is_five_percent():
    assert GEMINI_IDLE_FIVE_HOUR_PERCENT == 5.0


@pytest.mark.parametrize(
    ("provider", "name"), [("claude", "five_hour"), ("codex", "five_hour"), ("claude", "seven_day")]
)
def test_other_providers_keep_the_shared_rule(provider, name):  # issue #15: only Gemini is exempt
    r = finalize(report(provider, name, 0.37), NOW, MAX_AGE)
    assert r.status is Status.UNKNOWN
    assert "has no reset time" in r.reason


@pytest.mark.parametrize("name", ["weekly", "seven_day"])
def test_gemini_non_five_hour_windows_keep_the_shared_rule(name):
    r = finalize(report("gemini", name, 0.37), NOW, MAX_AGE)
    assert r.status is Status.UNKNOWN and "has no reset time" in r.reason


def test_gemini_five_hour_exemption_is_below_the_threshold_only():
    assert finalize(report("gemini", "five_hour", 4.99), NOW, MAX_AGE).status is Status.OK
    assert finalize(report("gemini", "five_hour", 5.0), NOW, MAX_AGE).status is Status.UNKNOWN


def test_exempt_window_stays_ok_when_finalized_again_later():
    r = finalize(report("gemini", "five_hour", 1.0), NOW, MAX_AGE)
    assert (
        finalize(r, NOW + timedelta(seconds=30), MAX_AGE).status is Status.OK
    )  # idempotent, as the web server does
