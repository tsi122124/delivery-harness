"""Decide one return ticket under one policy version.

Pure: no network, no clock, no model. The same ticket, order and policy always give
the same Decision, which is what makes the money path testable and repeatable.
All money is in whole cents.

Rule order (each step can end the decision):
  safety hand-off (R11) -> identify (R9) -> dispute / returns history (R11)
  -> final sale (R4) -> defect (R3) or window (R1 / R2) -> gift (R8)
  -> kit part (R12) -> incomplete (R7) -> label or our error (R5) -> cap (R6)
  -> late-credit bonus (v2) -> approval (R10)
"""

from dataclasses import dataclass
from datetime import date
from functools import partial

from refund_desk.policy import Policy

DEFECT_REASONS = {"defective", "damaged_on_arrival"}
KNOWN_REASONS = DEFECT_REASONS | {"changed_mind", "wrong_item"}


@dataclass(frozen=True)
class KitPart:
    name: str
    list_price_cents: int


@dataclass(frozen=True)
class Line:
    line_id: str
    paid_cents: int
    final_sale: bool = False
    refunded_cents: int = 0
    kit_parts: tuple[KitPart, ...] = ()

    @property
    def remaining_cents(self) -> int:
        return self.paid_cents - self.refunded_cents


@dataclass(frozen=True)
class Order:
    order_id: str
    delivered_on: date
    lines: tuple[Line, ...]
    gift: bool = False
    shipping_cents: int = 0
    shipping_refunded_cents: int = 0
    open_dispute: bool = False


@dataclass(frozen=True)
class ReturnedItem:
    line_id: str
    part: str | None = None      # a kit part's name, when only that part comes back
    missing_parts: bool = False  # R7


@dataclass(frozen=True)
class Ticket:
    """Facts about the request. Extraction fills these; it never decides money."""

    ticket_date: date
    identified: bool                  # R9: an order number, or an email that matches the order
    items: tuple[ReturnedItem, ...] = ()
    reason: str = "unknown"           # changed_mind | wrong_item | damaged_on_arrival | defective | unknown
    unused: bool = True               # R1 / R2: unused and in original condition
    injury: bool = False              # R11
    legal_threat: bool = False        # R11
    replacement: str | None = None    # R3: None until offered, then "declined" or "out_of_stock"
    recent_returns: int = 0           # R11: the customer's returns in the policy's window


@dataclass(frozen=True)
class Payout:
    line_id: str
    cents: int


@dataclass(frozen=True)
class Decision:
    # ask_identification | hand_off | decline | offer_replacement | offer_credit_or_exchange | refund | credit
    action: str
    status: str  # the help desk status: waiting_on_customer | with_person | solved
    rules: tuple[str, ...]
    reason: str
    policy_version: str
    payouts: tuple[Payout, ...] = ()
    shipping_refund_cents: int = 0
    free_label: bool = False
    needs_approval: bool = False

    @property
    def total_cents(self) -> int:
        return sum(payout.cents for payout in self.payouts) + self.shipping_refund_cents


def round_half_up(numerator: int, denominator: int) -> int:
    """numerator / denominator rounded to a whole cent, halves up. Inputs are never negative."""
    return (2 * numerator + denominator) // (2 * denominator)


def days_since_delivery(order: Order, ticket: Ticket) -> int:
    """The day of delivery is day 0, so day 30 is inside a 30-day window."""
    return (ticket.ticket_date - order.delivered_on).days


def refund_window_days(order: Order, policy: Policy) -> int:
    if policy.holiday_refund_window_days is not None:
        start = date(order.delivered_on.year, *policy.holiday_delivered_from)
        end = date(order.delivered_on.year, *policy.holiday_delivered_to)
        if start <= order.delivered_on <= end:
            return policy.holiday_refund_window_days
    return policy.refund_window_days


def item_value(line: Line, item: ReturnedItem, policy: Policy, rules: list[str]) -> int:
    """What one returned item is worth before return-level fees: R12, then R7."""
    value = line.paid_cents
    if item.part is not None:
        part = next(p for p in line.kit_parts if p.name == item.part)
        value = round_half_up(line.paid_cents * part.list_price_cents,
                              sum(p.list_price_cents for p in line.kit_parts))
        rules.append("R12")
    if item.missing_parts:
        value -= round_half_up(value * policy.incomplete_deduction_pct, 100)
        rules.append("R7")
    return value


def decide(ticket: Ticket, order: Order | None, policy: Policy) -> Decision:
    make = partial(Decision, policy_version=policy.version)

    def hand_off(reason: str, rule: str = "R11") -> Decision:
        return make("hand_off", "with_person", (rule,), reason)

    # Safety before anything else, even before the order is known: a person must see it.
    if ticket.injury:
        return hand_off("injury or safety incident")
    if ticket.legal_threat:
        return hand_off("legal threat")
    if not ticket.identified or order is None:
        return make("ask_identification", "waiting_on_customer", ("R9",), "no order number or matching email")
    if order.open_dispute:
        return hand_off("open payment dispute")
    if ticket.recent_returns > policy.max_recent_returns:
        return hand_off(f"{ticket.recent_returns} returns in the last {policy.recent_returns_window_days} days")

    lines_by_id = {line.line_id: line for line in order.lines}
    if not ticket.items or any(item.line_id not in lines_by_id for item in ticket.items):
        return hand_off("cannot tell which item is being returned", rule="uncovered")
    if any(item.part is not None and item.part not in {p.name for p in lines_by_id[item.line_id].kit_parts}
           for item in ticket.items):
        return hand_off("the returned part is not part of that kit", rule="uncovered")
    if ticket.reason not in KNOWN_REASONS:
        return hand_off("the reason for the return is unclear", rule="uncovered")

    day = days_since_delivery(order, ticket)
    if day < 0:
        return hand_off("the ticket is dated before the delivery", rule="uncovered")
    defect = ticket.reason in DEFECT_REASONS
    returned = [(lines_by_id[item.line_id], item) for item in ticket.items]

    if any(line.final_sale for line, _ in returned) and not defect:
        if ticket.reason == "wrong_item":
            return hand_off("a final-sale item sent in error", rule="uncovered")
        return make("decline", "solved", ("R4",), "final-sale items cannot be returned unless defective")

    rules: list[str] = []
    if defect:
        if day > policy.defect_cover_days:
            return make("decline", "solved", ("R3",), "defects are covered for 1 year from delivery")
        if ticket.replacement is None:
            return make("offer_replacement", "solved", ("R3", "R5"), "defective: a replacement is offered first",
                        free_label=True)
        rules += ["R3", "R5"]
        kind = "refund"
    else:
        window = refund_window_days(order, policy)
        if day <= window:
            kind = "refund"
            rules.append("R1")
        elif day <= policy.late_return_last_day:
            kind = "late"
            rules.append("R2")
        else:
            return make("decline", "solved", ("R2",), f"day {day} is after day {policy.late_return_last_day}")
        if not ticket.unused and ticket.reason != "wrong_item":
            return make("decline", "solved", (rules[0],), "only unused items in original condition can be returned")
        if ticket.reason == "wrong_item" and kind == "late":
            return hand_off("an item sent in error, reported late", rule="uncovered")
        rules.append("R5")

    our_error = defect or ticket.reason == "wrong_item"
    values = {line.line_id: item_value(line, item, policy, rules) for line, item in returned}

    # R6 first: what can come back is capped at what is left on the line. The label fee is then
    # taken from that, so it is never lost inside the cap (see DEFAULTS["cap_before_label"]).
    for line_id, value in values.items():
        remaining = lines_by_id[line_id].remaining_cents
        if value > remaining:
            values[line_id] = remaining
            if "R6" not in rules:
                rules.append("R6")

    if not our_error:
        # R5: one label fee per return, taken from the line with the most money.
        fee_line = max(values, key=lambda line_id: values[line_id])
        values[fee_line] -= policy.label_fee_cents

    payouts = []
    for line_id, value in values.items():
        capped = max(value, 0)
        if kind == "late" and policy.late_credit_bonus_pct:
            # The holiday bonus is added after the cap: the brief's own example offers
            # $167.20 on boots that cost $160 (see DEFAULTS["bonus_after_cap"]).
            capped += round_half_up(capped * policy.late_credit_bonus_pct, 100)
        payouts.append(Payout(line_id, capped))
    shipping = order.shipping_cents - order.shipping_refunded_cents if our_error else 0

    total = sum(payout.cents for payout in payouts) + shipping
    if total <= 0:
        return hand_off("nothing is left to refund on these items", rule="uncovered")

    if order.gift:
        action, status, reason = "credit", "solved", "a gift recipient gets store credit only"
        rules.insert(0, "R8")
    elif kind == "late":
        action, status, reason = "offer_credit_or_exchange", "waiting_on_customer", f"day {day}: store credit or an exchange"
    else:
        action, status, reason = "refund", "solved", f"day {day}: refund to the original payment method"

    # R10 applies to money that moves now. An offer moves nothing until the customer chooses.
    needs_approval = action in ("refund", "credit") and total > policy.approval_limit_cents
    if needs_approval:
        rules.append("R10")

    return make(action, status, tuple(dict.fromkeys(rules)), reason, payouts=tuple(payouts),
                shipping_refund_cents=shipping, free_label=our_error, needs_approval=needs_approval)
