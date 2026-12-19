"""The pipeline's world client survives dropped connections, and never retries a refusal."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from harness import pipeline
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


class OutageWorld:
    """A world that is unreachable for its first calls, as Sim Hours was for about 45 s in run 01a28f6c."""

    def __init__(self, failures, error=None):
        self.failures = failures
        self.error = error or ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("connect failed")])
        self.calls = []

    async def call(self, tool, **args):
        self.calls.append(tool)
        if len(self.calls) <= self.failures:
            raise self.error
        return {"recorded": True}


def test_go_live_outlasts_an_outage_of_the_world(monkeypatch):
    monkeypatch.setattr(pipeline, "TELL_WORLD_FIRST_DELAY_S", 0)
    world = OutageWorld(failures=3)
    asyncio.run(pipeline.Pipeline._tell_world(world, "mark_build_complete", order_id="o-1", release={"version": "1.0.0"}))
    assert world.calls == ["mark_build_complete"] * 4


def test_go_live_gives_up_only_after_its_window_with_the_real_cause(monkeypatch):
    monkeypatch.setattr(pipeline, "TELL_WORLD_FOR_S", 0)
    world = OutageWorld(failures=99)
    with pytest.raises(ExceptionGroup) as raised:
        asyncio.run(pipeline.Pipeline._tell_world(world, "mark_build_complete", order_id="o-1", release={}))
    assert pipeline.root_cause(raised.value) == "ConnectionError: connect failed"
    assert len(world.calls) == 1


def test_go_live_does_not_retry_a_refusal(monkeypatch):
    monkeypatch.setattr(pipeline, "TELL_WORLD_FIRST_DELAY_S", 0)
    world = OutageWorld(failures=99, error=ToolCallError('{"code": "invalid_args"}'))
    with pytest.raises(ToolCallError):
        asyncio.run(pipeline.Pipeline._tell_world(world, "mark_build_complete", order_id="o-1", release={}))
    assert len(world.calls) == 1


def test_it_gives_up_after_its_attempts(monkeypatch):
    opened = flaky_sessions(monkeypatch, [ConnectionError("down")] * 3)
    with pytest.raises(ConnectionError):
        asyncio.run(ResilientWorld(WORLD, attempts=3, delay_s=0).call("view"))
    assert len(opened) == 3
