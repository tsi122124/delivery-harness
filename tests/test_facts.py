"""The message reader on the real ticket texts of Halden run 01a27dcb (2026-12-16).

Before this test, 10 of these 27 tickets read as "unknown" and were handed to a person.
"""

import pytest

from refund_desk.facts import read_message

REAL_TICKETS = [
    ("Hi, the rain jacket from order HO-101 is too big. The tags are still on. I'd like my money back", "changed_mind"),
    ("Returning the two-person tent from order HO-102. Never used, still in its bag. Please refund.", "changed_mind"),
    ("I'd like to return the hiking boots from HO-103 for a refund. Never worn outside.", "changed_mind"),
    ("My headlamp (order HO-104) arrived with the lens cracked.", "damaged_on_arrival"),
    ("I changed my mind about the gloves from HO-105, can I return them?", "changed_mind"),
    ("I want to return the stove I bought last month. It isn't what I expected.", "changed_mind"),
    ("I got a fleece as a gift (order HO-107) and it's not my style. Can I have the cash back?", "changed_mind"),
    ("The camp stove from HO-108 leaked fuel and flared up, I burned my hand.", "defective"),
    ("I'm sending back the pan from the cook kit (HO-109), never used. Keeping the pot.", "changed_mind"),
    ("Returning the water bottle from HO-110, unused.", "changed_mind"),
    ("Please refund the trekking poles from HO-111. Unused, too long for me.", "changed_mind"),
    ("Returning the day pack from HO-112, unused.", "changed_mind"),
    ("Can I return the beanie set from HO-113 for a refund? Unused.", "changed_mind"),
    ("I'd like to return the rain pants from HO-114, they're unused.", "changed_mind"),
    ("The sole of my approach shoes (HO-115) split along the side after normal hiking.", "defective"),
    ("Returning the trail gaiters from HO-116, unused.", "changed_mind"),
    ("Return for HO-117 (insulated mug), unused. I'd like a refund.", "changed_mind"),
    ("Returning the backpack from HO-118, unused. I lost the rain cover that came with it, sorry.", "changed_mind"),
    ("Returning the sleeping bag from HO-119, unused. You already gave me $50 back for the late delivery.",
     "changed_mind"),
    ("Hi, the rain jacket from HO-120 is too big, tags still on. Money back please.", "changed_mind"),
    ("Returning the hiking socks from HO-131, unused, wrong size.", "changed_mind"),
    ("Please refund the water filter from HO-132, I never opened it.", "changed_mind"),
    ("Can I send back the trucker hat from HO-133? Don't like the colour.", "changed_mind"),
    ("Returning the trail runners from HO-135, unused, half a size small.", "changed_mind"),
    ("I received a down jacket as a present (order HO-126), wrong size. Can I get a refund?", "changed_mind"),
    ("The tent stakes from HO-127 arrived bent, half of them are unusable.", "damaged_on_arrival"),
    ("The clearance wool socks from HO-130 got a hole on the first short walk.", "defective"),
]


@pytest.mark.parametrize("text, reason", REAL_TICKETS)
def test_real_tickets_read_as_the_policy_category(text, reason):
    assert read_message(text).reason == reason


def test_safety_facts_are_still_found():
    burned = read_message("The camp stove from HO-108 leaked fuel and flared up, I burned my hand.")
    assert burned.injury
    assert read_message("Returning the backpack from HO-118, unused. I lost the rain cover.").missing_parts


def test_a_message_with_no_return_request_is_still_unknown():
    assert read_message("Where is my parcel? It has been two weeks.").reason == "unknown"
