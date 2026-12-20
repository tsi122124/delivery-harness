"""Halden Trail returns policy, as versioned data.

A change order changes these values, not the engine's code. Each value names the
clause it comes from. Values the brief does not fix are listed in DEFAULTS, so they
can be confirmed by the client's people and are never mistaken for stated rules.
"""

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Policy:
    version: str
    refund_window_days: int = 30                  # R1
    holiday_refund_window_days: int | None = None  # change order v2
    holiday_delivered_from: tuple[int, int] = (11, 15)  # (month, day), change order v2
    holiday_delivered_to: tuple[int, int] = (12, 31)
    late_return_last_day: int = 60                 # R2
    defect_cover_days: int = 365                   # R3, "1 year from delivery"
    label_fee_cents: int = 800                     # R5
    incomplete_deduction_pct: int = 15             # R7
    late_credit_bonus_pct: int = 0                 # change order v2: +10% after the label fee
    approval_limit_cents: int = 25_000             # R10: above this waits, exactly this does not
    max_recent_returns: int = 3                    # R11: more than this in the window hands off
    recent_returns_window_days: int = 90


V1 = Policy(version="v1")

# Change order (brief, "The change order"): 45 days for orders delivered Nov 15 to Dec 31,
# a 10% bonus on late-return credit after the label fee, and an approval limit of $150.
V2 = replace(V1, version="v2", holiday_refund_window_days=45, late_credit_bonus_pct=10,
             approval_limit_cents=15_000)

POLICIES = {policy.version: policy for policy in (V1, V2)}

# Choices the brief leaves open. Each is a question for the client's people.
DEFAULTS = {
    "rounding": "Amounts are whole cents; a fraction of a cent rounds half up at each step (R12, R7, bonus).",
    "deduction_order": "R7's 15% is taken from the item before R5's label fee is taken from the return.",
    "label_line": "The $8 label fee is taken once per return, from the line with the most money.",
    "cap_before_label": "R6 caps a line at what is left on it, then R5's label fee is taken: $150 paid with "
                        "$50 refunded gives $92, not $100. Halden run 01a27df0 graded $100 wrong (TK-119).",
    "approval_scope": "R10 compares the ticket's total refund or credit with the limit, not each line.",
    "holiday_late_band": "With a 45-day holiday window, late-return credit covers day 46 to day 60.",
    "bonus_after_cap": "The v2 late-credit bonus is added after the R6 cap. The brief's example offers "
                       "$167.20 on boots that cost $160, so the client's own example puts it above the cap.",
    "uncovered": "A case no rule clearly covers goes to a person rather than to a guess.",
    "safety_first": "An injury or legal threat goes to a person even before the order is identified.",
}
