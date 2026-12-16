"""Helpers for calling remote MCP servers (the Sim Hours relay and a run's world)."""

import json
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import certifi
import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from harness.errors import ToolCallError

# Built once at import. httpx otherwise reloads the CA bundle for every new client,
# which took 1 to 6 s on this laptop and froze the event loop, so every other
# message waited (measured in the contract-check run of 2026-12-16).
TLS_CONTEXT = ssl.create_default_context(cafile=certifi.where())


@asynccontextmanager
async def open_session(url: str, bearer: str, read_timeout_s: float = 60.0) -> AsyncIterator[ClientSession]:
    """Open an initialised MCP session to url, authenticated with a bearer token."""
    timeout = httpx.Timeout(10.0, read=read_timeout_s)
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {bearer}"}, timeout=timeout,
                                 verify=TLS_CONTEXT) as http:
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
