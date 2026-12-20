"""Rebuild a client's app with the harness's own builder, offline, from a saved run's world.

The world is replayed from the files a real run saved in its product folder (view.json,
tools.json, policy pages, conversations.jsonl): ask_person returns the answer the person gave
to the same question in that run, or says there is no recorded answer. The builder and the
examiner call their real models through the gateway, so the cost and the gate are real. Sim
Hours and GitHub are not touched: the product repo stays local.

    python -m scripts.replay_build workdir/runs/<run_id>/products/<product> --label replay-1

It prints what was built, whether the gate accepted it, the model calls and their cost.
"""

import argparse
import asyncio
import json
import logging
import shutil
import time
from pathlib import Path

from harness import contract, models
from harness.builder import Builder
from harness.config import ROOT
from harness.pipeline import Pipeline
from harness.store import Store


class ReplayWorld:
    """A client's world as one real run saw it."""

    def __init__(self, saved: Path) -> None:
        self.view = json.loads((saved / "view.json").read_text(encoding="utf-8"))
        self.view["scenario"] = {**self.view.get("scenario", {}), "id": "replay"}  # no hand-written app for it
        self.tool_list = json.loads((saved / "tools.json").read_text(encoding="utf-8"))
        self.policies = {path.stem.removeprefix("policy-"): json.loads(path.read_text(encoding="utf-8"))
                         for path in saved.glob("policy-*.json") if path.name != "policy-list.json"}
        self.answers = {}
        for line in (saved / "conversations.jsonl").read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            self.answers[(entry["persona_id"], entry["question"])] = entry["answer"]
        self.calls = []

    async def tools(self):
        return self.tool_list

    async def call(self, tool, **args):
        self.calls.append((tool, args))
        if tool == "view":
            return self.view
        if tool == "policy_list":
            return {"pages": [{"page_id": page_id} for page_id in self.policies]}
        if tool == "policy_read":
            return self.policies[args["page_id"]]
        if tool == "ask_person":
            recorded = self.answers.get((args["persona_id"], args["question"]))
            if recorded is not None:
                return recorded
            # A follow-up the recorded run did not ask gets everything this person said in that
            # run, so the builder still works from the client's real answers.
            said = [answer for (person, _), answer in self.answers.items() if person == args["persona_id"]]
            return {"answer": "(replay: not asked in the recorded run; everything this person said there) "
                              + " | ".join(said)[:6000]}
        return {"ok": True, "replayed": tool}


async def replay(saved: Path, label: str) -> dict:
    work = ROOT / "workdir" / "replays" / label
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    store = Store(work / "harness.db")
    world = ReplayWorld(saved)
    contract.submit_order(store, {"order_id": f"{label}-order", "run_id": label, "kind": "new_product",
                                  "product_id": "replay-client", "client_name": "Replay client",
                                  "request_text": world.view.get("scenario", {}).get("instruction_md", ""),
                                  "world": {"mcp_url": "https://replay.invalid/mcp"}})
    gateway = models.Gateway()
    spent_before = gateway.spent_usd(label)
    line = Pipeline(store, products_dir=work / "products", builder=Builder(gateway))
    started = time.monotonic()
    try:
        await line._build_new(store.get_order(f"{label}-order"), world)
        outcome = "live"
    except Exception as error:  # the replay reports how the build ended, whatever it was
        outcome = f"{type(error).__name__}: {error}"
    await asyncio.gather(*line._builder_tasks, return_exceptions=True)
    ledger = store.ledger_rows("replay-client")
    return {"outcome": outcome, "seconds": round(time.monotonic() - started, 1),
            "live": store.get_live("replay-client"),
            "ledger": [{key: row[key] for key in ("stage", "outcome", "harness", "model", "cost_usd", "note")}
                       for row in ledger],
            "builder_cost_usd": round(gateway.spent_usd(label) - spent_before, 9),
            "factory_calls": [tool for tool, _ in world.calls if tool in ("mark_build_complete", "report_change_live")],
            "product_dir": str(work / "products" / "replay-client")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("saved", type=Path, help="a product folder from a real run")
    parser.add_argument("--label", default="replay-1", help="names the replay's folder and tags its model calls")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(json.dumps(asyncio.run(replay(args.saved, args.label)), indent=2, default=str))


if __name__ == "__main__":
    main()
