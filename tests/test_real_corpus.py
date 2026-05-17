"""Broad regression over the real Innovus logs in innovus_log/ (§14).

Skipped automatically if the corpus is not present (the logs are large
sample captures, not committed fixtures). Asserts the parser never raises,
keeps line order, detects the version, and gets the crash verdict right:
the "*4" runs end cleanly with '--- Ending "Innovus"'; the others are
truncated captures and must be flagged.
"""

import os

import pytest

from logbuster.driver import FileParser
from logbuster.schema import validate_event

_CORPUS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "innovus_log",
)
_CASES = [
    ("innovus.log3", True), ("innovus.log4", False), ("innovus.log5", True),
    ("innovus.logv3", True), ("innovus.logv4", False), ("innovus.logv5", True),
]

pytestmark = pytest.mark.skipif(
    not os.path.isdir(_CORPUS), reason="innovus_log/ corpus not present"
)


@pytest.mark.parametrize("name,crashed", _CASES)
def test_real_log_parses_cleanly(name, crashed):
    fp = FileParser(os.path.join(_CORPUS, name))
    last = 0
    n = 0
    for e in fp.events():
        validate_event(e)
        assert e.line_no >= last
        last = e.line_no
        assert e.tool == "innovus"
        n += 1
    assert n > 50

    summ = fp.summary()
    sec = summ["sections"][0]["summary"]
    assert sec["version"] == "16.12-s051_1"
    assert summ["likely_crashed"] is crashed
    # Wrapper-prefixed variants must yield real timestamps somewhere.
    if "logv" in name:
        fp2 = FileParser(os.path.join(_CORPUS, name))
        assert any(e.timestamp is not None for e in fp2.events())
