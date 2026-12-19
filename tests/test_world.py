"""The pipeline's world client survives dropped connections, and never retries a refusal."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from harness import world as world_module
from harness.mcp_util import ToolCallError
from harness.world import ResilientWorld

WORLD = {"mcp_url": "https://world.example/mcp", "factory_token": "t"}


def result(text, is_error=False):
    return SimpleNamespace(content=[SimpleNamespace(text=text)], is_error=is_error, structured_content=None)


def flaky_sessions(monkeypatch, answers):
    """Each new session gives the next answer: an exception to raise on connecting, or a call result."""
    opened = []

    @asynccontextmanager
    async def open_session(url, bearer, read_timeout_s=60.0):
        answer = answers[len(opened)]
        opened.append(url)
        if isinstance(answer, Exception):
            raise answer

        async def call_tool(tool, args):
            return answer

        yield SimpleNamespace(call_tool=call_tool)

    monkeypatch.setattr(world_module, "open_session", open_session)
    return opened


def test_a_dropped_connection_is_retried_on_a_new_session(monkeypatch):
    dropped = ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("peer closed")])
    opened = flaky_sessions(monkeypatch, [dropped, dropped, result('{"ok": true, "data": {"answer": "18:00"}}')])
    client = ResilientWorld(WORLD, delay_s=0)
    assert asyncio.run(client.call("ask_person", persona_id="declan", question="Cutoff?")) == {"answer": "18:00"}
    assert len(opened) == 3


def test_a_refusal_from_the_world_is_not_retried(monkeypatch):
    opened = flaky_sessions(monkeypatch, [result('{"code": "invalid_args"}', is_error=True), result("{}")])
    with pytest.raises(ToolCallError, match="invalid_args"):
        asyncio.run(ResilientWorld(WORLD, delay_s=0).call("orders_get", order_id="x"))
    assert len(opened) == 1


def test_it_gives_up_after_its_attempts(monkeypatch):
    opened = flaky_sessions(monkeypatch, [ConnectionError("down")] * 3)
    with pytest.raises(ConnectionError):
        asyncio.run(ResilientWorld(WORLD, attempts=3, delay_s=0).call("view"))
    assert len(opened) == 3
