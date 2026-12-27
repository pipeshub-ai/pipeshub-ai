"""A turn's people and dates hold every knowledge tool search (TS-RET-13, TS-ISO-07).

The turn's ``filters.people`` and its dates (``turn_time_range`` in the tool state) reach each
``search_with_filters`` call a tool makes. A tool's own date arguments intersect with the turn's dates, never
replace them, and nothing a tool asks for widens what the turn allowed.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.outside_dates import (
    DATE_FILTER_SAFETY_NET_ENV_VAR,
)
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.agents.actions.knowledge_graph.ops.time_range import parse_time_range
from app.agents.actions.knowledge_graph.ops.timeline import (
    TIMELINE_SUMMARIES_ENV_VAR,
    execute_timeline_search,
)
from app.modules.agents.knowledge_scope import resolve_agent_filters
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from app.services.graph_db.interface.graph_db_provider import AccessCheck

_PEOPLE = [{"roles": ["author"], "emails": ["priya@example.com"]}]


def _range(**dates: str) -> dict[str, int]:
    time_range, error = parse_time_range(**dates)
    assert error is None
    assert time_range is not None
    return time_range


# The turn: created in the first quarter of 2025.
_TURN = _range(created_after="2025-01-01", created_before="2025-03-31")


def _empty_retrieval() -> AsyncMock:
    retrieval = AsyncMock()
    retrieval.search_with_filters = AsyncMock(
        return_value={"status_code": 200, "searchResults": [], "virtual_to_record_map": {}},
    )
    return retrieval


def _state(retrieval: Any, filters: dict[str, Any], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "logger": MagicMock(),
        "retrieval_service": retrieval,
        "graph_provider": AsyncMock(),
        "config_service": MagicMock(),
        "org_id": "o1",
        "user_id": "u1",
        "user_info": {"userId": "u1", "orgId": "o1"},
        "filters": filters,
        "final_results": [],
        **extra,
    }


@pytest.fixture(autouse=True)
def _plain_ranked_search(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TIMELINE_SUMMARIES_ENV_VAR, "false")


@pytest.mark.asyncio
async def test_agent_turn_people_intersect_agent_scope() -> None:
    """TS-RET-13: an agent's turn asks for a source outside the agent and for people. The search keeps
    the agent's own source only, and carries the people with it: they narrow inside the agent's scope."""
    agent_knowledge = [{"connectorId": "app-agent", "type": "JIRA"}]
    filters = resolve_agent_filters(
        agent_knowledge,
        {"apps": ["app-agent", "app-elsewhere"], "people": _PEOPLE},
        is_universal_agent=False,
    ).filters
    retrieval = _empty_retrieval()
    state = _state(retrieval, filters, agent_knowledge=agent_knowledge, **{TURN_TIME_RANGE_STATE_KEY: _TURN})

    with patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep") as grep:
        await execute_search(state, "renewal terms")

    retrieval.search_with_filters.assert_awaited()
    for call in retrieval.search_with_filters.await_args_list:
        groups = call.kwargs["filter_groups"]
        assert groups.get("apps") == ["app-agent"]
        assert groups["people"] == _PEOPLE
        assert call.kwargs["time_range"] == _TURN
    # Grep does not take the people: run, its hits would come from outside them.
    grep.assert_not_called()


@pytest.mark.asyncio
async def test_agent_turn_without_people_keeps_grep() -> None:
    """The control for the grep check above: the same turn without people runs grep."""
    retrieval = _empty_retrieval()
    state = _state(retrieval, {"apps": ["app-agent"], "kb": []})
    with patch(
        "app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", new=AsyncMock(return_value=[]),
    ) as grep:
        await execute_search(state, "renewal terms")
    grep.assert_called_once()
    assert "people" not in retrieval.search_with_filters.await_args.kwargs["filter_groups"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_dates", "expected"),
    [
        # Inside the turn: the tool's own bounds hold.
        ({"created_after": "2025-02-01", "created_before": "2025-02-28"},
         _range(created_after="2025-02-01", created_before="2025-02-28")),
        # Wider than the turn: the turn's bounds hold.
        ({"created_after": "2024-01-01", "created_before": "2025-12-31"}, _TURN),
        # Overlapping: the later start and the earlier end.
        ({"created_after": "2025-03-01", "created_before": "2025-06-30"},
         _range(created_after="2025-03-01", created_before="2025-03-31")),
        # Another date: both hold.
        ({"modified_after": "2025-02-15"}, {**_TURN, **_range(modified_after="2025-02-15")}),
        # None: the turn's.
        ({}, _TURN),
    ],
    ids=["inside", "wider", "overlap", "other-date", "none"],
)
async def test_tool_dates_intersect_turn_dates(
    monkeypatch: pytest.MonkeyPatch, tool_dates: dict[str, str], expected: dict[str, int],
) -> None:
    """A tool's own dates narrow inside the turn's and never widen past them; the search without the tool's
    dates (the outside-dates net) drops only the tool's own, never the turn's."""
    monkeypatch.setenv(DATE_FILTER_SAFETY_NET_ENV_VAR, "true")
    retrieval = _empty_retrieval()
    state = _state(retrieval, {"apps": ["app-1"], "kb": []}, **{TURN_TIME_RANGE_STATE_KEY: _TURN})

    with patch(
        "app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", new=AsyncMock(return_value=[]),
    ):
        await execute_search(state, "renewal terms", **tool_dates)

    ranges = [call.kwargs["time_range"] for call in retrieval.search_with_filters.await_args_list]
    assert ranges[0] == expected
    if not tool_dates:
        # The turn's dates have no outside to look in: no second search runs.
        assert len(ranges) == 1
    for time_range in ranges:
        # Every search, the net included, stays inside the turn's quarter.
        assert time_range["source_created_after_ms"] >= _TURN["source_created_after_ms"]
        assert time_range["source_created_before_ms"] <= _TURN["source_created_before_ms"]


class _Recorder:
    """A retrieval that records each search and finds nothing."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def search_with_filters(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        self.calls.append(kwargs)
        return {"status_code": 404, "searchResults": [], "message": "No accessible documents"}


@pytest.mark.asyncio
async def test_timeline_dates_intersect_turn_dates() -> None:
    """The timeline tool: every period and the whole-span search stay inside the turn's dates, carry its people
    and types, and name the token user for ``self``."""
    retrieval = _Recorder()
    state = _state(
        retrieval, {"apps": ["app-1"], "kb": [], "people": _PEOPLE},
        user_info={"userId": "u1", "orgId": "o1", "callerUserId": "caller-1"},
        **{TURN_TIME_RANGE_STATE_KEY: _TURN},
    )

    await execute_timeline_search(state, "renewal terms", start="2024-06-01", end="2025-12-31")

    assert retrieval.calls
    for call in retrieval.calls:
        time_range = call["time_range"] or {}
        assert time_range.get("source_created_after_ms", 0) >= _TURN["source_created_after_ms"]
        assert time_range.get("source_created_before_ms", 2**62) <= _TURN["source_created_before_ms"]
        assert call["filter_groups"]["people"] == _PEOPLE
        assert call["caller_user_id"] == "caller-1"


@pytest.mark.asyncio
async def test_timeline_outside_the_turn_dates_finds_nothing_without_searching() -> None:
    """A timeline whose span lies wholly outside the turn's dates searches nothing."""
    retrieval = _Recorder()
    state = _state(retrieval, {"apps": ["app-1"], "kb": []}, **{TURN_TIME_RANGE_STATE_KEY: _TURN})

    result = await execute_timeline_search(state, "renewal terms", start="2025-06-01", end="2025-09-30")

    assert retrieval.calls == []
    assert '"result_count": 0' in result


@pytest.mark.asyncio
async def test_replayed_people_filter_matches_only_readable(
    logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store,
) -> None:
    """TS-ISO-07: a turn replays the people filter copied from another person's conversation. The search runs as
    the replayer, and the record-filter engine (here its contract: the matches the replayer can read) reads as the
    replayer: a record the copied people match that only the other person reads never reaches the vector query."""
    from tests.unit.modules.retrieval.test_retrieval_service import _engine_with

    service = _real_retrieval(logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store)
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "replayer-key", "email": "r@example.com"}
    # What the replayer reads; "vr-theirs" is the other person's alone.
    mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr-mine": "rec-mine"}
    mock_graph_provider.check_access = AsyncMock(side_effect=lambda _key, _org, *, node_ids=(), virtual_record_ids=(), **_kw: AccessCheck(
        node_ids=frozenset(n for n in node_ids if n == "rec-mine"), node_ids_in_scope=frozenset(n for n in node_ids if n == "rec-mine"),
        records_by_vrid={v: "rec-mine" for v in virtual_record_ids if v == "vr-mine"},
    ))
    copied = [{"roles": ["author"], "ids": ["person-from-their-chat"]}]
    resolve = AsyncMock(return_value=[{"userIds": ["person-from-their-chat"], "personIds": [], "outTypes": ["AUTHOR"], "inTypes": []}])
    resolve.vids = frozenset({"vr-mine", "vr-theirs"})
    resolve.error = None
    mock_graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)

    state = _state(service, {"apps": [], "kb": [], "people": copied}, user_id="replayer",
                   user_info={"userId": "replayer", "orgId": "o1"})
    with _engine_with(resolve, readable={"vr-mine": "rec-mine"}) as inputs, \
            patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep") as grep:
        await execute_search(state, "renewal terms")

    assert [i["user_id"] for i in inputs] == ["replayer"]
    assert resolve.await_args.kwargs["user_id"] == "replayer"
    assert resolve.await_args.kwargs["clauses"] == copied
    must = mock_vector_db_service.filter_collection.await_args.kwargs["must"]
    assert must["virtualRecordId"] == ["vr-mine"]
    assert must["orgId"] == "o1"
    grep.assert_not_called()


def _real_retrieval(logger, config, vector_db, graph, blob):  # noqa: ANN202
    """A real ``RetrievalService`` over the shared fakes, with no sparse model and nothing published."""
    from app.modules.retrieval.retrieval_service import RetrievalService
    from tests.support.ai_mode_config import resolver_ready

    config = resolver_ready(config)  # the search reads the org's AI mode through it; a bare AsyncMock reads wrong
    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=["test_collection"])
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder") as sparse_cls:
        sparse_cls.return_value = AsyncMock(embed_query=AsyncMock(return_value=MagicMock(indices=[0], values=[1.0])))
        service = RetrievalService(
            logger=logger, config_service=config, collection_registry=registry,
            vector_db_service=vector_db, graph_provider=graph, blob_store=blob,
        )
    service.publications = MagicMock(enabled=AsyncMock(return_value=False))
    service._execute_parallel_searches = AsyncMock(return_value=[])
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["search", "timeline"])
async def test_service_agent_self_is_the_token_user_not_the_service_identity(
    tool, logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store,
) -> None:
    """A service-account agent reads knowledge as its own identity, yet ``self`` names the person asking: the token
    user, never the agent's account or creator. No ``callerUserId`` is set, as on every route today."""
    from tests.unit.modules.retrieval.test_retrieval_service import _engine_with

    service = _real_retrieval(logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store)
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "svc-key", "email": "svc@example.com"}
    mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr-1": "rec-1"}
    mock_graph_provider.check_access = AsyncMock(side_effect=lambda _key, _org, *, node_ids=(), virtual_record_ids=(), **_kw: AccessCheck(
        node_ids=frozenset(n for n in node_ids if n == "rec-1"), node_ids_in_scope=frozenset(n for n in node_ids if n == "rec-1"),
        records_by_vrid={v: "rec-1" for v in virtual_record_ids if v == "vr-1"},
    ))
    resolve = AsyncMock(return_value=[{"userIds": ["person-1"], "personIds": [], "outTypes": ["AUTHOR"], "inTypes": []}])
    resolve.vids = frozenset({"vr-1"})
    resolve.error = None
    mock_graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)
    state = _state(
        service, {"apps": [], "kb": [], "people": [{"roles": ["author"], "self": True}]},
        user_id="person-1", knowledge_user_id="service-1", user_info={"userId": "person-1", "orgId": "o1"},
    )
    with _engine_with(resolve, readable={"vr-1": "rec-1"}) as inputs, \
            patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep"):
        if tool == "search":
            await execute_search(state, "my notes")
        else:
            await execute_timeline_search(state, "my notes", start="2025-01-01", end="2025-03-31")

    resolve.assert_awaited()
    assert {call.kwargs["user_id"] for call in resolve.await_args_list} == {"person-1"}
    # Knowledge is still read as the service identity.
    assert inputs and {i["user_id"] for i in inputs} == {"service-1"}
