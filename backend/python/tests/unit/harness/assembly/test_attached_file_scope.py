"""An attached file is part of the question, never a source: the turn's filters are what was chosen, with or without it.

What the tools then read, on real stores: ``tests/integration/graph_db/test_attached_file_real_backends.py``.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops.scope import derive_scope, search_scope
from app.agents.chat_modes.policy import resolve_chat_mode_policy
from app.agents.chat_modes.setup import prepare_chat_state
from app.harness.assembly.context import RunContext
from app.harness.assembly.tool_environment import build_tool_environment
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort
from tests.support.record_access import InMemoryRecordAccess
from tests.unit.agents.adapter.conftest import FakeChatModel

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

FILE = {"recordId": "rec-f", "recordName": "Notes.pdf", "mimeType": "application/pdf", "virtualRecordId": "vr-f"}
CHOSEN: dict[str, dict[str, Any]] = {
    "nothing": {},
    "empty lists": {"apps": [], "kb": []},
    "a source and a collection": {"apps": ["app-1"], "kb": ["kb-2", "kb-1"]},
    "a project without a source": {"apps": [], "kb": [], "strictScope": True},
    "none of the sources": {"apps": [], "kb": ["NO_KB_SELECTED"]},
}


@pytest.fixture(autouse=True)
def _deployment() -> Iterator[None]:
    with w.deployment():
        yield


def _services(agent: dict[str, Any] | None = None) -> w.Services:
    """The world of a run whose person may open the attached file."""
    services = w.Services(agent=agent or {})
    InMemoryRecordAccess().readable(w.ACTOR, w.ORG, FILE["recordId"], virtualRecordId=FILE["virtualRecordId"]).serve(services.graph)
    services.graph.get_records_by_virtual_record_id = AsyncMock(return_value=[FILE["recordId"]])
    return services


async def _setup(filters: dict[str, Any], attachments: list[dict[str, Any]]) -> Any:  # noqa: ANN401
    services = _services()
    return await prepare_chat_state(
        {"query": "q", "chatMode": "internal_search", "filters": filters, "attachments": attachments, "previous_conversations": []},
        {"userId": w.ACTOR, "orgId": w.ORG, "userEmail": "user@corp.example", "sendUserInfo": True}, FakeChatModel(),
        resolve_chat_mode_policy("internal_search"), logging.getLogger("attached-file"), retrieval_service=services.retrieval,
        graph_provider=services.graph, reranker_service=None, config_service=services.config, org_info=None, model_name="m",
        model_key="k", is_multimodal_llm=False, system_prompts_config={}, client_name="pipeshub-ai", org_id=w.ORG,
    )


@pytest.mark.parametrize("chosen", CHOSEN)
async def test_the_assistant_s_filters_are_what_was_chosen(chosen: str) -> None:
    plain, with_file = [await _setup(dict(CHOSEN[chosen]), files) for files in ([], [FILE])]
    assert with_file.attachments.virtual_record_ids == with_file.chat_state["attachment_record_ids"] == ["vr-f"]
    assert with_file.query_info["filters"] == plain.query_info["filters"]
    for part in ("filters", "apps", "kb", "has_knowledge", "picked_source_ids"):
        assert with_file.chat_state[part] == plain.chat_state[part], part
    for scope in (search_scope, derive_scope):
        assert scope(with_file.chat_state) == scope(plain.chat_state)


async def test_an_agent_s_filters_are_its_sources() -> None:
    agent = w.agent_doc()
    filters = []
    for files in ([], [FILE]):
        services = _services(agent)
        run = RunContext.from_claim(w.claim(w.pinned_spec(tool_ids=[], kb=["kb-1"]), query="q", attachments=files))
        port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
        environment = await build_tool_environment(run, services, await w.model_factory(port)(run, services))
        filters.append(environment.context.tool_state["filters"])
    assert filters[0] == filters[1]
    assert "vr-f" not in str(filters[1])
