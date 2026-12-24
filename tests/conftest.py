from datetime import UTC, datetime
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixture():
    return lambda name: (FIXTURES / name).read_bytes()


def utc(*parts):
    return datetime(*parts, tzinfo=UTC)
