"""Client for a run's world: the MCP server at world.mcp_url that holds the people and services."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.client.session import ClientSession

from harness.mcp_util import open_session, tool_output


class WorldUnavailable(Exception):
    """The order carries no real world to call, for example the synthetic one in Check contract."""


def is_real_world(world: dict[str, Any]) -> bool:
    """The contract check sends a synthetic mcp_url. Only an https URL is a real world."""
    return str(world.get("mcp_url", "")).startswith("https://")


class World:
    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def call(self, tool: str, **args: Any) -> dict[str, Any]:
        return tool_output(await self._session.call_tool(tool, args))

    async def tool_names(self) -> list[str]:
        listing = await self._session.list_tools()
        return [tool.name for tool in listing.tools]


@asynccontextmanager
async def connect(world: dict[str, Any], token_field: str = "factory_token") -> AsyncIterator[World]:
    """Open the world with one of its two tokens: factory_token for the harness, app_token for the app."""
    if not is_real_world(world):
        raise WorldUnavailable(f"not a real world url: {world.get('mcp_url')!r}")
    async with open_session(world["mcp_url"], world[token_field]) as session:
        yield World(session)
