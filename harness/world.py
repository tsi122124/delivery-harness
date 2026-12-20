"""Client for a run's world: the MCP server at world.mcp_url that holds the people and services."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.client.session import ClientSession

from harness.contract import is_real_world
from harness.mcp_util import ToolCallError, open_session, tool_output

log = logging.getLogger("world")

RESILIENT_ATTEMPTS = 5
RESILIENT_DELAY_S = 3.0  # then 6, 9, 12 s: about half a minute in all before giving up
RESILIENT_READ_S = 120.0  # a person's answer can take a while


class WorldUnavailable(Exception):
    """The order carries no real world to call, for example the synthetic one in Check contract."""


def unwrap(output: Any) -> Any:
    """Peel the world's envelopes off an answer, or raise the error inside one.

    The world wraps every answer: {"ok": true, "data": ...}. A client service's answer
    has its own envelope inside that: {"status": "ok", "replayed": false, "response": ...}.
    So a ticket arrives wrapped twice (seen in the contract-check run of 2026-12-16).
    """
    while isinstance(output, dict):
        if output.get("error") or output.get("ok") is False:
            raise ToolCallError(json.dumps(output.get("error") or output))
        if "ok" in output and "data" in output:
            output = output["data"]
        elif "status" in output and "response" in output:
            output = output["response"]
        else:
            break
    return output


class World:
    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def call(self, tool: str, **args: Any) -> Any:
        return unwrap(tool_output(await self._session.call_tool(tool, args)))

    async def tool_names(self) -> list[str]:
        return [tool["name"] for tool in await self.tools()]

    async def tools(self) -> list[dict[str, Any]]:
        """Every tool this token may call, with its input and output schemas."""
        listing = await self._session.list_tools()
        return [tool.model_dump(mode="json", exclude_none=True) for tool in listing.tools]


class ResilientWorld:
    """The world for a long order: a fresh session per call, retried when the network fails.

    One session held for a whole order died with the connection in Larkspur run
    01a28f1e-dc2c-72ec-a78e-9b0e44e67e65: the relay dropped six times in five minutes, and the
    order failed mid-discovery. A refusal from the world is a ToolCallError and is raised at once;
    only a transport failure is retried.
    """

    def __init__(self, world: dict[str, Any], token_field: str = "factory_token",
                 attempts: int = RESILIENT_ATTEMPTS, delay_s: float = RESILIENT_DELAY_S) -> None:
        if not is_real_world(world):
            raise WorldUnavailable(f"not a real world url: {world.get('mcp_url')!r}")
        self._url = world["mcp_url"]
        self._token = world[token_field]
        self._attempts = attempts
        self._delay_s = delay_s

    async def _with_session(self, use):
        for attempt in range(1, self._attempts + 1):
            try:
                async with open_session(self._url, self._token, read_timeout_s=RESILIENT_READ_S) as session:
                    return await use(session)
            except ToolCallError:
                raise
            except Exception as error:  # httpx and anyio failures arrive wrapped in an ExceptionGroup
                if attempt == self._attempts:
                    raise
                log.warning("world connection failed (attempt %d of %d), reconnecting: %r",
                            attempt, self._attempts, error)
                await asyncio.sleep(self._delay_s * attempt)

    async def call(self, tool: str, **args: Any) -> Any:
        async def use(session: ClientSession):
            return await session.call_tool(tool, args)

        # The world's own refusal is read outside the session, so it is never mistaken for a
        # transport failure and retried.
        return unwrap(tool_output(await self._with_session(use)))

    async def tool_names(self) -> list[str]:
        return [tool["name"] for tool in await self.tools()]

    async def tools(self) -> list[dict[str, Any]]:
        async def use(session: ClientSession):
            return await session.list_tools()

        listing = await self._with_session(use)
        return [tool.model_dump(mode="json", exclude_none=True) for tool in listing.tools]


@asynccontextmanager
async def connect(world: dict[str, Any], token_field: str = "factory_token") -> AsyncIterator[World]:
    """Open the world with one of its two tokens: factory_token for the harness, app_token for the app."""
    if not is_real_world(world):
        raise WorldUnavailable(f"not a real world url: {world.get('mcp_url')!r}")
    async with open_session(world["mcp_url"], world[token_field]) as session:
        yield World(session)
