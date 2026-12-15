"""The order pipeline: what the harness does in the background after submit_order.

new_product: discover -> mold -> gate -> deploy v1 -> mark_build_complete -> live
change:      mold v(n+1) -> gate -> start beside the live version -> swap pointer -> report_change_live

Every stage writes a ledger row and moves the order's state, which order_status reports.
"""

import asyncio
import json
import logging
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from harness.config import ROOT
from harness.mcp_util import ToolCallError
from harness.store import Store
from harness.world import World, connect, is_real_world

log = logging.getLogger("pipeline")

PRODUCTS_DIR = ROOT / "workdir" / "products"
QUESTIONS_DIR = Path(__file__).resolve().parent / "questions"
QUESTION_BUDGET = 60
FIRST_VERSION = "1.0.0"
LIVE_WAIT_S = 300.0
LIVE_POLL_S = 2.0


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()


def next_version(current: str) -> str:
    """A change order bumps the minor version: 1.0.0 -> 1.1.0 -> 1.2.0."""
    major, minor, _patch = (int(part) for part in current.split("."))
    return f"{major}.{minor + 1}.0"


def plan_questions(product_id: str, people: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """The questions to ask, as (persona_id, question) pairs, within the budget.

    A product's own question file comes first. Then each person's suggested
    questions from view, then the generic fallback for anyone not covered.
    """
    planned: list[tuple[str, str]] = []
    product_file = QUESTIONS_DIR / f"{product_id}.json"
    if product_file.exists():
        for persona_id, questions in json.loads(product_file.read_text(encoding="utf-8")).items():
            planned += [(persona_id, q) for q in questions]
    generic = json.loads((QUESTIONS_DIR / "default.json").read_text(encoding="utf-8"))
    asked_people = {persona_id for persona_id, _ in planned}
    for person in people:
        persona_id = person["id"]
        planned += [(persona_id, q) for q in person.get("suggested_questions", [])]
        if persona_id not in asked_people:
            planned += [(persona_id, q) for q in generic]

    unique = list(dict.fromkeys(planned))  # drops repeats, keeps the first-asked order
    return [(persona_id, q[:500]) for persona_id, q in unique][:QUESTION_BUDGET]


class Pipeline:
    def __init__(self, store: Store) -> None:
        self.store = store
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def start(self, order_id: str) -> None:
        """Run an order's pipeline once. A repeated submit_order never starts a second run."""
        if order_id in self._tasks:
            return
        order = self.store.get_order(order_id)
        if order is None or order["state"] != "queued":
            return
        self._tasks[order_id] = asyncio.create_task(self._run(order_id))

    @contextmanager
    def _stage(self, order: dict[str, Any], state: str, stage: str, note: str):
        """Move the order into a stage and write one ledger row for it, however it ends."""
        self.store.update_order(order["order_id"], state=state, stage=stage, note=note)
        started = time.monotonic()
        outcome = "failed"
        try:
            yield
            outcome = "passed"
        finally:
            self.store.add_ledger_row(product_id=order["product_id"], order_id=order["order_id"], stage=stage,
                                      seconds=time.monotonic() - started, outcome=outcome, note=note)

    async def _run(self, order_id: str) -> None:
        order = self.store.get_order(order_id)
        world = order["args"].get("world") or {}
        if not is_real_world(world):
            log.info("order %s has no real world (contract check), nothing to build", order_id)
            return
        try:
            async with connect(world) as client:
                if order["kind"] == "new_product":
                    await self._build_new(order, client)
                else:
                    await self._ship_change(order, client)
        except Exception as error:
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", stage="error", note=f"{type(error).__name__}: {error}"[:500])

    async def _build_new(self, order: dict[str, Any], world: World) -> None:
        product_dir = PRODUCTS_DIR / order["product_id"]
        product_dir.mkdir(parents=True, exist_ok=True)

        with self._stage(order, "discovering", "discover", "Reading the brief and asking the client's people"):
            view = await world.call("view")
            (product_dir / "view.json").write_text(json.dumps(view, indent=2), encoding="utf-8")
            conversation = await self._discover(order, world, view, product_dir)

        with self._stage(order, "building", "mold", "Writing mold v1 from the order and the answers"):
            self._write_mold(order, product_dir, FIRST_VERSION, conversation)

        with self._stage(order, "testing", "gate", "Running the checks before release"):
            await self._run_gate()

        with self._stage(order, "deploying", "deploy", f"Pointing live traffic at version {FIRST_VERSION}"):
            self.store.set_live(order["product_id"], FIRST_VERSION, policy="v1", order_id=order["order_id"])
            release = {
                "product_id": order["product_id"],
                "version": FIRST_VERSION,
                "repo_url": git("remote", "get-url", "origin"),
                "commit_sha": git("rev-parse", "HEAD"),
                "notes": f"Version {FIRST_VERSION}, from mold-{FIRST_VERSION}.json",
            }
            await world.call("mark_build_complete", order_id=order["order_id"], release=release)

        self.store.update_order(order["order_id"], state="live", stage="live",
                                note=f"Version {FIRST_VERSION} is live", release=FIRST_VERSION)

    async def _wait_for_live(self, product_id: str) -> dict[str, Any]:
        """A change can arrive while the first version is still being built. Wait for it, within a limit."""
        give_up_at = time.monotonic() + LIVE_WAIT_S
        while (live := self.store.get_live(product_id)) is None:
            if time.monotonic() >= give_up_at:
                raise RuntimeError(f"change order for {product_id}, which never got a live version")
            await asyncio.sleep(LIVE_POLL_S)
        return live

    async def _ship_change(self, order: dict[str, Any], world: World) -> None:
        live = await self._wait_for_live(order["product_id"])
        version = next_version(live["version"])
        policy = f"v{int(live['policy'].lstrip('v')) + 1}"
        product_dir = PRODUCTS_DIR / order["product_id"]

        with self._stage(order, "building", "mold", f"Writing mold for version {version} from the change order"):
            self._write_mold(order, product_dir, version, conversation=[])

        with self._stage(order, "testing", "gate", f"Running the checks on version {version}"):
            await self._run_gate()

        with self._stage(order, "deploying", "switch", f"Switching live traffic from {live['version']} to {version}"):
            self.store.set_live(order["product_id"], version, policy=policy, order_id=order["order_id"])
            await world.call("report_change_live", order_id=order["order_id"], version=version,
                             commit_sha=git("rev-parse", "HEAD"))

        self.store.update_order(order["order_id"], state="live", stage="live",
                                note=f"Version {version} is live", release=version)

    async def _discover(self, order: dict[str, Any], world: World, view: dict[str, Any], product_dir: Path) -> list[dict[str, str]]:
        """Ask the planned questions and keep every answer with who gave it."""
        conversation: list[dict[str, str]] = []
        log_file = product_dir / "conversations.jsonl"
        for persona_id, question in plan_questions(order["product_id"], view.get("people", [])):
            try:
                answer = json.dumps(await world.call("ask_person", persona_id=persona_id, question=question))
            except ToolCallError as error:
                # One unanswered question must not stop the build. It is kept, marked, and the mold
                # falls back to a default for anything it would have covered.
                log.warning("ask_person %s failed: %s", persona_id, error)
                answer = f"NO ANSWER: {error}"
            entry = {"persona_id": persona_id, "question": question, "answer": answer}
            conversation.append(entry)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        return conversation

    def _write_mold(self, order: dict[str, Any], product_dir: Path, version: str, conversation: list[dict[str, str]]) -> None:
        args = order["args"]
        mold = {
            "product_id": order["product_id"],
            "version": version,
            "order_id": order["order_id"],
            "kind": order["kind"],
            "client_name": args.get("client_name"),
            "request_text": args.get("request_text"),
            "virtual_now": args.get("virtual_now"),
            "answers": conversation,
        }
        product_dir.mkdir(parents=True, exist_ok=True)
        (product_dir / f"mold-{version}.json").write_text(json.dumps(mold, indent=2), encoding="utf-8")

    async def _run_gate(self) -> None:
        """Release only if the test suite passes. Holdout checks join this gate later."""
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pytest", "-q", cwd=ROOT,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError("gate failed: " + output.decode(errors="replace")[-400:])
