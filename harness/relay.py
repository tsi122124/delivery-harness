"""Relay worker: connects out to Sim Hours and serves the contract through its inbox.

Loop: endpoint_inbox_next (long-poll) -> endpoint_inbox_ack -> handle -> endpoint_reply.
Each item is handled in its own task, so one slow delivery never blocks the next.

Run: python -m harness.relay
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.client.session import ClientSession

from harness import contract
from harness.builder import Builder
from harness.config import LOG_DIR, RUNS_DIR, load_env
from harness.contract import ContractError
from harness.forge import Forge
from harness.mcp_util import open_session, tool_output
from harness.pipeline import Pipeline
from harness.runtime import app_server, run_app
from harness.store import Store

POLL_WAIT_S = 20
DEFAULT_DEADLINE_S = 60.0
REPLY_MARGIN_S = 2.0
RECONNECT_DELAY_S = 5.0
REPLY_GRACE_S = 5.0  # keep trying a reply a little past its deadline: late beats never
SECRET_FIELDS = {"token", "secret", "authorization", "relay_key", "key"}
SECRET_SUFFIXES = ("_token", "_secret")
NO_RUN = "no-run"  # Check contract calls carry no run_id
RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9-]{1,64}")

log = logging.getLogger("relay")


def redact(value: Any) -> Any:
    """Copy a payload with every secret field masked, so logs never hold tokens or secrets."""
    if isinstance(value, dict):
        return {
            k: "***" if k.lower() in SECRET_FIELDS or k.lower().endswith(SECRET_SUFFIXES) else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def seconds_left(deadline: Any) -> float:
    """Turn an item's deadline (unix seconds or ISO time) into seconds from now."""
    now = datetime.now(timezone.utc)
    try:
        if isinstance(deadline, (int, float)):
            target = datetime.fromtimestamp(deadline, timezone.utc)
        else:
            target = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return DEFAULT_DEADLINE_S
    return max((target - now).total_seconds(), 0.0)


@dataclass
class Run:
    """Everything that belongs to one Sim Hours run, kept apart from every other run."""

    store: Store
    pipeline: Pipeline
    run_dir: Path


class RelayWorker:
    def __init__(self, url: str, key: str) -> None:
        self.url = url
        self.key = key
        self.in_flight: set[str] = set()
        self.runs: dict[str, Run] = {}
        self.session: ClientSession | None = None
        self.handlers: set[asyncio.Task[None]] = set()
        LOG_DIR.mkdir(exist_ok=True)
        self.event_log = LOG_DIR / "relay.jsonl"

    def record(self, event: str, **fields: Any) -> None:
        entry = {"at": datetime.now(timezone.utc).isoformat(), "event": event, **redact(fields)}
        with self.event_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def for_run(self, run_id: str | None) -> Run:
        """The store, pipeline and folder of one run, under workdir/runs/<run_id>."""
        key = run_id or NO_RUN
        if not RUN_ID_PATTERN.fullmatch(key):
            # The run id becomes a folder name, so anything but letters, digits and dashes is refused.
            raise ContractError("invalid_args", "run_id has unexpected characters")
        if key not in self.runs:
            run_dir = RUNS_DIR / key
            run_dir.mkdir(parents=True, exist_ok=True)
            store = Store(run_dir / "harness.db")
            pipeline = Pipeline(store, products_dir=run_dir / "products", github=Forge.from_env(), builder=Builder(records=(RUNS_DIR, LOG_DIR / "relay.jsonl")))
            self.runs[key] = Run(store, pipeline, run_dir)
        return self.runs[key]

    async def call_contract_tool(self, run_id: str | None, tool: str, args: dict[str, Any],
                                 deadline_s: float) -> dict[str, Any]:
        if tool == "describe":
            return contract.describe(args)
        run = self.for_run(run_id)
        if tool == "submit_order":
            output = contract.submit_order(run.store, args)
            # Answer first (10 s limit), then build in the background.
            run.pipeline.start(args["order_id"])
            return output
        if tool == "order_status":
            return contract.order_status(run.store, args)
        if tool == "deliver":
            return await contract.deliver(run.store, args, deadline_s, app_server(run.store, run.run_dir))
        raise ContractError("unknown_tool", f"this harness has no tool {tool}")

    async def handle_webhook(self, item: dict[str, Any], deadline_s: float) -> dict[str, Any]:
        """An event for the app (approval.decided, refund.settled), served by the live version."""
        run = self.for_run(item.get("run_id"))
        envelope = item.get("args") or item.get("body") or {}
        envelope = envelope.get("body", envelope) if isinstance(envelope, dict) else {}
        live = run.store.live_products()
        if len(live) != 1:
            return {"status": "rejected", "summary": f"{len(live)} live products, cannot tell which app this is for"}
        request_id = str(item.get("webhook_id") or item.get("message_id") or "")
        return await run_app(run.store, run.run_dir, live[0], str(envelope.get("type", "")), envelope, "", deadline_s,
                             request_id=request_id)

    async def answer(self, item: dict[str, Any]) -> dict[str, Any]:
        """Work out the reply for one inbox item: {"output": ...} or {"error": ...}."""
        kind = item.get("kind")
        deadline_s = max(seconds_left(item.get("deadline")) - REPLY_MARGIN_S, 1.0)
        try:
            if kind in ("call", "health"):
                output = await self.call_contract_tool(item.get("run_id"), item.get("tool", ""),
                                                       item.get("args") or {}, deadline_s)
                return {"output": output}
            if kind == "webhook":
                return {"output": await self.handle_webhook(item, deadline_s)}
            if kind == "probe":
                live = self.for_run(item.get("run_id")).store.live_products()
                if not live:
                    return {"output": {"status": 503, "body": {"error": "no app version is deployed yet"}}}
                return {"output": {"status": 200, "body": {"live": {p["product_id"]: p["version"] for p in live}}}}
            raise ContractError("unknown_kind", f"unknown inbox item kind {kind}")
        except ContractError as error:
            return {"error": {"code": error.code, "message": error.message}}

    async def handle(self, item: dict[str, Any]) -> None:
        """Answer one item. It runs outside any one connection, so a relay drop mid-way
        does not cancel it: the reply goes out on whichever connection is live."""
        message_id = item["message_id"]
        try:
            reply = await self.answer(item)
        except Exception as error:  # last line of defence: every item must get an answer
            log.exception("handler crashed on %s", message_id)
            reply = {"error": {"code": "internal_error", "message": type(error).__name__}}
        try:
            await self.send_reply(message_id, reply, seconds_left(item.get("deadline")) + REPLY_GRACE_S)
        finally:
            self.in_flight.discard(message_id)

    async def send_reply(self, message_id: str, reply: dict[str, Any], within_s: float) -> None:
        give_up_at = asyncio.get_running_loop().time() + max(within_s, REPLY_GRACE_S)
        while True:
            session = self.session
            if session is not None:
                try:
                    status = tool_output(await session.call_tool("endpoint_reply", {"message_id": message_id, **reply}))
                    self.record("replied", message_id=message_id, reply=reply, relay_status=status)
                    return
                except Exception as error:
                    # Logged, not raised: one failed reply must not stop the others.
                    log.warning("reply to %s failed, will retry: %r", message_id, error)
                    self.record("reply_retry", message_id=message_id, error=repr(error))
            if asyncio.get_running_loop().time() >= give_up_at:
                self.record("reply_failed", message_id=message_id)
                return
            await asyncio.sleep(1.0)

    async def serve(self, session: ClientSession) -> None:
        self.session = session
        while True:
            item = tool_output(await session.call_tool("endpoint_inbox_next", {"wait_s": POLL_WAIT_S})).get("item")
            if not item:
                continue
            message_id = item["message_id"]
            self.record("received", item=item)
            if message_id in self.in_flight:
                continue  # already being handled; the relay sent it again
            self.in_flight.add(message_id)
            await session.call_tool("endpoint_inbox_ack", {"message_id": message_id})
            task = asyncio.create_task(self.handle(item))
            self.handlers.add(task)  # keep a reference until it finishes, or it can be garbage-collected
            task.add_done_callback(self.handlers.discard)

    async def run_forever(self) -> None:
        while True:
            try:
                async with open_session(self.url, self.key, read_timeout_s=POLL_WAIT_S + 20) as session:
                    log.info("connected to the relay")
                    await self.serve(session)
            except Exception:
                log.exception("relay connection lost, reconnecting in %.0f s", RECONNECT_DELAY_S)
                self.record("disconnected")
            finally:
                self.session = None
            await asyncio.sleep(RECONNECT_DELAY_S)


def main() -> None:
    # The log also goes to a file, so a failure can be read after the fact without the terminal's
    # scrollback (logs/ is not committed). No handler logs tokens or secrets.
    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(LOG_DIR / "harness.log", encoding="utf-8")])
    env = load_env()
    worker = RelayWorker(env["SIMHOURS_RELAY_URL"], env["SIMHOURS_RELAY_KEY"])
    asyncio.run(worker.run_forever())


if __name__ == "__main__":
    main()
