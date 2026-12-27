"""With no AI mode saved and none set for the deployment, a chat turn sends the model exactly what it sent before
private AI modes existed: the same system prompt, tool list and message layout, byte for byte.

Everything below the HTTP route runs for real (`run_chat_stream`, `PipesHubAgentFactory`, the loop and
`LangChainTransport`); the chat model is scripted and records each request. The snapshot was taken from the code
before the private modes' chat path was added. Re-record it only for a change that is meant to alter cloud chat:
`GOLDEN_RECORD=1 pytest tests/integration/test_chat_turn_layout_golden.py`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, BaseMessage

from app.api.routes.chatbot import askAIStream
from tests.integration.test_agent_turn_limit_e2e import _request, _ScriptedChatModel
from tests.integration.test_chat_stream_agent_loop_e2e import (  # noqa: F401  (fixture)
    _bound_as_auth,
    _drain,
    _events_by_name,
    _mock_cancellation_registry,
    _mock_retrieval_service,
)
from tests.support.chat_turn_fixtures import answer_citing, fake_prefetch, stable
from tests.support.edition_defaults import (
    edition_chat_driver,  # noqa: F401 - a fixture, used by name
    golden_snapshot,
)
from tests.support.loop_caller import loop_caller_verified  # noqa: F401 - a fixture, used by name

pytestmark = pytest.mark.usefixtures("loop_caller_verified", "edition_chat_driver")

_SNAPSHOT = golden_snapshot(Path(__file__).parent / "golden" / "chat_turn_layout_cloud.json")
_TIME = {"currentTime": "2026-12-04T10:00:00+00:00", "timezone": "UTC"}
_Q1 = "How often do snapshots run?"
_A1 = answer_citing("vr-backup", 3, "Every 14 days at 03:00 UTC.")
_Q2 = "And how long is a snapshot kept?"
_A2 = answer_citing("vr-backup", 3, "For 90 days.")
_Q3 = "Can I restore a file I purged from the trash?"


def _history() -> list[dict[str, Any]]:
    return [
        {"role": "user_query", "content": _Q1},
        {
            "role": "bot_response", "content": _A1,
            "tool_results": [{
                "tool_name": "knowledgegraph__search", "tool_id": "history-0", "status": "success",
                "args": {"query": "snapshot schedule"},
                "result": "Snapshots run every 14 days at 03:00 UTC [source](ref1).",
            }],
        },
        {"role": "user_query", "content": _Q2},
        {"role": "bot_response", "content": _A2},
    ]


_CASES: dict[str, dict[str, Any]] = {
    "internal_search_first_turn": {"query": _Q1, "chatMode": "internal_search"},
    "internal_search_turn_3": {"query": _Q3, "chatMode": "internal_search", "previousConversations": _history()},
    "agent_turn_3": {"query": _Q3, "chatMode": "agent", "previousConversations": _history()},
}


class _ConfigWithoutMode:
    """The configuration store of an install where no AI mode was ever saved."""

    def __init__(self) -> None:
        self.get_config = AsyncMock(side_effect=self._get)

    async def _get(self, key: str, *args: object, **kwargs: object) -> dict[str, Any]:
        if key == "/services/webSearch":
            return {"providers": [{"provider": "duckduckgo", "providerKey": "k", "configuration": {}, "isDefault": True}]}
        return {"providers": []}

    def add_change_listener(self, listener: object) -> None:
        return None

    def change_feed_seen_at(self) -> float | None:
        return None

    async def publish_change_heartbeat(self) -> None:
        return None

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - anything else the route reads is a no-op
        return AsyncMock(return_value=None)


def _graph() -> AsyncMock:
    graph = AsyncMock()
    graph.get_nodes_by_filters.return_value = []
    return graph


def _content(message: BaseMessage) -> Any:  # noqa: ANN401 - str or provider parts
    return message.content if isinstance(message.content, str) else json.loads(json.dumps(message.content))


def _sent(model: _ScriptedChatModel) -> dict[str, Any]:
    first = model.calls[0]
    return {
        "tools": model.bound_tool_names[0] if model.bound_tool_names else [],
        "messages": [{"type": m.type, "content": stable(json.dumps(_content(m), ensure_ascii=False))} for m in first],
    }


async def _run(body: dict[str, Any]) -> dict[str, Any]:
    model = _ScriptedChatModel(responses=[AIMessage(content="Yes, within 90 days [source](ref1).")])
    with (
        patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.api.routes.chatbot.get_llm_for_chat", new=AsyncMock(return_value=(
            model, {"provider": "openAICompatible", "isMultimodal": False, "contextLength": 32768}, {},
        ))),
        patch("app.agents.chat_modes.setup.prefetch_retrieval", new=fake_prefetch),
    ):
        response = await askAIStream(
            request=_request({**body, **_TIME}),
            retrieval_service=_mock_retrieval_service(),
            graph_provider=_graph(),
            config_service=_ConfigWithoutMode(),
            cancellation_registry=_mock_cancellation_registry(),
        )
        events = _events_by_name(await _drain(response))
    assert "RUN_ERROR" not in events, events.get("RUN_ERROR")
    return _sent(model)


@pytest.fixture(autouse=True)
def _no_mode_anywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    monkeypatch.delenv("PIPESHUB_PRIVATE_AI_MODES", raising=False)
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    for name in ("PIPESHUB_PRIVATE_EXTENT_JUDGES", "PIPESHUB_PRIVATE_EXTENT_SHADOW", "PIPESHUB_PRIVATE_EXTENT_AB"):
        monkeypatch.delenv(name, raising=False)
    # The toolset catalogue is filled by whichever connector modules earlier tests imported: an empty one makes the
    # tool list the same whatever ran before (the snapshot was taken with it empty).
    from app.agents.registry.toolset_registry import ToolsetRegistry

    monkeypatch.setattr(ToolsetRegistry, "_instance", None)


@pytest.mark.parametrize("case", sorted(_CASES))
async def test_a_turn_with_no_ai_mode_sends_what_it_sent_before(case: str) -> None:
    sent = await _run(_CASES[case])
    if os.environ.get("GOLDEN_RECORD") == "1":
        snapshot = json.loads(_SNAPSHOT.read_text()) if _SNAPSHOT.exists() else {}
        snapshot[case] = sent
        _SNAPSHOT.parent.mkdir(exist_ok=True)
        _SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
    expected = json.loads(_SNAPSHOT.read_text())[case]
    assert sent["tools"] == expected["tools"]
    assert [m["type"] for m in sent["messages"]] == [m["type"] for m in expected["messages"]]
    for got, want in zip(sent["messages"], expected["messages"], strict=True):
        assert got == want
