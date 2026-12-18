"""The guard's promises hold for any app: schema checks, repeat-safe writes, retries, attribution."""

import asyncio
import json

import pytest

from harness.errors import ToolCallError
from harness.guard import (ANSWER_MARGIN_S, MAX_KEY_LENGTH, Attribution, GuardedWorld, InvalidCall, is_transient,
                           stable_key)
from harness.runtime import answer_safely, case_of

# Shapes copied from the Halden world's published tools.json: a read, and a write that takes a key.
TOOLS = [
    {"name": "helpdesk_get_ticket", "input_schema": {
        "type": "object", "additionalProperties": False, "required": ["ticket_id"],
        "properties": {"ticket_id": {"type": "string", "minLength": 1}}}},
    {"name": "payments_refund", "input_schema": {
        "type": "object", "additionalProperties": False,
        "required": ["amount", "idempotency_key", "line_id", "order_id", "reason"],
        "properties": {"order_id": {"type": "string", "minLength": 1}, "line_id": {"type": "string", "minLength": 1},
                       "amount": {"type": "integer", "minimum": 1}, "reason": {"type": "string", "minLength": 1},
                       "idempotency_key": {"type": "string", "minLength": 1}}}},
]
WHO = Attribution(request_id="TK-7", version="1.0.0", case_id="TK-7")
REFUND = {"order_id": "HO-7", "line_id": "L1", "amount": 4343, "reason": "R12 kit part"}


class FakeWorld:
    """Answers from a script: each call takes the next outcome (an exception is raised)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def call(self, tool, **args):
        self.calls.append((tool, dict(args)))
        outcome = self.outcomes.pop(0) if self.outcomes else {"ok": True}
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def guard(world, tmp_path, give_up_at=60.0, clock=None):
    clock = clock or FakeClock()
    return GuardedWorld(world, TOOLS, tmp_path / "world-calls.jsonl", WHO, give_up_at, clock=clock, sleep=clock.sleep)


def logged(tmp_path):
    return [json.loads(line) for line in (tmp_path / "world-calls.jsonl").read_text("utf-8").splitlines()]


def test_a_call_that_breaks_the_schema_is_never_sent(tmp_path):
    # Contract-check run 01a27db7 sent three refunds without a reason; the guard stops them here.
    world = FakeWorld()
    no_reason = {key: value for key, value in REFUND.items() if key != "reason"}
    with pytest.raises(InvalidCall, match="'reason' is a required property"):
        asyncio.run(guard(world, tmp_path).call("payments_refund", **no_reason))
    assert world.calls == []
    assert logged(tmp_path)[0]["result"]["error"].startswith("not sent")


def test_an_unknown_tool_is_refused_without_a_call(tmp_path):
    world = FakeWorld()
    with pytest.raises(InvalidCall, match="unknown_tool"):
        asyncio.run(guard(world, tmp_path).call("payments_wire_money", amount=1))
    assert world.calls == []


def test_a_write_without_a_key_gets_a_stable_one(tmp_path):
    world = FakeWorld()
    asyncio.run(guard(world, tmp_path).call("payments_refund", **REFUND))
    asyncio.run(guard(world, tmp_path).call("payments_refund", **REFUND))  # the same step, delivered again
    first_key, second_key = (args["idempotency_key"] for _, args in world.calls)
    assert first_key == second_key == stable_key("TK-7", "payments_refund", REFUND)


def test_a_different_step_gets_a_different_key(tmp_path):
    world = FakeWorld()
    asyncio.run(guard(world, tmp_path).call("payments_refund", **REFUND))
    asyncio.run(guard(world, tmp_path).call("payments_refund", **{**REFUND, "line_id": "L2"}))
    first_key, second_key = (args["idempotency_key"] for _, args in world.calls)
    assert first_key != second_key


def test_the_apps_own_key_is_kept(tmp_path):
    world = FakeWorld()
    asyncio.run(guard(world, tmp_path).call("payments_refund", **REFUND, idempotency_key="TK-7:refund:L1"))
    assert world.calls[0][1]["idempotency_key"] == "TK-7:refund:L1"


def test_a_read_gets_no_key(tmp_path):
    world = FakeWorld({"text": "hello"})
    asyncio.run(guard(world, tmp_path).call("helpdesk_get_ticket", ticket_id="TK-7"))
    assert world.calls == [("helpdesk_get_ticket", {"ticket_id": "TK-7"})]


def test_an_outage_is_retried_until_it_answers(tmp_path):
    clock = FakeClock()
    world = FakeWorld(ToolCallError("503 service_unavailable"), ToolCallError("503 service_unavailable"), {"ok": True})
    asyncio.run(guard(world, tmp_path, clock=clock).call("payments_refund", **REFUND))
    assert len(world.calls) == 3 and clock.slept == [1.0, 2.0]
    assert len({args["idempotency_key"] for _, args in world.calls}) == 1  # every retry is the same write


def test_a_refusal_is_not_retried(tmp_path):
    world = FakeWorld(ToolCallError('{"code": "exceeds_remaining"}'))
    with pytest.raises(ToolCallError, match="exceeds_remaining"):
        asyncio.run(guard(world, tmp_path).call("payments_refund", **REFUND))
    assert len(world.calls) == 1


def test_retrying_stops_before_the_answer_would_be_late(tmp_path):
    clock = FakeClock()
    world = FakeWorld(*[ToolCallError("503 service_unavailable")] * 50)
    with pytest.raises(ToolCallError, match="503"):
        asyncio.run(guard(world, tmp_path, give_up_at=30.0, clock=clock).call("payments_refund", **REFUND))
    assert clock.now < 30.0 - ANSWER_MARGIN_S  # time is left to answer


def test_every_call_is_logged_with_who_made_it(tmp_path):
    world = FakeWorld({"text": "hello"}, {"ok": True})
    checked = guard(world, tmp_path)
    asyncio.run(checked.call("helpdesk_get_ticket", ticket_id="TK-7"))
    asyncio.run(checked.call("payments_refund", **REFUND))
    entries = logged(tmp_path)
    assert [(entry["tool"], entry["write"]) for entry in entries] == [("helpdesk_get_ticket", False),
                                                                    ("payments_refund", True)]
    assert all(entry["request_id"] == "TK-7" and entry["version"] == "1.0.0" for entry in entries)


def test_a_refused_call_never_looks_like_an_outage():
    assert not is_transient(InvalidCall('{"message": "timeout_s is a required property"}'))
    assert is_transient(ToolCallError("503 service_unavailable"))


def test_the_case_comes_from_the_payload_or_falls_back_to_the_request():
    assert case_of({"ticket_id": "TK-7"}, "req-1") == "TK-7"
    assert case_of({"data": {"approval_id": "ap_3"}}, "req-1") == "ap_3"
    assert case_of({}, "req-1") == "req-1"


def test_a_long_case_still_gets_a_key_the_schema_accepts(tmp_path):
    world = FakeWorld()
    long_case = Attribution(request_id="r", version="1.0.0", case_id="C" * 300)
    checked = GuardedWorld(world, TOOLS, tmp_path / "world-calls.jsonl", long_case, 60.0)
    asyncio.run(checked.call("payments_refund", **REFUND))  # Halden's keys allow 200 characters
    assert len(world.calls[0][1]["idempotency_key"]) <= MAX_KEY_LENGTH


def test_a_repeat_under_a_new_request_id_is_the_same_case():
    # Sim Hours re-delivers work as "again-..." with a new request id; its writes must get the same keys.
    payload = {"week": "2026-W51", "kitchen": "north"}
    assert case_of(payload, "req-1") == case_of(payload, "again-req-1")
    assert case_of(payload, "req-1") != case_of({"week": "2026-W52", "kitchen": "north"}, "req-1")


async def crashing_app():
    raise KeyError("lines")


async def outage():
    raise ToolCallError("503 service_unavailable")


async def refusal():
    raise ToolCallError('{"code": "exceeds_remaining"}')


def test_a_bug_in_the_app_still_gets_an_honest_answer():
    answer = asyncio.run(answer_safely(crashing_app, "test"))
    assert answer["status"] == "rejected" and "app error KeyError" in answer["summary"]


def test_an_outage_is_raised_so_sim_hours_retries():
    with pytest.raises(ToolCallError, match="503"):
        asyncio.run(answer_safely(outage, "test"))


def test_a_refusal_is_answered_not_raised():
    answer = asyncio.run(answer_safely(refusal, "test"))
    assert answer["status"] == "rejected" and "refused" in answer["summary"]
