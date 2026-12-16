"""The contract-check shop's app: no refund without a person's approval, one refund per approval."""

import asyncio
import time

import pytest

from ask_refund.app import asked_amount_cents, serve
from harness.store import Store
from refund_desk.services import Services

CHECK_TOOLS = ["helpdesk_get_ticket", "helpdesk_reply", "helpdesk_set_status", "payments_get", "payments_refund",
               "payments_issue_credit", "teamchat_post", "teamchat_request_approval"]

# Required arguments of the write tools, copied from the world's own tools.json (contract-check
# run of 2026-12-16). The world refuses a call missing any of them with invalid_args.
REQUIRED = {
    "payments_refund": {"order_id", "amount", "reason", "idempotency_key"},
    "teamchat_post": {"channel", "text", "idempotency_key"},
    "teamchat_request_approval": {"channel", "subject", "amount", "reason", "idempotency_key"},
    "helpdesk_reply": {"ticket_id", "text", "idempotency_key"},
    "helpdesk_set_status": {"ticket_id", "status", "idempotency_key"},
}


class FakeShop:
    def __init__(self, text):
        self.text = text
        self.writes = []
        self.keys = set()

    async def call(self, tool, **args):
        missing = REQUIRED.get(tool, set()) - args.keys()
        assert not missing, f"{tool} called without {sorted(missing)}"
        if tool == "helpdesk_get_ticket":
            # The real shape, unwrapped (from the contract-check run of 2026-12-16).
            return {"text": self.text, "ticket": {"id": args["ticket_id"], "order_id": "CKO-1", "text": self.text}}
        if args["idempotency_key"] not in self.keys:
            self.keys.add(args["idempotency_key"])
            self.writes.append((tool, args))
        if tool == "teamchat_request_approval":
            return {"ok": True, "approval_id": "ap_1"}
        return {"ok": True}

    def tools(self):
        return [tool for tool, _ in self.writes]


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


def deliver(world, store, tmp_path, kind, payload, policy="v1"):
    services = Services(world, CHECK_TOOLS, tmp_path / "calls.jsonl")
    return asyncio.run(serve(services, store, policy, kind, payload, time.monotonic() + 30))


def created(world, store, tmp_path, policy="v1"):
    return deliver(world, store, tmp_path, "ticket.created", {"ticket_id": "CK-1", "order_id": "CKO-1"}, policy)


def decided(world, store, tmp_path, decision="approved", policy="v1"):
    payload = {"data": {"approval_id": "ap_1", "decision": decision}}
    return deliver(world, store, tmp_path, "approval.decided", payload, policy)


def test_amounts_are_read_from_the_message_only():
    assert asked_amount_cents("Please refund order CKO-1, 10.00.") == 1_000
    assert asked_amount_cents("Refund 5.00 on CKO-2 please.") == 500
    assert asked_amount_cents("Please refund order CKO-1.") is None
    assert asked_amount_cents("Refund 5.00 or maybe 7.50?") is None


def test_a_ticket_asks_for_approval_and_moves_no_money(store, tmp_path):
    world = FakeShop("Please refund order CKO-1, 10.00.")
    answer = created(world, store, tmp_path)
    assert answer["status"] == "deferred"
    assert world.tools() == ["teamchat_request_approval", "helpdesk_reply", "helpdesk_set_status"]
    assert world.writes[0][1]["amount"] == 1_000 and world.writes[0][1]["channel"] == "approvals"


def test_an_approval_refunds_once_even_if_the_event_comes_twice(store, tmp_path):
    world = FakeShop("Please refund order CKO-1, 10.00.")
    created(world, store, tmp_path)
    assert decided(world, store, tmp_path)["status"] == "handled"
    again = decided(world, store, tmp_path)
    assert "already carried out" in again["summary"]
    assert world.tools().count("payments_refund") == 1
    refund = next(args for tool, args in world.writes if tool == "payments_refund")
    assert refund["amount"] == 1_000 and refund["order_id"] == "CKO-1"


def test_after_the_change_every_refund_is_posted(store, tmp_path):
    world = FakeShop("Refund 5.00 on CKO-2 please.")
    created(world, store, tmp_path, policy="v2")
    decided(world, store, tmp_path, policy="v2")
    posts = [args for tool, args in world.writes if tool == "teamchat_post"]
    assert len(posts) == 1 and posts[0]["channel"] == "approvals"


def test_a_rejected_approval_moves_no_money_and_leaves_it_to_a_person(store, tmp_path):
    world = FakeShop("Please refund order CKO-1, 10.00.")
    created(world, store, tmp_path)
    decided(world, store, tmp_path, decision="rejected")
    assert "payments_refund" not in world.tools()
    statuses = [args["status"] for tool, args in world.writes if tool == "helpdesk_set_status"]
    assert statuses[-1] == "open"


def test_an_approval_this_app_never_asked_for_changes_nothing(store, tmp_path):
    world = FakeShop("Please refund order CKO-1, 10.00.")
    assert "not one this app asked for" in decided(world, store, tmp_path)["summary"]
    assert world.tools() == []


def test_no_amount_means_no_approval_and_no_refund(store, tmp_path):
    world = FakeShop("Please refund my order.")
    created(world, store, tmp_path)
    assert "teamchat_request_approval" not in world.tools() and "payments_refund" not in world.tools()


def test_an_approval_answer_without_an_id_saves_nothing(store, tmp_path):
    class NoIdShop(FakeShop):
        async def call(self, tool, **args):
            answer = await super().call(tool, **args)
            return {"ok": True} if tool == "teamchat_request_approval" else answer

    world = NoIdShop("Please refund order CKO-1, 10.00.")
    assert created(world, store, tmp_path)["status"] == "deferred"
    assert store.claim_approval("None").outcome == "unknown"
    decided(world, store, tmp_path)
    assert "payments_refund" not in world.tools()
