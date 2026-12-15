"""Relay worker: connects out to Sim Hours and serves the contract through its inbox.

Loop: endpoint_inbox_next (long-poll) -> endpoint_inbox_ack -> handle -> endpoint_reply.
Each item is handled in its own task, so one slow delivery never blocks the next.

Run: python -m harness.relay
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from harness import contract
from harness.config import DB_PATH, LOG_DIR, load_env
from harness.contract import ContractError
from harness.store import Store

POLL_WAIT_S = 20
DEFAULT_DEADLINE_S = 60.0
REPLY_MARGIN_S = 2.0
RECONNECT_DELAY_S = 5.0
SECRET_FIELDS = {"factory_token", "app_token", "token", "secret", "authorization", "relay_key", "key"}

log = logging.getLogger("relay")


class RelayError(Exception):
    """The relay answered a call with an error."""


def redact(value: Any) -> Any:
    """Copy a payload with every secret field masked, so logs never hold tokens."""
    if isinstance(value, dict):
        return {k: "***" if k.lower() in SECRET_FIELDS or k.lower().endswith("_token") else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def tool_output(result: Any) -> dict[str, Any]:
    """Read a relay tool's JSON answer from an MCP CallToolResult."""
    if result.is_error:
        raise RelayError(" ".join(getattr(block, "text", "") for block in result.content))
    if result.structured_content is not None:
        return result.structured_content
    text = "".join(getattr(block, "text", "") for block in result.content)
    return json.loads(text) if text else {}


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


class RelayWorker:
    def __init__(self, store: Store, url: str, key: str) -> None:
        self.store = store
        self.url = url
        self.key = key
        self.in_flight: set[str] = set()
        LOG_DIR.mkdir(exist_ok=True)
        self.event_log = LOG_DIR / "relay.jsonl"

    def record(self, event: str, **fields: Any) -> None:
        entry = {"at": datetime.now(timezone.utc).isoformat(), "event": event, **redact(fields)}
        with self.event_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    async def call_contract_tool(self, tool: str, args: dict[str, Any], deadline_s: float) -> dict[str, Any]:
        if tool == "describe":
            return contract.describe(args)
        if tool == "submit_order":
            return contract.submit_order(self.store, args)
        if tool == "order_status":
            return contract.order_status(self.store, args)
        if tool == "deliver":
            return await contract.deliver(self.store, args, deadline_s)
        raise ContractError("unknown_tool", f"this harness has no tool {tool}")

    async def answer(self, item: dict[str, Any]) -> dict[str, Any]:
        """Work out the reply for one inbox item: {"output": ...} or {"error": ...}."""
        kind = item.get("kind")
        deadline_s = max(seconds_left(item.get("deadline")) - REPLY_MARGIN_S, 1.0)
        try:
            if kind in ("call", "health"):
                output = await self.call_contract_tool(item.get("tool", ""), item.get("args") or {}, deadline_s)
                return {"output": output}
            if kind == "webhook":
                # Webhook handling arrives with the app. Acknowledge receipt only.
                return {"output": {}}
            if kind == "probe":
                return {"output": {"status": 503, "body": {"error": "no app version is deployed yet"}}}
            raise ContractError("unknown_kind", f"unknown inbox item kind {kind}")
        except ContractError as error:
            return {"error": {"code": error.code, "message": error.message}}

    async def handle(self, session: ClientSession, item: dict[str, Any]) -> None:
        message_id = item["message_id"]
        try:
            reply = await self.answer(item)
        except Exception as error:  # last line of defence: every item must get an answer
            log.exception("handler crashed on %s", message_id)
            reply = {"error": {"code": "internal_error", "message": type(error).__name__}}
        try:
            status = tool_output(await session.call_tool("endpoint_reply", {"message_id": message_id, **reply}))
            self.record("replied", message_id=message_id, reply=reply, relay_status=status)
        except Exception as error:
            # Logged, not raised: one failed reply must not stop the loop serving everything else.
            log.exception("reply to %s failed", message_id)
            self.record("reply_failed", message_id=message_id, error=repr(error))
        finally:
            self.in_flight.discard(message_id)

    async def serve(self, session: ClientSession) -> None:
        async with asyncio.TaskGroup() as tasks:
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
                tasks.create_task(self.handle(session, item))

    async def run_forever(self) -> None:
        timeout = httpx.Timeout(10.0, read=POLL_WAIT_S + 20)
        while True:
            try:
                async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.key}"}, timeout=timeout) as http:
                    async with streamable_http_client(self.url, http_client=http) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            log.info("connected to the relay")
                            await self.serve(session)
            except Exception:
                log.exception("relay connection lost, reconnecting in %.0f s", RECONNECT_DELAY_S)
                self.record("disconnected")
                await asyncio.sleep(RECONNECT_DELAY_S)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    env = load_env()
    worker = RelayWorker(Store(DB_PATH), env["SIMHOURS_RELAY_URL"], env["SIMHOURS_RELAY_KEY"])
    asyncio.run(worker.run_forever())


if __name__ == "__main__":
    main()
