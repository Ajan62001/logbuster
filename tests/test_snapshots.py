"""Integration snapshots — §11 tier 2.

Each fixture log has a companion ``.expected.json``. Regenerate after an
intentional behavior change with::

    REGEN_SNAPSHOTS=1 python -m pytest tests/test_snapshots.py
"""

import json
import os

import pytest

from logbuster.driver import FileParser

from helpers import event_to_dict

CASES = [
    ("innovus/basic.log", 500),
    ("innovus/crashed.log", 500),
    ("innovus/real_plain.log", 500),
    ("innovus/real_wrapped.log", 500),
    ("generic/misc.log", 500),
    ("multitool/generic_then_innovus.log", 3),
]


@pytest.mark.parametrize("rel,sample", CASES)
def test_fixture_matches_snapshot(fixtures_dir, rel, sample):
    log_path = os.path.join(fixtures_dir, rel)
    exp_path = log_path + ".expected.json"

    fp = FileParser(log_path, sample_size=sample)
    events = [event_to_dict(e) for e in fp.events()]
    actual = {
        "events": events,
        "sections": [
            {k: v for k, v in s.items() if k != "summary"} | {
                "summary": s["summary"],
            }
            for s in fp.sections
        ],
    }

    # Round-trip so tuples become lists, matching what json.load returns.
    actual = json.loads(json.dumps(actual, sort_keys=True))

    if os.environ.get("REGEN_SNAPSHOTS"):
        with open(exp_path, "w") as f:
            json.dump(actual, f, indent=2, sort_keys=True)
            f.write("\n")
        pytest.skip(f"regenerated {exp_path}")

    assert os.path.exists(exp_path), f"missing snapshot: {exp_path}"
    with open(exp_path) as f:
        expected = json.load(f)
    assert actual == expected
