"""The entity tools read what the user can reach on each call.

One read serves the uses inside a call. Nothing of it stays in the run's state, so the next call, and an agent that was
handed the state earlier, answer for the access the user has then.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops import (
    co_mentions,
    entity_discovery,
    entity_records,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    load_entity_access_context,
    remember_entities,
)
from app.agents.actions.knowledge_graph.ops.turn_people import one_tool_call
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
    EntityHit,
    EntityRecordPage,
    RecordCount,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

COLLECTION = "Harbor collection"
RECORD = "Harbor budget"
TOPIC = "Harbor relocation"


class _Reach:
    """A user who reaches one collection until ``take_away``."""

    def __init__(self) -> None:
        self.apps = [{"id": "kb-1", "name": COLLECTION, "type": "KB"}]
        self.error: Exception | None = None
        self.graph = MagicMock()
        self.graph.get_entity_access_context = AsyncMock(side_effect=self._read)
        self.graph.resolve_named_entity_redirects = AsyncMock(return_value={})
        self.graph.get_named_entity_mentions_from_records = AsyncMock(return_value=[])

    async def _read(self, *_: object, **__: object) -> dict[str, Any]:
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return {"user_key": "ukey", "apps": list(self.apps), "record_group_ids": []}

    def take_away(self) -> None:
        self.apps = []

    @property
    def reads(self) -> int:
        return self.graph.get_entity_access_context.await_count


@pytest.fixture
def reach() -> _Reach:
    return _Reach()


@pytest.fixture
def state(reach: _Reach) -> dict[str, Any]:
    return {
        "org_id": "org-1", "user_id": "user-1", "graph_provider": reach.graph, "entity_vector_store": MagicMock(),
        KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(
            mode=KnowledgeGraphMode.FULL, named_entities=True, search_by_entities=True, record_query=True,
        ),
    }


@pytest.fixture(autouse=True)
def _stores(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stores behind the tools answer for the context they are given, as the real ones do."""
    row = {"_key": "rec-1", "recordName": RECORD, "recordType": "FILE", "connectorId": "kb-1", "virtualRecordId": "vr-1"}

    async def hits(_store: object, _graph: object, context: EntityAccessContext, *_: object, **__: object) -> list[EntityHit]:
        if not context.app_ids:
            return []
        return [EntityHit(
            entity_id="topic-1", entity_type="topic", name=TOPIC, score=0.9, records=[row], more_records=False,
        )]

    async def listing(_graph: object, context: EntityAccessContext, **_: object) -> EntityRecordPage:
        return EntityRecordPage(records=[row] if context.app_ids else [], next_cursor=None)

    monkeypatch.setattr(entity_discovery, "search_entities_for_user", hits)
    monkeypatch.setattr(entity_records, "count_accessible_entity_records", AsyncMock(
        return_value=RecordCount(frozenset(), exact=True),
    ))
    for module in (entity_records, co_mentions):
        monkeypatch.setattr(module, "list_accessible_entity_records", listing)
        monkeypatch.setattr(module, "first_readable_offsets", AsyncMock(return_value={}))
        monkeypatch.setattr(module, "resolve_frontend_url", AsyncMock(return_value=None))
    monkeypatch.setattr(entity_records, "cite_listed_records", AsyncMock(return_value={}))


_NAMING = {
    "search_entities": {"query": "harbor"},
    "_search_entities_with_queries": {"queries": ["harbor", "budget"]},
    "find_records_by_entity": {"entity_id": "topic-1", "entity_type": "topic"},
    "find_co_mentioned_entities": {"entity_ids": ["topic-1"]},
}
_EVERY_TOOL = {
    **_NAMING,
    "search_by_entities": {"mentions": [{"name": "Harbor"}]},
    "find_records_by_person": {"person": "Ada Lovelace"},
    "find_records_by_value": {"kinds": ["date"], "date_from": "2026-01-01"},
    "find_records": {"where": [{"entity": {"type": "topic", "id": "topic-1"}}]},
    "_merged_find_records_by_entity": {"entity_id": "topic-1", "entity_type": "topic"},
    "_merged_find_records_by_person": {"person": "Ada Lovelace"},
    "_merged_find_records_by_value": {"kinds": ["date"], "date_from": "2026-01-01"},
}


def _call(state: dict[str, Any], tool: str) -> Awaitable[Any]:
    method: Callable[..., Awaitable[Any]] = getattr(KnowledgeGraph(state=state), tool)
    return method(**_EVERY_TOOL[tool])


@pytest.mark.parametrize("tool", sorted(_NAMING))
async def test_a_call_answers_for_the_access_the_user_has_then(
    reach: _Reach, state: dict[str, Any], tool: str,
) -> None:
    first = str(await _call(state, tool))
    assert TOPIC in first or RECORD in first or "readable records" in first
    remember_entities(state, [{"entityId": "topic-1", "entityType": "topic", "name": TOPIC}])
    handed_earlier = dict(state)
    reach.take_away()

    # The run itself, and an agent it handed its state to before.
    for holder in (state, handed_earlier):
        later = str(await _call(holder, tool))
        for told in (COLLECTION, RECORD, TOPIC, "rec-1", "kb-1"):
            assert told not in later, f"{tool}: {told}"


@pytest.mark.parametrize("tool", sorted(_EVERY_TOOL))
async def test_a_failed_read_is_a_failed_call_never_the_earlier_reach(
    reach: _Reach, state: dict[str, Any], tool: str,
) -> None:
    await load_entity_access_context(state)
    before = reach.reads
    reach.error = RuntimeError("graph down")

    later = str(await _call(state, tool))

    assert reach.reads > before, "the call did not read the user's reach"
    assert COLLECTION not in later and "No readable records" not in later and "No accessible" not in later


async def test_the_uses_inside_one_call_share_one_read(reach: _Reach, state: dict[str, Any]) -> None:
    with one_tool_call():
        contexts = await asyncio.gather(*(load_entity_access_context(state) for _ in range(3)))
        contexts.append(await load_entity_access_context(state))
    assert reach.reads == 1
    assert all(context.app_ids == {"kb-1"} for context in contexts)

    await _call(state, "_search_entities_with_queries")
    assert reach.reads == 2


async def test_nothing_of_the_reach_is_kept_in_the_state(reach: _Reach, state: dict[str, Any]) -> None:
    keys = set(state)
    with one_tool_call():
        await load_entity_access_context(state)
    assert set(state) == keys


async def test_a_failed_read_inside_a_call_is_an_error_and_read_again(reach: _Reach, state: dict[str, Any]) -> None:
    with one_tool_call():
        reach.error = RuntimeError("graph down")
        with pytest.raises(EntityAccessError):
            await load_entity_access_context(state)
        reach.error = None
        assert (await load_entity_access_context(state)).app_ids == {"kb-1"}
