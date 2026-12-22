"""The deepest request the record cut can send fits every vector backend.

`FUSION_RECORD_CUT` asks for up to 300 points per query (the over-fetch cap)
and each backend widens its legs further. These pin what Qdrant, OpenSearch
and Redis are asked for at that depth, against their own hard limits.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.record_cut import MAX_FUSION_DEPTH, RecordCut
from app.modules.retrieval.retrieval_service import _OVERFETCH_ABSOLUTE_CAP
from app.services.vector_db.fusion import MAX_TIE_READ, TIE_MARGIN
from app.services.vector_db.models import HybridSearchRequest, SparseVector
from app.services.vector_db.opensearch.utils import OpenSearchUtils
from app.services.vector_db.qdrant.utils import QdrantUtils
from app.services.vector_db.redis import redis_vector
from app.services.vector_db.redis.config import RedisVectorConfig
from tests.unit.services.vector_db.redis_mocks import holding

# OpenSearch's default index.max_result_window and its k-NN `k` ceiling.
_OPENSEARCH_MAX_WINDOW = 10_000


def _deepest() -> int:
    """The largest fused request any limit up to the cap produces."""
    return max(
        RecordCut(depth=depth).fused_limit(limit, _OVERFETCH_ABSOLUTE_CAP)
        for depth in range(1, MAX_FUSION_DEPTH + 1)
        for limit in range(1, _OVERFETCH_ABSOLUTE_CAP + 1)
    )


def _request(**kwargs) -> HybridSearchRequest:
    return HybridSearchRequest(dense_query=[0.1, 0.2], limit=_deepest(), **kwargs)


def test_the_deepest_request_is_the_cap() -> None:
    assert _deepest() == _OVERFETCH_ABSOLUTE_CAP == 300


def test_qdrant_legs() -> None:
    legs = QdrantUtils.search_request_to_qdrant(
        _request(sparse_query=SparseVector(indices=[1], values=[1.0]))
    )

    assert [leg.limit for leg in legs] == [600 + TIE_MARGIN, 600 + TIE_MARGIN]


def test_qdrant_legs_carry_no_payload_and_survive_grpc() -> None:
    from qdrant_client.conversions.conversion import RestToGrpc

    # Payloads are read once for the fused points, with the named fields only
    # (test_qdrant_search_params); the legs ask for none.
    (leg,) = QdrantUtils.search_request_to_qdrant(_request(with_payload=["page_content", "metadata"]))

    assert leg.with_payload is False
    # The service talks gRPC: the leg must convert.
    grpc = RestToGrpc.convert_query_request(leg, "c")
    assert grpc.with_payload.enable is False


def test_opensearch_window_and_k() -> None:
    body = OpenSearchUtils.build_hybrid_query(_request(text_query="quarterly revenue"))

    knn = body["query"]["hybrid"]["queries"][1]["knn"]["dense_embedding"]
    assert body["size"] == 300
    assert knn["k"] == 600
    assert knn["k"] <= _OPENSEARCH_MAX_WINDOW
    assert body["size"] <= _OPENSEARCH_MAX_WINDOW
    assert max(600 + TIE_MARGIN, MAX_TIE_READ) <= _OPENSEARCH_MAX_WINDOW        # each leg is read on its own, deeper on a tie at its cut


@pytest.mark.asyncio
async def test_redis_window_and_limit() -> None:
    service = redis_vector.RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    client = holding(AsyncMock())
    client.execute_command = AsyncMock(return_value=[0])
    pipeline = MagicMock()
    pipeline.execute = AsyncMock(return_value=[])
    client.pipeline = MagicMock(return_value=pipeline)
    service.client = client

    await service.query_nearest_points("records", [_request(text_query="quarterly revenue")])

    legs = [list(c.args) for c in client.execute_command.await_args_list if c.args[0] == "FT.SEARCH"]
    assert len(legs) == 2                                                   # lexical and KNN, fused in the service
    for args in legs:
        assert int(args[args.index("LIMIT") + 2]) == 600 + TIE_MARGIN
    knn = next(args for args in legs if "PARAMS" in args)
    assert int(knn[knn.index("k") + 1]) == 600 + TIE_MARGIN
    assert max(600 + TIE_MARGIN, MAX_TIE_READ) <= redis_vector._MAX_SEARCH_RESULTS     # deeper reads on a tie stop at MAX_TIE_READ
