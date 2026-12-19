"""Runs the examiner's checks against one release. Started by the gate, not collected by the suite.

Environment: EXAMINER_CHECKS (checks.json), NB_PACKAGE (the release's package),
PYTHONPATH (the release folder). The gate runs pytest with --tb=no, so a failure shows only
the check id and its rules, never the expected value.
"""

import copy
import importlib
import json
import os

import pytest

CHECKS = json.loads(open(os.environ["EXAMINER_CHECKS"], encoding="utf-8").read())
decide = importlib.import_module(f"{os.environ['NB_PACKAGE']}.rules").decide


@pytest.mark.parametrize("check", CHECKS, ids=[f"{c['id']}-{'+'.join(map(str, c['rules']))}" for c in CHECKS])
def test_examiner_check(check):
    first = decide(copy.deepcopy(check["input"]))
    second = decide(copy.deepcopy(check["input"]))  # every decision runs twice: same input, same answer
    assert first == second
    for field, value in check["expected"].items():
        assert first.get(field) == value
