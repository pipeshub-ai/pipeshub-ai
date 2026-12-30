"""What each model call announces (``agent.model_call.started`` and ``agent.model_call.finished``): ids, enums and
counts, one of each per call, and nothing at all when no plug-in listens."""

from __future__ import annotations

import ast
import gc
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from app import platform_events
from app.agent_loop_lib.core.messages import UserMessage
from app.agent_loop_lib.core.responses import TokenUsage
from app.agent_loop_lib.core.tool_schema import ToolSchema
from app.agents.agent_loop.agent_call_events import (
    ModelCallRequest,
    principal_key,
    sent_tools,
)
from app.agents.agent_loop.usage_transport import (
    UsageReportingTransport,
    with_usage_reporting,
)
from harness_core.kernel.core.usage_source import llm_usage_source
from tests.unit.agents.adapter.support.scripted_transport import ScriptedTransport

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

MODEL = "claude-opus-5-5"
TOOLS = [ToolSchema(name="search", description="find records", input_schema={"type": "object", "properties": {}})]
EVENTS = ("agent.model_call.started", "agent.model_call.finished")


@pytest.fixture
def heard() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    got: list[tuple[str, dict[str, Any]]] = []

    def listen(name: str, payload: Mapping[str, Any]) -> None:
        got.append((name, dict(payload)))

    offs = [platform_events.on(name, listen) for name in EVENTS]
    yield got
    for off in offs:
        off()


def _transport(usage: TokenUsage | None = None, request: ModelCallRequest | None = None) -> UsageReportingTransport:
    inner = ScriptedTransport().add_text("ok", usage=usage or TokenUsage(input_tokens=10))
    inner._model = MODEL  # pyright: ignore[reportPrivateUsage]
    return UsageReportingTransport(inner, lambda *_: None, model_calls=request or ModelCallRequest())


async def test_each_call_announces_its_start_and_its_cache_counts(heard: list[tuple[str, dict[str, Any]]]) -> None:
    usage = TokenUsage(
        input_tokens=1_000, output_tokens=7, cache_read_tokens=600, cache_write_tokens=300, cache_write_1h_tokens=100,
        cache_reported=True,
    )
    request = ModelCallRequest(conversation_id="conv-1", principal_key="key-1", opening=True)
    await _transport(usage, request).complete([UserMessage(content="the question")], TOOLS)
    [(started_name, started), (finished_name, finished)] = heard
    assert (started_name, finished_name) == EVENTS
    list_id = started.pop("tool_list_id")
    assert isinstance(list_id, int)
    assert started == {
        "source": "main", "provider": "scripted", "model": MODEL, "principal_key": "key-1",
        "conversation_id": "conv-1", "new_conversation": True,
    }
    assert finished == {
        "source": "main", "provider": "scripted", "model": MODEL, "tokens_in": 1_000, "cache_read_tokens": 600,
        "cache_write_tokens": 300, "cache_write_1h_tokens": 100, "cache_reported": True,
    }
    assert request.opening is False, "the request's first main call opened the conversation"


async def test_a_call_carries_ids_and_counts_only(heard: list[tuple[str, dict[str, Any]]]) -> None:
    """No prompt, schema or live object leaves in a payload: the tool list is a number."""
    await _transport(request=ModelCallRequest(conversation_id="c", principal_key="k")).complete(
        [UserMessage(content="the question")], TOOLS,
    )
    for _name, payload in heard:
        for value in payload.values():
            assert value is None or isinstance(value, (str, int, float, bool)), value
            assert "the question" not in str(value) and "find records" not in str(value)


async def test_a_sub_agent_is_announced_by_its_route_never_its_name(heard: list[tuple[str, dict[str, Any]]]) -> None:
    request = ModelCallRequest(conversation_id="c", opening=True)
    with llm_usage_source("sub_agent:payroll-helper"):
        await _transport(request=request).complete([UserMessage(content="hi")])
    assert {payload["source"] for _name, payload in heard} == {"sub_agent"}
    assert request.opening is True, "only a main call opens the conversation"


async def test_every_call_of_a_request_names_the_same_list_once_digested(heard: list[tuple[str, dict[str, Any]]]) -> None:
    """Each turn builds a list of its own from the same schemas: one id for the request, across its registrations."""
    request = ModelCallRequest(conversation_id="c")
    for _ in range(3):
        factory = with_usage_reporting(lambda: _transport()._inner, lambda *_: None, model_calls=request)  # pyright: ignore[reportPrivateUsage]
        await factory().complete([UserMessage(content="hi")], list(TOOLS))
    ids = {payload["tool_list_id"] for name, payload in heard if name == EVENTS[0]}
    assert len(ids) == 1
    assert sent_tools(ids.pop()) == tuple(TOOLS)


async def test_a_listener_reads_a_list_only_while_its_request_lives(heard: list[tuple[str, dict[str, Any]]]) -> None:
    request = ModelCallRequest(conversation_id="c")
    await _transport(request=request).complete([UserMessage(content="hi")], TOOLS)
    list_id = heard[0][1]["tool_list_id"]
    assert sent_tools(list_id) == tuple(TOOLS)
    del request
    gc.collect()
    assert sent_tools(list_id) is None


async def test_with_no_listener_nothing_is_announced_or_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """A build without the telemetry plug-in (or with it switched off) pays for no payload and no tool-list id."""
    monkeypatch.setattr(platform_events, "_listeners", {})
    emitted: list[str] = []
    monkeypatch.setattr(platform_events, "emit", lambda name, **_payload: emitted.append(name))
    request = ModelCallRequest(conversation_id="c", principal_key="k", opening=True)
    usage = TokenUsage(input_tokens=10, cache_read_tokens=5, cache_reported=True)
    await _transport(usage, request).complete([UserMessage(content="hi")], TOOLS)
    assert emitted == []
    assert request.tool_lists._lists == {}  # pyright: ignore[reportPrivateUsage]
    assert request.opening is False


async def test_a_listener_that_raises_never_costs_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    # The process-wide count of listener errors is left as it was: other suites assert it stays empty.
    monkeypatch.setattr(platform_events, "_errors", {})

    def broken(_name: str, _payload: Mapping[str, Any]) -> None:
        raise RuntimeError("listener bug")

    offs = [platform_events.on(name, broken) for name in EVENTS]
    try:
        response = await _transport().complete([UserMessage(content="hi")], TOOLS)
    finally:
        for off in offs:
            off()
    assert response.message is not None
    assert platform_events.listener_errors() == dict.fromkeys(EVENTS, 1)


def test_the_principal_key_is_opaque_and_one_per_principal() -> None:
    """A service caller's principal can be an email address: the key never shows it, and two callers of one service
    agent (one shared user id) are two principals."""
    key = principal_key("org-1", "caller:ana@example.com")
    assert key == principal_key("org-1", "caller:ana@example.com")
    assert "ana" not in key and "example" not in key
    assert key != principal_key("org-1", "caller:ben@example.com")
    assert principal_key("org-1", "user:u1") != principal_key("org-2", "user:u1")
    assert principal_key("org-1", None) is None


APP = Path(__file__).resolve().parents[4] / "app"


def test_the_model_call_path_reaches_plugins_only_through_platform_events() -> None:
    """The agent loop and the harness's assembly ask no plug-in for anything (no ``app.plugins`` import, no capability
    lookup): a build without the telemetry plug-in has nothing there to stub."""
    found = []
    for folder in ("agents", "harness/assembly"):
        for path in sorted((APP / folder).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                if any(name == "app.plugins" or name.startswith("app.plugins.") for name in names):
                    found.append(f"{path.relative_to(APP.parent)}:{node.lineno}")
    assert found == []
