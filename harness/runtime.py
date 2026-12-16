"""Runs a product's live app version for one delivery or event.

The app acts on the client's services with the run's app token, never the factory
token. Which app and which policy version serve it are read from the live version
when the delivery arrives.
"""

import time
from pathlib import Path
from typing import Any

from ask_refund import app as ask_refund
from harness.apps import NO_APP
from harness.contract import is_real_world
from harness.errors import ToolCallError
from harness.store import Store
from harness.world import connect
from refund_desk.app import DETERMINISTIC_FAILURES, Desk, failure_answer, is_refusal, serve
from refund_desk.policy import POLICIES
from refund_desk.services import Services


def product_world(store: Store, product_id: str) -> dict[str, Any] | None:
    """The world handed over with the product's new_product order (it holds the app token)."""
    for order in store.orders_for_product(product_id):
        if order["kind"] == "new_product":
            return order["args"].get("world") or {}
    return None


async def run_app(store: Store, run_dir: Path, live: dict[str, Any], kind: str, payload: dict[str, Any],
                  virtual_now: str, deadline_s: float) -> dict[str, str]:
    if live["app"] == NO_APP:
        return {"status": "rejected", "summary": "no app has been built for this client yet"}
    world = product_world(store, live["product_id"])
    if not world or not is_real_world(world):
        return {"status": "rejected", "summary": "no client world to act on (a contract check without a run)"}
    async with connect(world, token_field="app_token") as client:
        services = Services(client, await client.tool_names(), run_dir / "app-calls.jsonl")
        try:
            if live["app"] == "ask_refund":
                return await ask_refund.serve(services, store, live["policy"], kind, payload,
                                              time.monotonic() + deadline_s)
            desk = Desk(store, services, POLICIES[live["policy"]], deadline_s)
            return await serve(desk, kind, payload, virtual_now)
        except DETERMINISTIC_FAILURES as error:
            return failure_answer(error)
        except ToolCallError as error:
            if not is_refusal(error):
                raise
            return failure_answer(error)


def app_server(store: Store, run_dir: Path):
    """The AppServer that contract.deliver calls for one run."""

    async def serve_delivery(live: dict[str, Any], args: dict[str, Any], deadline_s: float) -> dict[str, str]:
        return await run_app(store, run_dir, live, args["kind"], args.get("payload") or {},
                             args.get("virtual_now", ""), deadline_s)

    return serve_delivery
