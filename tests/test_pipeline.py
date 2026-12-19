"""Tests for the order pipeline, against a fake world that records every call."""

import asyncio
import json

import pytest

from harness import contract, pipeline, relay
from harness.config import ROOT
from harness.contract import ContractError
from harness.mcp_util import ToolCallError
from harness.pipeline import Pipeline, next_version, plan_questions
from harness.store import Store
from harness.world import unwrap


class FakeWorld:
    def __init__(self, people, scenario_id="halden-trail"):
        self.people = people
        self.scenario_id = scenario_id
        self.calls = []

    async def tools(self):
        return [{"name": "policy_list"}, {"name": "policy_read"}]

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        if tool == "policy_list":
            return {"pages": [{"page_id": "returns", "title": "Returns"}]}
        if tool == "policy_read":
            return {"page_id": args["page_id"], "text": "R1 ..."}
        if tool == "view":
            # The shape World.call returns after unwrapping, copied from a real run's view.
            return {"personas": self.people, "scenario": {"id": self.scenario_id, "instruction_md": "test brief"}}
        if tool == "ask_person":
            return {"answer": f"answer from {args['persona_id']}"}
        return {"ok": True}


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Keep product files in the temp folder and skip the real gate (pytest inside pytest)."""
    monkeypatch.setattr(pipeline, "PRODUCTS_DIR", tmp_path / "products")

    async def gate_passes(_self, _paths):
        return None

    monkeypatch.setattr(Pipeline, "_run_gate", gate_passes)


def new_order(store):
    args = {"order_id": "ord-1", "run_id": "run-1", "kind": "new_product", "client_name": "Halden Trail",
            "request_text": "Build a refund desk", "world": {"mcp_url": "https://example/api/mcp/runs/1"}}
    contract.submit_order(store, args)
    return store.get_order("ord-1")


def test_next_version_bumps_minor():
    assert next_version("1.0.0") == "1.1.0"
    assert next_version("1.1.0") == "1.2.0"


def test_plan_questions_stays_in_budget_and_has_no_duplicates():
    people = [{"id": f"p{i}", "suggested_questions": ["What matters most?", "What matters most?"]} for i in range(20)]
    planned = plan_questions("unknown-product", people)
    assert len(planned) <= pipeline.QUESTION_BUDGET
    assert len(planned) == len(set(planned))
    assert all(len(question) <= 500 for _, question in planned)


def test_new_order_reaches_live_and_marks_build_complete(store):
    order = new_order(store)
    world = FakeWorld([{"id": "rosa", "suggested_questions": ["How do you measure success?"]}])
    asyncio.run(Pipeline(store)._build_new(order, world))

    tools = [tool for tool, _ in world.calls]
    assert tools[0] == "view"
    assert "ask_person" in tools
    assert tools[-1] == "mark_build_complete"
    release = world.calls[-1][1]["release"]
    assert release["product_id"] == "halden-trail"
    assert release["version"] == "1.0.0"
    assert "webhook_url" not in release  # the guide says to omit it over relay

    status = contract.order_status(store, {"order_id": "ord-1"})
    assert status["state"] == "live"
    assert status["release"] == "1.0.0"  # a string, as the guide requires
    stages = [row["stage"] for row in store.ledger_rows("halden-trail")]
    assert stages == ["discover", "mold", "gate", "deploy"]


def test_change_order_switches_version_and_reports_live(store):
    order = new_order(store)
    asyncio.run(Pipeline(store)._build_new(order, FakeWorld([])))

    contract.submit_order(store, {"order_id": "chg-1", "kind": "change", "product_id": "halden-trail",
                                  "request_text": "Holiday policy"})
    world = FakeWorld([])
    asyncio.run(Pipeline(store)._ship_change(store.get_order("chg-1"), world))

    assert store.get_live("halden-trail")["version"] == "1.1.0"
    assert world.calls[-1][0] == "report_change_live"
    assert world.calls[-1][1]["version"] == "1.1.0"
    assert world.calls[-1][1]["order_id"] == "chg-1"


def test_deliveries_name_the_version_that_served_them(store):
    order = new_order(store)
    asyncio.run(Pipeline(store)._build_new(order, FakeWorld([])))
    args = {"product_id": "halden-trail", "request_id": "r-1", "kind": "ticket.created", "payload": {}}
    result = asyncio.run(contract.deliver(store, args, deadline_s=5))
    assert result["served_by_version"] == "1.0.0"


def test_a_failed_question_does_not_stop_the_build(store):
    class FlakyWorld(FakeWorld):
        async def call(self, tool, **args):
            if tool == "ask_person" and args["persona_id"] == "sam":
                self.calls.append((tool, args))
                raise ToolCallError("question budget used up")
            return await super().call(tool, **args)

    order = new_order(store)
    world = FlakyWorld([{"id": "sam", "suggested_questions": ["Which systems?"]},
                        {"id": "rosa", "suggested_questions": ["What is success?"]}])
    asyncio.run(Pipeline(store)._build_new(order, world))
    assert world.calls[-1][0] == "mark_build_complete"
    assert store.get_live("halden-trail")["version"] == "1.0.0"


def test_change_order_waits_for_the_first_version(store, monkeypatch):
    monkeypatch.setattr(pipeline, "LIVE_POLL_S", 0.05)
    new_order(store)
    contract.submit_order(store, {"order_id": "chg-1", "kind": "change", "product_id": "halden-trail"})
    world = FakeWorld([])

    async def change_then_first_version_goes_live():
        change = asyncio.create_task(Pipeline(store)._ship_change(store.get_order("chg-1"), world))
        await asyncio.sleep(0.2)  # the change order is already waiting
        store.set_live("halden-trail", "1.0.0", policy="v1", order_id="ord-1")
        await change

    asyncio.run(change_then_first_version_goes_live())
    assert store.get_live("halden-trail")["version"] == "1.1.0"
    assert world.calls[-1][0] == "report_change_live"


def test_failed_gate_blocks_release(store, monkeypatch):
    async def gate_fails(_self, _paths):
        raise RuntimeError("gate failed")

    monkeypatch.setattr(Pipeline, "_run_gate", gate_fails)
    order = new_order(store)
    world = FakeWorld([])
    with pytest.raises(RuntimeError):
        asyncio.run(Pipeline(store)._build_new(order, world))
    assert store.get_live("halden-trail") is None
    assert "mark_build_complete" not in [tool for tool, _ in world.calls]


def test_world_unwraps_the_envelope():
    # A real view arrives as {"ok": true, "data": {...}}. Reading it unwrapped made
    # discovery ask 0 questions in the contract-check run of 2026-12-16.
    assert unwrap({"ok": True, "data": {"personas": [{"id": "sam"}]}}) == {"personas": [{"id": "sam"}]}
    with pytest.raises(ToolCallError):
        unwrap({"ok": False, "data": None, "error": {"code": "run_ended"}})
    # The client's services use another envelope (seen in the contract-check run of 2026-12-16).
    ticket = {"status": "ok", "replayed": False, "response": {"text": "Please refund order CKO-1, 10.00."}}
    assert unwrap(ticket) == {"text": "Please refund order CKO-1, 10.00."}
    # ...and it arrives inside the world's own envelope, so it is wrapped twice.
    assert unwrap({"ok": True, "data": ticket}) == {"text": "Please refund order CKO-1, 10.00."}


def test_discovery_asks_the_people_in_a_real_view(store):
    order = new_order(store)
    world = FakeWorld([{"id": "sam", "display_name": "Sam", "role": "shop-owner", "suggested_questions": []}])
    asyncio.run(Pipeline(store)._build_new(order, world))
    asked = [args["persona_id"] for tool, args in world.calls if tool == "ask_person"]
    assert asked and set(asked) == {"sam"}  # no suggested questions, so the generic ones are asked


def test_each_run_has_its_own_store(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "RUNS_DIR", tmp_path / "runs")
    worker = relay.RelayWorker("https://relay.example", "key")
    first = worker.for_run("run-a").store
    second = worker.for_run("run-b").store
    contract.submit_order(first, {"order_id": "check-order-1", "kind": "new_product", "client_name": "Shop"})
    # Runs reuse order ids, so the second run must start from an empty store.
    assert second.get_order("check-order-1") is None
    with pytest.raises(ContractError):
        worker.for_run("../escape")


def test_change_order_gates_on_the_policy_tests_only(store, monkeypatch):
    gates = []

    async def record_gate(_self, paths):
        gates.append(paths)

    monkeypatch.setattr(Pipeline, "_run_gate", record_gate)
    asyncio.run(Pipeline(store)._build_new(new_order(store), FakeWorld([])))
    contract.submit_order(store, {"order_id": "chg-1", "kind": "change", "product_id": "halden-trail"})
    asyncio.run(Pipeline(store)._ship_change(store.get_order("chg-1"), FakeWorld([])))
    assert gates == [pipeline.FULL_GATE, pipeline.CHANGE_GATES["refund_desk"]]
    store.set_live("halden-trail", "1.1.0", policy="v2", order_id="chg-1", app="ask_refund")
    contract.submit_order(store, {"order_id": "chg-2", "kind": "change", "product_id": "halden-trail"})
    asyncio.run(Pipeline(store)._ship_change(store.get_order("chg-2"), FakeWorld([])))
    assert gates[-1] == pipeline.CHANGE_GATES["ask_refund"]


def test_discovery_saves_tool_schemas_and_policy_pages(store, tmp_path):
    asyncio.run(Pipeline(store)._build_new(new_order(store), FakeWorld([])))
    product_dir = pipeline.PRODUCTS_DIR / "halden-trail"
    assert (product_dir / "tools.json").exists()
    assert (product_dir / "policy-returns.json").exists()


def test_halden_questions_come_first_and_stay_in_budget():
    people = [{"id": name, "suggested_questions": ["What matters most to you?"]} for name in ("rosa", "tomas", "ivy", "sam")]
    planned = plan_questions("halden-trail", people)
    assert planned[0][0] == "rosa"
    assert len(planned) <= pipeline.QUESTION_BUDGET
    assert {persona for persona, _ in planned} == {"rosa", "tomas", "ivy", "sam"}


def test_question_file_is_found_by_scenario_when_the_client_name_differs():
    planned = plan_questions("halden-trail-outfitters", [{"id": "tomas", "suggested_questions": []}], "halden-trail")
    from_file = json.loads((ROOT / "harness" / "questions" / "halden-trail.json").read_text(encoding="utf-8"))["tomas"]
    assert set(from_file) <= {question for _, question in planned}
