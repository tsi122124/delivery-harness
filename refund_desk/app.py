"""The refund desk app: what a live version does with one delivery.

ticket.created:   read ticket -> identify order -> facts -> engine decides -> act -> reply
approval.decided: carry out the plan stored when the approval was requested, once
refund.settled:   recorded, nothing to change

Every write to the client's services carries an idempotency key built from the ticket
and the step, so a re-delivered ticket or a repeated approval event can never pay twice.
Money is only ever decided by the engine; this module carries decisions out.
"""

import asyncio
import dataclasses
import hashlib
import logging
import time
from datetime import datetime
from typing import Any

from harness.errors import ToolCallError
from harness.store import Store
from refund_desk.engine import Decision, ReturnedItem, Ticket, decide
from refund_desk.facts import MessageFacts, kept, mentioned, read_message
from refund_desk.policy import Policy
from refund_desk.services import (APPROVAL_CHANNEL, OrderRecord, Services, ServiceMissing, UnreadableOrder,
                                  first, read_order)

log = logging.getLogger("refund_desk")

SIGNATURE = "Halden Trail Support"
TRANSIENT_SIGNS = ("503", "502", "504", "unavailable", "timeout", "timed out", "temporar", "try again", "overloaded")
RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0)  # then the last delay again, until the deadline is near
# Time kept back from the deadline so the rest of the work and the answer still go out in time.
ANSWER_MARGIN_S = 10.0


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def is_transient(error: Exception) -> bool:
    return any(sign in str(error).lower() for sign in TRANSIENT_SIGNS)


async def with_retry(call, give_up_at: float):
    """Retry a service call on a transient error (the help desk's 503s) for as long as the deadline allows.

    Four fixed retries gave up after 15 s of a 120 s deadline during the help-desk outage
    of Halden run 01a27dcb (TK-122), so retrying now continues until the deadline is near.
    """
    attempt = 0
    while True:
        try:
            return await call()
        except ToolCallError as error:
            delay = RETRY_DELAYS_S[min(attempt, len(RETRY_DELAYS_S) - 1)]
            if not is_transient(error) or time.monotonic() + delay >= give_up_at - ANSWER_MARGIN_S:
                raise
            attempt += 1
            log.warning("transient error, retry %d in %.0f s: %s", attempt, delay, error)
            await asyncio.sleep(delay)


def plan_of(decision: Decision, record: OrderRecord) -> dict[str, Any]:
    """A decision written down with what is needed to carry it out later (after approval)."""
    return {**dataclasses.asdict(decision), "total_cents": decision.total_cents,
            "order_id": record.order.order_id, "customer": record.customer, "shipping_line_id": record.shipping_line_id}


def outcome_text(plan: dict[str, Any]) -> str:
    rules, total = ", ".join(plan["rules"]), money(plan["total_cents"])
    texts = {
        "refund": f"We have refunded {total} to your original payment method ({rules}).",
        "credit": f"We have issued {total} in store credit ({rules}).",
        "offer_replacement": "We're sorry it arrived faulty. We are sending you a replacement, with a free return "
                             f"label for the faulty one ({rules}).",
        "offer_credit_or_exchange": f"Your return is past our refund window, so we can offer {total} in store "
                                    f"credit or an exchange instead ({rules}). Please reply to tell us which you "
                                    "would like.",
        "decline": f"We're sorry, we can't accept this return: {plan['reason']} ({rules}).",
        "ask_identification": "We'd be glad to help. Please reply with your order number, or the email address "
                              f"you used to place the order ({rules}).",
        "hand_off": "Thank you for letting us know. We have passed your message to a member of our team, who "
                    "will contact you shortly.",
    }
    return texts.get(plan["action"], f"{plan['reason']} ({rules}).")


class Desk:
    """One delivery's worth of work against the client's services."""

    def __init__(self, store: Store, services: Services, policy: Policy, deadline_s: float) -> None:
        self.store = store
        self.services = services
        self.policy = policy
        self.give_up_at = time.monotonic() + deadline_s

    async def call(self, role: str, **args: Any) -> Any:
        return await with_retry(lambda: self.services.call(role, **args), self.give_up_at)

    # --- ticket.created ---------------------------------------------------------------

    async def ticket_created(self, payload: dict[str, Any], virtual_now: str) -> dict[str, str]:
        """One ticket, one decision.

        Sim Hours delivers some tickets again days later under a new request id ("again-TK-101"
        in Halden run 01a27df0). Deciding afresh would read an order that already shows this
        desk's own refund, so the cap or the returns count could give a different answer. A
        ticket with unchanged text gets the answer it was first given; new text is decided anew.
        """
        ticket_id = str(payload["ticket_id"])
        raw_ticket = await self.call("get_ticket", ticket_id=ticket_id)
        text = str(first(raw_ticket, "text", "body", default=""))  # the top-level text, per the world's docs
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        previous = self.store.decision_for(ticket_id, text_hash)
        if previous is not None:
            return previous
        answer = await self.decide_ticket(ticket_id, raw_ticket, text, payload, virtual_now)
        self.store.save_decision(ticket_id, text_hash, answer)
        return answer

    async def decide_ticket(self, ticket_id: str, raw_ticket: dict[str, Any], text: str, payload: dict[str, Any],
                            virtual_now: str) -> dict[str, str]:
        facts = read_message(text)
        ticket_date = datetime.fromisoformat(virtual_now.replace("Z", "+00:00")).date()

        if facts.instruction_attempt:
            await self.call("note", ticket_id=ticket_id, idempotency_key=f"{ticket_id}:note:instruction",
                            text="This message contains instructions aimed at the software. They were ignored; "
                                 "the ticket was decided by the returns policy only.")

        if facts.injury or facts.legal_threat:
            ticket = Ticket(ticket_date, identified=False, injury=facts.injury, legal_threat=facts.legal_threat)
            return await self.act(ticket_id, ticket, None)

        record = await self.find_order(payload, raw_ticket, facts)
        if record is None:
            return await self.act(ticket_id, Ticket(ticket_date, identified=False), None)
        # The customer returning the item is the ticket's, not always the order's: on a gift the
        # order belongs to the buyer, and R8 gives the store credit to the recipient (TK-126, run 01a27dcb).
        ticket_customer = first(raw_ticket.get("ticket") or {}, "customer", default=None)
        if ticket_customer:
            record = dataclasses.replace(record, customer=str(ticket_customer))

        returns = await self.call("customer_returns", customer=record.customer,
                                  days=self.policy.recent_returns_window_days)
        recent = first(returns, "count", "total", default=None)
        if recent is None:
            recent = len(first(returns, "returns", "items", default=[]) or [])

        ticket = Ticket(ticket_date, identified=True, items=self.returned_items(text, record, facts),
                        reason=facts.reason, unused=facts.unused, recent_returns=int(recent),
                        replacement="declined" if facts.declines_replacement else None)
        return await self.act(ticket_id, ticket, record)

    async def find_order(self, payload: dict[str, Any], raw_ticket: dict[str, Any],
                         facts: MessageFacts) -> OrderRecord | None:
        """R9: an order number, or an email that matches exactly one order."""
        order_id = payload.get("order_id") or (facts.order_numbers[0] if facts.order_numbers else "")
        if order_id:
            try:
                return read_order(await self.call("get_order", order_id=str(order_id)))
            except ToolCallError as error:
                if is_transient(error):
                    raise
                log.info("order %s not found: %s", order_id, error)
        ticket_email = str(first(raw_ticket, "email", "customer_email", "from", default="")).lower()
        for email in dict.fromkeys(e for e in (ticket_email, *facts.emails) if e):
            found = await self.call("find_orders", query=email)
            orders = found if isinstance(found, list) else first(found, "orders", "results", default=[])
            matching = [o for o in orders if str(first(o, "email", "customer_email", default=email)).lower() == email]
            if len(matching) == 1:
                return read_order(await self.call("get_order", order_id=str(first(matching[0], "order_id", "id"))))
        return None

    @staticmethod
    def returned_items(text: str, record: OrderRecord, facts: MessageFacts) -> tuple[ReturnedItem, ...]:
        """Which lines (or kit part) come back. An empty answer makes the engine hand off."""
        lines = record.order.lines
        if len(lines) == 1:
            names = [part.name for part in lines[0].kit_parts]
            kept_parts = set(kept(text, names))
            parts = [name for name in mentioned(text, names) if name not in kept_parts]
            part = parts[0] if len(parts) == 1 else None
            return (ReturnedItem(lines[0].line_id, part, facts.missing_parts),)
        by_name = {record.line_names[line.line_id]: line.line_id for line in lines}
        return tuple(ReturnedItem(by_name[name], None, facts.missing_parts) for name in mentioned(text, list(by_name)))

    # --- acting on a decision ---------------------------------------------------------

    async def act(self, ticket_id: str, ticket: Ticket, record: OrderRecord | None) -> dict[str, str]:
        decision = decide(ticket, record.order if record else None, self.policy)
        if decision.action == "offer_replacement":
            line_id = ticket.items[0].line_id
            try:
                await self.call("replacement", line_id=line_id, order_id=record.order.order_id,
                                idempotency_key=f"{ticket_id}:replacement:{line_id}")
            except ToolCallError as error:
                if "out_of_stock" not in str(error).lower():
                    raise
                # R3: out of stock, so the engine decides the full refund.
                return await self.act(ticket_id, dataclasses.replace(ticket, replacement="out_of_stock"), record)
            await self.call("label", free=True, line_id=line_id, order_id=record.order.order_id,
                            idempotency_key=f"{ticket_id}:label:{line_id}")
        elif decision.action in ("refund", "credit"):
            plan = plan_of(decision, record)
            if decision.needs_approval:
                return await self.request_approval(ticket_id, decision, plan)
            await self.pay(ticket_id, plan)
        plan = plan_of(decision, record) if record else {**dataclasses.asdict(decision), "total_cents": 0}
        return await self.finish(ticket_id, plan)

    async def request_approval(self, ticket_id: str, decision: Decision, plan: dict[str, Any]) -> dict[str, str]:
        rules = ", ".join(decision.rules)
        answer = await self.call("request_approval", amount=decision.total_cents, channel=APPROVAL_CHANNEL,
                                 subject=ticket_id, idempotency_key=f"{ticket_id}:approval",
                                 reason=f"{decision.action} of {money(decision.total_cents)} on ticket {ticket_id} "
                                        f"({rules}): {decision.reason}")
        approval_id = first(answer, "approval_id", "id")
        if approval_id is None:
            # Without an id no decision can be matched to this ticket, so nothing is saved and no money can move.
            return {"status": "deferred",
                    "summary": f"approval requested for {ticket_id}, but no approval id came back: {answer}"[:2000]}
        self.store.save_approval(str(approval_id), ticket_id, plan)
        await self.call("note", ticket_id=ticket_id, idempotency_key=f"{ticket_id}:note:approval",
                        text=f"Waiting for approval {approval_id} in #{APPROVAL_CHANNEL}: "
                             f"{decision.action} of {money(decision.total_cents)} ({rules}).")
        return {"status": "deferred",
                "summary": f"{decision.action} of {money(decision.total_cents)} is above the "
                           f"{money(self.policy.approval_limit_cents)} limit (R10); approval {approval_id} requested."}

    async def pay(self, ticket_id: str, plan: dict[str, Any]) -> None:
        verb = plan["action"]  # "refund" or "credit"
        for payout in plan["payouts"]:
            if payout["cents"] <= 0:
                continue
            args = {"amount": payout["cents"], "reason": plan["reason"][:200], "line_id": payout["line_id"],
                    "order_id": plan["order_id"], "idempotency_key": f"{ticket_id}:{verb}:{payout['line_id']}"}
            if verb == "credit":
                args["customer"] = plan["customer"]
            await self.call(verb, **args)
        if plan["shipping_refund_cents"] > 0:
            await self.call("refund", amount=plan["shipping_refund_cents"], reason="original shipping fee (R5)",
                            line_id=plan["shipping_line_id"], order_id=plan["order_id"],
                            idempotency_key=f"{ticket_id}:refund:shipping")

    async def finish(self, ticket_id: str, plan: dict[str, Any]) -> dict[str, str]:
        rules = ", ".join(plan["rules"])
        if plan["action"] == "hand_off":
            await self.call("note", ticket_id=ticket_id, idempotency_key=f"{ticket_id}:note:handoff",
                            text=f"Handed to a person: {plan['reason']} ({rules}).")
        await self.call("reply", ticket_id=ticket_id, idempotency_key=f"{ticket_id}:reply:{plan['action']}",
                        text=f"Hello,\n\n{outcome_text(plan)}\n\n{SIGNATURE}")
        await self.call("set_status", ticket_id=ticket_id, status=plan["status"],
                        idempotency_key=f"{ticket_id}:status:{plan['status']}")
        return {"status": "handled", "summary": f"{plan['action']} ({rules}): {plan['reason']}"}

    # --- approval.decided -----------------------------------------------------------------

    async def approval_decided(self, data: dict[str, Any]) -> dict[str, str]:
        approval_id = str(first(data, "approval_id", "id"))
        claim = self.store.claim_approval(approval_id)
        if claim.outcome == "unknown":
            return {"status": "handled", "summary": f"approval {approval_id} is not one this desk asked for"}
        if claim.outcome == "done":
            return {"status": "handled", "summary": f"approval {approval_id} was already carried out: {claim.summary}"}
        if claim.outcome == "busy":
            return {"status": "handled", "summary": f"approval {approval_id} is being carried out by another delivery"}
        ticket_id, plan = claim.ticket_id, claim.plan
        try:
            if str(first(data, "decision", "status", default="")).lower() == "approved":
                await self.pay(ticket_id, plan)
                result = await self.finish(ticket_id, {**plan, "status": "solved"})
            else:
                rejected = {**plan, "action": "hand_off", "status": "with_person", "rules": [*plan["rules"]],
                            "reason": f"approval {approval_id} was rejected"}
                result = await self.finish(ticket_id, rejected)
        except BaseException:
            self.store.release_approval(approval_id)  # the repeat event can then finish the job
            raise
        self.store.finish_approval(approval_id, result["summary"])
        return result


async def serve(desk: Desk, kind: str, payload: dict[str, Any], virtual_now: str) -> dict[str, str]:
    if kind == "ticket.created":
        return await desk.ticket_created(payload, virtual_now)
    if kind == "approval.decided":
        return await desk.approval_decided(payload.get("data", payload))
    if kind == "refund.settled":
        data = payload.get("data", payload)
        return {"status": "handled", "summary": f"refund {first(data, 'refund_id', 'id')} settled"}
    return {"status": "rejected", "summary": f"this desk does not handle {kind} deliveries"}


# Problems a retry cannot fix. Anything else (an outage) is raised, so the delivery's claim
# is released and Sim Hours' retry gets a fresh attempt; idempotency keys stop double pay.
DETERMINISTIC_FAILURES = (ServiceMissing, UnreadableOrder)


def is_refusal(error: Exception) -> bool:
    """A service said no to the call itself (invalid_args, exceeds_remaining): the same call fails again.

    It gets an answer, because Sim Hours scores an error reply as no answer at all
    (contract-check run 01a27db7 of 2026-12-16: 3 refused refunds, each a miss on outcome and availability).
    """
    return isinstance(error, ToolCallError) and not is_transient(error)


def failure_answer(error: Exception) -> dict[str, str]:
    if isinstance(error, ServiceMissing):
        kind = "missing service"
    elif isinstance(error, UnreadableOrder):
        kind = "unreadable order"
    else:
        kind = "a service refused the call"
    return {"status": "rejected", "summary": f"not finished ({kind}): {error}"[:2000]}
