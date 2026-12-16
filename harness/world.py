"""Client for a run's world: the MCP server at world.mcp_url that holds the people and services."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.client.session import ClientSession

from harness.contract import is_real_world
from harness.mcp_util import ToolCallError, open_session, tool_output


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


@asynccontextmanager
async def connect(world: dict[str, Any], token_field: str = "factory_token") -> AsyncIterator[World]:
    """Open the world with one of its two tokens: factory_token for the harness, app_token for the app."""
    if not is_real_world(world):
        raise WorldUnavailable(f"not a real world url: {world.get('mcp_url')!r}")
    async with open_session(world["mcp_url"], world[token_field]) as session:
        yield World(session)
