"""Supervised build: question rounds, a gated release from a real git commit, and traffic to it."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from harness import contract, examiner, forge, pipeline, supervised
from harness.pipeline import Pipeline
from harness.store import Store
from tests.test_pipeline import FakeWorld

RULES = "def decide(case):\n    return {'double': case['n'] * 2}\n"
BROKEN_RULES = "def decide(case):\n    return {'double': case['n'] * 3}\n"
APP = (
    "from . import rules\n\n"
    "async def serve(world, store, kind, payload, virtual_now, give_up_at):\n"
    "    return {'status': 'handled', 'summary': str(rules.decide(payload))}\n"
)
TEST = "from pkg.rules import decide\n\ndef test_double():\n    assert decide({'n': 2}) == {'double': 4}\n"


def commit_product(repo: Path, rules: str, message: str = "build") -> str:
    """A tiny product repo: package pkg with rules and app, its own test, and a mold."""
    (repo / "pkg").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "rules.py").write_text(rules, encoding="utf-8")
    (repo / "pkg" / "app.py").write_text(APP, encoding="utf-8")
    (repo / "tests" / "test_rules.py").write_text(TEST, encoding="utf-8")
    (repo / "mold.json").write_text(json.dumps({"rules": [], "decision_interface": {}}), encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    if not (repo / ".git").exists():
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", message], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def write_build(product_dir: Path, version: str, repo: Path, sha: str) -> None:
    supervised.build_file(product_dir, version).write_text(json.dumps(
        {"repo": str(repo), "commit_sha": sha, "package": "pkg", "repo_url": "https://example/repo",
         "mold": "mold.json"}), encoding="utf-8")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


@pytest.fixture(autouse=True)
def fast(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(supervised, "WAIT_POLL_S", 0.02)

    async def no_examiner(_release, _build, _checks_dir, row):
        row["harness"] = "examiner-skipped"
        return None

    monkeypatch.setattr(examiner, "write_checks", no_examiner)


def order_for(store):
    contract.submit_order(store, {"order_id": "ord-1", "run_id": "run-1", "kind": "new_product",
                                  "client_name": "Larkspur Pantry", "world": {"mcp_url": "https://example/w"}})
    return store.get_order("ord-1")


async def wait_file(path: Path) -> None:
    while not path.exists():
        await asyncio.sleep(0.02)


def test_unknown_client_asks_rounds_then_releases_the_named_commit(store, tmp_path):
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    world = FakeWorld([{"id": "kim"}], scenario_id="larkspur-pantry")

    async def builder():
        await wait_file(product_dir / "home.json")
        (product_dir / "questions-1.json").write_text(json.dumps(
            [{"persona_id": "kim", "question": "What is the cutoff?"}]), encoding="utf-8")
        await wait_file(product_dir / "answers-1.json")
        repo = Path(forge.read_home(product_dir)["repo_dir"])  # without a bot token the home is local
        write_build(product_dir, "1.0.0", repo, commit_product(repo, RULES, "feat: build\n\nrun run-1"))

    async def run():
        await asyncio.gather(Pipeline(store)._build_new(order_for(store), world), builder())

    asyncio.run(run())
    answers = json.loads((product_dir / "answers-1.json").read_text(encoding="utf-8"))
    assert answers[0]["question"] == "What is the cutoff?"
    name, args = world.calls[-1]
    assert name == "mark_build_complete"
    assert args["release"]["commit_sha"] == supervised.read_build(supervised.build_file(product_dir, "1.0.0"))["commit_sha"]
    assert args["release"]["repo_url"] == "https://example/repo"
    live = store.get_live("larkspur-pantry")
    assert live["version"] == "1.0.0" and supervised.is_supervised(live["app"])
    ledger = {row["stage"]: row for row in store.ledger_rows("larkspur-pantry")}
    assert ledger["build"]["harness"] == "claude-code" and ledger["build"]["commit_sha"] == args["release"]["commit_sha"]
    assert ledger["gate"]["outcome"] == "passed"


def test_question_rounds_stay_within_the_budget(store, monkeypatch):
    monkeypatch.setattr(pipeline, "QUESTION_BUDGET", 2)
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    product_dir.mkdir(parents=True)
    rounds = [[{"persona_id": "kim", "question": f"Q{i}?"} for i in range(2)],
              [{"persona_id": "kim", "question": "One too many?"}]]
    for number, round_ in enumerate(rounds, start=1):
        (product_dir / f"questions-{number}.json").write_text(json.dumps(round_), encoding="utf-8")
    (supervised.build_file(product_dir, "1.0.0")).write_text("{}", encoding="utf-8")
    world = FakeWorld([{"id": "kim"}], scenario_id="larkspur-pantry")
    asyncio.run(Pipeline(store)._supervised_discovery(order_for(store), world, product_dir))
    asked = [args["question"] for tool, args in world.calls if tool == "ask_person"]
    assert asked == ["Q0?", "Q1?"]
    second = json.loads((product_dir / "answers-2.json").read_text(encoding="utf-8"))
    assert second[0]["answer"].startswith("NOT ASKED")


def test_a_build_that_fails_its_gate_is_rejected_and_the_next_one_ships(store, tmp_path):
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    product_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    world = FakeWorld([], scenario_id="larkspur-pantry")
    broken = commit_product(repo, BROKEN_RULES)
    write_build(product_dir, "1.0.0", repo, broken)

    async def builder_fixes_it():
        await wait_file(product_dir / "build-1.0.0.rejected-1.json")
        write_build(product_dir, "1.0.0", repo, commit_product(repo, RULES))

    async def run():
        await asyncio.gather(Pipeline(store)._release_supervised(order_for(store), world, product_dir, "1.0.0"),
                             builder_fixes_it())

    asyncio.run(run())
    assert world.calls[-1][0] == "mark_build_complete"
    assert world.calls[-1][1]["release"]["commit_sha"] != broken
    gates = [row["outcome"] for row in store.ledger_rows("larkspur-pantry") if row["stage"] == "gate"]
    assert gates == ["failed", "passed"]


def test_live_release_serves_a_delivery(store, tmp_path):
    product_dir = tmp_path / "products" / "larkspur-pantry"
    repo = tmp_path / "repo"
    build = {"repo": str(repo), "commit_sha": commit_product(repo, RULES), "package": "pkg"}
    release = supervised.extract_release(build, supervised.release_dir(product_dir, "1.0.0"))
    app = supervised.load_release(release, "pkg")
    assert asyncio.run(app.serve(None, store, "schedule.x", {"n": 5}, "", 0.0)) == {
        "status": "handled", "summary": "{'double': 10}"}


def test_two_versions_of_one_package_load_side_by_side(tmp_path):
    repo = tmp_path / "repo"
    first = commit_product(repo, RULES)
    second = commit_product(repo, BROKEN_RULES)
    old = supervised.load_release(supervised.extract_release({"repo": str(repo), "commit_sha": first},
                                                             tmp_path / "r1"), "pkg")
    new = supervised.load_release(supervised.extract_release({"repo": str(repo), "commit_sha": second},
                                                             tmp_path / "r2"), "pkg")
    assert old.rules.decide({"n": 1}) == {"double": 2}
    assert new.rules.decide({"n": 1}) == {"double": 3}


def test_a_change_waiting_for_its_builder_does_not_hold_deliveries(store):
    contract.submit_order(store, {"order_id": "chg-1", "kind": "change", "product_id": "p",
                                  "world": {"mcp_url": "https://example/w"}})
    store.update_order("chg-1", state="building", stage="build", note="waiting for the coding harness")
    assert not contract.change_in_progress(store, "p")
    store.update_order("chg-1", state="testing", stage="gate", note="gating")
    assert contract.change_in_progress(store, "p")


def test_examiner_rejects_malformed_checks():
    with pytest.raises(ValueError):
        examiner.parse_checks(json.dumps([{"id": "X01", "rules": ["R1"], "input": {}}]))
    with pytest.raises(ValueError):
        examiner.parse_checks(json.dumps([{"id": "X01", "rules": [], "input": {}, "expected": {}}] * 2))
    assert examiner.parse_checks(json.dumps([{"id": "X01", "rules": ["R1"], "input": {}, "expected": {}}]))


def test_a_failed_examiner_check_names_its_wrong_fields_but_never_their_values(tmp_path):
    release = tmp_path / "releases" / "1.0.0" / "try-1"
    (release / "pkg").mkdir(parents=True)
    (release / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (release / "pkg" / "rules.py").write_text(
        "def decide(case):\n    return {'action': 'refund', 'approval_needed': False}\n", encoding="utf-8")
    (release / "tests").mkdir()
    (release / "tests" / "test_rules.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "checks.json").write_text(json.dumps([
        {"id": "TC1", "rules": ["R11"], "input": {}, "expected": {"action": "refund", "approval_needed": True}},
        {"id": "TC2", "rules": ["R1"], "input": {}, "expected": {"action": "refund"}}]), encoding="utf-8")
    gates = tmp_path / "gates"

    with pytest.raises(RuntimeError, match="TC1-R11"):
        asyncio.run(Pipeline(Store(tmp_path / "t.db"))._run_release_gate(release, "pkg", checks, gates))
    report = (gates / "1.0.0-try-1-fields.txt").read_text(encoding="utf-8")
    assert report.splitlines()[1:] == ["TC1: approval_needed"]  # TC2 passed, so it is not listed
    assert "True" not in report and "True" not in (gates / "1.0.0-try-1-examiner.txt").read_text(encoding="utf-8")
