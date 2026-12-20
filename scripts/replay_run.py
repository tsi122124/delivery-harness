"""Replay a recorded Halden run through the current refund desk and show every decision that changes.

The run's own records are the input: app-calls.jsonl holds what the world answered (tickets,
orders, return counts), and harness.db holds what each delivery was answered and which
version served it. Nothing is sent to Sim Hours: writes go to a recorder.

    python scripts/replay_run.py workdir/runs/<run_id>
"""

import asyncio
import json
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from harness.errors import ToolCallError  # noqa: E402
from harness.guard import Attribution, GuardedWorld  # noqa: E402
from harness.store import Store  # noqa: E402
from harness.guard import is_transient  # noqa: E402
from refund_desk.app import Desk, serve  # noqa: E402
from refund_desk.policy import V1, V2  # noqa: E402
from refund_desk.services import Services  # noqa: E402

READS = ("helpdesk_get_ticket", "payments_get_order", "helpdesk_customer_returns", "payments_find_orders")
MONEY = ("payments_refund", "payments_refund_line", "payments_credit", "payments_credit_line",
         "teamchat_request_approval", "payments_replacement")
AGAIN = "again-"
APPROVAL_ID = re.compile(r"\b(ap_\w+|replay-\d+)\b")


def read_key(tool: str, args: dict) -> str:
    return tool + json.dumps({k: v for k, v in sorted(args.items()) if k != "idempotency_key"})


class ReplayWorld:
    """Answers reads with what the real world answered; records writes and changes nothing."""

    def __init__(self, recorded_reads: dict[str, object], refusals: dict[str, str]):
        self.reads = recorded_reads
        self.refusals = refusals  # writes the real world refused, such as a replacement out of stock
        self.writes: list[tuple[str, dict]] = []

    async def call(self, tool: str, **args):
        if tool in READS:
            key = read_key(tool, args)
            if key not in self.reads:
                raise ToolCallError(json.dumps({"code": "not_recorded", "message": key}))
            return self.reads[key]
        self.writes.append((tool, args))
        if read_key(tool, args) in self.refusals:
            raise ToolCallError(self.refusals[read_key(tool, args)])
        return {"ok": True, "approval_id": f"replay-{len(self.writes)}"}


def recorded(run_dir: Path):
    reads, refusals, money_by_ticket = {}, {}, defaultdict(list)
    for line in (run_dir / "app-calls.jsonl").read_text("utf-8").splitlines():
        call = json.loads(line)
        result = call.get("result")
        if isinstance(result, dict) and "error" in result:
            if call["tool"] not in READS and not is_transient(Exception(result["error"])):
                refusals[read_key(call["tool"], call["args"])] = result["error"]
            continue
        if call["tool"] in READS:
            reads.setdefault(read_key(call["tool"], call["args"]), result)
        elif call["tool"] in MONEY:
            key = str(call["args"].get("idempotency_key", ""))
            ticket = call["args"].get("subject") or key.split(":")[0]
            entry = (call["tool"], call["args"].get("amount"))
            if entry not in money_by_ticket[ticket]:
                money_by_ticket[ticket].append(entry)
    return reads, refusals, money_by_ticket


def same_words(summary: str) -> str:
    """Approval ids differ between the run and the replay; the decision is what must match."""
    return APPROVAL_ID.sub("<approval>", summary)


def money_moved(world: ReplayWorld) -> list[tuple[str, object]]:
    moved = []
    for tool, args in world.writes:
        if tool in MONEY and read_key(tool, args) not in world.refusals and (tool, args.get("amount")) not in moved:
            moved.append((tool, args.get("amount")))
    return moved


def main(run_dir: Path) -> int:
    reads, refusals, money_before = recorded(run_dir)
    tool_list = json.loads(next((run_dir / "products").glob("*/tools.json")).read_text("utf-8"))
    tools = [tool["name"] for tool in tool_list]
    store_rows = Store(run_dir / "harness.db")._conn.execute("SELECT request_id, result FROM deliveries").fetchall()
    rows = {request_id: json.loads(result) for request_id, result in store_rows if result is not None}
    # First deliveries, then the same tickets delivered again two virtual days later.
    first = sorted(r for r in rows if r.startswith("TK-"))
    again = sorted(r for r in rows if r.startswith(AGAIN) and r[len(AGAIN):] in rows)
    changed = inconsistent = 0
    answers: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        for request_id in first + again:
            ticket_id = request_id.removeprefix(AGAIN)
            ticket = reads.get(read_key("helpdesk_get_ticket", {"ticket_id": ticket_id}))
            if not ticket:
                continue
            before = rows[request_id]
            policy = V1 if before.get("served_by_version") == "1.0.0" else V2
            world = ReplayWorld(reads, refusals)
            # One store per ticket, shared by its first and its repeated delivery, as in the live harness.
            # The same guard as live traffic: schema checks, repeat-safe writes, attribution.
            who = Attribution(request_id, before.get("served_by_version", ""), ticket_id)
            calls_log = Path(scratch) / "world-calls.jsonl"
            guarded = GuardedWorld(world, tool_list, calls_log, who, time.monotonic() + 60)
            desk = Desk(Store(Path(scratch) / f"{ticket_id}.db"), Services(guarded, tools, Path(scratch) / "calls.jsonl"),
                        policy, deadline_s=60)
            after = asyncio.run(serve(desk, "ticket.created", {"ticket_id": ticket_id},
                                      ticket["ticket"]["created_at"]))
            money_after = money_moved(world)
            if request_id in again:
                first_answer = answers.get(ticket_id)
                if first_answer is None or after["summary"] != first_answer["summary"] or money_after:
                    inconsistent += 1
                    print(f"{request_id} answered differently from {ticket_id}, or moved money again\n"
                          f"  first: {first_answer and first_answer['summary'][:110]}\n"
                          f"  again: {after['summary'][:110]}  money {money_after}")
                continue
            answers[ticket_id] = after
            # The money this delivery moves (or asks approval for) must be money the run moved for
            # the ticket; an approved refund itself pays later, in an approval.decided delivery.
            same = (same_words(before["summary"]) == same_words(after["summary"])
                    and set(money_after) <= set(money_before.get(request_id, [])))
            if not same:
                changed += 1
                print(f"{request_id} [{policy.version}]\n  before: {before['status']} {before['summary'][:110]}"
                      f"  money {money_before.get(request_id, [])}\n  after:  {after['status']} "
                      f"{after['summary'][:110]}  money {money_after}")
    print(f"\n{changed} decision(s) changed; {len(again)} repeated deliveries, {inconsistent} inconsistent")
    return 0

if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
