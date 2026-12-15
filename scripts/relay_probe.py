"""Connect to the Sim Hours relay and print what it offers, without calling any tool.

Reads SIMHOURS_RELAY_URL and SIMHOURS_RELAY_KEY from .env. The key is never printed.

Usage: python -m scripts.relay_probe
"""

import asyncio
import json

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from harness.config import load_env


async def probe(url: str, key: str) -> None:
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(headers=headers, timeout=30) as http_client:
        async with streamable_http_client(url, http_client=http_client) as streams:
            read_stream, write_stream = streams[0], streams[1]
            async with ClientSession(read_stream, write_stream) as session:
                init = await session.initialize()
                print("== initialize result ==")
                print(init.model_dump_json(indent=2, exclude_none=True))
                tools = await session.list_tools()
                print(f"== tools ({len(tools.tools)}) ==")
                for tool in tools.tools:
                    print(f"\n--- {tool.name} ---")
                    print(json.dumps(tool.model_dump(exclude_none=True), indent=2))


if __name__ == "__main__":
    env = load_env()
    asyncio.run(probe(env["SIMHOURS_RELAY_URL"], env["SIMHOURS_RELAY_KEY"]))
