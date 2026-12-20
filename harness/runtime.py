"""Runs a product's live app version for one delivery or event.

The app acts on the client's services with the run's app token, never the factory
token. Which app and which policy version serve it are read from the live version
when the delivery arrives.
"""

import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ask_refund import app as ask_refund
from harness import supervised
from harness.apps import NO_APP
from harness.contract import is_real_world
from harness.errors import ToolCallError
from harness.guard import Attribution, GuardedWorld, is_transient
from harness.store import Store
from harness.world import connect
from refund_desk.app import DETERMINISTIC_FAILURES, Desk, failure_answer, is_refusal, serve
from refund_desk.policy import POLICIES
from refund_desk.services import Services

log = logging.getLogger("runtime")

# Payload fields that name the case a delivery is about, most specific first.
CASE_FIELDS = ("ticket_id", "case_id", "order_id", "subscription_id", "approval_id", "job", "id")


def case_of(payload: dict[str, Any], request_id: str) -> str:
    """The case a delivery is about, so the guard's keys tie each write to it.

    With no field naming the case, the payload itself is the case. Not the request id:
    Sim Hours delivers the same work again under a new request id ("again-TK-101"), and a
    key built from the request id would let that repeat act a second time.
    """
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    for field in CASE_FIELDS:
        if data.get(field):
            return str(data[field])
    if payload:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        return f"payload-{digest[:16]}"
    return request_id or "unknown-case"


async def answer_safely(handle: Callable[[], Awaitable[dict[str, str]]], what: str) -> dict[str, str]:
    """Run an app's handler and turn whatever goes wrong into an answer, or a retry.

    An outage is raised, so Sim Hours' retry gets a fresh attempt (idempotency keys stop
    double pay). A refusal or a known unreadable input is answered as not finished. Anything
    else is a bug in the app: an honest "not finished" answer is still an answer, where a
    crash would score as none at all. The traceback is kept in the log.
    """
    try:
        return await handle()
    except DETERMINISTIC_FAILURES as error:
        return failure_answer(error)
    except ToolCallError as error:
        if not is_refusal(error):
            raise
        return failure_answer(error)
    except Exception as error:
        if is_transient(error):
            raise
        log.exception("app crashed: %s", what)
        return {"status": "rejected", "summary": f"not finished (app error {type(error).__name__}): {error}"[:2000]}


def product_world(store: Store, product_id: str) -> dict[str, Any] | None:
    """The world handed over with the product's new_product order (it holds the app token)."""
    for order in store.orders_for_product(product_id):
        if order["kind"] == "new_product":
            return order["args"].get("world") or {}
    return None


async def run_app(store: Store, run_dir: Path, live: dict[str, Any], kind: str, payload: dict[str, Any],
                  virtual_now: str, deadline_s: float, request_id: str = "") -> dict[str, str]:
    if live["app"] == NO_APP:
        return {"status": "rejected", "summary": "no app has been built for this client yet"}
    world = product_world(store, live["product_id"])
    if not world or not is_real_world(world):
        return {"status": "rejected", "summary": "no client world to act on (a contract check without a run)"}
    async with connect(world, token_field="app_token") as client:
        tools = await client.tools()
        who = Attribution(request_id=request_id, version=live["version"], case_id=case_of(payload, request_id))
        guard = GuardedWorld(client, tools, run_dir / "world-calls.jsonl", who, time.monotonic() + deadline_s)
        services = Services(guard, [tool["name"] for tool in tools], run_dir / "app-calls.jsonl")

        async def handle() -> dict[str, str]:
            if supervised.is_supervised(live["app"]):
                # A supervised build's live row keeps its release folder in the policy field.
                app = supervised.load_release(Path(live["policy"]), supervised.package_of(live["app"]))
                return await app.serve(guard, store, kind, payload, virtual_now, time.monotonic() + deadline_s)
            if live["app"] == "ask_refund":
                return await ask_refund.serve(services, store, live["policy"], kind, payload,
                                              time.monotonic() + deadline_s)
            desk = Desk(store, services, POLICIES[live["policy"]], deadline_s)
            return await serve(desk, kind, payload, virtual_now)

        return await answer_safely(handle, f"{live['app']} {live['version']} on {kind} {request_id}")


def app_server(store: Store, run_dir: Path):
    """The AppServer that contract.deliver calls for one run."""

    async def serve_delivery(live: dict[str, Any], args: dict[str, Any], deadline_s: float) -> dict[str, str]:
        return await run_app(store, run_dir, live, args["kind"], args.get("payload") or {},
                             args.get("virtual_now", ""), deadline_s, request_id=str(args.get("request_id", "")))

    return serve_delivery
