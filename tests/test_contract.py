"""Tests for the contract tools and the exactly-once store."""

import asyncio
import time

import pytest

from harness import contract
from harness.contract import ContractError
from harness.relay import redact
from harness.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test.db")


def delivery(request_id="req-1", **overrides):
    args = {
        "product_id": "halden-trail",
        "request_id": request_id,
        "kind": "ticket.created",
        "virtual_now": "2026-12-14T09:00:00-05:00",
        "payload": {"ticket_id": "T-1", "order_id": "O-1"},
    }
    args.update(overrides)
    return args


def test_describe_has_contract_fields():
    out = contract.describe()
    assert out["contract_version"] == "1"
    assert {"name", "version", "repo_url", "harnesses", "models"} <= out.keys()


def test_same_order_twice_is_one_order(store):
    args = {"order_id": "ord-1", "run_id": "run-1", "kind": "new_product", "client_name": "Halden Trail"}
    first = contract.submit_order(store, args)
    second = contract.submit_order(store, args)
    # The contract check failed an earlier version whose repeat answer used different words.
    assert second == first
    assert first["accepted"] is True
    assert first["product_id"] == "halden-trail"


def test_order_status_leaves_out_release_until_one_exists(store):
    contract.submit_order(store, {"order_id": "ord-3", "kind": "new_product", "client_name": "Halden Trail"})
    status = contract.order_status(store, {"order_id": "ord-3"})
    assert status["state"] == "queued"
    assert "release" not in status


def test_change_order_needs_product_id(store):
    with pytest.raises(ContractError) as error:
        contract.submit_order(store, {"order_id": "ord-2", "kind": "change"})
    assert error.value.code == "invalid_args"


def test_order_status_unknown_order(store):
    with pytest.raises(ContractError) as error:
        contract.order_status(store, {"order_id": "nope"})
    assert error.value.code == "unknown_order"


def test_repeat_delivery_returns_first_result(store):
    first = asyncio.run(contract.deliver(store, delivery(), deadline_s=5))
    # A retry may carry a later virtual clock and must still match the first request.
    again = asyncio.run(contract.deliver(store, delivery(virtual_now="2026-12-14T09:05:00-05:00"), deadline_s=5))
    assert again == first


def test_marked_repeat_gets_the_first_answer(store):
    # Sim Hours' contract check repeats a delivery with payload.repeat_of added. An earlier
    # version refused it as a conflict, which the run scored as no answer (2026-12-16).
    first = asyncio.run(contract.deliver(store, delivery(), deadline_s=5))
    repeat = delivery(payload={"ticket_id": "T-1", "order_id": "O-1", "repeat_of": "req-1"})
    assert asyncio.run(contract.deliver(store, repeat, deadline_s=5)) == first


def test_delivery_after_a_change_order_waits_for_the_switch(store):
    store.set_live("halden-trail", "1.0.0", policy="v1", order_id="ord-1")
    contract.submit_order(store, {"order_id": "chg-1", "kind": "change", "product_id": "halden-trail",
                                  "world": {"mcp_url": "https://example/api/mcp"}})

    async def switch_soon():
        await asyncio.sleep(0.3)
        store.set_live("halden-trail", "1.1.0", policy="v2", order_id="chg-1")
        store.update_order("chg-1", state="live", stage="live", note="live", release="1.1.0")

    async def run():
        result, _ = await asyncio.gather(contract.deliver(store, delivery(), deadline_s=6), switch_soon())
        return result

    assert asyncio.run(run())["served_by_version"] == "1.1.0"


def test_a_stuck_change_does_not_hold_a_delivery_past_its_share(store):
    store.set_live("halden-trail", "1.0.0", policy="v1", order_id="ord-1")
    contract.submit_order(store, {"order_id": "chg-1", "kind": "change", "product_id": "halden-trail",
                                  "world": {"mcp_url": "https://example/api/mcp"}})
    started = time.monotonic()
    result = asyncio.run(contract.deliver(store, delivery(), deadline_s=1.5))
    waited = time.monotonic() - started
    assert result["served_by_version"] == "1.0.0"  # answered by the version that is live
    assert waited < 1.5 * contract.CHANGE_WAIT_SHARE + 0.5


def test_concurrent_duplicates_do_the_work_once(store, monkeypatch):
    calls = []

    async def slow_route(_store, args, _serve=None, _deadline_s=0):
        calls.append(args["request_id"])
        await asyncio.sleep(0.5)  # the second copy arrives while the first is still running
        return {"request_id": args["request_id"], "status": "handled", "served_by_version": "v1", "summary": "ok"}

    monkeypatch.setattr(contract, "route_to_live_version", slow_route)

    async def both():
        return await asyncio.gather(
            contract.deliver(store, delivery(), deadline_s=5),
            contract.deliver(store, delivery(), deadline_s=5),
        )

    first, second = asyncio.run(both())
    assert first == second
    assert calls == ["req-1"]


def test_crash_frees_the_claim_for_the_retry(store, monkeypatch):
    async def broken(_store, _args, _serve=None, _deadline_s=0):
        raise RuntimeError("app crashed")

    monkeypatch.setattr(contract, "route_to_live_version", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(contract.deliver(store, delivery(), deadline_s=5))
    assert store.claim_delivery("req-1", contract.delivery_fingerprint(delivery())).outcome == "new"


def test_redact_hides_tokens_but_keeps_ids():
    item = {"args": {"world": {"factory_token": "secret-1", "app_token": "secret-2", "mcp_url": "https://w"}, "order_id": "o"}}
    clean = redact(item)
    assert clean["args"]["world"]["factory_token"] == "***"
    assert clean["args"]["world"]["app_token"] == "***"
    assert clean["args"]["world"]["mcp_url"] == "https://w"
    assert clean["args"]["order_id"] == "o"
