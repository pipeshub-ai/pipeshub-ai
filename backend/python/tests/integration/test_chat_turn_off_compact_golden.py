"""Cloud and a Private mode on the standard profile (gpu_large) send the model exactly what they sent before the
compact profile learned to fetch by citation id, read whole records and say an answer is partial: every call of the
turn, byte for byte, the same number of calls, and the same answer.

The turns are the ones those changes act on: a list request over a long record whose model fetches by a `refN` with
`mode="full"` and then by the bare ref, and a summary of a document named by a year. Everything below the HTTP route
runs for real; the model is scripted and the read gate denies every record, as it would one the asker cannot read.

The snapshot was recorded on the code before those changes (ec3932218d). Re-record it only for a change that is
meant to alter these paths: `GOLDEN_RECORD=1 pytest tests/integration/test_chat_turn_off_compact_golden.py`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage, BaseMessage

from app.agents.chat_modes.prefetch import PrefetchResult
from app.api.routes.chatbot import askAIStream
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url
from tests.integration.test_agent_turn_limit_e2e import _request, _ScriptedChatModel
from tests.integration.test_chat_stream_agent_loop_e2e import (  # noqa: F401  (fixture)
    _bound_as_auth,
    _drain,
    _events_by_name,
    _mock_cancellation_registry,
    _mock_retrieval_service,
)
from tests.integration.test_chat_turn_layout_golden import _ConfigWithoutMode, _graph
from tests.support.chat_turn_fixtures import FRONTEND, stable
from tests.support.deployment_key import (
    deployment_key_pinned,  # noqa: F401 - a fixture, used by name
)
from tests.support.edition_defaults import (
    edition_chat_driver,  # noqa: F401 - a fixture, used by name
    golden_snapshot,
)
from tests.support.loop_caller import loop_caller_verified  # noqa: F401 - a fixture, used by name

pytestmark = pytest.mark.usefixtures("loop_caller_verified", "edition_chat_driver", "deployment_key_pinned")

_SNAPSHOT = golden_snapshot(Path(__file__).parent / "golden" / "chat_turn_off_compact.json")
_TIME = {"currentTime": "2026-12-04T10:00:00+00:00", "timezone": "UTC"}
_FETCH = "knowledgegraph__fetch_record"
_PLAN_ID = "rec-plan-0009"
_ITEMS = [f"Action {i}: item {i} of the plan, owned by owner {i}. " + "Detail of the action. " * 8 for i in range(80)]
_LIST = "List all actions in the management action plan, each with its owner."
_NAMED = "Summarize the VBI Group Policy Manual 2027."


async def _plan_prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401 - prefetch_retrieval's keywords
    mapper = kwargs.get("ref_mapper") or CitationRefMapper()
    units = [
        {"virtual_record_id": "vr-plan", "block_index": i, "block_type": "text", "content": _ITEMS[i],
         "block_web_url": build_block_web_url(FRONTEND, _PLAN_ID, i),
         "metadata": {"recordId": _PLAN_ID, "recordName": "Management Action Plan"}}
        for i in (7, 31)
    ]
    record = {
        "id": _PLAN_ID, "record_name": "Management Action Plan", "origin": "UPLOAD", "virtual_record_id": "vr-plan",
        "frontend_url": FRONTEND,
        "block_containers": {"blocks": [{"index": i, "type": "text", "data": t} for i, t in enumerate(_ITEMS)],
                             "block_groups": []},
    }
    lines = [f"Citation ID: {mapper.get_or_create_ref(u['block_web_url'])}\n{u['content']}" for u in units]
    return PrefetchResult(
        formatted_context="\n\n".join(lines), final_results=units, virtual_record_id_to_result={"vr-plan": record},
        tool_records=[record], citation_ref_mapper=mapper, is_empty=False, ranked_results=units,
    )


class _DeniedGate:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    async def decide_grants(self, ids: list[str]) -> dict[str, Any]:
        from harness_core.knowledge.publications import ReadGrant

        return {rid: ReadGrant("denied") for rid in ids}


async def _still_readable(context: Any, _requested: list[str]) -> dict[str, str]:  # noqa: ANN401 - the agent context
    """The records shown before can still be read: only the id asked for is refused."""
    return dict(context.tool_state.get("known_record_names") or {})


class _GpuLargeConfig(_ConfigWithoutMode):
    async def _get(self, key: str, *args: object, **kwargs: object) -> dict[str, Any]:
        if key == "/services/aiModels":
            return {"aiMode": {"mode": "gpu_large"}}
        return await super()._get(key, *args, **kwargs)


_CONFIGS = {"cloud": _ConfigWithoutMode, "gpu_large": _GpuLargeConfig}
_CASES: dict[str, dict[str, Any]] = {
    "list_request_fetches_by_ref": {
        "body": {"query": _LIST, "chatMode": "internal_search"},
        "script": [
            AIMessage(content="", tool_calls=[
                {"name": _FETCH, "args": {"record_ids": ["ref1"], "mode": "full"}, "id": "call-1"}]),
            AIMessage(content="", tool_calls=[{"name": _FETCH, "args": {"record_ids": ["ref1"]}, "id": "call-2"}]),
            AIMessage(content="Action 7 and Action 31 [source](ref1)."),
        ],
    },
    "summary_of_a_document_named_by_a_year": {
        "body": {"query": _NAMED, "chatMode": "internal_search"},
        "script": [AIMessage(content="It covers policies [source](ref1).")],
    },
}


def _content(message: BaseMessage) -> Any:  # noqa: ANN401 - str or provider parts
    return message.content if isinstance(message.content, str) else json.loads(json.dumps(message.content))


async def _run(case: dict[str, Any], config: type) -> dict[str, Any]:
    model = _ScriptedChatModel(responses=list(case["script"]))
    searched: list[str] = []

    async def prefetch(**kwargs: Any) -> PrefetchResult:  # noqa: ANN401
        searched.append(str(kwargs.get("query") or ""))
        return await _plan_prefetch(**kwargs)

    with (
        patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
        patch("app.api.routes.chatbot.get_llm_for_chat", new=AsyncMock(return_value=(
            model, {"provider": "openAICompatible", "isMultimodal": False, "contextLength": 32768}, {},
        ))),
        patch("app.agents.chat_modes.setup.prefetch_retrieval", new=prefetch),
        patch("app.utils.fetch_full_record.RecordReadGate", _DeniedGate),
        patch("app.agents.actions.knowledge_graph.ops.fetch._readable_known_names", new=_still_readable),
    ):
        response = await askAIStream(
            request=_request({**case["body"], **_TIME}), retrieval_service=_mock_retrieval_service(),
            graph_provider=_graph(), config_service=config(), cancellation_registry=_mock_cancellation_registry(),
        )
        events = _events_by_name(await _drain(response))
    assert "RUN_ERROR" not in events, events.get("RUN_ERROR")
    return {
        "searched": len(searched),
        "model_calls": len(model.calls),
        "tools": model.bound_tool_names,
        "calls": [
            [{"type": m.type, "content": stable(json.dumps(_content(m), ensure_ascii=False))} for m in call]
            for call in model.calls
        ],
        "answer": stable(events["RUN_FINISHED"][0]["result"]["answer"]),
    }


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PIPESHUB_AI_MODE", "PIPESHUB_PRIVATE_AI_MODES", "SANDBOX_MODE", "TIMELINE_SUMMARIES",
                 "PIPESHUB_PRIVATE_AI_BUDGET"):
        monkeypatch.delenv(name, raising=False)
    from app.agents.registry.toolset_registry import ToolsetRegistry

    monkeypatch.setattr(ToolsetRegistry, "_instance", None)


@pytest.mark.parametrize("mode", sorted(_CONFIGS))
@pytest.mark.parametrize("case", sorted(_CASES))
async def test_the_turn_is_what_it_was_before(case: str, mode: str) -> None:
    sent = await _run(_CASES[case], _CONFIGS[mode])
    key = f"{mode}/{case}"
    if os.environ.get("GOLDEN_RECORD") == "1":
        snapshot = json.loads(_SNAPSHOT.read_text()) if _SNAPSHOT.exists() else {}
        snapshot[key] = sent
        _SNAPSHOT.parent.mkdir(exist_ok=True)
        _SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False, sort_keys=True) + "\n")
    expected = json.loads(_SNAPSHOT.read_text())[key]
    # No extra work: the same searches and model calls, and the same bytes (so the same prompt tokens) in each.
    assert (sent["searched"], sent["model_calls"]) == (expected["searched"], expected["model_calls"])
    assert sent["tools"] == expected["tools"]
    for got, want in zip(sent["calls"], expected["calls"], strict=True):
        assert got == want
    assert sent["answer"] == expected["answer"]
