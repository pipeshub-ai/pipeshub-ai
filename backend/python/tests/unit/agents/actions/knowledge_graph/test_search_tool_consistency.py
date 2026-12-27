"""The agent's knowledge search tool: two readers with the same access, the same query, the same results.

``execute_search`` over the real ``RetrievalService`` (an in-memory vector store, and a graph that lists the same
records in a different order for each reader: tests/support/cross_user_world.py). The tool's own text is what the
model reads, so the order of the records in it is what is compared, and the references it minted.
"""

from __future__ import annotations

import re
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import app.modules.retrieval.retrieval_service as retrieval_module
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.models.blocks import BlockType
from app.services.vector_db.models import CollectionConfig
from tests.support import cross_user_world as world
from tests.support.in_memory_vector_db import InMemoryVectorDBService

_SEARCH = "app.agents.actions.knowledge_graph.ops.search"
_BUILDER = "app.modules.retrieval.context.builder"


def _record(vrid: str) -> dict[str, Any]:
    return {
        "id": f"rec-{vrid}", "_id": f"records/rec-{vrid}", "virtual_record_id": vrid, "record_name": f"Doc {vrid}",
        "context_metadata": f"Record ID: rec-{vrid}\nName: Doc {vrid}", "frontend_url": "https://app.example",
        "block_containers": {"blocks": [{"type": BlockType.TEXT.value, "data": f"{vrid} block {i}"} for i in range(2)], "block_groups": []},
    }


async def _flatten(results: list[dict[str, Any]], _blob: Any, _org: Any, _mm: Any, vr_map: dict[str, Any], *_a: Any, **_k: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    units = []
    for result in results:
        vrid = result["metadata"]["virtualRecordId"]
        vr_map.setdefault(vrid, _record(vrid))
        units.append({
            "virtual_record_id": vrid, "block_index": result["metadata"].get("blockIndex", 0), "block_type": BlockType.TEXT.value,
            "content": result["content"], "metadata": {}, "score": result["score"],
        })
    return units


async def _tool_result(user: str, *, query: str = world.QUERY) -> tuple[list[str], list[str]]:
    store = InMemoryVectorDBService()
    await store.create_collection("records", CollectionConfig(embedding_size=world.DIM))
    await store.upsert_points("records", world.points())
    state: dict[str, Any] = {
        "logger": MagicMock(), "retrieval_service": world.service(store, "records"), "graph_provider": AsyncMock(),
        "config_service": None, "org_id": world.ORG, "user_id": user, "filters": {"apps": ["app-drive"], "kb": []},
    }
    with ExitStack() as stack:
        stack.enter_context(patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})))
        stack.enter_context(patch.object(retrieval_module, "describe_search_records", AsyncMock()))
        stack.enter_context(patch(f"{_BUILDER}.get_flattened_results", side_effect=_flatten))
        stack.enter_context(patch(f"{_BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock))
        stack.enter_context(patch(f"{_SEARCH}.BlobStorage"))
        retrieval_module._user_cache.clear()
        result = await execute_search(state, query)
    text = result if isinstance(result, str) else "".join(getattr(p, "text", "") for p in result)
    records = re.findall(r"Name: Doc (vr-[\w-]+)", text)
    return list(dict.fromkeys(records)), [state["citation_ref_mapper"].ref_to_url[r] for r in sorted(state["citation_ref_mapper"].ref_to_url)]


async def test_equal_access_same_results_and_references() -> None:
    runs = {user: [await _tool_result(user) for _ in range(3)] for user in (world.USER_U, world.USER_W)}

    first_records, first_refs = runs[world.USER_U][0]
    assert len(first_records) >= 5, "the tool returned too little for the comparison to mean anything"
    for user, seen in runs.items():
        for records, refs in seen:
            assert records == first_records, f"{user} was shown other records"
            assert refs == first_refs, f"{user} was given other references"


async def test_the_search_runs_on_the_query_the_agent_wrote() -> None:
    """Not on the user's message: the agent picks its own query text, so that text is what a result is keyed by."""
    seen: list[list[str]] = []
    real = retrieval_module.RetrievalService.search_with_filters

    async def spy(self: Any, queries: list[str], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        seen.append(list(queries))
        return await real(self, queries, *args, **kwargs)

    with patch.object(retrieval_module.RetrievalService, "search_with_filters", spy):
        await _tool_result(world.USER_U, query="the agent's own wording")

    assert seen and all(queries == ["the agent's own wording"] for queries in seen)
