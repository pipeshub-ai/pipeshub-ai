"""The checks at the end of a write read the record once, not once each.

The orphan check reads the record and finds it; the membership resync that follows asks the same question. Within one run,
moments apart, the second read is the first one's answer.
"""

from __future__ import annotations

import logging
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.transformers import vectorstore as vs
from app.modules.transformers.vectorstore import VectorStore
from tests.support.vector_db import make_collection_registry


def _store(doc: dict | None) -> VectorStore:
    db = MagicMock()
    db.get_capabilities = MagicMock(return_value=MagicMock(supports_sparse_vectors=False))
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=doc)
    return VectorStore(
        logger=logging.getLogger("t"), config_service=AsyncMock(), graph_provider=graph,
        collection_registry=make_collection_registry(), vector_db_service=db,
    )


@pytest.mark.asyncio
async def test_the_orphan_check_that_found_the_record_answers_the_resync() -> None:
    store = _store({"id": "r"})
    log = vs._PointLog()
    token = vs._POINTED.set(log)
    try:
        await store._cleanup_orphaned_embeddings_if_needed("r", "vr", "org", None)
        assert await store._record_is_gone("r") is False
    finally:
        vs._POINTED.reset(token)
    assert store.graph_provider.get_document.await_count == 1


@pytest.mark.asyncio
async def test_an_old_answer_is_not_reused() -> None:
    store = _store({"id": "r"})
    log = vs._PointLog()
    log.present_at = time.monotonic() - vs._PRESENCE_REUSE_SECONDS - 1
    token = vs._POINTED.set(log)
    try:
        assert await store._record_is_gone("r") is False
    finally:
        vs._POINTED.reset(token)
    assert store.graph_provider.get_document.await_count == 1


@pytest.mark.asyncio
async def test_a_record_that_is_gone_is_still_found_gone() -> None:
    store = _store(None)
    log = vs._PointLog()
    token = vs._POINTED.set(log)
    try:
        assert log.present_at is None  # nothing found it, so nothing is reused
        assert await store._record_is_gone("r") is True
    finally:
        vs._POINTED.reset(token)
