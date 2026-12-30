"""Rerank and the evidence cut see only what the permission filter admitted, on every retrieval path.

Denied passages are planted at the top of the vector ranking, holding every query word, on each path a search can
take: the container search, the record-id search (the graph declines containers), the container search moved to
record ids for a narrow reader, and a tool's own record-id list. The enumeration over-admits them, as a stale cache
or a RESTRICTED page does. Whatever the path, a recording reranker sees none of them, and what it sees does not change
with how many there are.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.models.blocks import BlockType
from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.modules.retrieval.context.evidence import EvidencePlan
from app.services.vector_db.const.const import CONNECTOR_IDS_FIELD
from app.services.vector_db.models import SearchResult
from tests.unit.modules.retrieval.context.test_evidence import SpyReranker
from tests.unit.modules.retrieval.test_narrow_access_fallback import (  # noqa: F401 - _isolated is an autouse fixture
    APPS,
    ORG,
    _Access,
    _FakeStore,
    _graph,
    _isolated,
    _service,
)

_BUILDER = "app.modules.retrieval.context.builder"
QUERY = "tides moon"


def _points(readable: int, denied: int, unreadable_filler: int = 0) -> list[SearchResult]:
    points: list[SearchResult] = []

    def add(vrid: str, text: str) -> None:
        points.append(SearchResult(
            id=f"{vrid}#0", score=1.0 - len(points) / 10_000,
            payload={"page_content": text, "metadata": {"virtualRecordId": vrid, "orgId": ORG},
                     CONNECTOR_IDS_FIELD: [APPS[0]]},
        ))

    for i in range(denied):
        add(f"d{i}", f"SECRET {i} tides moon tides moon")
    for i in range(unreadable_filler):
        add(f"u{i}", f"other {i}")
    for i in range(readable):
        add(f"r{i}", f"readable {i} tides" + (" moon" if i % 3 == 0 else ""))
    return points


def _record(vrid: str) -> dict[str, Any]:
    return {
        "id": f"rec-{vrid}", "virtual_record_id": vrid, "record_name": f"{vrid}.txt",
        "context_metadata": f"Record ID: rec-{vrid}", "frontend_url": "https://app.example",
        "block_containers": {"blocks": [{"type": BlockType.TEXT.value, "data": "x"}], "block_groups": []},
    }


def _flatten_every_hit(extra: list[dict[str, Any]]):  # noqa: ANN202
    """Units for every hit retrieval returned, plus ``extra``: what a flattener with a bug upstream would add."""

    async def flatten(search_results, blob_store, org_id, is_multimodal_llm, records, *args, **kwargs):  # noqa: ANN202
        units = []
        for hit in [*search_results, *extra]:
            vrid = hit["metadata"]["virtualRecordId"]
            records[vrid] = _record(vrid)
            units.append({
                "virtual_record_id": vrid, "block_index": 0, "block_type": BlockType.TEXT.value,
                "content": hit["content"], "score": hit["score"], "metadata": {},
            })
        return units

    return flatten


async def _evidence(path: str, denied: int, *, inject: bool = False) -> tuple[SpyReranker, Any, dict]:
    readable = {f"r{i}" for i in range(60)}
    denied_ids = {f"d{i}" for i in range(denied)}
    filler = 400 if path == "narrow" else 0
    access = _Access(readable, readable | denied_ids)
    store = _FakeStore(_points(60, denied, filler))
    service = _service(store, _graph(access), containers=path != "record_id")
    spy = SpyReranker()
    plan = EvidencePlan(
        query=QUERY, language="en", first_stage=50, rerank_top_n=24, keep_max=None, evidence_tokens=1_200,
        reranker=spy, floor=None,
    )
    service.evidence_plan = AsyncMock(return_value=plan)
    kwargs: dict[str, Any] = {}
    if path == "tool_ids":
        kwargs["virtual_record_ids_from_tool"] = sorted(readable | denied_ids)
    response = await service.search_with_filters([QUERY], "alice", ORG, limit=10, evidence_for=QUERY, **kwargs)
    assert response.get("evidencePlan") is plan, response.get("message")
    hits = response["searchResults"]
    planted = [{"metadata": {"virtualRecordId": "d0"}, "content": "SECRET planted tides moon", "score": 9.0}] if inject else []
    with (
        patch(f"{_BUILDER}.get_flattened_results", side_effect=_flatten_every_hit(planted)),
        patch(f"{_BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock),
        patch(f"{_BUILDER}.enrich_records_with_address_links", new_callable=AsyncMock),
    ):
        knowledge = await KnowledgeContextBuilder(
            blob_store=object(), graph_provider=None, org_id=ORG, user_id="alice",
        ).build(hits, response["virtual_to_record_map"], is_multimodal_llm=False, evidence=plan)
    return spy, knowledge, response


PATHS = ("container", "record_id", "narrow", "tool_ids")


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("denied", [1, 5, 30])
async def test_no_denied_passage_is_scored_or_shown(path: str, denied: int) -> None:
    spy, knowledge, response = await _evidence(path, denied)

    # Every first-stage passage was scored once, over all the rerank's calls, and none of them saw a denied one.
    assert spy.calls >= 1 and len(spy.seen) == knowledge.selection.counts["first_stage"]
    assert not any("SECRET" in doc for doc in spy.seen)
    assert all(unit["virtual_record_id"].startswith("r") for unit in knowledge.ranked)
    assert not any(hit["metadata"]["virtualRecordId"].startswith("d") for hit in response["searchResults"])
    assert knowledge.selection.unreadable_dropped == 0


@pytest.mark.parametrize("path", PATHS)
async def test_what_is_scored_does_not_change_with_the_number_of_denied_passages(path: str) -> None:
    clean, clean_knowledge, _ = await _evidence(path, 0)
    for denied in (1, 5):
        spy, knowledge, _ = await _evidence(path, denied)
        assert spy.seen == clean.seen
        assert [u["virtual_record_id"] for u in knowledge.ranked] == [u["virtual_record_id"] for u in clean_knowledge.ranked]


@pytest.mark.parametrize("path", PATHS)
async def test_the_first_stage_is_fifty_readable_passages(path: str) -> None:
    _, knowledge, response = await _evidence(path, 30)
    assert len(response["searchResults"]) >= 50
    assert knowledge.selection.counts["first_stage"] == 50


@pytest.mark.parametrize("path", PATHS)
async def test_a_unit_outside_the_permission_answer_is_dropped_before_scoring(path: str) -> None:
    spy, knowledge, _ = await _evidence(path, 3, inject=True)
    assert knowledge.selection.unreadable_dropped == 1
    assert not any("SECRET" in doc for doc in spy.seen)
    assert all(unit["virtual_record_id"].startswith("r") for unit in knowledge.ranked)
