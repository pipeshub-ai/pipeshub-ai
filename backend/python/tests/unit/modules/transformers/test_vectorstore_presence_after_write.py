"""IX1 QA probe: the membership resync must read the record AFTER a write of points, never reuse an answer taken before it.

`_refresh_kept_points` upserts points after the orphan check of `_apply_locked` stored `present_at`, then calls
`_resync_membership_after_write`, whose `_record_is_gone` is now answered from that earlier read (<= 2 s). A record deleted
between the orphan check and the kept-point rewrite is then not released: the rewritten points stay orphaned.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import org_context
from app.modules.transformers import vectorstore as vs
from app.modules.transformers.vectorstore import VectorStore
from tests.support.vector_db import make_collection_registry


def _store() -> VectorStore:
    db = MagicMock()
    db.get_capabilities = MagicMock(return_value=MagicMock(supports_sparse_vectors=False))
    db.filter_collection = AsyncMock(return_value=object())
    db.upsert_points = AsyncMock()
    graph = AsyncMock()
    return VectorStore(
        logger=logging.getLogger("t"), config_service=AsyncMock(), graph_provider=graph,
        collection_registry=make_collection_registry(), vector_db_service=db,
    )


@pytest.mark.asyncio
async def test_a_record_deleted_before_the_kept_points_are_rewritten_is_released() -> None:
    store = _store()
    store.graph_provider.get_document = AsyncMock(return_value={"id": "r"})
    log = vs._PointLog()
    token = vs._POINTED.set(log)
    try:
        # the orphan check at the end of _apply_locked: the record is there
        await store._cleanup_orphaned_embeddings_if_needed("r", "vr", "org", None)
        # the record is deleted now (another process); its delete found the points as they were
        store.graph_provider.get_document = AsyncMock(return_value=None)
        # _refresh_kept_points rewrites kept points (an upsert) and then resyncs membership
        block = SimpleNamespace(id="b1", index=1)
        record = SimpleNamespace(
            id="r", org_id="org", virtual_record_id="vr",
            block_containers=SimpleNamespace(blocks=[block], block_groups=[]),
        )
        point = SimpleNamespace(id="p1", payload={"metadata": {"blockId": "b1", "blockIndex": 0}}, dense_vector=[0.1], sparse_vector=None)
        store.vector_db_service.scroll = AsyncMock(return_value=SimpleNamespace(points=[point], next_offset=None))
        store._read_points_whole = AsyncMock(return_value=[point])  # type: ignore[method-assign]
        store.collection_registry.resolve_write_collection = MagicMock(return_value="records")  # type: ignore[method-assign]
        released = AsyncMock()
        with patch.object(store, "release_abandoned_virtual_record", released, create=True), patch.object(vs, "_require_lease", AsyncMock()), \
                patch.object(vs, "_attempt_rev", return_value=None), \
                patch.object(vs, "sync_vector_membership", AsyncMock()):
            with org_context.for_org("org", job="test"):
                await store._refresh_kept_points(record)  # type: ignore[arg-type]
        store.vector_db_service.upsert_points.assert_awaited()  # the kept point was rewritten
    finally:
        vs._POINTED.reset(token)
    released.assert_awaited_once()  # the rewritten points of a deleted record are released
