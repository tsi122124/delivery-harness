"""The harness's own builder: discovery rounds, the mold, code checked before the gate, and a change."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from harness import builder, contract, examiner, forge, models, pipeline, supervised
from harness.builder import Builder, check_build, package_name, parse_files, parse_mold
from harness.pipeline import Pipeline
from harness.store import Store
from tests.test_pipeline import FakeWorld

PACKAGE = package_name("larkspur-pantry")
CLIENT_TOOLS = ["helpdesk_get_ticket", "helpdesk_reply", "orders_get"]

MOLD = {"product_id": "larkspur-pantry", "version": "1.0.0", "summary": "Skips boxes before the cutoff.",
        "rules": [{"id": "R1", "rule": "A skip before the cutoff is accepted.", "source": "kim", "default": False,
                   "reason": "Kim: skips are fine until the cutoff."}],
        "decision_interface": {"input": {"before_cutoff": "bool"}, "output": {"action": "skip or refuse"}}}

RULES = "def decide(case):\n    return {'action': 'skip' if case['before_cutoff'] else 'refuse'}\n"
APP = (
    "from . import rules\n\n"
    "async def serve(world, store, kind, payload, virtual_now, give_up_at):\n"
    "    ticket = await world.call('helpdesk_get_ticket', ticket_id=payload['ticket_id'])\n"
    "    decision = rules.decide({'before_cutoff': True})\n"
    "    await world.call(\"helpdesk_reply\", ticket_id=payload['ticket_id'], text=decision['action'])\n"
    "    return {'status': 'handled', 'summary': 'R1'}\n"
)
TESTS = (f"from {PACKAGE}.rules import decide\n\n"
         "def test_skip_before_cutoff():\n    assert decide({'before_cutoff': True}) == {'action': 'skip'}\n")


def files_reply(app=APP, rules=RULES, tests=TESTS):
    blocks = {f"{PACKAGE}/__init__.py": "", f"{PACKAGE}/rules.py": rules, f"{PACKAGE}/app.py": app,
              "tests/test_rules.py": tests, "README.md": "# Larkspur box desk\n"}
    return "\n".join(f"<<<FILE {path}>>>\n{body}<<<END>>>" for path, body in blocks.items())


class ScriptedGateway:
    """Answers each stage from a script, like the real gateway: accept() decides if a reply is usable."""

    def __init__(self, script):
        self.script = {stage: list(replies) for stage, replies in script.items()}
        self.prompts = []

    def ask(self, stage, prompt, accept, json_mode=False, run=None):
        self.prompts.append((stage, run, prompt))
        if not self.script.get(stage):
            raise models.ModelUnavailable(f"no scripted reply for {stage}")
        text = self.script[stage].pop(0)
        reply = models.Reply(text, "openrouter", f"model-for-{stage}", 100, 50, 0.001, "provider", {})
        return reply, accept(text)


class ClientWorld(FakeWorld):
    async def tools(self):
        return [*(await super().tools()), *({"name": name} for name in CLIENT_TOOLS)]


@pytest.fixture(autouse=True)
def fast(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "PRODUCTS_DIR", tmp_path / "products")
    monkeypatch.setattr(supervised, "WAIT_POLL_S", 0.02)

    async def no_examiner(_release, _build, _checks_dir, row):
        row["harness"] = "examiner-skipped"
        return None

    monkeypatch.setattr(examiner, "write_checks", no_examiner)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


def new_order(store):
    contract.submit_order(store, {"order_id": "ord-1", "run_id": "run-1", "kind": "new_product",
                                  "client_name": "Larkspur Pantry", "request_text": "Build a box desk.",
                                  "world": {"mcp_url": "https://example/w"}})
    return store.get_order("ord-1")


async def build_new(store, gateway, world):
    """The pipeline and the builder together, as the relay runs them, until the builder is done."""
    line = Pipeline(store, builder=Builder(gateway))
    await line._build_new(new_order(store), world)
    await asyncio.gather(*line._builder_tasks)
    return line


def test_the_builder_builds_a_new_client_app_end_to_end(store):
    gateway = ScriptedGateway({
        "questions": [json.dumps([{"persona_id": "kim", "question": "When is the skip cutoff?"},
                                  {"persona_id": "nobody", "question": "Who are you?"}])],
        "mold": [json.dumps(MOLD)],
        "code": [files_reply()],
    })
    world = ClientWorld([{"id": "kim", "suggested_questions": ["What do customers ask for most?"]}],
                        scenario_id="larkspur-pantry")
    asyncio.run(build_new(store, gateway, world))

    asked = [args["question"] for tool, args in world.calls if tool == "ask_person"]
    assert asked[0] == "What do customers ask for most?"
    assert asked[-1] == "When is the skip cutoff?" and "Who are you?" not in asked  # only people in the world
    name, args = world.calls[-1]
    assert name == "mark_build_complete"
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    repo = Path(forge.read_home(product_dir)["repo_dir"])
    assert args["release"]["commit_sha"] == forge.git(repo, "rev-parse", "HEAD")
    assert "run run-1" in forge.git(repo, "log", "-1", "--format=%B")
    assert json.loads((repo / "mold.json").read_text())["rules"][0]["id"] == "R1"
    assert {run for _, run, _ in gateway.prompts} == {"run-1"}  # every call counts against this run
    build_row = next(row for row in store.ledger_rows("larkspur-pantry") if row["stage"] == "build")
    assert build_row["harness"] == builder.HARNESS_NAME and build_row["model"] == "model-for-code"
    assert build_row["cost_usd"] == pytest.approx(0.003)


def test_a_build_that_fails_the_free_checks_is_fixed_before_the_gate(store):
    calls_a_made_up_tool = APP.replace("'helpdesk_get_ticket'", "'orders_teleport'")
    gateway = ScriptedGateway({"questions": ["[]"], "mold": [json.dumps(MOLD)],
                               "code": [files_reply(app=calls_a_made_up_tool), files_reply()]})
    world = ClientWorld([{"id": "kim"}], scenario_id="larkspur-pantry")
    asyncio.run(build_new(store, gateway, world))

    fix_prompt = [prompt for stage, _, prompt in gateway.prompts if stage == "code"][1]
    assert "orders_teleport" in fix_prompt and "THE LAST BUILD WAS REFUSED" in fix_prompt
    gates = [row["outcome"] for row in store.ledger_rows("larkspur-pantry") if row["stage"] == "gate"]
    assert gates == ["passed"]  # the broken build never reached the gate


def test_a_change_order_rebuilds_from_the_current_code(store):
    gateway = ScriptedGateway({"questions": ["[]"], "mold": [json.dumps(MOLD)], "code": [files_reply()]})
    world = ClientWorld([{"id": "kim"}], scenario_id="larkspur-pantry")
    line = asyncio.run(build_new(store, gateway, world))

    changed = {**MOLD, "version": "1.1.0",
               "rules": [{**MOLD["rules"][0], "rule": "A skip is accepted up to the cutoff, inclusive.",
                          "changed_in": "1.1.0"}]}
    gateway.script = {"mold": [json.dumps(changed)], "code": [files_reply(tests=TESTS + "# cutoff is inclusive\n")]}
    contract.submit_order(store, {"order_id": "chg-1", "run_id": "run-1", "kind": "change",
                                  "product_id": "larkspur-pantry", "request_text": "Cutoff is inclusive now.",
                                  "world": {"mcp_url": "https://example/w"}})

    async def change():
        await line._ship_change(store.get_order("chg-1"), world)
        await asyncio.gather(*line._builder_tasks)

    asyncio.run(change())
    assert world.calls[-1][0] == "report_change_live"
    mold_prompt = [prompt for stage, _, prompt in gateway.prompts if stage == "mold"][-1]
    assert "Cutoff is inclusive now." in mold_prompt and "THE CURRENT MOLD" in mold_prompt
    code_prompt = [prompt for stage, _, prompt in gateway.prompts if stage == "code"][-1]
    assert "THE APP AS IT IS NOW" in code_prompt
    assert store.get_live("larkspur-pantry")["version"] == "1.1.0"


def test_a_builder_that_stops_fails_the_order_with_its_reason(store):
    gateway = ScriptedGateway({"questions": ["[]"]})  # no model answers the mold stage
    world = ClientWorld([{"id": "kim"}], scenario_id="larkspur-pantry")
    with pytest.raises(supervised.BuildNotReady, match="builder stopped: ModelUnavailable"):
        asyncio.run(build_new(store, gateway, world))
    assert not any(tool == "mark_build_complete" for tool, _ in world.calls)


def test_a_fix_sees_failed_check_inputs_never_their_expected_answers(tmp_path):
    checks_dir = tmp_path / "checks" / "1.0.0"
    checks_dir.mkdir(parents=True)
    (checks_dir / "checks.json").write_text(json.dumps([
        {"id": "X1", "rules": ["R1"], "input": {"amount": 101}, "expected": {"action": "SECRET-ANSWER"}},
        {"id": "X10", "rules": ["R2"], "input": {"amount": 5}, "expected": {"action": "refund"}}]))
    shown = builder.failed_check_inputs(tmp_path, "1.0.0", "FAILED runner.py::test_examiner_check[X1-R1]")
    assert '"amount": 101' in shown and "X10" not in shown
    assert "SECRET-ANSWER" not in shown and "expected" not in shown


def test_a_made_up_argument_name_is_caught_before_the_gate():
    source = ("async def serve(world, store, kind, payload, virtual_now, give_up_at):\n"
              "    await world.call('helpdesk_reply', ticket_id='t', body='hi')\n"
              "    await world.call('helpdesk_reply', ticket_id='t', text='hi')\n"
              "    await world.call('helpdesk_reply', **{'anything': 1})\n")
    schemas = {"helpdesk_reply": {"properties": {"ticket_id": {}, "text": {}, "idempotency_key": {}}}}
    problems = builder.argument_problems(source, schemas)
    assert len(problems) == 1 and "line 2" in problems[0] and "['body']" in problems[0]


def test_the_model_cannot_write_outside_the_product():
    for path in ("../harness/models.py", "/etc/passwd", "harness/models.py", "app_x/../../x.py", "tests\\..\\x.py"):
        with pytest.raises(ValueError, match="outside the product"):
            parse_files(f"<<<FILE {path}>>>\nx = 1\n<<<END>>>", "app_x")


def test_a_mold_needs_sourced_rules_and_an_interface():
    with pytest.raises(ValueError, match="missing"):
        parse_mold(json.dumps({**MOLD, "rules": [{"id": "R1", "rule": "x"}]}))
    with pytest.raises(ValueError, match="decision_interface"):
        parse_mold(json.dumps({**MOLD, "decision_interface": {}}))
    assert parse_mold("```json\n" + json.dumps(MOLD) + "\n```")["rules"][0]["source"] == "kim"


def test_the_free_checks_refuse_factory_tools_and_broken_code(tmp_path):
    repo = tmp_path / "repo"
    for path, body in parse_files(files_reply(app=APP.replace("'helpdesk_get_ticket'", "'mark_build_complete'")),
                                  PACKAGE).items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(body, encoding="utf-8")
    problems = check_build(repo, PACKAGE, set(CLIENT_TOOLS) | {"mark_build_complete"})
    assert any("factory tools" in problem for problem in problems)
    (repo / PACKAGE / "rules.py").write_text("def decide(case:\n", encoding="utf-8")
    assert any("does not compile" in problem for problem in check_build(repo, PACKAGE, set(CLIENT_TOOLS)))


def test_an_app_that_deploy_cannot_load_fails_the_free_checks(tmp_path):
    """Larkspur run 3: `from <package> import rules` passed a plain import and the gate, then
    failed on deploy, which loads each release under its own name."""
    repo = tmp_path / "repo"
    for path, body in parse_files(files_reply(), PACKAGE).items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(body, encoding="utf-8")
    assert check_build(repo, PACKAGE, set(CLIENT_TOOLS)) == []
    (repo / PACKAGE / "app.py").write_text(APP.replace("from . import rules", f"from {PACKAGE} import rules"),
                                           encoding="utf-8")
    problems = check_build(repo, PACKAGE, set(CLIENT_TOOLS))
    assert any("the way deploy loads it" in problem for problem in problems)


def test_a_rejected_build_carries_its_reason(store, tmp_path):
    product_dir = pipeline.PRODUCTS_DIR / "larkspur-pantry"
    product_dir.mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "rules.py").write_text("def decide(case):\n    return {}\n")
    (repo / "tests" / "test_rules.py").write_text("def test_fails():\n    assert False, 'R7 broke'\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "build"], check=True)
    sha = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    supervised.build_file(product_dir, "1.0.0").write_text(json.dumps({"repo": str(repo), "commit_sha": sha,
                                                                        "package": "pkg"}))

    async def gate_once():
        task = asyncio.create_task(Pipeline(store)._release_supervised(new_order(store), FakeWorld([]),
                                                                       product_dir, "1.0.0"))
        rejected = product_dir / "build-1.0.0.rejected-1.json"
        while not rejected.exists():
            await asyncio.sleep(0.02)
        task.cancel()
        return json.loads(rejected.read_text())

    rejected = asyncio.run(gate_once())
    assert "R7 broke" in rejected["rejected_because"]
    assert not supervised.build_file(product_dir, "1.0.0").exists()


def write_records(tmp_path):
    """One earlier run's world calls and the relay's log of what it received, as the relay records them."""
    runs, log = tmp_path / "runs", tmp_path / "relay.jsonl"
    run_dir = runs / "run-old"
    (run_dir / "products" / "larkspur-pantry").mkdir(parents=True)
    calls = [
        {"tool": "helpdesk_get_ticket", "write": False, "args": {"ticket_id": "LR-2"},
         "result": {"text": "One meal was missing.", "ticket": {"kind": "missing-item", "order_id": "LRO-2"}}},
        {"tool": "helpdesk_reply", "write": True, "args": {"ticket_id": "LR-2", "text": "Send more detail."},
         "result": {"ok": True}},
        {"tool": "teamchat_post", "write": True, "args": {"channel": "#helpdesk", "text": "look"},
         "result": {"error": "\"channel_unknown\""}},
    ]
    (run_dir / "world-calls.jsonl").write_text("".join(json.dumps(c) + "\n" for c in calls), encoding="utf-8")
    received = [{"event": "received", "item": {"run_id": run, "tool": "deliver", "args": {
        "kind": "ticket.created", "payload": {"ticket_id": ticket}, "virtual_now": "2026-03-09T07:31:00Z"}}}
        for run, ticket in (("run-old", "LR-2"), ("run-other", "XX-9"))]
    log.write_text("".join(json.dumps(r) + "\n" for r in received), encoding="utf-8")
    return runs, log


def test_recorded_calls_show_reads_and_refused_writes_but_not_old_decisions(tmp_path):
    text = builder.recorded_calls("larkspur-pantry", *write_records(tmp_path))
    assert '"kind": "missing-item"' in text  # the real spelling the app must match
    assert "channel_unknown" in text  # a refused write is the tool's real answer
    assert "Send more detail." not in text  # a write that worked is the old app's decision
    assert "LR-2" in text and "XX-9" not in text  # deliveries from that run only
    assert builder.recorded_calls("other-client", *write_records(tmp_path / "again")) == ""


def test_the_builder_shows_recorded_calls_to_the_mold_and_the_code(store, tmp_path):
    gateway = ScriptedGateway({"questions": ["[]"], "mold": [json.dumps(MOLD)], "code": [files_reply()]})
    world = ClientWorld([{"id": "kim"}], scenario_id="larkspur-pantry")
    line = Pipeline(store, builder=Builder(gateway, records=write_records(tmp_path)))

    async def run():
        await line._build_new(new_order(store), world)
        await asyncio.gather(*line._builder_tasks)

    asyncio.run(run())
    prompts = {stage: prompt for stage, _, prompt in gateway.prompts}
    for stage in ("mold", "code"):
        assert "REAL CALLS FROM AN EARLIER RUN" in prompts[stage] and "missing-item" in prompts[stage]


def test_without_records_the_prompts_carry_no_recorded_calls(store):
    gateway = ScriptedGateway({"questions": ["[]"], "mold": [json.dumps(MOLD)], "code": [files_reply()]})
    asyncio.run(build_new(store, gateway, ClientWorld([{"id": "kim"}], scenario_id="larkspur-pantry")))
    assert not any("REAL CALLS FROM AN EARLIER RUN" in prompt for _, _, prompt in gateway.prompts)
