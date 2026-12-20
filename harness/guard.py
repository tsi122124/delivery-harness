"""The guard between any app and the client's world: the harness's promises, whatever the business.

An app (hand-written or built from a mold) only ever reaches the client's services through
this guard, so these hold for every client without the app having to remember them:

1. A call that breaks the tool's published input schema is never sent (InvalidCall).
2. A write, meaning any tool whose schema takes an idempotency_key, always carries a stable
   key. The app may give its own; if it gives none, the guard makes one from the case, the
   tool and the arguments, so the same step repeated can never act twice.
3. An outage (503, timeout) is retried until the delivery's deadline is near. A refusal
   (invalid_args, exceeds_remaining) is not retried: the same call would fail again.
4. Every call is logged with the delivery and the version that made it.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from harness.errors import ToolCallError

log = logging.getLogger("guard")

IDEMPOTENCY_KEY = "idempotency_key"
MAX_KEY_LENGTH = 120
TRANSIENT_SIGNS = ("503", "502", "504", "unavailable", "timeout", "timed out", "temporar", "try again", "overloaded")
RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0)  # then the last delay again, until the deadline is near
# Time kept back from the deadline so the rest of the work and the answer still go out in time.
ANSWER_MARGIN_S = 10.0


class InvalidCall(ToolCallError):
    """The app asked for a call the tool's published schema forbids. It was not sent.

    It is a ToolCallError that is not transient, so it is answered as a refusal, exactly
    like the world's own invalid_args, instead of crashing the delivery.
    """


def is_transient(error: Exception) -> bool:
    """An outage worth retrying. A call refused before sending is never one, even if a field
    in its message happens to be named like a sign (a 'timeout_s' argument, say)."""
    if isinstance(error, InvalidCall):
        return False
    return any(sign in str(error).lower() for sign in TRANSIENT_SIGNS)


def is_write(schema: dict[str, Any]) -> bool:
    """The world marks every tool that changes something by giving it an idempotency_key."""
    return IDEMPOTENCY_KEY in schema.get("properties", {})


def stable_key(case_id: str, tool: str, args: dict[str, Any]) -> str:
    """The same step of the same case always gets the same key; a different step gets another.

    A readable key is kept when short. A long one is hashed down, so a generated key can never
    break a tool's own length limit (Halden's keys allow 200 characters).
    """
    digest = hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    key = f"{case_id}:{tool}:{digest[:16]}"
    if len(key) > MAX_KEY_LENGTH:
        key = "k:" + hashlib.sha256(key.encode("utf-8")).hexdigest()
    return key


@dataclass(frozen=True)
class Attribution:
    """Who is acting: the delivery, the version serving it, and the case it is about."""

    request_id: str
    version: str
    case_id: str


class GuardedWorld:
    """The only way an app reaches the client's services."""

    def __init__(self, world: Any, tools: list[dict[str, Any]], log_path: Path, who: Attribution,
                 give_up_at: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.world = world
        self.schemas = {tool["name"]: tool.get("input_schema") or tool.get("inputSchema") or {} for tool in tools}
        self.validators = {name: Draft202012Validator(schema) for name, schema in self.schemas.items()}
        self.log_path = log_path
        self.who = who
        self.give_up_at = give_up_at
        self.clock = clock
        self.sleep = sleep

    def has(self, tool: str) -> bool:
        return tool in self.schemas

    async def call(self, tool: str, **args: Any) -> Any:
        if tool not in self.schemas:
            raise InvalidCall(json.dumps({"code": "unknown_tool", "message": f"the world has no tool {tool}"}))
        schema = self.schemas[tool]
        if is_write(schema) and not args.get(IDEMPOTENCY_KEY):
            args[IDEMPOTENCY_KEY] = stable_key(self.who.case_id, tool, args)
        problems = sorted(self.validators[tool].iter_errors(args), key=lambda problem: list(problem.path))
        if problems:
            message = "; ".join(problem.message for problem in problems)[:500]
            self._record(tool, args, {"error": f"not sent: {message}"})
            raise InvalidCall(json.dumps({"code": "invalid_args", "message": f"{tool}: {message}"}))
        try:
            result = await self._with_retry(tool, args)
        except Exception as error:
            self._record(tool, args, {"error": str(error)})
            raise
        self._record(tool, args, result)
        return result

    async def _with_retry(self, tool: str, args: dict[str, Any]) -> Any:
        attempt = 0
        while True:
            try:
                return await self.world.call(tool, **args)
            except ToolCallError as error:
                delay = RETRY_DELAYS_S[min(attempt, len(RETRY_DELAYS_S) - 1)]
                if not is_transient(error) or self.clock() + delay >= self.give_up_at - ANSWER_MARGIN_S:
                    raise
                attempt += 1
                log.warning("%s: transient error, retry %d in %.0f s: %s", tool, attempt, delay, error)
                await self.sleep(delay)

    def _record(self, tool: str, args: dict[str, Any], result: Any) -> None:
        entry = {"request_id": self.who.request_id, "version": self.who.version, "case_id": self.who.case_id,
                 "tool": tool, "write": is_write(self.schemas.get(tool, {})), "args": args, "result": result}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")
