"""A hybrid search's legs reach the Qdrant client already resolved, and the client sends them without copying them.

The client hook (``_resolve_query_request``) is private to qdrant-client: these tests run against the real client so a
version that renames or reshapes it fails here instead of silently copying again.
"""

from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import NearestQuery, QueryRequest
from qdrant_client.http.models import SparseVector as QdrantSparseVector

from app.services.vector_db.models import HybridSearchRequest, SparseVector
from app.services.vector_db.qdrant.qdrant import _send_resolved_queries_as_is
from app.services.vector_db.qdrant.utils import QdrantUtils


def _client() -> AsyncQdrantClient:
    return _send_resolved_queries_as_is(AsyncQdrantClient(location=":memory:"))


def test_search_legs_are_resolved_queries() -> None:
    legs = QdrantUtils.search_request_to_qdrant(
        HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            sparse_query=SparseVector(indices=[1, 7], values=[0.5, 0.25]),
            limit=5,
        )
    )

    assert [leg.using for leg in legs] == ["dense", "sparse"]
    assert all(isinstance(leg.query, NearestQuery) for leg in legs)
    assert legs[0].query.nearest == [0.1, 0.2, 0.3]
    assert legs[1].query.nearest == QdrantSparseVector(indices=[1, 7], values=[0.5, 0.25])


def test_a_resolved_request_is_sent_without_a_copy() -> None:
    dense = QueryRequest(query=NearestQuery(nearest=[0.1, 0.2]), using="dense", limit=3)
    sparse = QueryRequest(
        query=NearestQuery(nearest=QdrantSparseVector(indices=[1], values=[0.5])), using="sparse", limit=3
    )

    sent = _client()._resolve_query_batch_request([dense, sparse])

    assert sent[0] is dense
    assert sent[1] is sparse


def test_a_request_that_needs_resolving_still_goes_through_the_client() -> None:
    raw = QueryRequest(query=[0.1, 0.2], using="dense", limit=3)

    (sent,) = _client()._resolve_query_batch_request([raw])

    assert sent is not raw
    assert sent.query == NearestQuery(nearest=[0.1, 0.2])
    assert raw.query == [0.1, 0.2]  # the caller's request is left as it was


def test_a_request_without_a_query_is_sent_through_the_client() -> None:
    bare = QueryRequest(using="dense", limit=3)

    (sent,) = _client()._resolve_query_batch_request([bare])

    assert sent.query is None
