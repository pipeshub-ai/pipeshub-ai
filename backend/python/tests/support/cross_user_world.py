"""Readers with the same access (U and W), and one with a direct grant more (V), and a corpus in which every chunk ties, for determinism tests.

Shared by the in-memory test (tests/unit/modules/retrieval/test_cross_user_determinism.py) and the
real-store test (tests/integration/vector_db/test_cross_user_determinism.py): the same question
asked by either reader must bring back the same sources in the same order.

The graph lists the records in a different order for each reader, as a traversal does. Every chunk
has the same dense vector and the same text, so every score ties on every leg; whatever fixes the
order is then the store's tie handling and the service's own, never the content.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import app.modules.retrieval.retrieval_service as mod
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.vector_db.models import VectorPoint
from tests.support.ai_mode_config import resolver_ready

ORG = "5f0c1d2e3a4b5c6d7e8f9a0b"
DIM = 8
CHUNKS_PER_RECORD = 2
SHARED = [f"vr-{i:02d}" for i in range(24)]
EXTRA = "vr-extra"  # the one record only a direct grant to USER_V reaches
# U and W have the same access (listed in opposite orders); V has the same plus one direct grant.
USER_U, USER_V, USER_W = "user-u", "user-v", "user-w"
QUERY = "quarterly planning"
VECTOR = [1.0] + [0.0] * (DIM - 1)


def points(prefix: str = "") -> list[VectorPoint]:
    """Every chunk of every record: the same vector, the same text."""
    from tests.integration.vector_db.helpers import (
        point_id,  # a UUID: Qdrant takes no other id
    )

    return [
        VectorPoint(
            id=point_id(f"{prefix}{vrid}#{block}"),
            dense_vector=list(VECTOR),
            payload={
                "page_content": "quarterly planning notes",
                "metadata": {"virtualRecordId": vrid, "orgId": ORG, "blockId": f"b{block}", "blockIndex": block},
                "connectorIds": ["app-drive"],
                "recordGroupIds": [],
            },
        )
        for vrid in [*SHARED, EXTRA] for block in range(CHUNKS_PER_RECORD)
    ]


def readable(user: str) -> list[str]:
    """What the graph lists for the user, in the user's own order."""
    base = list(SHARED) if user == USER_U else list(reversed(SHARED))
    return [*base, EXTRA] if user == USER_V else base  # V: reversed like W, plus the grant


def graph() -> AsyncMock:
    g = AsyncMock()

    async def accessible(user_id: str, org_id: str, filters: dict | None = None, **_: object) -> dict[str, str]:
        return {v: f"rec-{v}" for v in readable(user_id)}

    async def records(record_ids: list[str], org_id: str, **_: object) -> list[dict[str, Any]]:
        return [
            {
                "_key": rid, "virtualRecordId": rid.removeprefix("rec-"), "origin": "CONNECTOR", "recordName": rid,
                "mimeType": "text/plain", "connectorName": "DRIVE", "connectorId": "app-drive",
                "webUrl": f"https://example.test/{rid}", "orgId": org_id,
            }
            for rid in record_ids
        ]

    async def verify(vrids: list[str], user_id: str, org_id: str, **_: object) -> dict[str, str]:
        mine = set(readable(user_id))
        return {v: f"rec-{v}" for v in vrids if v in mine}

    async def check(user_key: str, org_id: str, *, virtual_record_ids=(), **_: object) -> AccessCheck:
        mine = set(readable(user_key))
        return AccessCheck(records_by_vrid={v: f"rec-{v}" for v in virtual_record_ids if v in mine})

    g.get_accessible_virtual_record_ids = AsyncMock(side_effect=accessible)
    g.filter_accessible_virtual_record_ids = AsyncMock(side_effect=verify)
    g.get_records_by_record_ids = AsyncMock(side_effect=records)
    g.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, **_: {"_key": user_id, "email": f"{user_id}@example.test"})
    g.check_access = AsyncMock(side_effect=check)
    g.get_knowledge_hub_access_v3 = AsyncMock(return_value={})
    return g


def service(store: Any, collection: str) -> mod.RetrievalService:  # noqa: ANN401
    """A fresh service (a cold process: no query-embedding cache, no user cache) over ``store``."""
    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=[collection])
    # A config the AI-mode resolver can read; nothing chose a mode, so the search is a cloud one.
    s = mod.RetrievalService(logging.getLogger("cross-user-determinism"), resolver_ready(AsyncMock()), registry, store, graph(), MagicMock())
    s.publications = MagicMock(enabled=AsyncMock(return_value=False))
    embedder = MagicMock()
    embedder.aembed_query = AsyncMock(return_value=list(VECTOR))
    s.get_embedding_model_instance = AsyncMock(return_value=embedder)
    s._ensure_sparse_embedder = AsyncMock(return_value=None)  # no model download: the dense leg and the text leg
    s._excluded_demo_apps = AsyncMock(return_value=frozenset())
    s._container_filter_enabled = AsyncMock(return_value=False)
    s._keep_permitted_hits = AsyncMock(side_effect=lambda hits, enumerated, *a, **k: enumerated)
    return s


async def sources(store: Any, collection: str, user: str, *, limit: int = 10) -> list[tuple[str, str, str]]:  # noqa: ANN401
    """(virtualRecordId, recordId, point id) of each result, best first, for ``user``'s search."""
    response = await service(store, collection).search_with_filters([QUERY], user, ORG, limit=limit, knowledge_search=True)
    assert response["status_code"] == 200, response
    return [
        (h["metadata"]["virtualRecordId"], h["metadata"]["recordId"], h["metadata"]["point_id"])
        for h in response["searchResults"]
    ]
