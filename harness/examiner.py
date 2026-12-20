"""The examiner: a second model writes the release checks from the mold alone.

The builder (harness-builder, or a person-steered harness) writes the app and its own tests.
The examiner (Gemini 3.8 Flash, then GPT 6.1 Terra, as routing.json orders them) never sees the code. It gets the mold's rules and its decision interface, and writes check
cases with the decision it expects. The cases are saved in the run's folder under
checks/<version>/, outside the product repo the builder works in, and the gate reports a
failed case only by its id and rule (examiner_runner.py), never by its expected answer.

If the examiner cannot run (no key, quota, outage), the gate still runs the builder's own
tests, and the ledger row records that no examiner checks were written.
"""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from harness import models

log = logging.getLogger("examiner")

STAGE = "examine"  # its models, their order and the budget live in routing.json
CHECK_FIELDS = ("id", "rules", "input", "expected")

PROMPT = """You are the examiner for a business application. You did not write it and you will not see its code.
Write test cases that check the application follows the client's rules below.

The application exposes one function, described by this interface:
{interface}

The client's rules, each with an id:
{rules}

Write test cases as a JSON array. Each case is an object with:
- "id": a short unique id like "X01"
- "rules": the rule ids the case checks
- "input": a value for the function's input, using only the fields in the interface
- "expected": only the output fields this case's rules determine, with the exact value the rules require

Cover every rule. For each rule include a normal case and every boundary the rule names, such as
a value exactly on a limit, one cent or one unit either side of it, and dates on and next to a cutoff.
Money values are integers in cents. Compute every expected value carefully from the rules alone.
If a rule is a default chosen by the builder, test it as written. Return only the JSON array."""


def _mold_digest(mold_text: str) -> str:
    return hashlib.sha256(mold_text.encode("utf-8")).hexdigest()


def parse_checks(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    if text.startswith("```"):  # models without a JSON mode often wrap the array in a fence
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    checks = json.loads(text)
    if not isinstance(checks, list) or not checks:
        raise ValueError("the examiner returned no list of checks")
    seen = set()
    for check in checks:
        if not isinstance(check, dict) or any(field not in check for field in CHECK_FIELDS):
            raise ValueError(f"a check is missing one of {CHECK_FIELDS}")
        if check["id"] in seen:
            raise ValueError(f"duplicate check id {check['id']}")
        seen.add(check["id"])
    return checks


async def write_checks(release: Path, build: dict[str, Any], checks_dir: Path, row: dict[str, Any]) -> Path | None:
    """Write checks.json for this release's mold, or reuse it if the mold has not changed."""
    mold_path = release / build.get("mold", "mold.json")
    if not mold_path.exists():
        row.update(harness="examiner-skipped", note=f"no mold at {mold_path.name}")
        return None
    mold_text = mold_path.read_text(encoding="utf-8")
    mold = json.loads(mold_text)
    digest = _mold_digest(mold_text)
    checks_file = checks_dir / "checks.json"
    digest_file = checks_dir / "mold.sha256"
    if checks_file.exists() and digest_file.exists() and digest_file.read_text().strip() == digest:
        row.update(harness="examiner", model="reused", note="mold unchanged, checks reused")
        return checks_dir

    prompt = PROMPT.format(interface=json.dumps(mold.get("decision_interface", {}), indent=2),
                           rules=json.dumps(mold.get("rules", []), indent=2))
    try:
        reply, checks = await asyncio.to_thread(models.Gateway().ask, STAGE, prompt, parse_checks, True)
    except models.ModelUnavailable as error:
        log.warning("examiner unavailable: %s", error)
        row.update(harness="examiner-unavailable", note=str(error)[:300])
        return None
    checks_dir.mkdir(parents=True, exist_ok=True)
    checks_file.write_text(json.dumps(checks, indent=2), encoding="utf-8")
    digest_file.write_text(digest, encoding="utf-8")
    (checks_dir / "examiner-call.json").write_text(json.dumps(
        {"provider": reply.provider, "model": reply.model, "model_version": reply.response.get("modelVersion"),
         "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens, "cost_usd": reply.cost_usd,
         "prompt": prompt}, indent=2), encoding="utf-8")
    row.update(harness="examiner", model=reply.model, tokens=reply.input_tokens + reply.output_tokens,
               cost_usd=reply.cost_usd, note=f"{len(checks)} checks written")
    return checks_dir
