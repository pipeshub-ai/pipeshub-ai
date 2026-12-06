"""Every vector store still constructs with the record index on the interface, and only Qdrant serves one.

``IVectorDBService.record_index`` is concrete (None): a store that has no record index needs no code for it, and record
queries keep the graph path there.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.opensearch.opensearch import OpenSearchService
from app.services.vector_db.pgvector.pgvector import PgVectorService
from app.services.vector_db.qdrant.qdrant import QdrantService
from app.services.vector_db.qdrant.record_index import QdrantRecordIndex
from app.services.vector_db.redis.redis_vector import RedisVectorService

WITHOUT_INDEX = [OpenSearchService, RedisVectorService, PgVectorService]


def test_record_index_is_not_abstract() -> None:
    assert "record_index" not in IVectorDBService.__abstractmethods__


@pytest.mark.parametrize("store", WITHOUT_INDEX, ids=lambda c: c.__name__)
def test_a_store_without_a_record_index_constructs_and_returns_none(store: type[IVectorDBService]) -> None:
    service = store(MagicMock())
    assert service.record_index() is None


def test_qdrant_serves_one_record_index_per_service() -> None:
    service = QdrantService(MagicMock())
    index = service.record_index()
    assert isinstance(index, QdrantRecordIndex)
    assert service.record_index() is index
