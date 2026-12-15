"""Inclusive gates from literal vendor JSON and configuration, before and after recording."""

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import store
from quota_router.cli import format_table
from quota_router.config import load_config
from quota_router.model import Status
from quota_router.planner import Decision, plan
from quota_router.project import Candidate, Role
from quota_router.sensors import claude_probe, codex, gemini
from quota_router.sensors._proc import RunResult


def reading(provider, value):
    if provider == "claude":
        raw = fixture_bytes(provider, "probe_live.jsonl").replace(
            b'"utilization": 0.89', f'"utilization": {value}'.encode()
        )
        report, _ = claude_probe.parse_stream(raw, now=NOW, max_age_seconds=MAX_AGE)
        return report, None
    if provider == "gemini":
        raw = fixture_bytes(provider, "live.json").replace(
            b'"remaining_fraction": 1,', f'"remaining_fraction": {value},'.encode(), 1
        )
        return gemini.parse_usage(raw, now=NOW, max_age_seconds=MAX_AGE), "Gemini Models"
    # Change both copies of the Codex window and clear the other bucket's independent veto.
    raw = fixture_bytes(provider, "two_buckets.jsonl").replace(
        b'"spendControlReached": true', b'"spendControlReached": false'
    )
    raw = raw.replace(b'"usedPercent": 20', f'"usedPercent": {value}'.encode())
    return codex.parse_run(RunResult(0, raw, b""), now=NOW, max_age_seconds=MAX_AGE), "codex"


def test_tolerance_does_not_round_up_display():
    report, _ = reading("claude", "0.0024999999999999999")
    assert "0.2%" in format_table([report], NOW)


@pytest.mark.parametrize("source", ["toml", "overrides"])
@pytest.mark.parametrize(
    ("provider", "value", "stop", "reserve", "decision"),
    [
        ("claude", "0.334", 100, "66.6", Decision.WAIT),
        ("gemini", "0.8", 20, 0, Decision.WAIT),
        ("gemini", "0.9875", "1.25", 0, Decision.WAIT),
        ("gemini", "0.057359827946175415", 100, "5.7359827946175415", Decision.WAIT),
        ("claude", "0.91246451595178014", 100, "8.753548404821986", Decision.WAIT),
        ("gemini", "0.48756640087646694", "51.243359912353306", 0, Decision.WAIT),
        ("claude", "0.17528418843630273", "17.528418843630273", 0, Decision.WAIT),
        ("claude", "0.7000000000000005", "70.00000000000005", 0, Decision.WAIT),
        ("claude", "0.76146155452390613", "76.146155452390613", 0, Decision.WAIT),
        ("claude", "0.46829373884968878", 100, "53.170626115031122", Decision.WAIT),
        ("gemini", "0.37078713285892352", "62.921286714107648", 0, Decision.WAIT),
        ("gemini", "0.65645305526328005", 100, "65.645305526328005", Decision.WAIT),
        ("codex", "70.000000000000041", "70.000000000000041", 0, Decision.WAIT),
        pytest.param(
            "claude", "0.5" + "0" * 699 + "1", "50." + "0" * 698 + "1", 0, Decision.WAIT, id="701-digits"
        ),
        ("claude", "0.3339999999", 100, "66.6", Decision.RUN),
        ("claude", "0.3340000001", 100, "66.6", Decision.WAIT),
        ("gemini", "0.8000000001", 20, 0, Decision.RUN),
        ("gemini", "0.7999999999", 20, 0, Decision.WAIT),
        ("gemini", "0.35000000000000003", 65, 0, Decision.WAIT),
        ("gemini", "1e-10", 100, 0, Decision.RUN),
        ("gemini", "5e-12", 100, 0, Decision.VETO),
        ("gemini", "6e-17", 100, 0, Decision.VETO),
        ("gemini", "1e-324", 100, 0, Decision.VETO),
        ("claude", "0.99999999999999999", 100, 0, Decision.VETO),
    ],
)
def test_live_and_recorded_gates(tmp_path, source, provider, value, stop, reserve, decision):
    path = tmp_path / "config.toml"
    if source == "overrides":
        (tmp_path / "overrides.json").write_text(
            f'{{"version": 1, "values": {{"providers.{provider}.stop_at.five_hour": {stop}, '
            f'"providers.{provider}.orchestrator_floor.reserve": {reserve}}}}}'
        )
        stop, reserve = 100, 0
    # The Gemini fixture already exceeds the weekly default.
    weekly = ", weekly = 100" if provider == "gemini" else ""
    path.write_text(
        f"""[providers.{provider}]
orchestrator = true
stop_at = {{ five_hour = {stop}{weekly} }}
orchestrator_floor = {{ window = "five_hour", reserve = {reserve} }}
"""
    )
    policies = load_config(path).providers
    live, group = reading(provider, value)
    assert live.status is Status.OK, live.reason
    role = Role("r", (Candidate(provider, "model", "high", group=group),), allow_wait=True)
    with store.opened(tmp_path / "quota.db") as conn:
        store.record(conn, [live], NOW)
        saved = store.latest_reports(conn, (provider,))[provider].report
    for report in (live, saved):
        result = plan(role, {provider: report}, policies, [], {}, NOW)
        assert result.decision is decision, result.reasons
