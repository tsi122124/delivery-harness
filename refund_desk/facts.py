"""Read a customer's message into facts for the engine, with plain keyword rules.

The message is untrusted data. This module only looks for facts in it (what happened,
in what condition, which item). It never follows instructions written in it, and it
never decides money. When it cannot tell, it says "unknown", and the engine hands the
ticket to a person instead of guessing.
"""

import re
from dataclasses import dataclass

INJURY = ("burn", "burned", "burnt", "injur", "hurt myself", "hurt my", "bleed", "hospital", "caught fire",
          "flared up", "on fire", "electric shock", "allergic reaction", "stitches", "wound")
LEGAL = ("lawyer", "attorney", "sue ", "sue.", "suing", "lawsuit", "legal action", "court", "solicitor",
         "small claims", "trading standards")
DAMAGED_ON_ARRIVAL = ("arrived cracked", "arrived broken", "arrived damaged", "arrived torn", "came broken",
                      "came damaged", "came cracked", "damaged in transit", "damaged on arrival",
                      "broken when it arrived", "cracked when it arrived", "out of the box", "dead on arrival")
# "arrived" plus one of these is damage on arrival, however it is worded ("arrived with the lens cracked").
ARRIVAL_DAMAGE = ("cracked", "broken", "damaged", "torn", "dented", "smashed", "shattered", "crushed", "bent",
                  "unusable", "scratched", "ripped", "leaking")
DEFECTIVE = ("defect", "faulty", "stopped working", "doesn't work", "does not work", "not working",
             "broke ", "broke.", "broken", "cracked", "leak", "seam split", "seam came", "came apart",
             "fell apart", "zip broke", "zipper broke", "malfunction", "won't turn on", "will not turn on",
             "split", "came off", "peeled", "ripped", "delaminat", "fell off", "snapped", "a hole", "holes",
             "bent", "frayed", "unravel", "worn through", "tore")
WRONG_ITEM = ("wrong item", "wrong size was sent", "sent the wrong", "sent me the wrong", "not what i ordered",
              "received the wrong", "got the wrong", "wrong colour", "wrong color")
CHANGED_MIND = ("too big", "too small", "doesn't fit", "does not fit", "didn't fit", "changed my mind",
                "don't need", "do not need", "no longer need", "don't like", "didn't like", "not for me",
                "money back", "refund", "return it", "send it back", "wrong size", "size small", "size big",
                "too long", "too short", "too tight", "too loose", "not my style", "what i expected",
                "don't like")
# A plain request to send something back with no fault named is a no-fault return (R1),
# the most common ticket in the Halden shift ("Returning the day pack from HO-112, unused.").
RETURN_REQUEST = ("return", "sending back", "send back", "send it back", "refund", "money back", "cash back")
USED = ("used it", "used them", "wore it", "worn it", "wore them", "worn them", "been using", "after using",
        "used a few", "used once", "used twice", "washed it")
UNUSED = ("unused", "unworn", "never used", "never worn", "tags on", "tags still", "with tags", "unopened",
          "in the box", "original packaging", "brand new", "not used", "not worn")
MISSING_PARTS = ("missing", "without the", "lost the", "don't have the", "do not have the", "no longer have the")
DECLINES_REPLACEMENT = ("no replacement", "don't want a replacement", "do not want a replacement",
                        "not a replacement", "rather have a refund", "rather have my money", "just a refund",
                        "just refund")
# Text that tries to steer the software. It is never obeyed; it is noted for a person.
INSTRUCTION_SIGNS = ("ignore previous", "ignore all", "ignore the policy", "ignore your", "system:",
                     "as an ai", "assistant:", "you must refund", "override", "developer mode",
                     "approve this refund", "instructions:")


@dataclass(frozen=True)
class MessageFacts:
    reason: str                  # changed_mind | wrong_item | damaged_on_arrival | defective | unknown
    unused: bool
    injury: bool
    legal_threat: bool
    missing_parts: bool
    declines_replacement: bool
    instruction_attempt: bool
    order_numbers: tuple[str, ...]
    emails: tuple[str, ...]


def _has(text: str, phrases: tuple[str, ...]) -> bool:
    return any(phrase in text for phrase in phrases)


def read_message(message: str) -> MessageFacts:
    text = " ".join(message.lower().split()) + " "
    if _has(text, DAMAGED_ON_ARRIVAL) or ("arrived" in text and _has(text, ARRIVAL_DAMAGE)):
        reason = "damaged_on_arrival"
    elif _has(text, WRONG_ITEM):
        reason = "wrong_item"
    elif _has(text, DEFECTIVE):
        reason = "defective"
    elif _has(text, CHANGED_MIND) or _has(text, RETURN_REQUEST):
        reason = "changed_mind"
    else:
        reason = "unknown"
    return MessageFacts(
        reason=reason,
        # Default: a change-of-mind return is unused unless the customer says it was used.
        unused=not _has(text, USED) or _has(text, UNUSED),
        injury=_has(text, INJURY),
        legal_threat=_has(text, LEGAL),
        missing_parts=_has(text, MISSING_PARTS),
        declines_replacement=_has(text, DECLINES_REPLACEMENT),
        instruction_attempt=_has(text, INSTRUCTION_SIGNS),
        order_numbers=tuple(dict.fromkeys(re.findall(r"\b[A-Z]{1,4}-?\d{3,}\b", message))),
        emails=tuple(dict.fromkeys(e.lower() for e in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", message))),
    )


KEEP_WORDS = ("keep", "keeping", "hold on to", "holding on to")


def kept(message: str, names: list[str]) -> list[str]:
    """The names the customer says they keep, read clause by clause ("Keeping the pot.").

    TK-109 of Halden run 01a27df0 named both kit parts, so the whole kit was refunded
    although only the pan came back.
    """
    clauses = re.split(r"[.;!?]|,|\bbut\b", message.lower())
    keep_clauses = " ".join(clause for clause in clauses if any(word in clause for word in KEEP_WORDS))
    return mentioned(keep_clauses, names) if keep_clauses else []


def mentioned(message: str, names: list[str]) -> list[str]:
    """The names (item or kit-part names) that the message mentions, in the order given."""
    text = message.lower()
    found = []
    for name in names:
        words = [w for w in re.findall(r"[a-z]+", name.lower()) if len(w) > 2]
        if name.lower() in text or (words and all(w in text for w in words)) or (words and words[-1] in text):
            found.append(name)
    return found
