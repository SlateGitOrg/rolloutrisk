from pathlib import Path

import pytest

from rolloutrisk.load import load_release

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
GOLDEN = Path(__file__).resolve().parent / "golden"


@pytest.fixture(scope="session")
def release41():
    return load_release(EXAMPLES / "release-41")


@pytest.fixture(scope="session")
def release42():
    return load_release(EXAMPLES / "release-42")
