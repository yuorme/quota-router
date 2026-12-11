from datetime import UTC, datetime
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
# The moment the live Codex and Gemini fixtures were captured.
NOW = datetime(2026, 12, 10, 19, 3, 24, tzinfo=UTC)
MAX_AGE = 900.0


def fixture_bytes(provider: str, name: str) -> bytes:
    return (FIXTURES / provider / name).read_bytes()


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def private_state_dir(monkeypatch, tmp_path_factory):
    """Commands run with default paths (e.g. `status` reading the history for pace) see a temporary state
    directory, never the user's ~/.local/state/quota-router."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("xdg-state")))
