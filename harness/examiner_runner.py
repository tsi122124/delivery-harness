"""Runs the examiner's checks against one release. Started by the gate, not collected by the suite.

Environment: EXAMINER_CHECKS (checks.json), NB_PACKAGE (the release's package),
PYTHONPATH (the release folder), and optionally EXAMINER_FIELDS, a file for the names of the
output fields each failed check got wrong. The gate runs pytest with --tb=no, so a failure shows
only the check id, its rules and those field names, never the expected value.

Field names are given because a check's rule label can be wrong. In Larkspur run 01a29109 check
TC19 was labelled R11 (store credit) but turned on R13 (refund over the remaining amount), and
five builds from two model families fixed R11 and failed again.
"""

import copy
import importlib
import json
import os
from pathlib import Path

import pytest

FIELDS_HEADER = ("THE OUTPUT FIELDS EACH FAILED CHECK GOT WRONG (names only; work out the right values "
                 "from the mold's rules, which may not be the rule the check is labelled with):\n")

CHECKS = json.loads(open(os.environ["EXAMINER_CHECKS"], encoding="utf-8").read())
decide = importlib.import_module(f"{os.environ['NB_PACKAGE']}.rules").decide


@pytest.mark.parametrize("check", CHECKS, ids=[f"{c['id']}-{'+'.join(map(str, c['rules']))}" for c in CHECKS])
def test_examiner_check(check):
    first = decide(copy.deepcopy(check["input"]))
    second = decide(copy.deepcopy(check["input"]))  # every decision runs twice: same input, same answer
    assert first == second
    wrong = [field for field, value in check["expected"].items() if first.get(field) != value]
    if wrong and os.environ.get("EXAMINER_FIELDS"):
        report = Path(os.environ["EXAMINER_FIELDS"])
        if not report.exists():
            report.write_text(FIELDS_HEADER, encoding="utf-8")
        with report.open("a", encoding="utf-8") as out:
            out.write(f"{check['id']}: {', '.join(wrong)}\n")
    assert not wrong
