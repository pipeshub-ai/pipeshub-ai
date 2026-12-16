"""A service-account agent's run is the person asking's, but its knowledge is read as the agent's identity.

The route hands the loop ``knowledgeUserId`` (the agent's bound service account, else its creator). Search, record
reads and the checks that decide which hits may be shown use it; the run's own ``user_id`` (skills, run ownership,
artifacts, audit) stays the person. Without it every read is the person's own, as for any other agent.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops.index_pending import pending_records
from app.agents.agent_loop.context import AgentContext
from app.harness.knowledge.knowledge_service import (
    FetchRequest,
    KnowledgeCall,
    KnowledgeService,
    backends_of,
)
from app.modules.agents.qna.chat_state import build_initial_state
from app.utils.record_access import knowledge_user_id_of
from tests.unit.harness.knowledge.knowledge_world import (
    ORG,
    FakeRetrieval,
    chat_state,
    rendering,
)


def test_the_knowledge_identity_defaults_to_the_runs_own() -> None:
    assert knowledge_user_id_of({"user_id": "bob"}) == "bob"
    assert knowledge_user_id_of({"user_id": "bob", "knowledge_user_id": "alice"}) == "alice"
    assert knowledge_user_id_of({"user_id": "bob", "knowledge_user_id": ""}) == "bob"
    assert knowledge_user_id_of(None) == ""


def test_the_state_and_the_context_carry_it_and_keep_the_run_the_persons() -> None:
    query_info = {"query": "q", "knowledgeUserId": "alice", "service_agent": True, "credentialOwner": "agent-1"}
    state = build_initial_state(
        query_info, {"userId": "bob", "orgId": ORG}, None, MagicMock(), None, None, None, None, None, None, None,
        "react", has_sql_connector=False,
    )
    assert (state["user_id"], state["knowledge_user_id"], state["service_agent"]) == ("bob", "alice", True)
    context = AgentContext.from_chat_state(state)
    assert (context.user_id, context.knowledge_user_id, context.service_agent) == ("bob", "alice", True)
    assert context.artifact_owner_user_id == "bob"
    plain = build_initial_state(
        {"query": "q"}, {"userId": "bob", "orgId": ORG}, None, MagicMock(), None, None, None, None, None, None, None,
        "react", has_sql_connector=False,
    )
    assert (plain["knowledge_user_id"], plain["service_agent"]) == ("bob", False)


async def test_search_reads_as_the_agents_identity_and_returns_what_the_person_cannot_read() -> None:
    retrieval = FakeRetrieval()
    # bob asks; the agent's identity is alice, who reads the Alpha plan bob cannot.
    state = chat_state("bob", retrieval, knowledge_user_id="alice")
    with rendering():
        out = str(await KnowledgeGraph(state).search(query="launch plan"))  # type: ignore[arg-type]
    assert "ALPHA7319" in out and "BRAVO5581" not in out
    assert [c["user_id"] for c in retrieval.calls] == ["alice"]
    # The run is still bob's.
    assert state["user_id"] == "bob"


async def test_search_without_an_agent_identity_is_the_persons_own() -> None:
    retrieval = FakeRetrieval()
    state = chat_state("bob", retrieval)
    with rendering():
        out = str(await KnowledgeGraph(state).search(query="launch plan"))  # type: ignore[arg-type]
    assert "BRAVO5581" in out and "ALPHA7319" not in out
    assert [c["user_id"] for c in retrieval.calls] == ["bob"]


@pytest.mark.parametrize("via", ["state", "context"])
async def test_a_record_read_checks_the_agents_identity(via: str) -> None:
    state = chat_state("bob", FakeRetrieval(), knowledge_user_id="alice")
    seen: dict[str, Any] = {}

    async def read(*, context: Any, **_k: Any) -> tuple[str, None]:  # noqa: ANN401
        seen["reader"] = context.user_id
        return "ok", None

    if via == "state":
        call = KnowledgeCall.from_state(state)
    else:
        call = KnowledgeCall.from_context(MagicMock(
            tool_state=state, org_id=ORG, user_id="bob", knowledge_user_id="alice", user_info={}, user_email="",
            is_service_account=False, filters={}, agent_knowledge=[], apps=[], kb=[], has_knowledge=True,
            llm=None, is_multimodal_llm=False, context_length=None, query="", needs_whole_document=False,
            include_retrieval_context=False,
        ))
    with patch("app.agents.actions.knowledge_graph.ops.fetch.execute_fetch_record", side_effect=read):
        await KnowledgeService(backends_of(state)).fetch(call, FetchRequest(record_ids=["rec-a"], reason="r"))
    assert seen["reader"] == "alice"
    assert state["user_id"] == "bob"


async def test_the_indexing_check_on_hits_uses_the_agents_identity() -> None:
    gates: list[str] = []

    class Gate:
        def __init__(self, _graph: object, _org: str, user_id: str, **_k: object) -> None:
            gates.append(user_id)

        async def decide_grants(self, _ids: list[str]) -> dict[str, Any]:
            return {}

    state = {"graph_provider": AsyncMock(), "user_id": "bob", "knowledge_user_id": "alice"}
    with patch("app.harness.knowledge.read_gate.RecordReadGate", Gate), \
            patch("app.agents.actions.knowledge_graph.ops.index_pending.bound_org_id", return_value=ORG):
        await pending_records(state, ["rec-a"])
    assert gates == ["alice"]
