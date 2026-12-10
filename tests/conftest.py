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
