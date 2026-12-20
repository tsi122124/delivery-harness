"""Factory contract v1: the four tools Sim Hours calls on the harness.

Each handler takes the call's arguments as a dict and returns the output dict the
contract specifies. Handlers do not know how the call arrived (relay or https).
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from harness.store import Store

CONTRACT_VERSION = "1"
HARNESS_NAME = "tsion-harness"
HARNESS_VERSION = "0.1.0"

ORDER_KINDS = {"new_product", "change"}
BUSY_POLL_SECONDS = 0.25
# At most this share of a delivery's deadline is spent waiting for a change to go live,
# so the rest is always left for the delivery's own work.
CHANGE_WAIT_SHARE = 1 / 3

log = logging.getLogger("contract")


class ContractError(Exception):
    """A call the harness refuses. The code is sent back to Sim Hours as the error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _require(args: dict[str, Any], *names: str) -> None:
    missing = [name for name in names if not args.get(name)]
    if missing:
        raise ContractError("invalid_args", f"missing: {', '.join(missing)}")


def is_real_world(world: dict[str, Any]) -> bool:
    """The contract check sends a synthetic mcp_url. Only an https URL is a real world."""
    return str(world.get("mcp_url", "")).startswith("https://")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def describe(_args: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "contract_version": CONTRACT_VERSION,
        "name": HARNESS_NAME,
        "version": HARNESS_VERSION,
        "repo_url": "",
        "harnesses": ["claude-code"],
        "models": ["claude-opus-5-5", "gemini-4-hydrogen"],
    }


def submit_order(store: Store, args: dict[str, Any]) -> dict[str, Any]:
    """Record the order once and answer at once. The build runs in the background.

    The answer is built only from the stored order, so a repeat of the same order_id
    gets exactly the same answer, word for word.
    """
    _require(args, "order_id", "kind")
    kind = args["kind"]
    if kind not in ORDER_KINDS:
        raise ContractError("invalid_args", f"kind must be one of {sorted(ORDER_KINDS)}")
    if kind == "change":
        _require(args, "product_id")
        product_id = args["product_id"]
    else:
        product_id = _slug(args.get("client_name") or "") or f"product-{_slug(args['order_id'])}"

    order, _created = store.record_order(args["order_id"], args.get("run_id", ""), kind, product_id, args)
    return {"accepted": True, "product_id": order["product_id"], "message": f"Order {order['order_id']} accepted"}


def order_status(store: Store, args: dict[str, Any]) -> dict[str, Any]:
    _require(args, "order_id")
    order = store.get_order(args["order_id"])
    if order is None:
        raise ContractError("unknown_order", f"no order {args['order_id']}")
    status = {"state": order["state"], "stage": order["stage"], "note": order["note"]}
    # The contract check refused "release": null, so release appears only once one exists.
    if order["release"] is not None:
        status["release"] = order["release"]
    return status


def delivery_fingerprint(args: dict[str, Any]) -> str:
    """Hash the parts of a delivery that define it. virtual_now is left out, because a
    retry of the same request may carry a later clock and must still match."""
    stable = {"product_id": args.get("product_id"), "kind": args.get("kind"), "payload": args.get("payload")}
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()


# The live app version's handler: (live version row, delivery args, seconds left) -> {status, summary}.
AppServer = Callable[[dict[str, Any], dict[str, Any], float], Awaitable[dict[str, str]]]


async def route_to_live_version(store: Store, args: dict[str, Any], serve: AppServer | None = None,
                                deadline_s: float = 60.0) -> dict[str, Any]:
    """Pass the delivery to the product's live version, read at the moment it arrives.

    The live pointer is read once, so a delivery that arrives during a switch is served
    entirely by one version. With no app to serve it, the delivery is answered honestly
    as rejected rather than pretending it was handled.
    """
    live = store.get_live(args["product_id"])
    if live is None:
        return {"request_id": args["request_id"], "status": "rejected", "served_by_version": "none",
                "summary": f"No live version of product {args['product_id']} is deployed yet."}
    if serve is None:
        return {"request_id": args["request_id"], "status": "rejected", "served_by_version": live["version"],
                "summary": f"Version {live['version']} has no app to handle {args['kind']} deliveries."}
    answer = await serve(live, args, deadline_s)
    return {"request_id": args["request_id"], "status": answer["status"], "served_by_version": live["version"],
            "summary": answer["summary"][:2000]}


def change_in_progress(store: Store, product_id: str) -> bool:
    """True while an accepted change order for the product has not gone live or failed.

    Orders without a real world (Check contract) are never built, so they never count.
    Nor does a change still waiting for its coding harness (stage "build"): that takes
    minutes, and every delivery would lose part of its deadline waiting for it.
    """
    return any(order["kind"] == "change" and order["state"] not in ("live", "failed")
               and order["stage"] != "build"
               and is_real_world(order["args"].get("world") or {})
               for order in store.orders_for_product(product_id))


async def wait_for_pending_change(store: Store, product_id: str, wait_s: float) -> None:
    """A delivery that arrives after a change order must follow the changed behaviour.

    So it waits for the switch, but only for part of its own deadline: if the change is
    slow or stuck, the delivery is still answered in time by the version that is live.
    """
    give_up_at = time.monotonic() + wait_s
    while change_in_progress(store, product_id) and time.monotonic() < give_up_at:
        await asyncio.sleep(BUSY_POLL_SECONDS)


async def deliver(store: Store, args: dict[str, Any], deadline_s: float,
                  serve: AppServer | None = None) -> dict[str, Any]:
    """Answer a delivery exactly once per request_id.

    The request_id is claimed before any work. A repeat gets the stored first answer,
    even if its body changed (Sim Hours adds payload.repeat_of to its repeats). A repeat
    that arrives while the first is still running waits for that answer.
    """
    _require(args, "request_id", "product_id", "kind")
    request_id = args["request_id"]
    fingerprint = delivery_fingerprint(args)
    give_up_at = time.monotonic() + deadline_s

    warned = False
    while True:
        claim = store.claim_delivery(request_id, fingerprint)
        if not claim.body_matches and not warned:
            log.warning("repeat of %s has a different body; answering with the first copy's result", request_id)
            warned = True
        if claim.outcome == "done":
            return claim.result
        if claim.outcome == "new":
            break
        if time.monotonic() >= give_up_at:
            raise ContractError("in_progress", "the first copy of this request is still being handled")
        await asyncio.sleep(BUSY_POLL_SECONDS)

    try:
        await wait_for_pending_change(store, args["product_id"], deadline_s * CHANGE_WAIT_SHARE)
        result = await route_to_live_version(store, args, serve, max(give_up_at - time.monotonic(), 1.0))
    except BaseException:
        # Free the claim on a crash or a cancellation (a dropped relay connection), so
        # Sim Hours' retry can do the work. Money calls carry their own stable
        # idempotency keys, so a retry after a partial run cannot pay twice.
        store.release_delivery(request_id)
        raise
    store.finish_delivery(request_id, result)
    return result
