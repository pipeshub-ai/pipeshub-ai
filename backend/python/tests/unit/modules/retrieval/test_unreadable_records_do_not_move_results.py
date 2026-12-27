"""A search answers the same whether or not the store holds matching records its reader cannot open.

``RetrievalService`` over the real ``QdrantService`` on qdrant-client's in-memory engine, which counts term rarity (IDF) as the
server does. The graph is a stand-in that says which records the reader may open.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from qdrant_client import AsyncQdrantClient

import app.modules.retrieval.retrieval_service as mod
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.vector_db.models import (
    CollectionConfig,
    QuantizationType,
    SparseVector,
    VectorPoint,
)
from app.services.vector_db.qdrant.qdrant import QdrantService
from tests.support.ai_mode_config import resolver_ready

ORG = "org-1"
FALCON, RENEWAL, OTHER = 1, 2, 3
QUERY = SparseVector(indices=[FALCON, RENEWAL], values=[1.0, 1.0])
#: Two records tie on the dense leg and hold one query word each; four more hold neither.
READABLE = {
    "vis-a": ([0.8, 0.6, 0.0], [RENEWAL]),
    "vis-b": ([0.8, 0.6, 0.0], [FALCON]),
    **{f"vis-f{i}": ([0.3, 0.0, 0.95], [OTHER]) for i in range(4)},
}


def _unreadable(term: int, dense: list[float]) -> dict[str, tuple[list[float], list[int]]]:
    return {f"hid-{i:02d}": (dense, [term]) for i in range(12)}


async def _store(records: dict[str, tuple[list[float], list[int]]]) -> QdrantService:
    store = QdrantService.__new__(QdrantService)
    QdrantService.__init__(store, MagicMock())
    store.client = AsyncQdrantClient(location=":memory:")
    store._server_version = AsyncMock(return_value=(1, 20, 2))
    await store.create_collection("records", CollectionConfig(embedding_size=3, quantization=QuantizationType.NONE))
    await store.upsert_points("records", [
        VectorPoint(
            id=f"00000000-0000-0000-0000-{i:012d}", dense_vector=dense,
            sparse_vector=SparseVector(indices=terms, values=[1.0] * len(terms)),
            payload={"page_content": vrid, "metadata": {"virtualRecordId": vrid, "orgId": ORG, "blockIndex": 0}},
        )
        for i, (vrid, (dense, terms)) in enumerate(records.items())
    ])
    return store


def _graph() -> AsyncMock:
    graph = AsyncMock()
    readable = {vrid: f"rec-{vrid}" for vrid in READABLE}

    async def check(_user: str, _org: str, *, virtual_record_ids: Any = (), **_: object) -> AccessCheck:  # noqa: ANN401
        return AccessCheck(records_by_vrid={v: readable[v] for v in virtual_record_ids if v in readable})

    async def records(ids: list[str], *_: object, **__: object) -> list[dict[str, Any]]:
        return [{"_key": i, "virtualRecordId": i.removeprefix("rec-"), "origin": "CONNECTOR", "recordName": i,
                 "mimeType": "text/plain", "connectorId": "app", "webUrl": f"https://example.test/{i}", "orgId": ORG} for i in ids]

    graph.get_accessible_virtual_record_ids = AsyncMock(return_value=readable)
    graph.check_access = AsyncMock(side_effect=check)
    graph.get_records_by_record_ids = AsyncMock(side_effect=records)
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "reader", "email": "reader@example.test"})
    graph.get_knowledge_hub_access_v3 = AsyncMock(return_value={})
    graph.get_records_people_summary = AsyncMock(return_value={})
    return graph


async def _answers(
    records: dict[str, tuple[list[float], list[int]]], monkeypatch: pytest.MonkeyPatch
) -> tuple[list, list]:
    """What the reader sees: (hits of the search, hits of the keyword search), ids and scores in order."""
    monkeypatch.setattr(mod, "_user_cache", {})
    mod.narrow_access_memo.clear()
    registry = MagicMock(strategy_name="single", resolve_for_query=AsyncMock(return_value=["records"]))
    service = mod.RetrievalService(
        logging.getLogger("test"), resolver_ready(AsyncMock()), registry, await _store(records), _graph(), MagicMock(),
    )
    service.publications = MagicMock(enabled=AsyncMock(return_value=False))
    service.get_embedding_model_instance = AsyncMock(
        return_value=MagicMock(aembed_query=AsyncMock(return_value=[1.0, 0.0, 0.0])),
    )
    service._ensure_sparse_embedder = AsyncMock(return_value=MagicMock(embed_query=AsyncMock(return_value=QUERY)))
    service._excluded_demo_apps = AsyncMock(return_value=frozenset())
    service.evidence_plan = AsyncMock(return_value=None)
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})), \
            patch.object(mod, "describe_search_records", AsyncMock()):
        found = await service.search_with_filters(["falcon renewal"], "reader", ORG, limit=10, knowledge_search=True)
        lexical = await service.search_lexical(["falcon renewal"], "reader", ORG, limit=10)
    assert found["status_code"] == 200, found
    return (
        [(hit["metadata"]["virtualRecordId"], hit["score"]) for hit in found["searchResults"]],
        [(hit.virtual_record_id, hit.score) for hit in lexical.hits[0]],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("term", [FALCON, RENEWAL])
@pytest.mark.parametrize("dense", [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], ids=["closest", "far"])
async def test_matching_records_the_reader_cannot_open_change_nothing(
    term: int, dense: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    alone = await _answers(READABLE, monkeypatch)
    assert {"vis-a", "vis-b"} <= {vrid for vrid, _ in alone[0]}
    assert alone[1]
    assert await _answers({**READABLE, **_unreadable(term, dense)}, monkeypatch) == alone
