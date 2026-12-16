"""The refund desk's view of the client's services (help desk, payments, team chat).

Tool names differ between service versions (payments@2.0.0 has payments_refund_line,
payments@1.0.0 has payments_refund), so each role is matched against the tools the
world actually lists. Responses are read tolerantly, and every raw response is saved,
so a shape I guessed wrong shows up in the run folder instead of as a wrong refund.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from refund_desk.engine import KitPart, Line, Order

ROLES = {
    "get_ticket": ("helpdesk_get_ticket",),
    "reply": ("helpdesk_reply",),
    "note": ("helpdesk_note",),
    "set_status": ("helpdesk_set_ticket_status", "helpdesk_set_status"),
    "customer_returns": ("helpdesk_customer_returns",),
    "get_order": ("payments_get_order", "payments_get"),
    "find_orders": ("payments_find_orders",),
    "refund": ("payments_refund_line", "payments_refund"),
    "credit": ("payments_credit_line", "payments_credit", "payments_issue_credit"),
    "replacement": ("payments_replacement",),
    "label": ("payments_label",),
    "request_approval": ("teamchat_request_approval",),
    "post": ("teamchat_post",),
}
APPROVAL_CHANNEL = "refund-approvals"  # without the "#", as the team chat tool expects


class ServiceMissing(Exception):
    """The world offers no tool for a role the app needs."""


class UnreadableOrder(Exception):
    """An order came back in a shape the app cannot read safely."""


def first(record: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def to_date(value: Any) -> date:
    if isinstance(value, (int, float)):  # epoch milliseconds
        return datetime.fromtimestamp(value / 1000).date()
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date() if "T" in str(value) \
        else date.fromisoformat(str(value)[:10])


def to_cents(value: Any) -> int:
    """Halden amounts are in cents already. A dict like {"amount": 1200} is read too."""
    if isinstance(value, dict):
        value = first(value, "amount", "cents", "value", default=0)
    return int(value)


@dataclass(frozen=True)
class OrderRecord:
    order: Order
    customer: str
    email: str
    line_names: dict[str, str]  # line_id -> item name, for matching the message
    shipping_line_id: str = "shipping"


def read_order(data: dict[str, Any]) -> OrderRecord:
    """Turn payments_get_order's answer into the engine's Order. Raises UnreadableOrder."""
    record = data.get("order", data) if isinstance(data, dict) else {}
    try:
        lines, names = [], {}
        raw_lines = first(record, "lines", "items", default=[])
        if isinstance(raw_lines, dict):  # Halden keys lines by id: {"L1": {...}} (run 01a27dcb, 2026-12-16)
            raw_lines = list(raw_lines.values())
        shipping_line = None  # Halden bills shipping as a line: {"line_id": "SHIP", "sku": "shipping", ...}
        for raw in raw_lines:
            line_id = str(first(raw, "line_id", "id"))
            if str(first(raw, "sku", default="")).lower() == "shipping" or line_id.upper() == "SHIP":
                shipping_line = raw
                continue
            paid = to_cents(first(raw, "paid", "price_paid", "paid_cents", "amount_paid", "price"))
            remaining = first(raw, "remaining", "remaining_cents")
            refunded = to_cents(first(raw, "refunded", "refunded_cents", default=0)) + \
                to_cents(first(raw, "credited", "credited_cents", default=0))
            if remaining is not None:
                refunded = paid - to_cents(remaining)
            parts = tuple(KitPart(str(first(p, "name", "sku", "part", "id")), to_cents(first(p, "list_price", "list_price_cents", "price")))
                          for p in first(raw, "kit_parts", "parts", "kit", default=[]) or [])
            lines.append(Line(line_id, paid, bool(first(raw, "final_sale", "is_final_sale", default=False)),
                              refunded, parts))
            names[line_id] = str(first(raw, "name", "title", "description", "sku", "product", default=line_id))
        if shipping_line is not None:
            shipping = to_cents(first(shipping_line, "paid", "price"))
            shipping_refunded = shipping - to_cents(first(shipping_line, "remaining", default=shipping))
        else:
            shipping_raw = first(record, "shipping", "shipping_fee", "shipping_line", default=0)
            shipping = to_cents(shipping_raw)
            shipping_refunded = to_cents(first(shipping_raw, "refunded", default=0)) if isinstance(shipping_raw, dict) else 0
        order = Order(
            order_id=str(first(record, "order_id", "id")),
            delivered_on=to_date(first(record, "delivered_at", "delivered_on", "delivery_date", "delivered")),
            lines=tuple(lines),
            gift=bool(first(record, "gift", "is_gift", default=False)),
            shipping_cents=shipping,
            shipping_refunded_cents=shipping_refunded,
            open_dispute=bool(first(record, "dispute_open", "open_dispute", "dispute", default=False)),
        )
    except (TypeError, ValueError, KeyError, StopIteration) as error:
        raise UnreadableOrder(f"{type(error).__name__}: {error}") from error
    if not order.lines:
        raise UnreadableOrder("the order has no lines")
    return OrderRecord(order, str(first(record, "customer", "customer_id", default="")),
                       str(first(record, "email", "customer_email", default="")).lower(), names,
                       str(first(shipping_line, "line_id", default="shipping")) if shipping_line else "shipping")


class Services:
    def __init__(self, world: Any, tool_names: list[str], raw_log: Path) -> None:
        self.world = world
        self.available = set(tool_names)
        self.raw_log = raw_log

    def tool(self, role: str) -> str:
        for name in ROLES[role]:
            if name in self.available:
                return name
        raise ServiceMissing(f"no tool for {role} (looked for {', '.join(ROLES[role])})")

    async def call(self, role: str, **args: Any) -> Any:
        tool = self.tool(role)
        try:
            result = await self.world.call(tool, **args)
            self._save(tool, args, result)
            return result
        except Exception as error:
            self._save(tool, args, {"error": str(error)})
            raise

    def _save(self, tool: str, args: dict[str, Any], result: Any) -> None:
        self.raw_log.parent.mkdir(parents=True, exist_ok=True)
        with self.raw_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"tool": tool, "args": args, "result": result}, default=str) + "\n")
