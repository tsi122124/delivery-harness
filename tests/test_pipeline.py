"""Tests for the order pipeline, against a fake world that records every call."""

import asyncio

import pytest

from harness import contract, pipeline
from harness.mcp_util import ToolCallError
from harness.pipeline import Pipeline, next_version, plan_questions
from harness.store import Store


class FakeWorld:
    def __init__(self, people):
        self.people = people
        self.calls = []

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        if tool == "view":
            return {"people": self.people, "brief": "test brief"}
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

    async def gate_passes(_self):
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
    async def gate_fails(_self):
        raise RuntimeError("gate failed")

    monkeypatch.setattr(Pipeline, "_run_gate", gate_fails)
    order = new_order(store)
    world = FakeWorld([])
    with pytest.raises(RuntimeError):
        asyncio.run(Pipeline(store)._build_new(order, world))
    assert store.get_live("halden-trail") is None
    assert "mark_build_complete" not in [tool for tool, _ in world.calls]
