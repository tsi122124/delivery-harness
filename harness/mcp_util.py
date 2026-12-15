"""Helpers for calling remote MCP servers (the Sim Hours relay and a run's world)."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client


class ToolCallError(Exception):
    """A remote tool answered with an error. The text is the tool's own message."""


@asynccontextmanager
async def open_session(url: str, bearer: str, read_timeout_s: float = 60.0) -> AsyncIterator[ClientSession]:
    """Open an initialised MCP session to url, authenticated with a bearer token."""
    timeout = httpx.Timeout(10.0, read=read_timeout_s)
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {bearer}"}, timeout=timeout) as http:
        async with streamable_http_client(url, http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


def tool_output(result: Any) -> dict[str, Any]:
    """Read a tool's JSON answer from an MCP CallToolResult, raising on a tool error."""
    text = "".join(getattr(block, "text", "") for block in result.content)
    if result.is_error:
        raise ToolCallError(text or "tool error")
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(text) if text else {}
