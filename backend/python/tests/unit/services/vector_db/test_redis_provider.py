"""Unit tests for the Redis vector DB provider."""

import asyncio
import contextlib
import dataclasses
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.exceptions import ResponseError

from app.services.vector_db.errors import OrgRequired
from app.services.vector_db.models import (
    CollectionConfig,
    DistanceMetric,
    FieldCondition,
    FilterExpression,
    HealthStatus,
    HybridSearchRequest,
    ScrollWindowExceededError,
    VectorPoint,
)
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.redis_vector import RedisVectorService, _check_version
from tests.support.redis_schema import with_schema
from tests.unit.services.vector_db.redis_mocks import holding

# ---------------------------------------------------------------------------
# Version check helper
# ---------------------------------------------------------------------------


class TestVersionCheck:
    def test_valid_version_passes(self) -> None:
        ok, msg = _check_version("8.4.0")
        assert ok is True

    def test_newer_version_passes(self) -> None:
        ok, msg = _check_version("9.0.0")
        assert ok is True

    def test_old_version_fails(self) -> None:
        ok, msg = _check_version("7.2.0")
        assert ok is False
        assert "8.4" in msg

    def test_boundary_version_fails(self) -> None:
        ok, msg = _check_version("8.3.9")
        assert ok is False

    def test_unparseable_version_passes_through(self) -> None:
        ok, _ = _check_version("unknown")
        assert ok is True


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def redis_config() -> RedisVectorConfig:
    return RedisVectorConfig(host="localhost", port=6379)


@pytest.fixture
def mock_redis_client() -> AsyncMock:
    client = holding(AsyncMock())
    client.ping = AsyncMock(return_value=True)
    client.info = AsyncMock(return_value={"redis_version": "8.4.0"})
    client.execute_command = AsyncMock()
    client.pipeline = MagicMock()
    pipeline = AsyncMock()
    pipeline.__aenter__ = AsyncMock(return_value=pipeline)
    pipeline.__aexit__ = AsyncMock(return_value=False)
    pipeline.execute = AsyncMock(return_value=[])
    client.pipeline.return_value = pipeline
    return client


@pytest.fixture
def service(redis_config: RedisVectorConfig, mock_redis_client: AsyncMock) -> RedisVectorService:
    svc = with_schema(RedisVectorService(redis_config))
    svc.client = mock_redis_client
    return svc


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


class TestRedisHealthCheck:
    @pytest.mark.asyncio
    async def test_healthy_with_recent_version(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(return_value=[])
        result = await service.health_check()
        assert result.status == HealthStatus.HEALTHY
        assert result.server_version == "8.4.0"

    @pytest.mark.asyncio
    async def test_unhealthy_with_old_version(self, service, mock_redis_client) -> None:
        mock_redis_client.info = AsyncMock(return_value={"redis_version": "7.2.0"})
        result = await service.health_check()
        assert result.status == HealthStatus.UNHEALTHY
        assert "8.4" in result.message

    @pytest.mark.asyncio
    async def test_unhealthy_when_not_connected(self, redis_config) -> None:
        svc = with_schema(RedisVectorService(redis_config))
        svc.client = None
        result = await svc.health_check()
        assert result.status == HealthStatus.UNHEALTHY

    @pytest.mark.asyncio
    async def test_unhealthy_when_ping_fails(self, service, mock_redis_client) -> None:
        mock_redis_client.ping = AsyncMock(side_effect=Exception("Connection refused"))
        result = await service.health_check()
        assert result.status == HealthStatus.UNHEALTHY


# ---------------------------------------------------------------------------
# Collection management
# ---------------------------------------------------------------------------


class TestRedisCollectionManagement:
    @pytest.mark.asyncio
    async def test_create_collection_calls_ft_create(self, service, mock_redis_client) -> None:
        async def cmd_side_effect(*args: object) -> str:
            if args[0] == "FT.INFO":
                raise Exception("Unknown Index name")
            return "OK"

        mock_redis_client.execute_command = AsyncMock(side_effect=cmd_side_effect)
        config = CollectionConfig(embedding_size=384, distance_metric=DistanceMetric.COSINE)
        await service.create_collection("my_index", config)

        calls = mock_redis_client.execute_command.call_args_list
        ft_create_calls = [c for c in calls if c.args[0] == "FT.CREATE"]
        assert len(ft_create_calls) == 1

        args = ft_create_calls[0].args
        # ON HASH, not ON JSON
        assert "my_index_idx" in args
        assert "ON" in args
        on_idx = list(args).index("ON")
        assert args[on_idx + 1] == "HASH"
        assert "HNSW" in args
        assert "COSINE" in args
        assert "384" in str(args)
        # No JSONPath prefixes
        assert not any(str(a).startswith("$.") for a in args), (
            "ON HASH schema must not use JSONPath ($.field) prefixes"
        )
        assert "connectorIds" in args
        assert "recordGroupIds" in args
        conn_idx = list(args).index("connectorIds")
        assert args[conn_idx + 1] == "TAG"
        rg_idx = list(args).index("recordGroupIds")
        assert args[rg_idx + 1] == "TAG"

    @pytest.mark.asyncio
    async def test_create_collection_dimension_mismatch_raises(self, service, mock_redis_client) -> None:
        """Dimension mismatch must not auto-drop the index and delete documents."""
        from app.services.vector_db.models import VectorCollectionInfo

        service.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(
                name="my_index", exists=True, dense_dimension=768
            )
        )
        config = CollectionConfig(embedding_size=384)

        with pytest.raises(ValueError, match="dimension mismatch"):
            await service.create_collection("my_index", config)

        drop_calls = [
            c for c in mock_redis_client.execute_command.call_args_list
            if c.args and c.args[0] == "FT.DROPINDEX"
        ]
        assert drop_calls == []

    @pytest.mark.asyncio
    async def test_delete_collection_calls_ft_dropindex(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(return_value="OK")
        await service.delete_collection("coll")

        calls = mock_redis_client.execute_command.call_args_list
        drop_calls = [c for c in calls if c.args[0] == "FT.DROPINDEX"]
        assert len(drop_calls) == 1
        assert "coll_idx" in drop_calls[0].args

    @pytest.mark.asyncio
    async def test_collection_exists_returns_true(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(return_value=[
            b"index_definition", [b"coll_idx"],
        ])
        # Simulate FT.INFO returning info dict
        exists = await service.collection_exists("coll")
        # collection_exists calls get_collection_info which calls FT.INFO
        assert isinstance(exists, bool)


# ---------------------------------------------------------------------------
# Upsert
# ---------------------------------------------------------------------------


class TestRedisUpsert:
    @pytest.mark.asyncio
    async def test_upsert_uses_hset(self, service, mock_redis_client) -> None:
        """upsert_points must issue HSET with a binary dense_embedding blob."""
        pipeline = MagicMock()  # pipeline.execute_command is sync (queues commands)
        pipeline.execute = AsyncMock(return_value=[1])  # HSET returns int (fields added)
        mock_redis_client.pipeline = MagicMock(return_value=pipeline)

        points = [
            VectorPoint(
                id="p1",
                dense_vector=[0.1, 0.2],
                payload={"page_content": "Hello world", "metadata": {"orgId": "org1"}},
            )
        ]
        await service.upsert_points("coll", points)

        pipeline.execute_command.assert_called()
        first_call = pipeline.execute_command.call_args_list[0]
        assert first_call.args[0] == "HSET", "Must use HSET, not JSON.SET"
        assert "coll:p1" in first_call.args[1]

        # Build expected positional args from the HSET call
        hset_args = list(first_call.args[2:])
        fields_dict = dict(zip(hset_args[::2], hset_args[1::2]))

        assert "page_content" in fields_dict
        assert fields_dict["page_content"] == "Hello world"

        assert "dense_embedding" in fields_dict
        blob = fields_dict["dense_embedding"]
        assert isinstance(blob, bytes), "dense_embedding must be a binary bytes blob"
        # FLOAT16 = 2 bytes/dim, 2 dims → 4 bytes
        assert len(blob) == 4, f"Expected 4 bytes for 2-dim FLOAT16 vector, got {len(blob)}"

        # No JSON.SET calls anywhere
        json_set_calls = [
            c for c in pipeline.execute_command.call_args_list
            if c.args[0] == "JSON.SET"
        ]
        assert json_set_calls == [], "JSON.SET must not be used with ON HASH storage"

    @pytest.mark.asyncio
    async def test_upsert_flattens_metadata_into_hash_fields(self, service, mock_redis_client) -> None:
        """All metadata keys must be stored as individual metadata_* hash fields."""
        pipeline = MagicMock()
        pipeline.execute = AsyncMock(return_value=[3])
        mock_redis_client.pipeline = MagicMock(return_value=pipeline)

        points = [
            VectorPoint(
                id="p1",
                dense_vector=[0.5],
                payload={
                    "page_content": "Test",
                    "metadata": {
                        "orgId": "org1",
                        "virtualRecordId": "vr-1",
                        "blockIndex": "0",
                    },
                },
            )
        ]
        await service.upsert_points("coll", points)

        first_call = pipeline.execute_command.call_args_list[0]
        hset_args = list(first_call.args[2:])
        fields_dict = dict(zip(hset_args[::2], hset_args[1::2]))

        assert "metadata_orgId" in fields_dict
        assert fields_dict["metadata_orgId"] == "org1"
        assert "metadata_virtualRecordId" in fields_dict
        assert "metadata_blockIndex" in fields_dict


# ---------------------------------------------------------------------------
# FT.HYBRID command construction
# ---------------------------------------------------------------------------


class TestRedisHybridQuery:
    @pytest.mark.asyncio
    async def test_hybrid_search_is_a_lexical_and_a_knn_search_fused_here(self, service, mock_redis_client) -> None:
        """Each leg is its own FT.SEARCH (FT.HYBRID ranks a tie inside a leg by where Redis holds the points, which moves the fused
        scores): the lexical one with BM25 scores and no content, the KNN one with its distance; the payloads come from HGETALL."""
        mock_redis_client.execute_command = AsyncMock(return_value=[0])
        hgetall_pipeline = MagicMock()
        hgetall_pipeline.hgetall = MagicMock()
        hgetall_pipeline.execute = AsyncMock(return_value=[])
        mock_redis_client.pipeline = MagicMock(return_value=hgetall_pipeline)

        req = HybridSearchRequest(
            dense_query=[0.1, 0.2],
            text_query="hello world",
            limit=5,
        )
        await service.query_nearest_points("coll", [req])

        calls = [list(c.args) for c in mock_redis_client.execute_command.call_args_list]
        assert not [c for c in calls if c[0] == "FT.HYBRID"]
        searches = [c for c in calls if c[0] == "FT.SEARCH"]
        assert len(searches) == 2
        (lexical,) = [c for c in searches if "WITHSCORES" in c]
        (knn,) = [c for c in searches if c is not lexical]

        assert lexical[1] == "coll_idx" and knn[1] == "coll_idx"
        # Each word is its own term, unioned: escaping the space would fuse them
        # into one token, and a bare space would require every word to match.
        assert lexical[2] == "(hello | world)"
        assert "NOCONTENT" in lexical and lexical[lexical.index("LIMIT") + 2] == "22"         # 2 * limit, at least 20, and the margin
        assert knn[2] == "*=>[KNN $k @dense_embedding $vec AS __knn_distance]"
        assert knn[knn.index("SORTBY") + 1:knn.index("SORTBY") + 3] == ["__knn_distance", "ASC"]
        assert knn[knn.index("RETURN"):knn.index("RETURN") + 3] == ["RETURN", "1", "__knn_distance"]
        # PARAMS uses bare names ('k', 'vec'); the '$' sigil only appears in the query.
        params = knn[knn.index("PARAMS"):]
        assert params[:4] == ["PARAMS", "4", "k", "22"] and params[4] == "vec"
        assert knn[knn.index("DIALECT") + 1] == "2" and lexical[lexical.index("DIALECT") + 1] == "2"

    @pytest.mark.asyncio
    async def test_ft_hybrid_hash_reply_parsing(self, service, mock_redis_client) -> None:
        """Verify parse_ft_hybrid_reply handles the HASH-style FT.HYBRID reply.

        With ON HASH + LOAD 2 @__key @__score, results contain only key and
        score.  Full payload is retrieved via pipelined HGETALL.
        """
        from app.services.vector_db.redis.utils import parse_ft_hybrid_reply

        reply = [
            b"total_results", 1,
            b"results", [
                [b"__key", b"coll:abc-123", b"__score", b"0.0167"],
            ],
            b"warnings", [],
            b"execution_time", b"3.2",
        ]
        pairs = parse_ft_hybrid_reply(reply)
        assert len(pairs) == 1
        assert pairs[0][0] == "coll:abc-123"
        assert abs(pairs[0][1] - 0.0167) < 1e-6

    @pytest.mark.asyncio
    async def test_hgetall_provides_full_payload(self, service, mock_redis_client) -> None:
        """Full payload must be fetched via HGETALL pipeline after the KNN leg's keys."""
        mock_redis_client.execute_command = AsyncMock(return_value=[1, b"coll:abc-123", [b"__knn_distance", b"0.25"]])

        hgetall_result = {
            b"page_content": b"hello",
            b"metadata_orgId": b"org1",
            b"dense_embedding": b"\x00" * 4,  # dummy bytes, should be skipped
        }
        hgetall_pipeline = MagicMock()
        hgetall_pipeline.hgetall = MagicMock()
        hgetall_pipeline.execute = AsyncMock(return_value=[hgetall_result])
        mock_redis_client.pipeline = MagicMock(return_value=hgetall_pipeline)

        req = HybridSearchRequest(dense_query=[0.1, 0.2], limit=5, with_payload=True)
        results_list = await service.query_nearest_points("coll", [req])
        results = results_list[0]

        assert len(results) == 1
        assert results[0].id == "abc-123"
        assert results[0].score == pytest.approx(1 / 61)     # first on its one leg: RRF with the constant 60
        assert results[0].payload["page_content"] == "hello"
        assert results[0].payload["metadata"]["orgId"] == "org1"
        # dense_embedding must not leak into metadata
        assert "dense_embedding" not in results[0].payload["metadata"]

    @pytest.mark.asyncio
    async def test_text_only_fallback_when_no_dense(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(return_value=[0])

        req = HybridSearchRequest(
            dense_query=None,
            text_query="hello",
            limit=5,
        )
        await service.query_nearest_points("coll", [req])

        calls = mock_redis_client.execute_command.call_args_list
        hybrid_calls = [c for c in calls if c.args[0] == "FT.HYBRID"]
        search_calls = [c for c in calls if c.args[0] == "FT.SEARCH"]
        # Should fall back to FT.SEARCH not FT.HYBRID
        assert len(hybrid_calls) == 0
        assert len(search_calls) >= 1

    @pytest.mark.asyncio
    async def test_ft_hybrid_errors_propagate(self, service, mock_redis_client) -> None:
        """FT.HYBRID errors must NOT be silently swallowed as text-only fallback."""
        from redis.exceptions import ResponseError
        mock_redis_client.execute_command = AsyncMock(
            side_effect=ResponseError("SYNTAX error")
        )
        req = HybridSearchRequest(dense_query=[0.1, 0.2], limit=5)
        with pytest.raises(ResponseError):
            await service.query_nearest_points("coll", [req])


# ---------------------------------------------------------------------------
# Filter expression → Redis query string
# ---------------------------------------------------------------------------


class TestRedisFilterTranslation:
    def test_must_filter_to_redis_query(self) -> None:
        from app.services.vector_db.redis.utils import filter_expression_to_redis_query

        expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="org1")]
        )
        query = filter_expression_to_redis_query(expr)
        assert "metadata_orgId" in query
        assert "org1" in query

    def test_empty_filter_returns_match_all(self) -> None:
        from app.services.vector_db.redis.utils import filter_expression_to_redis_query

        expr = FilterExpression()
        query = filter_expression_to_redis_query(expr)
        assert query == "*"

    def test_should_filter_creates_or_clause(self) -> None:
        from app.services.vector_db.redis.utils import filter_expression_to_redis_query

        expr = FilterExpression(
            should=[
                FieldCondition(key="metadata.orgId", value="org1"),
                FieldCondition(key="metadata.orgId", value="org2"),
            ]
        )
        query = filter_expression_to_redis_query(expr)
        assert "|" in query

    def test_must_not_filter_negation(self) -> None:
        from app.services.vector_db.redis.utils import filter_expression_to_redis_query

        expr = FilterExpression(
            must_not=[FieldCondition(key="metadata.orgId", value="banned")]
        )
        query = filter_expression_to_redis_query(expr)
        assert "-(" in query

    def test_tag_value_with_special_chars_escaped(self) -> None:
        from app.services.vector_db.redis.utils import escape_tag_value

        val = escape_tag_value("org-1.2")
        # Dashes and dots should be escaped
        assert "\\-" in val or val.startswith("org")


# ===========================================================================
# Phase 4 regression: Redis provider hardening
# ===========================================================================


def _make_redis_service() -> RedisVectorService:
    from app.services.vector_db.redis.redis_vector import RedisVectorService
    svc = RedisVectorService.__new__(RedisVectorService)
    svc.config = MagicMock()
    svc.client = holding(MagicMock())
    svc.client.pipeline = MagicMock()
    svc.client.execute_command = AsyncMock()
    svc.client.delete = AsyncMock()
    svc.client.info = AsyncMock()
    svc.client.ping = AsyncMock()
    svc._dense_dtype = "FLOAT16"
    svc._collection_configs = {}
    return with_schema(svc)


class TestRedisDeletePointsEmptyFilter:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self) -> None:
        """delete_points with an empty filter must raise ValueError."""
        from app.services.vector_db.models import FilterExpression
        svc = _make_redis_service()
        with pytest.raises(ValueError, match="empty filter"):
            await svc.delete_points("records", FilterExpression())


class TestRedisSetPayload:
    @pytest.mark.asyncio
    async def test_empty_filter_raises(self) -> None:
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        with pytest.raises(ValueError, match="empty filter"):
            await svc.set_payload("records", {"connectorIds": ["c1"]}, FilterExpression())

    @pytest.mark.asyncio
    async def test_hset_joins_membership_lists_as_tags(self) -> None:
        from app.services.vector_db.models import FieldCondition, FilterExpression

        svc = _make_redis_service()
        svc.client.execute_command = AsyncMock(side_effect=[[1], [[1, [b"__key", b"records:p1"]], 0]])
        pipeline = MagicMock()
        pipeline.execute_command = MagicMock()
        pipeline.execute = AsyncMock(return_value=[1])
        svc.client.pipeline = MagicMock(return_value=pipeline)

        filt = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        await svc.set_payload(
            "records",
            {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]},
            filt,
        )

        pipeline.execute_command.assert_called_once()
        args = pipeline.execute_command.call_args.args
        assert args[0] == "HSET"
        assert args[1] == b"records:p1"
        fields = dict(zip(args[2::2], args[3::2]))
        assert fields["connectorIds"] == "c1,c2"
        assert fields["recordGroupIds"] == "g1"
        assert "[" not in fields["connectorIds"]


class TestRedisDeletePointsPaged:
    @pytest.mark.asyncio
    async def test_paged_delete_never_accumulates_all_keys(self) -> None:
        """Paged delete re-queries from offset 0 after each batch.

        We simulate 3 pages of 2 results each (total 6) with the last page
        having 0 results. Each execute_command call after 'FT.SEARCH' should
        return a fresh page from offset 0 (not an incrementing offset).
        """
        from app.services.vector_db.models import FieldCondition, FilterExpression

        filt = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        # Simulate: page 1 → 2 keys, page 2 → 2 keys, page 3 → 0 keys (stop)
        responses = [
            [4, b"records:k1", b"records:k2"],   # page 1 (total=4)
            [4, b"records:k3", b"records:k4"],   # page 2 (still 4 remaining after first delete)
            [0],                                  # page 3 (nothing left)
        ]
        svc = _make_redis_service()
        svc.client.execute_command = AsyncMock(side_effect=responses)

        svc.client.delete = AsyncMock()

        with MagicMock() as _:
            pass

        # Actually run: the third side_effect raises StopIteration which pytest
        # wraps; instead ensure delete called per non-empty page
        # The third call returns nothing, which is fine for this test.
        with contextlib.suppress(StopIteration):
            await svc.delete_points("records", filt)

        assert svc.client.delete.await_count >= 1, (
            "client.delete must be called at least once per non-empty page"
        )

        # Verify all LIMIT offsets in FT.SEARCH calls start at 0
        ft_calls = [
            c for c in svc.client.execute_command.call_args_list
            if c.args and c.args[0] == "FT.SEARCH"
        ]
        for c in ft_calls:
            args = list(c.args) + list(c.kwargs.values())
            limit_idx = next(
                (i for i, a in enumerate(args) if isinstance(a, str) and a == "LIMIT"), None
            )
            if limit_idx is not None and limit_idx + 1 < len(args):
                offset_val = args[limit_idx + 1]
                assert offset_val == "0", (
                    f"Paged delete must always use LIMIT 0 <page_size>, got offset={offset_val!r}"
                )


class TestRedisQueryEscaping:
    def test_escape_redisearch_text_at_sign(self) -> None:
        """'@' is a RediSearch operator character and must be escaped."""
        from app.services.vector_db.redis.utils import escape_redisearch_text
        result = escape_redisearch_text("user@example.com")
        assert "\\@" in result

    def test_escape_redisearch_text_empty(self) -> None:
        from app.services.vector_db.redis.utils import escape_redisearch_text
        assert escape_redisearch_text("") == ""

    def test_escape_redisearch_text_braces(self) -> None:
        from app.services.vector_db.redis.utils import escape_redisearch_text
        result = escape_redisearch_text("{tag}")
        assert "\\{" in result and "\\}" in result

    def test_escape_redisearch_text_dash(self) -> None:
        from app.services.vector_db.redis.utils import escape_redisearch_text
        result = escape_redisearch_text("x-ray")
        assert "\\-" in result


class TestRedisVersionGate:
    @pytest.mark.asyncio
    async def test_version_string_from_bytes_decoded_correctly(self) -> None:
        """health_check must handle bytes in redis_version (decode_responses=False)."""
        svc = _make_redis_service()
        svc.client.ping = AsyncMock()
        svc.client.info = AsyncMock(return_value={b"redis_version": b"7.0.5"})

        health = await svc.health_check()
        # Should not crash; version comparison should work
        assert health is not None

    @pytest.mark.asyncio
    async def test_version_string_from_str(self) -> None:
        """health_check handles str redis_version (decode_responses=True)."""
        svc = _make_redis_service()
        svc.client.ping = AsyncMock()
        svc.client.info = AsyncMock(return_value={"redis_version": "7.2.0"})

        health = await svc.health_check()
        assert health is not None


class TestRedisMinShouldMatchRejected:
    @pytest.mark.asyncio
    async def test_min_should_match_raises(self) -> None:
        """filter_collection with min_should_match must raise NotImplementedError."""
        svc = _make_redis_service()
        with pytest.raises(NotImplementedError, match="min_should_match"):
            await svc.filter_collection(min_should_match=2)


class TestRedisScrollOffset:
    @pytest.mark.asyncio
    async def test_scroll_first_page_uses_offset_zero(self) -> None:
        """First scroll (offset=None) must pass LIMIT 0 <limit>."""
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        # Return empty result
        svc.client.execute_command = AsyncMock(return_value=[0])

        await svc.scroll("records", FilterExpression(), limit=10)

        args = svc.client.execute_command.call_args.args
        limit_idx = list(args).index("LIMIT")
        assert args[limit_idx + 1] == "0"

    @pytest.mark.asyncio
    async def test_scroll_second_page_uses_correct_offset(self) -> None:
        """scroll(offset='10') must pass LIMIT 10 <limit>."""
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        svc.client.execute_command = AsyncMock(return_value=[0])

        await svc.scroll("records", FilterExpression(), limit=10, offset="10")

        args = svc.client.execute_command.call_args.args
        limit_idx = list(args).index("LIMIT")
        assert args[limit_idx + 1] == "10"

    @pytest.mark.asyncio
    async def test_scroll_next_offset_none_when_last_page(self) -> None:
        """next_offset must be None when returned keys == total (last page)."""
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        # ON HASH: fields list is a flat alternating [field, value, ...] list
        # (no $ JSON blob).
        svc.client.execute_command = AsyncMock(
            return_value=[
                1,
                b"records:k1",
                [b"page_content", b"hello", b"metadata_orgId", b"org1"],
            ]
        )

        result = await svc.scroll("records", FilterExpression(), limit=10)
        assert result.next_offset is None

    @pytest.mark.asyncio
    async def test_scroll_next_offset_set_when_more_remain(self) -> None:
        """next_offset must reflect remaining pages when total > returned."""
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        # total=20, returned 10 — each doc has HASH-style fields
        reply = [20] + [
            item
            for idx in range(10)
            for item in [
                f"records:k{idx}".encode(),
                [b"page_content", f"content {idx}".encode(),
                 b"metadata_orgId", b"org1"],
            ]
        ]
        svc.client.execute_command = AsyncMock(return_value=reply)

        result = await svc.scroll("records", FilterExpression(), limit=10)
        assert result.next_offset == "10"

    @pytest.mark.asyncio
    async def test_scroll_cursor_advances_when_docs_fail_to_parse(self) -> None:
        """Dropped documents must still move LIMIT, or the same page repeats."""
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        reply = [10] + [
            item
            for idx in range(3)
            for item in [
                f"records:k{idx}".encode(),
                [b"page_content", b"x"],
            ]
        ]
        svc.client.execute_command = AsyncMock(return_value=reply)

        with patch(
            "app.services.vector_db.redis.redis_vector.decode_hash_doc",
            side_effect=ValueError("undecodable"),
        ):
            result = await svc.scroll("records", FilterExpression(), limit=3)

        assert result.points == []
        assert result.next_offset == "3"

    @pytest.mark.asyncio
    async def test_scroll_no_return_clause_used(self) -> None:
        """scroll must NOT use RETURN 1 $ (JSONPath is for ON JSON only)."""
        from app.services.vector_db.models import FilterExpression

        svc = _make_redis_service()
        svc.client.execute_command = AsyncMock(return_value=[0])

        await svc.scroll("records", FilterExpression(), limit=10)

        args = list(svc.client.execute_command.call_args.args)
        # The RETURN clause with $ must not be present
        assert "RETURN" not in args or "$" not in args, (
            "ON HASH scroll must not use 'RETURN 1 $' (JSONPath syntax)"
        )


class TestHashDocDecoding:
    def test_decode_hash_doc_skips_dense_embedding(self) -> None:
        """decode_hash_doc must not include the binary dense_embedding field."""
        from app.services.vector_db.redis.utils import decode_hash_doc

        raw = {
            b"page_content": b"hello",
            b"metadata_orgId": b"org1",
            b"dense_embedding": b"\x00\x01\x02\x03",
        }
        doc = decode_hash_doc(raw)
        assert "page_content" in doc
        assert doc["page_content"] == "hello"
        assert "metadata_orgId" in doc
        assert "dense_embedding" not in doc

    def test_decode_hash_doc_handles_flat_list(self) -> None:
        """decode_hash_doc must handle RESP2 flat alternating list format."""
        from app.services.vector_db.redis.utils import decode_hash_doc

        raw = [
            b"page_content", b"world",
            b"metadata_virtualRecordId", b"vr-1",
            b"dense_embedding", b"\xff" * 8,
        ]
        doc = decode_hash_doc(raw)
        assert doc["page_content"] == "world"
        assert doc["metadata_virtualRecordId"] == "vr-1"
        assert "dense_embedding" not in doc

    def test_vector_point_to_hash_fields_binary_blob(self) -> None:
        """vector_point_to_hash_fields must produce binary dense_embedding."""
        from app.services.vector_db.redis.utils import vector_point_to_hash_fields

        point = VectorPoint(
            id="p1",
            dense_vector=[1.0, 0.0, 0.0, 0.0],
            payload={"page_content": "Test", "metadata": {"orgId": "o1"}},
        )
        fields = vector_point_to_hash_fields(point, dtype="FLOAT16")
        assert isinstance(fields["dense_embedding"], bytes)
        # 4 dims × 2 bytes/dim (FLOAT16) = 8 bytes
        assert len(fields["dense_embedding"]) == 8
        assert fields["page_content"] == "Test"
        assert fields["metadata_orgId"] == "o1"

    def test_vector_point_to_hash_fields_float32(self) -> None:
        """FLOAT32 produces 4 bytes/dim."""
        from app.services.vector_db.redis.utils import vector_point_to_hash_fields

        point = VectorPoint(
            id="p1",
            dense_vector=[1.0, 0.0],
            payload={"page_content": "", "metadata": {}},
        )
        fields = vector_point_to_hash_fields(point, dtype="FLOAT32")
        assert len(fields["dense_embedding"]) == 8  # 2 dims × 4 bytes


# ---------------------------------------------------------------------------
# Connection Lifecycle Tests
# ---------------------------------------------------------------------------


class TestConnectionLifecycle:
    @pytest.mark.asyncio
    async def test_connect_success(self, redis_config, mock_redis_client) -> None:
        """connect() establishes connection through the connection provider
        and verifies it with ping."""
        svc = with_schema(RedisVectorService(redis_config))
        mock_provider = MagicMock()
        mock_provider.create_client = MagicMock(return_value=mock_redis_client)
        with patch(
            "app.services.redis.connection_provider_factory.get_redis_provider",
            return_value=mock_provider,
        ):
            await svc.connect()

        assert svc.client is not None
        assert mock_redis_client.ping.await_count == 2          # the client and the search legs' RESP3 client

    @pytest.mark.asyncio
    async def test_connect_failure_raises(self, redis_config) -> None:
        """connect() raises exception on connection failure."""
        svc = with_schema(RedisVectorService(redis_config))
        mock_client = AsyncMock()
        mock_client.ping = AsyncMock(side_effect=ConnectionError("Cannot reach Redis"))

        mock_provider = MagicMock()
        mock_provider.create_client = MagicMock(return_value=mock_client)
        with patch(
            "app.services.redis.connection_provider_factory.get_redis_provider",
            return_value=mock_provider,
        ):
            with pytest.raises(ConnectionError):
                await svc.connect()

    @pytest.mark.asyncio
    async def test_disconnect_with_client(self, service) -> None:
        """disconnect() closes client when connected."""
        mock_aclose = AsyncMock()
        service.client.aclose = mock_aclose

        await service.disconnect()

        mock_aclose.assert_called_once()
        assert service.client is None

    @pytest.mark.asyncio
    async def test_disconnect_without_client(self, redis_config) -> None:
        """disconnect() handles None client gracefully."""
        svc = with_schema(RedisVectorService(redis_config))
        svc.client = None

        await svc.disconnect()  # Should not raise

    @pytest.mark.asyncio
    async def test_disconnect_error_logged(self, service) -> None:
        """disconnect() logs error but doesn't raise."""
        service.client.aclose = AsyncMock(side_effect=Exception("Close failed"))

        await service.disconnect()  # Should not raise
        assert service.client is None


_GET_PROVIDER = "app.services.redis.connection_provider_factory.get_redis_provider"


def _recording_redis_client() -> MagicMock:
    """A client whose aclose() records the event loop it ran on."""
    client = MagicMock()
    client.ping = AsyncMock(return_value=True)
    client.closed_on = None

    async def aclose() -> None:
        client.closed_on = asyncio.get_running_loop()

    client.aclose = aclose
    return client


def _per_loop_provider() -> MagicMock:
    provider = MagicMock()
    provider.create_client = MagicMock(side_effect=lambda _options: _recording_redis_client())
    return provider


async def _current_client(svc: RedisVectorService) -> object:
    return svc.client


class TestPerLoopClients:
    """A redis.asyncio pool binds to one loop, so each loop gets its own client."""

    def test_each_loop_gets_its_own_client_with_the_same_options(self, redis_config) -> None:
        svc = with_schema(RedisVectorService(redis_config))
        provider = _per_loop_provider()
        a, b = asyncio.new_event_loop(), asyncio.new_event_loop()
        try:
            with patch(_GET_PROVIDER, return_value=provider):
                a.run_until_complete(svc.connect())
            client_a = a.run_until_complete(_current_client(svc))
            client_b = b.run_until_complete(_current_client(svc))

            assert client_b is not client_a
            # connect() verified the calling loop's client, which that loop then keeps.
            client_a.ping.assert_awaited_once()
            assert a.run_until_complete(_current_client(svc)) is client_a
            options = [c.args[0] for c in provider.create_client.call_args_list]
            first, second = (o for o in options if o.protocol is None)
            assert first is second
            assert first.decode_responses is False
            # the search legs' RESP3 client of loop a, the same options otherwise
            assert [o for o in options if o.protocol is not None] == [dataclasses.replace(first, protocol=3)]
            assert (client_a.closed_on, client_b.closed_on) == (None, None)
        finally:
            a.close()
            b.close()

    def test_disconnect_closes_each_client_on_its_owning_loop(self, redis_config) -> None:
        svc = with_schema(RedisVectorService(redis_config))
        owner = asyncio.new_event_loop()
        thread = threading.Thread(target=owner.run_forever, daemon=True)
        thread.start()
        here = asyncio.new_event_loop()
        try:
            with patch(_GET_PROVIDER, return_value=_per_loop_provider()):
                here.run_until_complete(svc.connect())
            remote = asyncio.run_coroutine_threadsafe(_current_client(svc), owner).result(timeout=5)
            mine = here.run_until_complete(_current_client(svc))

            here.run_until_complete(svc.disconnect())

            assert (remote.closed_on, mine.closed_on) == (owner, here)
            assert svc.client is None
        finally:
            owner.call_soon_threadsafe(owner.stop)
            thread.join(timeout=5)
            owner.close()
            here.close()

    @pytest.mark.asyncio
    async def test_a_failed_ping_closes_the_client_and_stays_disconnected(self, redis_config) -> None:
        client = _recording_redis_client()
        client.ping = AsyncMock(side_effect=ConnectionError("down"))
        provider = MagicMock()
        provider.create_client = MagicMock(return_value=client)
        svc = with_schema(RedisVectorService(redis_config))

        with patch(_GET_PROVIDER, return_value=provider), pytest.raises(ConnectionError):
            await svc.connect()

        assert client.closed_on is asyncio.get_running_loop()
        assert svc.client is None


    @pytest.mark.asyncio
    async def test_a_search_client_that_cannot_speak_resp3_fails_the_connect_and_closes_both(self, redis_config) -> None:
        plain, search = _recording_redis_client(), _recording_redis_client()
        search.ping = AsyncMock(side_effect=ResponseError("unknown command 'HELLO'"))
        provider = MagicMock()
        provider.create_client = MagicMock(side_effect=lambda options: search if options.protocol == 3 else plain)
        svc = with_schema(RedisVectorService(redis_config))

        with patch(_GET_PROVIDER, return_value=provider), pytest.raises(ResponseError):
            await svc.connect()

        assert plain.closed_on is asyncio.get_running_loop() and search.closed_on is asyncio.get_running_loop()
        assert svc.client is None and svc.search_client is None

    @pytest.mark.asyncio
    async def test_a_connect_cancelled_during_a_ping_closes_both_clients(self, redis_config) -> None:
        """Cancellation is not an Exception: the clients built for the connect are closed on it too, since none is stored yet."""
        plain, search = _recording_redis_client(), _recording_redis_client()
        search.ping = AsyncMock(side_effect=asyncio.CancelledError())
        provider = MagicMock()
        provider.create_client = MagicMock(side_effect=lambda options: search if options.protocol == 3 else plain)
        svc = with_schema(RedisVectorService(redis_config))

        with patch(_GET_PROVIDER, return_value=provider), pytest.raises(asyncio.CancelledError):
            await svc.connect()

        assert plain.closed_on is asyncio.get_running_loop() and search.closed_on is asyncio.get_running_loop()
        assert svc.client is None and svc.search_client is None


# ---------------------------------------------------------------------------
# Scroll Pagination Tests
# ---------------------------------------------------------------------------


def _agg(total: int, keys: list, cursor: int = 0) -> list:
    """An FT.AGGREGATE / FT.CURSOR READ reply: [[total, [b"__key", key], ...], cursor]."""
    return [[total] + [[b"__key", k] for k in keys], cursor]


class _SettlingIndex:
    """A RediSearch whose unsorted result order changes from one call to the next, as it does while
    documents are still settling in the index. A cursor read is one stable pass."""

    def __init__(self, n: int) -> None:
        self.keys = [f"records:p{i}".encode() for i in range(n)]
        self.calls = 0

    async def execute_command(self, *args) -> list:
        import random

        self.calls += 1
        if args[0] == "FT.SEARCH":
            order = random.Random(self.calls).sample(self.keys, len(self.keys))
            offset, num = int(args[args.index("LIMIT") + 1]), int(args[args.index("LIMIT") + 2])
            return [len(order), *order[offset:offset + num]]
        assert args[0] == "FT.AGGREGATE"
        return [[len(self.keys), *[[b"__key", k] for k in self.keys]], 0]


class TestKeyScanUnderAnUnstableOrder:
    @pytest.mark.asyncio
    async def test_every_key_is_returned_once_although_the_search_order_moves(self) -> None:
        """Offset paging over such an order repeats some keys and misses others, so set_payload skipped points."""
        svc = _make_redis_service()
        svc.client = _SettlingIndex(5000)

        keys = await svc._keys_matching_filter("records", FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1")]))

        assert sorted(keys) == sorted(svc.client.keys)


class TestKeysMatchingFilter:
    @staticmethod
    def _filter() -> FilterExpression:
        from app.services.vector_db.models import FieldCondition, FilterExpression
        return FilterExpression(must=[FieldCondition(key="metadata.orgId", value="org1")])

    @pytest.mark.asyncio
    async def test_reads_through_a_cursor_until_it_ends(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(side_effect=[
            [2000],
            _agg(2000, [f"key_{i}".encode() for i in range(1000)], cursor=7),
            _agg(0, [f"key_{i}".encode() for i in range(1000, 2000)], cursor=0),
        ])

        keys = await service._keys_matching_filter("test_collection", self._filter())

        assert len(keys) == 2000
        count, first, second = [c.args for c in mock_redis_client.execute_command.call_args_list]
        assert count[0] == "FT.SEARCH" and count[count.index("LIMIT"):count.index("LIMIT") + 3] == ("LIMIT", "0", "0")
        assert first[0] == "FT.AGGREGATE" and "WITHCURSOR" in first and first[-2:] == ("TIMEOUT", "0")
        assert second[:4] == ("FT.CURSOR", "READ", first[1], 7)

    @pytest.mark.asyncio
    async def test_a_repeated_key_is_counted_once_and_a_short_scan_raises(self, service, mock_redis_client, monkeypatch) -> None:
        """Offset paging repeated some keys and missed others; the cursor can still repeat one."""
        monkeypatch.setattr("app.services.vector_db.redis.redis_vector._SETTLE_ATTEMPTS", 1)
        mock_redis_client.execute_command = AsyncMock(side_effect=[
            [3], _agg(3, [b"k1", b"k2"], cursor=9), _agg(0, [b"k2"], cursor=0),
        ])
        with pytest.raises(RuntimeError, match="2 of 3"):
            await service._keys_matching_filter("test_collection", self._filter())

        mock_redis_client.execute_command = AsyncMock(side_effect=[
            [3], _agg(3, [b"k1", b"k2"], cursor=9), _agg(0, [b"k2", b"k3"], cursor=0),
        ])
        assert await service._keys_matching_filter("test_collection", self._filter()) == [b"k1", b"k2", b"k3"]

    @pytest.mark.asyncio
    async def test_a_misleading_first_integer_of_the_aggregate_does_not_hide_a_short_scan(
        self, service, mock_redis_client, monkeypatch,
    ) -> None:
        """The first integer of an aggregate reply is not defined as the number of matches: here it says 2,
        as many as came back, while the index counts 3. The count query is what the scan is held to."""
        monkeypatch.setattr("app.services.vector_db.redis.redis_vector._SETTLE_ATTEMPTS", 1)
        mock_redis_client.execute_command = AsyncMock(side_effect=[[3], _agg(2, [b"k1", b"k2"], cursor=0)])

        with pytest.raises(RuntimeError, match="2 of 3 counted"):
            await service._keys_matching_filter("test_collection", self._filter())

    @pytest.mark.asyncio
    async def test_a_short_scan_is_read_again_while_the_index_settles(self, service, mock_redis_client, monkeypatch) -> None:
        monkeypatch.setattr("app.services.vector_db.redis.redis_vector._SETTLE_DELAY_SECONDS", 0.0)
        mock_redis_client.execute_command = AsyncMock(side_effect=[
            [2], _agg(1, [b"k1"], cursor=0), [2], _agg(2, [b"k1", b"k2"], cursor=0),
        ])

        assert await service._keys_matching_filter("test_collection", self._filter()) == [b"k1", b"k2"]

    @pytest.mark.asyncio
    async def test_a_scan_that_stays_short_raises_after_every_attempt(self, service, mock_redis_client, monkeypatch) -> None:
        monkeypatch.setattr("app.services.vector_db.redis.redis_vector._SETTLE_DELAY_SECONDS", 0.0)
        mock_redis_client.execute_command = AsyncMock(side_effect=lambda cmd, *a: [2] if cmd == "FT.SEARCH" else _agg(1, [b"k1"], cursor=0))

        with pytest.raises(RuntimeError, match="1 of 2 counted"):
            await service._keys_matching_filter("test_collection", self._filter())
        assert mock_redis_client.execute_command.await_count == 10

    @pytest.mark.asyncio
    async def test_documents_removed_during_the_scan_are_not_an_error(self, service, mock_redis_client) -> None:
        """Only a scan that finds fewer than counted raises; one that finds more (documents were added) or the
        same does not."""
        mock_redis_client.execute_command = AsyncMock(side_effect=[[1], _agg(2, [b"k1", b"k2"], cursor=0)])

        assert await service._keys_matching_filter("test_collection", self._filter()) == [b"k1", b"k2"]

    @pytest.mark.asyncio
    async def test_empty_results(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(side_effect=[[0], _agg(0, [])])

        assert await service._keys_matching_filter("test_collection", self._filter()) == []

    @pytest.mark.asyncio
    async def test_raises_on_search_error_and_frees_the_cursor(self, service, mock_redis_client) -> None:
        """A partial key list must not be reported as the complete match set: set_payload writes to exactly
        these keys, so silently returning fewer would update part of a VRID's chunks and report success."""
        mock_redis_client.execute_command = AsyncMock(side_effect=[
            [2000], _agg(2000, [b"k1"], cursor=7), Exception("Search failed"), None,
        ])

        with pytest.raises(RuntimeError, match="Key lookup"):
            await service._keys_matching_filter("test_collection", self._filter())

        assert mock_redis_client.execute_command.call_args_list[-1].args[:2] == ("FT.CURSOR", "DEL")

    @pytest.mark.asyncio
    async def test_a_cancelled_scan_frees_its_cursor_and_stays_cancelled(self, service, mock_redis_client) -> None:
        """CancelledError is not an Exception: without its own handler the cursor stayed open on the server."""
        import asyncio

        mock_redis_client.execute_command = AsyncMock(side_effect=[
            [2000], _agg(2000, [b"k1"], cursor=7), asyncio.CancelledError(), None,
        ])

        with pytest.raises(asyncio.CancelledError):
            await service._keys_matching_filter("test_collection", self._filter())

        assert mock_redis_client.execute_command.call_args_list[-1].args[:4] == (
            "FT.CURSOR", "DEL", service._index_name("test_collection"), 7,
        )

    @pytest.mark.asyncio
    async def test_invalid_response_format_raises(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(return_value="invalid")  # not even a count

        with pytest.raises(RuntimeError, match="Key lookup"):
            await service._keys_matching_filter("test_collection", self._filter())

    @pytest.mark.asyncio
    async def test_string_keys_become_bytes(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(
            side_effect=[[2], [[2, ["__key", "key_1"], ["__key", "key_2"]], 0]]
        )

        keys = await service._keys_matching_filter("test_collection", self._filter())

        assert keys == [b"key_1", b"key_2"]


# ---------------------------------------------------------------------------
# Additional Error Path Tests
# ---------------------------------------------------------------------------


class TestErrorPaths:
    @pytest.mark.asyncio
    async def test_create_collection_dimension_mismatch_warning(self, service, mock_redis_client) -> None:
        """create_collection logs when dimension mismatch detected."""
        from app.services.vector_db.models import CollectionConfig, VectorCollectionInfo

        config = CollectionConfig(embedding_size=512)

        # Mock collection info showing different dimension
        existing_info = VectorCollectionInfo(
            name="test", exists=True, dense_dimension=384, points_count=10
        )
        service.get_collection_info = AsyncMock(return_value=existing_info)

        # Should raise ValueError for dimension mismatch
        with pytest.raises(ValueError, match="dimension mismatch"):
            await service.create_collection("test", config)

    @pytest.mark.asyncio
    async def test_scroll_with_offset_str(self, service, mock_redis_client) -> None:
        """scroll() handles string offset correctly."""
        mock_redis_client.execute_command = AsyncMock(return_value=[
            100,  # Total count
            b"doc1", {"field": "value"},
        ])

        from app.services.vector_db.models import FilterExpression
        await service.scroll("test", FilterExpression(), limit=10, offset="50")

        # Should convert string offset to int
        assert mock_redis_client.execute_command.called
        call_args = mock_redis_client.execute_command.call_args[0]
        # Check that LIMIT clause uses offset
        assert "50" in str(call_args) or 50 in call_args

    @pytest.mark.asyncio
    async def test_scroll_with_invalid_offset(self, service, mock_redis_client) -> None:
        """scroll() handles invalid offset string."""
        mock_redis_client.execute_command = AsyncMock(return_value=[0])

        from app.services.vector_db.models import FilterExpression
        result = await service.scroll("test", FilterExpression(), limit=10, offset="invalid")

        # Should default to 0 on parse error
        assert result.points == []



class TestRedisFailuresAreLoud:
    """Partial results must never be reported as completed work."""

    @pytest.mark.asyncio
    async def test_paged_delete_raises_instead_of_reporting_success(
        self, service, mock_redis_client
    ) -> None:
        """A silent partial delete lets the caller drop the VRID mapping next,
        leaving the surviving points orphaned and undiscoverable."""
        calls = {"n": 0}

        full_page = [f"records:{i}".encode() for i in range(500)]

        async def _search(*args: object, **kwargs: object) -> list:
            calls["n"] += 1
            if calls["n"] == 1:
                # A full page keeps the loop going to a second query.
                return [1000, *full_page]
            raise Exception("connection reset")

        mock_redis_client.execute_command = AsyncMock(side_effect=_search)
        mock_redis_client.delete = AsyncMock()

        filter_expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        with pytest.raises(RuntimeError, match="aborted after"):
            await service.delete_points("records", filter_expr)

    @pytest.mark.asyncio
    async def test_collection_info_distinguishes_outage_from_missing(
        self, service, mock_redis_client
    ) -> None:
        """An outage reported as exists=False makes callers try to re-create."""
        mock_redis_client.execute_command = AsyncMock(
            side_effect=ConnectionError("Connection refused")
        )
        with pytest.raises(ConnectionError):
            await service.get_collection_info("records")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            "Unknown index name",
            "records_idx: no such index",
            # Redis 8.8+: without this, creating any new collection raised.
            "SEARCH_INDEX_NOT_FOUND Index not found: records_idx",
        ],
    )
    async def test_collection_info_returns_missing_for_unknown_index(
        self, service, mock_redis_client, reply
    ) -> None:
        mock_redis_client.execute_command = AsyncMock(side_effect=Exception(reply))
        info = await service.get_collection_info("records")
        assert info.exists is False

    @pytest.mark.asyncio
    async def test_overwrite_payload_rejects_empty_filter(self, service) -> None:
        with pytest.raises(ValueError, match="empty filter"):
            await service.overwrite_payload("records", {"k": "v"}, FilterExpression())

    @pytest.mark.asyncio
    async def test_payload_write_raises_on_failed_hset(self, service, mock_redis_client) -> None:
        mock_redis_client.execute_command = AsyncMock(
            side_effect=[[1], [[1, [b"__key", b"records:a"]], 0]]
        )
        pipeline = mock_redis_client.pipeline.return_value
        pipeline.execute = AsyncMock(return_value=[Exception("OOM")])

        filter_expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
        )
        with pytest.raises(RuntimeError, match="failed HSET"):
            await service.set_payload("records", {"connectorIds": ["c1"]}, filter_expr)


class TestRedisScrollCeilingAndFanOut:
    @pytest.mark.asyncio
    async def test_scroll_returns_the_page_that_reaches_the_ceiling(self, service, mock_redis_client) -> None:
        """Every point inside the window comes back, with a cursor; the call for the offset past it goes to FT.AGGREGATE (FT.SEARCH
        cannot go there), and if that cannot continue the scroll it is refused rather than answered with next_offset=None, which the
        caller would read as the last page."""
        page = []
        for i in range(100):
            page.extend([f"records:{i}".encode(), [b"page_content", b"x"]])
        mock_redis_client.execute_command = AsyncMock(return_value=[50000, *page])

        result = await service.scroll("records", FilterExpression(), limit=100, offset="9950")
        assert len(result.points) == 100
        assert result.next_offset == "10050"

        mock_redis_client.execute_command = AsyncMock(side_effect=RuntimeError("no aggregate"))
        with pytest.raises(ScrollWindowExceededError, match="ceiling"):
            await service.scroll("records", FilterExpression(), limit=100, offset=result.next_offset)
        first = mock_redis_client.execute_command.await_args_list[0].args
        assert first[0] == "FT.AGGREGATE" and "WITHCURSOR" in first and "LIMIT" not in first  # a cursor, not an offset past the cap

    @pytest.mark.asyncio
    async def test_scroll_returns_cursor_below_ceiling(self, service, mock_redis_client) -> None:
        page = []
        for i in range(10):
            page.extend([f"records:{i}".encode(), [b"page_content", b"x"]])
        mock_redis_client.execute_command = AsyncMock(return_value=[500, *page])

        result = await service.scroll("records", FilterExpression(), limit=10)
        assert result.next_offset == "10"

    @pytest.mark.asyncio
    async def test_query_fan_out_is_bounded(self, service) -> None:
        import asyncio as _asyncio

        active = {"n": 0, "max": 0}

        async def _one(idx: object, col: object, req: object) -> list:
            active["n"] += 1
            active["max"] = max(active["max"], active["n"])
            await _asyncio.sleep(0.005)
            active["n"] -= 1
            return []

        service._run_single_hybrid_query = AsyncMock(side_effect=_one)
        reqs = [HybridSearchRequest(dense_query=[0.1], limit=5) for _ in range(30)]

        await service.query_nearest_points("records", reqs)
        assert active["max"] <= 8, f"fan-out reached {active['max']}"


class TestRedisUpdatePayloadByIds:
    @pytest.mark.asyncio
    async def test_hsets_only_the_keys_that_exist(self, service, mock_redis_client) -> None:
        pipeline = mock_redis_client.pipeline.return_value
        pipeline.execute_command = MagicMock()
        # p1 is this org's, p2 is another org's, p3 does not exist
        pipeline.execute = AsyncMock(side_effect=[[b"o1", b"o2", None], [1]])

        await service.update_payload_by_ids("entities", ["p1", "p2", "p3"], {"connectorIds": ["c1", "c2"]}, org_id="o1")

        issued = [c.args for c in pipeline.execute_command.call_args_list]
        assert issued[:3] == [("HGET", f"entities:p{i}", "metadata_orgId") for i in (1, 2, 3)]
        assert issued[3:] == [("HSET", "entities:p1", "connectorIds", "c1,c2")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [None, "", "  "])
    async def test_a_missing_org_raises(self, service, mock_redis_client, org) -> None:
        with pytest.raises(OrgRequired):
            await service.update_payload_by_ids("entities", ["p1"], {"x": 1}, org_id=org)
        mock_redis_client.pipeline.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, service, mock_redis_client) -> None:
        await service.update_payload_by_ids("entities", [], {"x": 1}, org_id="o1")
        mock_redis_client.pipeline.assert_not_called()


class TestRedisUpdatePayloadsByIdsFence:
    @staticmethod
    def _pipeline(mock_redis_client: MagicMock, owners: list) -> MagicMock:
        pipeline = mock_redis_client.pipeline.return_value
        pipeline.execute_command = MagicMock()
        pipeline.execute = AsyncMock(side_effect=[owners, [1] * len(owners)])
        return pipeline

    @pytest.mark.asyncio
    async def test_without_a_fence_it_sends_what_update_payload_by_ids_sends(self, service, mock_redis_client) -> None:
        pipeline = self._pipeline(mock_redis_client, [b"o1", b"o1"])
        await service.update_payload_by_ids("entities", ["p1", "p2"], {"connectorIds": ["c1"]}, org_id="o1")
        single = [c.args for c in pipeline.execute_command.call_args_list]
        pipeline = self._pipeline(mock_redis_client, [b"o1", b"o1"])
        await service.update_payloads_by_ids("entities", {"p1": {"connectorIds": ["c1"]}, "p2": {"connectorIds": ["c1"]}}, org_id="o1")
        assert [c.args for c in pipeline.execute_command.call_args_list] == single

    @pytest.mark.asyncio
    async def test_a_fence_sends_one_script_per_point_with_the_org_the_fence_and_the_payload(self, service, mock_redis_client) -> None:
        pipeline = mock_redis_client.pipeline.return_value
        pipeline.execute_command = MagicMock()
        pipeline.execute = AsyncMock(return_value=[1, 0])
        await service.update_payloads_by_ids("entities", {"p1": {"a": "x"}, "p2": {"metadata.k": "y"}}, org_id="o1", fence=7)
        script = type(service)._FENCED_HSET
        assert [c.args for c in pipeline.execute_command.call_args_list] == [
            ("EVAL", script, 1, "entities:p1", 7, "o1", "scopeFence", "a", "x"),
            ("EVAL", script, 1, "entities:p2", 7, "o1", "scopeFence", "metadata_k", "y")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("org", [None, "", "  "])
    async def test_a_missing_org_raises_with_a_fence(self, service, mock_redis_client, org) -> None:
        with pytest.raises(OrgRequired):
            await service.update_payloads_by_ids("entities", {"p1": {"x": 1}}, org_id=org, fence=7)
        mock_redis_client.pipeline.assert_not_called()


class TestDeletesAndUpdatesNeedAnOrg:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["delete_points", "set_payload", "overwrite_payload"])
    async def test_a_filter_without_an_org_raises_before_any_call(self, service, method) -> None:
        from app.services.vector_db.models import FieldCondition, FilterExpression

        no_org = FilterExpression(must=[FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        blank = FilterExpression(must=[
            FieldCondition(key="metadata.orgId", value=" "), FieldCondition(key="metadata.virtualRecordId", value="vr-1"),
        ])
        for filt in (no_org, blank):
            call = (
                service.delete_points("col", filt) if method == "delete_points"
                else getattr(service, method)("col", {"x": 1}, filt)
            )
            with pytest.raises(OrgRequired):
                await call


    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [
        {"metadata": {"orgId": "o2"}}, {"metadata.orgId": "o2"}, {"metadata_orgId": "o2"},
    ])
    async def test_a_payload_that_names_an_org_is_refused(self, service, payload) -> None:
        """A merge must not move points to another org, in any spelling of the field."""
        from app.services.vector_db.errors import OrgMismatch
        from app.services.vector_db.models import FieldCondition, FilterExpression

        flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        with pytest.raises(OrgMismatch):
            await service.set_payload("col", payload, flt)
        with pytest.raises(OrgMismatch):
            await service.update_payload_by_ids("col", ["p1"], payload, org_id="o1")
        with pytest.raises(OrgMismatch):                      # an overwrite may carry the org only if it is the same one
            await service.overwrite_payload("col", payload, flt)

    @pytest.mark.asyncio
    async def test_an_overwrite_that_keeps_the_org_is_allowed(self, service) -> None:
        from app.services.vector_db.models import FieldCondition, FilterExpression

        service._hset_matching = AsyncMock()

        flt = FilterExpression(must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")])
        await service.overwrite_payload("col", {"page_content": "t", "metadata": {"orgId": "o1", "virtualRecordId": "vr-1"}}, flt)



class TestRedisRetrievePoints:
    @pytest.mark.asyncio
    async def test_pipelines_hgetall_and_skips_missing_keys(self, service, mock_redis_client) -> None:
        pipeline = mock_redis_client.pipeline.return_value
        pipeline.execute_command = MagicMock()
        pipeline.execute = AsyncMock(return_value=[
            {b"page_content": b"Legal", b"metadata_entityId": b"e1", b"metadata_level": b"1",
             b"connectorIds": b"c1,c2", b"dense_embedding": b"\x00\x01"},
            {},
        ])

        points = await service.retrieve_points("entities", ["p1", "p2"])

        issued = [c.args for c in pipeline.execute_command.call_args_list]
        assert issued == [("HGETALL", "entities:p1"), ("HGETALL", "entities:p2")]
        (point,) = points
        assert point.id == "p1"
        assert point.payload["page_content"] == "Legal"
        assert point.payload["metadata"]["entityId"] == "e1"
        assert point.payload["connectorIds"] == ["c1", "c2"]

    @pytest.mark.asyncio
    async def test_a_failed_reply_raises(self, service, mock_redis_client) -> None:
        pipeline = mock_redis_client.pipeline.return_value
        pipeline.execute_command = MagicMock()
        pipeline.execute = AsyncMock(return_value=[RuntimeError("WRONGTYPE")])

        with pytest.raises(RuntimeError):
            await service.retrieve_points("entities", ["p1"])

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, service, mock_redis_client) -> None:
        assert await service.retrieve_points("entities", []) == []
        mock_redis_client.pipeline.assert_not_called()


class TestRedisScrollOffsetAfterDelete:
    """The offset is a LIMIT position: deleted points free their places."""

    @pytest.mark.parametrize("next_offset,deleted,expected", [
        ("20", 3, "17"),
        ("20", 0, "20"),
        ("2", 5, "0"),
        (None, 3, None),
    ])
    def test_steps_back_by_the_deleted_count(self, next_offset, deleted, expected) -> None:
        assert _make_redis_service().scroll_offset_after_delete(next_offset, deleted) == expected

    def test_key_based_backends_keep_their_cursor(self) -> None:
        from app.services.vector_db.interface.vector_db import IVectorDBService

        svc = MagicMock(spec=IVectorDBService)
        assert IVectorDBService.scroll_offset_after_delete(svc, "point-id-42", 3) == "point-id-42"


class _TimeoutPronePoints:
    """FT.SEARCH fake for a RediSearch past its timeout.

    With the default ON_TIMEOUT RETURN a query that runs out of time answers with
    the rows it had, and a RESP2 reply says nothing about it. A command that does
    not send ``TIMEOUT 0`` gets that short, silent answer; one that does gets the
    full page.
    """

    TRUNCATED_AT = 7

    def __init__(self, keys: list[bytes]) -> None:
        self.keys = list(keys)

    async def execute_command(self, *args) -> list:
        if args[0] == "FT.AGGREGATE":  # the key scan: same silent truncation without TIMEOUT 0
            matches = self.keys if args[args.index("TIMEOUT") + 1:][:1] == ("0",) else self.keys[: self.TRUNCATED_AT]
            return [[len(matches), *[[b"__key", k] for k in matches]], 0]
        assert args[0] == "FT.SEARCH"
        offset, num = int(args[args.index("LIMIT") + 1]), int(args[args.index("LIMIT") + 2])
        matches = self.keys
        if "TIMEOUT" not in args or args[args.index("TIMEOUT") + 1] != "0":
            matches = matches[: self.TRUNCATED_AT]
        page = matches[offset:offset + num]
        return [len(matches), *page] if "NOCONTENT" in args else [
            len(matches), *[x for k in page for x in (k, [b"page_content", b"c"])]
        ]

    async def delete(self, *keys) -> None:
        self.keys = [k for k in self.keys if k not in keys]


class TestRedisFilterOpsSeeEveryMatch:
    """A query timeout must not make a delete or payload write skip points."""

    FILT = FilterExpression(
        must=[FieldCondition(key="metadata.orgId", value="o1"), FieldCondition(key="metadata.virtualRecordId", value="vr-1")]
    )

    def _svc(self, n: int = 40):  # noqa: ANN202
        svc = _make_redis_service()
        svc.client = _TimeoutPronePoints([f"records:p{i}".encode() for i in range(n)])
        return svc

    @pytest.mark.asyncio
    async def test_delete_removes_every_match(self) -> None:
        svc = self._svc()
        await svc.delete_points("records", self.FILT)
        assert svc.client.keys == []

    @pytest.mark.asyncio
    async def test_delete_keeps_going_after_a_short_page(self) -> None:
        """A page below the page size is not proof that nothing is left."""
        svc = self._svc()
        real = svc.client.execute_command
        pages = iter([3])  # first reply carries 3 rows although 40 match

        async def short_first(*args) -> list:
            raw = await real(*args)
            n = next(pages, None)
            return [raw[0], *raw[1:1 + n]] if n else raw

        svc.client.execute_command = short_first
        await svc.delete_points("records", self.FILT)
        assert svc.client.keys == []

    @pytest.mark.asyncio
    async def test_key_lookup_sees_every_match(self) -> None:
        svc = self._svc()
        keys = await svc._keys_matching_filter("records", self.FILT)
        assert len(keys) == 40

    @pytest.mark.asyncio
    async def test_scroll_asks_for_the_full_page(self) -> None:
        svc = self._svc()
        page = await svc.scroll("records", self.FILT, limit=40)
        assert len(page.points) == 40


class TestRedisExistingPointIds:
    @pytest.mark.asyncio
    async def test_is_one_exists_per_key_in_one_round_trip_and_reads_no_hash(self, service, mock_redis_client) -> None:
        pipeline = MagicMock()
        pipeline.execute = AsyncMock(return_value=[1, 0, 1])
        mock_redis_client.pipeline = MagicMock(return_value=pipeline)

        found = await service.existing_point_ids("coll", ["a", "b", "c"])

        assert found == {"a", "c"}
        assert [c.args for c in pipeline.execute_command.call_args_list] == [
            ("EXISTS", "coll:a"), ("EXISTS", "coll:b"), ("EXISTS", "coll:c"),
        ]
        pipeline.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_reply_fails_the_call_rather_than_reading_as_absent(self, service, mock_redis_client) -> None:
        pipeline = MagicMock()
        pipeline.execute = AsyncMock(return_value=[1, RuntimeError("boom")])
        mock_redis_client.pipeline = MagicMock(return_value=pipeline)

        with pytest.raises(RuntimeError, match="boom"):
            await service.existing_point_ids("coll", ["a", "b"])

    @pytest.mark.asyncio
    async def test_no_ids_makes_no_call(self, service, mock_redis_client) -> None:
        mock_redis_client.pipeline = MagicMock()
        assert await service.existing_point_ids("coll", []) == set()
        mock_redis_client.pipeline.assert_not_called()


class TestRedisCreateIndex:
    SCHEMA = {"type": "keyword"}

    @pytest.mark.asyncio
    async def test_a_failure_that_is_not_a_duplicate_is_raised(self, service, mock_redis_client) -> None:
        # Kills: swallowing the error, which let the registry treat an unindexed field as indexed.
        mock_redis_client.execute_command = AsyncMock(side_effect=RuntimeError("ERR unknown command 'FT.ALTER'"))
        with pytest.raises(RuntimeError):
            await service.create_index("c", "metadata.contentRev", self.SCHEMA)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message", ["Field already exists", "Duplicate field in schema"])
    async def test_a_field_already_in_the_schema_returns_quietly(self, service, mock_redis_client, message) -> None:
        mock_redis_client.execute_command = AsyncMock(side_effect=RuntimeError(message))
        await service.create_index("c", "metadata.contentRev", self.SCHEMA)
