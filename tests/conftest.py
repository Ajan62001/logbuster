import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
# Repo root (so `import logbuster` works) and tests dir (so `import helpers`).
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import pytest  # noqa: E402

FIXTURES = os.path.join(_HERE, "fixtures")


@pytest.fixture
def fixtures_dir() -> str:
    return FIXTURES
