"""
Unit tests for OpenSearchUtils and OpenSearchService filter-related functionality.

Tests cover:
- OpenSearchUtils.build_conditions: dict to FieldCondition list conversion
- OpenSearchUtils.filter_expression_to_bool_query: FilterExpression to OpenSearch bool query
- OpenSearchUtils._field_condition_to_clause: single FieldCondition to OpenSearch clause
- OpenSearchUtils.vector_point_to_document: VectorPoint to OpenSearch document
- OpenSearchUtils.hit_to_search_result: OpenSearch hit to SearchResult
- OpenSearchUtils.build_hybrid_query: HybridSearchRequest to OpenSearch query body
- OpenSearchService.filter_collection: mode dispatch, kwargs routing, empty filters
"""

import pytest
from unittest.mock import MagicMock

from app.services.vector_db.filters import FilterTooLarge
from app.services.vector_db.opensearch.utils import DEFAULT_MAX_TERMS_COUNT, MAX_FILTER_TERMS, OpenSearchUtils

# OpenSearchUtils is pure and needs no SDK; only the service import does. Keep the
# skip on the service tests alone so the util assertions still run without opensearch-py.
try:
    from app.services.vector_db.opensearch.opensearch import OpenSearchService
except ImportError:  # pragma: no cover - depends on optional extra
    OpenSearchService = None

requires_opensearchpy = pytest.mark.skipif(
    OpenSearchService is None, reason="opensearch-py not installed"
)
from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    FilterMode,
    FusionMethod,
    HybridSearchRequest,
    SearchResult,
    SparseVector,
    VectorPoint,
)


# ---------------------------------------------------------------------------
# OpenSearchUtils.build_conditions
# ---------------------------------------------------------------------------

class TestBuildConditions:

    def test_empty_filters(self):
        result = OpenSearchUtils.build_conditions({})
        assert result == []

    def test_single_string_value(self):
        result = OpenSearchUtils.build_conditions({"orgId": "org-123"})
        assert len(result) == 1
        assert result[0].key == "metadata.orgId"
        assert result[0].value == "org-123"

    def test_metadata_prefix_added(self):
        result = OpenSearchUtils.build_conditions({"status": "active"})
        assert result[0].key == "metadata.status"

    def test_integer_value(self):
        result = OpenSearchUtils.build_conditions({"count": 5})
        assert len(result) == 1
        assert result[0].value == 5

    def test_float_value(self):
        result = OpenSearchUtils.build_conditions({"score": 0.95})
        assert len(result) == 1
        assert result[0].value == 0.95

    def test_bool_value(self):
        result = OpenSearchUtils.build_conditions({"active": True})
        assert len(result) == 1
        assert result[0].value is True

    def test_bool_false_value(self):
        result = OpenSearchUtils.build_conditions({"active": False})
        assert len(result) == 1
        assert result[0].value is False

    def test_list_value_uses_values_field(self):
        result = OpenSearchUtils.build_conditions({"roles": ["admin", "user"]})
        assert len(result) == 1
        cond = result[0]
        assert cond.key == "metadata.roles"
        assert cond.values == ["admin", "user"]

    def test_tuple_value_uses_values_field(self):
        result = OpenSearchUtils.build_conditions({"roles": ("admin", "user")})
        assert len(result) == 1
        assert result[0].values == ["admin", "user"]

    def test_list_with_none_values_filtered(self):
        result = OpenSearchUtils.build_conditions({"roles": ["admin", None, "user"]})
        assert len(result) == 1
        assert result[0].values == ["admin", "user"]

    def test_list_all_none_values_matches_nothing(self):
        result = OpenSearchUtils.build_conditions({"roles": [None, None]})
        assert [c.key for c in result] == ["metadata.roles"]
        assert result[0].values == []

    def test_empty_list_matches_nothing(self):
        result = OpenSearchUtils.build_conditions({"roles": []})
        assert [c.key for c in result] == ["metadata.roles"]
        assert result[0].values == []

    def test_none_value_filtered_out(self):
        result = OpenSearchUtils.build_conditions({"orgId": None})
        assert result == []

    def test_empty_string_value_filtered_out(self):
        result = OpenSearchUtils.build_conditions({"orgId": ""})
        assert result == []

    def test_whitespace_string_value_filtered_out(self):
        result = OpenSearchUtils.build_conditions({"orgId": "   "})
        assert result == []

    def test_multiple_filters(self):
        result = OpenSearchUtils.build_conditions({
            "orgId": "org-123",
            "status": "active",
        })
        assert len(result) == 2
        keys = {c.key for c in result}
        assert keys == {"metadata.orgId", "metadata.status"}

    def test_mixed_valid_and_invalid_filters(self):
        result = OpenSearchUtils.build_conditions({
            "orgId": "org-123",
            "empty": "",
            "none_val": None,
            "roles": ["admin"],
            "empty_list": [],
        })
        assert len(result) == 3
        keys = {c.key for c in result}
        assert keys == {"metadata.orgId", "metadata.roles", "metadata.empty_list"}

    def test_zero_integer_is_valid_condition(self):
        result = OpenSearchUtils.build_conditions({"count": 0})
        assert len(result) == 1
        assert result[0].value == 0

    def test_top_level_membership_fields_not_prefixed(self):
        result = OpenSearchUtils.build_conditions(
            {"connectorIds": ["c1"], "recordGroupIds": ["g1"], "orgId": "o1"}
        )
        keys = {c.key for c in result}
        assert keys == {"connectorIds", "recordGroupIds", "metadata.orgId"}


# ---------------------------------------------------------------------------
# OpenSearchUtils._field_condition_to_clause
# ---------------------------------------------------------------------------

class TestFieldConditionToClause:

    def test_single_value_produces_term(self):
        cond = FieldCondition(key="metadata.orgId", value="org-123")
        result = OpenSearchUtils._field_condition_to_clause(cond)
        assert result == {"term": {"metadata.orgId": "org-123"}}

    def test_list_values_produces_terms(self):
        cond = FieldCondition(key="metadata.roles", values=["admin", "user"])
        result = OpenSearchUtils._field_condition_to_clause(cond)
        assert result == {"terms": {"metadata.roles": ["admin", "user"]}}

    def test_bool_value_produces_term(self):
        cond = FieldCondition(key="metadata.active", value=True)
        result = OpenSearchUtils._field_condition_to_clause(cond)
        assert result == {"term": {"metadata.active": True}}

    def test_integer_value_produces_term(self):
        cond = FieldCondition(key="metadata.count", value=42)
        result = OpenSearchUtils._field_condition_to_clause(cond)
        assert result == {"term": {"metadata.count": 42}}


# ---------------------------------------------------------------------------
# OpenSearchUtils.filter_expression_to_bool_query
# ---------------------------------------------------------------------------

class TestFilterExpressionToBoolQuery:

    def test_empty_expression(self):
        expr = FilterExpression()
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert result == {"match_all": {}}

    def test_must_conditions(self):
        expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="org-123")]
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert "bool" in result
        assert result["bool"]["must"] is not None
        assert len(result["bool"]["must"]) == 1
        assert result["bool"]["must"][0] == {"term": {"metadata.orgId": "org-123"}}

    def test_should_conditions(self):
        expr = FilterExpression(
            should=[FieldCondition(key="metadata.role", values=["admin", "user"])]
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert result["bool"]["should"] is not None
        assert len(result["bool"]["should"]) == 1
        assert result["bool"]["should"][0] == {"terms": {"metadata.role": ["admin", "user"]}}

    def test_should_with_min_should_match(self):
        expr = FilterExpression(
            should=[
                FieldCondition(key="metadata.role", values=["admin", "user"]),
            ],
            min_should_match=1,
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert result["bool"]["minimum_should_match"] == 1

    def test_should_without_min_should_match(self):
        expr = FilterExpression(
            should=[FieldCondition(key="metadata.role", value="admin")]
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert "minimum_should_match" not in result["bool"]

    def test_must_not_conditions(self):
        expr = FilterExpression(
            must_not=[FieldCondition(key="metadata.status", value="deleted")]
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert result["bool"]["must_not"] is not None
        assert len(result["bool"]["must_not"]) == 1

    def test_combined_conditions(self):
        expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="org-123")],
            should=[FieldCondition(key="metadata.role", values=["admin"])],
            must_not=[FieldCondition(key="metadata.banned", value=True)],
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert len(result["bool"]["must"]) == 1
        assert len(result["bool"]["should"]) == 1
        assert len(result["bool"]["must_not"]) == 1

    def test_must_plus_should_forces_minimum_should_match(self):
        """The single line standing between container-scoped search and a
        full-org disclosure.

        OpenSearch defaults `minimum_should_match` to **0** when a `must` or
        `filter` clause is present, which turns every should clause into a
        scoring hint. The permission filter is exactly this shape — `orgId` in
        must, the reachable containers in should — and the caller cannot pass
        `min_should_match` explicitly because Redis raises on it. So the
        provider has to supply the 1 itself, and nothing else in the suite
        would notice if it stopped.
        """
        expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="org-123")],
            should=[
                FieldCondition(key="connectorIds", values=["c1"]),
                FieldCondition(key="recordGroupIds", values=["rg1"]),
            ],
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert result["bool"]["minimum_should_match"] == 1

    def test_an_explicit_min_should_match_is_not_overridden(self):
        expr = FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="org-123")],
            should=[
                FieldCondition(key="connectorIds", values=["c1"]),
                FieldCondition(key="recordGroupIds", values=["rg1"]),
            ],
            min_should_match=2,
        )
        result = OpenSearchUtils.filter_expression_to_bool_query(expr)
        assert result["bool"]["minimum_should_match"] == 2


# ---------------------------------------------------------------------------
# OpenSearchUtils.vector_point_to_document
# ---------------------------------------------------------------------------

class TestVectorPointToDocument:

    def test_basic(self):
        point = VectorPoint(
            id="abc-123",
            dense_vector=[0.1, 0.2, 0.3],
            payload={
                "metadata": {"orgId": "org1"},
                "page_content": "hello world",
            },
        )
        doc = OpenSearchUtils.vector_point_to_document(point)
        assert doc["metadata"] == {"orgId": "org1"}
        assert doc["page_content"] == "hello world"
        assert doc["dense_embedding"] == [0.1, 0.2, 0.3]
        assert doc["connectorIds"] == []
        assert doc["recordGroupIds"] == []

    def test_includes_membership_arrays(self):
        point = VectorPoint(
            id="abc-123",
            dense_vector=[0.1],
            payload={
                "metadata": {"orgId": "org1"},
                "page_content": "hello",
                "connectorIds": ["c1", "c2"],
                "recordGroupIds": ["g1"],
            },
        )
        doc = OpenSearchUtils.vector_point_to_document(point)
        assert doc["connectorIds"] == ["c1", "c2"]
        assert doc["recordGroupIds"] == ["g1"]
        assert "connectorIds" not in doc["metadata"]

    def test_no_dense_vector(self):
        point = VectorPoint(
            id="abc-123",
            payload={"metadata": {}, "page_content": "test"},
        )
        doc = OpenSearchUtils.vector_point_to_document(point)
        assert "dense_embedding" not in doc

    def test_empty_payload(self):
        point = VectorPoint(id="abc-123")
        doc = OpenSearchUtils.vector_point_to_document(point)
        assert doc["metadata"] == {}
        assert doc["page_content"] == ""

    def test_with_sparse_vector_ignored(self):
        point = VectorPoint(
            id="abc-123",
            dense_vector=[0.1, 0.2],
            sparse_vector=SparseVector(indices=[0, 5], values=[1.0, 0.5]),
            payload={"metadata": {}, "page_content": "test"},
        )
        doc = OpenSearchUtils.vector_point_to_document(point)
        assert "dense_embedding" in doc
        assert "sparse" not in doc


# ---------------------------------------------------------------------------
# OpenSearchUtils.hit_to_search_result
# ---------------------------------------------------------------------------

class TestHitToSearchResult:

    def test_basic(self):
        hit = {
            "_id": "doc-1",
            "_score": 0.95,
            "_source": {
                "metadata": {"orgId": "org1"},
                "page_content": "hello",
            },
        }
        result = OpenSearchUtils.hit_to_search_result(hit)
        assert isinstance(result, SearchResult)
        assert result.id == "doc-1"
        assert result.score == 0.95
        assert result.payload["metadata"]["orgId"] == "org1"
        assert result.payload["page_content"] == "hello"

    def test_membership_arrays_round_trip(self):
        hit = {
            "_id": "doc-1",
            "_score": 0.5,
            "_source": {
                "metadata": {"orgId": "org1"},
                "page_content": "hello",
                "connectorIds": ["c1"],
                "recordGroupIds": ["g1", "g2"],
            },
        }
        result = OpenSearchUtils.hit_to_search_result(hit)
        assert result.payload["connectorIds"] == ["c1"]
        assert result.payload["recordGroupIds"] == ["g1", "g2"]

    def test_missing_fields(self):
        hit = {"_id": "doc-1"}
        result = OpenSearchUtils.hit_to_search_result(hit)
        assert result.id == "doc-1"
        assert result.score == 0.0
        assert result.payload["metadata"] == {}
        assert result.payload["page_content"] == ""

    def test_missing_id(self):
        hit = {"_score": 0.5, "_source": {"metadata": {}, "page_content": "x"}}
        result = OpenSearchUtils.hit_to_search_result(hit)
        assert result.id == ""

    def test_none_score(self):
        hit = {"_id": "doc-1", "_score": None, "_source": {"metadata": {}, "page_content": ""}}
        result = OpenSearchUtils.hit_to_search_result(hit)
        assert result.score == 0.0

    def test_integer_id(self):
        hit = {"_id": 42, "_score": 0.8, "_source": {"metadata": {}, "page_content": ""}}
        result = OpenSearchUtils.hit_to_search_result(hit)
        assert result.id == "42"


# ---------------------------------------------------------------------------
# OpenSearchUtils.build_hybrid_query
# ---------------------------------------------------------------------------

class TestBuildHybridQuery:

    def test_full_hybrid(self):
        """Filter is embedded in each query leg, not post_filter."""
        from app.services.vector_db.models import FieldCondition, FilterExpression
        cond = FieldCondition(key="metadata.orgId", value="org1")
        fexpr = FilterExpression(must=[cond])
        req = HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            text_query="hello world",
            limit=20,
            filter=fexpr,
        )
        body = OpenSearchUtils.build_hybrid_query(req)

        assert body["size"] == 20
        assert "hybrid" in body["query"]
        assert len(body["query"]["hybrid"]["queries"]) == 2
        # Filter embedded in each leg, not post_filter
        assert "post_filter" not in body

    def test_dense_only(self):
        req = HybridSearchRequest(
            dense_query=[0.1, 0.2, 0.3],
            limit=10,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        # Single query — either a knn or wrapped knn in bool
        query = body["query"]
        assert "knn" in query or ("bool" in query and "must" in query["bool"])
        assert body["size"] == 10

    def test_text_only(self):
        req = HybridSearchRequest(
            text_query="hello",
            limit=10,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        # Should have a match in the query (possibly wrapped in bool)
        import json
        body_str = json.dumps(body)
        assert "match" in body_str
        assert "hello" in body_str

    def test_no_queries(self):
        req = HybridSearchRequest(limit=10)
        body = OpenSearchUtils.build_hybrid_query(req)
        assert body["query"] == {"match_all": {}}

    def test_no_filter(self):
        req = HybridSearchRequest(
            dense_query=[0.1],
            text_query="hello",
            limit=5,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        assert "post_filter" not in body

    def test_empty_filter(self):
        req = HybridSearchRequest(
            dense_query=[0.1],
            limit=5,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        assert "post_filter" not in body

    def test_sparse_query_without_text_skips_bm25(self):
        """A sparse_query with no text_query should not add a BM25 leg."""
        req = HybridSearchRequest(
            dense_query=[0.1, 0.2],
            sparse_query=SparseVector(indices=[0, 1], values=[1.0, 0.5]),
            limit=10,
        )
        body = OpenSearchUtils.build_hybrid_query(req)
        import json
        body_str = json.dumps(body)
        # No BM25 leg
        assert "match" not in body_str

    def test_source_excludes_dense_embedding(self):
        req = HybridSearchRequest(dense_query=[0.1], limit=5)
        body = OpenSearchUtils.build_hybrid_query(req)
        assert body["_source"]["exclude"] == ["dense_embedding"]


# ---------------------------------------------------------------------------
# OpenSearchService.filter_collection (returns FilterExpression)
# ---------------------------------------------------------------------------

@requires_opensearchpy
class TestFilterCollection:

    def _make_service(self):
        service = OpenSearchService.__new__(OpenSearchService)
        service.client = MagicMock()
        service.config_service = MagicMock()
        return service

    @pytest.mark.asyncio
    async def test_raises_when_client_not_connected(self):
        service = OpenSearchService.__new__(OpenSearchService)
        service.client = None
        service.config_service = MagicMock()
        # filter_collection should still return a FilterExpression even without client
        # (it doesn't require client connection)
        result = await service.filter_collection(must={"orgId": "123"})
        from app.services.vector_db.models import FilterExpression
        assert isinstance(result, FilterExpression)

    @pytest.mark.asyncio
    async def test_empty_filters_returns_empty_filter_expression(self):
        service = self._make_service()
        result = await service.filter_collection()
        assert isinstance(result, FilterExpression)
        assert result.is_empty()

    @pytest.mark.asyncio
    async def test_default_mode_is_must(self):
        service = self._make_service()
        result = await service.filter_collection(orgId="org-1", status="active")
        assert len(result.must) == 2

    @pytest.mark.asyncio
    async def test_explicit_must_dict(self):
        service = self._make_service()
        result = await service.filter_collection(must={"orgId": "123"})
        assert len(result.must) == 1
        assert result.must[0].key == "metadata.orgId"

    @pytest.mark.asyncio
    async def test_should_mode_with_kwargs(self):
        service = self._make_service()
        result = await service.filter_collection(
            filter_mode=FilterMode.SHOULD,
            department="IT",
            role="admin",
        )
        assert len(result.should) == 2

    @pytest.mark.asyncio
    async def test_must_not_mode_with_kwargs(self):
        service = self._make_service()
        result = await service.filter_collection(
            filter_mode=FilterMode.MUST_NOT,
            status="deleted",
        )
        assert len(result.must_not) == 1

    @pytest.mark.asyncio
    async def test_string_mode_conversion(self):
        service = self._make_service()
        result = await service.filter_collection(
            filter_mode="should", department="IT"
        )
        assert len(result.should) == 1

    @pytest.mark.asyncio
    async def test_invalid_string_mode(self):
        service = self._make_service()
        with pytest.raises(ValueError, match="Invalid mode"):
            await service.filter_collection(
                filter_mode="invalid_mode", field="value"
            )

    @pytest.mark.asyncio
    async def test_combined_must_should_must_not(self):
        service = self._make_service()
        result = await service.filter_collection(
            must={"orgId": "123", "active": True},
            should={"roles": ["admin", "user"]},
            must_not={"banned": True},
        )
        assert len(result.must) == 2
        assert len(result.should) == 1
        assert len(result.must_not) == 1

    @pytest.mark.asyncio
    async def test_list_value_in_must(self):
        service = self._make_service()
        result = await service.filter_collection(
            must={"roles": ["admin", "user"]},
        )
        assert len(result.must) == 1
        assert result.must[0].values == ["admin", "user"]

    @pytest.mark.asyncio
    async def test_min_should_match_passed_through(self):
        service = self._make_service()
        result = await service.filter_collection(
            should={"department": "IT"},
            min_should_match=1,
        )
        assert result.min_should_match == 1


# ---------------------------------------------------------------------------
# Value lists longer than index.max_terms_count
# ---------------------------------------------------------------------------

def _vrids(n: int) -> list[str]:
    return [f"vr-{i}" for i in range(n)]


def _chunks(clause: dict) -> list[list[str]]:
    assert clause["bool"]["minimum_should_match"] == 1 and set(clause["bool"]) == {"should", "minimum_should_match"}
    return [c["terms"]["metadata.virtualRecordId"] for c in clause["bool"]["should"]]


class TestLongTermsLists:

    def test_constants(self) -> None:
        assert (DEFAULT_MAX_TERMS_COUNT, MAX_FILTER_TERMS) == (65_536, 200_000)

    def test_a_list_at_the_limit_is_one_terms_query(self) -> None:
        values = _vrids(65_536)
        clause = OpenSearchUtils._field_condition_to_clause(FieldCondition(key="metadata.virtualRecordId", values=values))
        assert clause == {"terms": {"metadata.virtualRecordId": values}}

    def test_one_value_over_the_limit_splits_into_two_ored_chunks(self) -> None:
        values = _vrids(65_537)
        chunks = _chunks(OpenSearchUtils._field_condition_to_clause(FieldCondition(key="metadata.virtualRecordId", values=values)))
        assert [len(c) for c in chunks] == [65_536, 1]
        assert [v for c in chunks for v in c] == values

    def test_chunks_follow_the_index_limit(self) -> None:
        values = _vrids(7)
        chunks = _chunks(OpenSearchUtils._field_condition_to_clause(FieldCondition(key="metadata.virtualRecordId", values=values), 3))
        assert chunks == [values[0:3], values[3:6], values[6:7]]

    def test_in_must_not_the_chunks_sit_under_the_negation(self) -> None:
        values = _vrids(70_000)
        query = OpenSearchUtils.filter_expression_to_bool_query(FilterExpression(
            must=[FieldCondition(key="metadata.orgId", value="o1")],
            must_not=[FieldCondition(key="metadata.virtualRecordId", values=values)],
        ))
        (negated,) = query["bool"]["must_not"]
        assert [len(c) for c in _chunks(negated)] == [65_536, 4_464]

    def test_the_dense_and_lexical_legs_both_carry_the_chunks(self) -> None:
        values = _vrids(100_000)
        body = OpenSearchUtils.build_hybrid_query(HybridSearchRequest(
            dense_query=[0.1], text_query="x", limit=5,
            filter=FilterExpression(must=[FieldCondition(key="metadata.virtualRecordId", values=values)]),
        ), max_terms=40_000)
        lexical, knn = body["query"]["hybrid"]["queries"]
        for flt in (lexical["bool"]["filter"][0], knn["knn"]["dense_embedding"]["filter"]):
            assert [len(c) for c in _chunks(flt["bool"]["must"][0])] == [40_000, 40_000, 20_000]

    def test_the_cap_is_allowed(self) -> None:
        clause = OpenSearchUtils._field_condition_to_clause(FieldCondition(key="metadata.virtualRecordId", values=_vrids(MAX_FILTER_TERMS)))
        assert sum(len(c) for c in _chunks(clause)) == MAX_FILTER_TERMS

    @pytest.mark.parametrize("where", ["must", "must_not", "should"])
    def test_over_the_cap_raises_and_never_truncates(self, where) -> None:
        cond = FieldCondition(key="metadata.virtualRecordId", values=_vrids(MAX_FILTER_TERMS + 1))
        with pytest.raises(FilterTooLarge) as caught:
            OpenSearchUtils.filter_expression_to_bool_query(FilterExpression(**{where: [cond]}))
        assert (caught.value.count, caught.value.cap, caught.value.store) == (MAX_FILTER_TERMS + 1, MAX_FILTER_TERMS, "OpenSearch")
        assert isinstance(caught.value, ValueError)

    def test_a_values_count_condition_with_a_long_list_is_chunked_too(self) -> None:
        clause = OpenSearchUtils._field_condition_to_clause(
            FieldCondition(key="metadata.virtualRecordId", values=_vrids(65_537), values_count_lte=1)
        )
        assert [len(c) for c in _chunks(clause["bool"]["must"][0])] == [65_536, 1]


@requires_opensearchpy
class TestIndexMaxTermsCount:

    def _service(self, settings: object) -> tuple:
        from unittest.mock import AsyncMock

        service = OpenSearchService.__new__(OpenSearchService)
        client = AsyncMock()
        client.indices.get_settings = (
            AsyncMock(side_effect=settings) if isinstance(settings, Exception) else AsyncMock(return_value=settings)
        )
        client.search = AsyncMock(return_value={"hits": {"hits": []}})
        service.client = client
        service._cfg = None
        service._assert_connected = AsyncMock()
        service._rescore_space = AsyncMock(return_value=None)
        return service, client

    @staticmethod
    def _request(n: int) -> HybridSearchRequest:
        return HybridSearchRequest(
            text_query="x", limit=5,
            filter=FilterExpression(must=[FieldCondition(key="metadata.virtualRecordId", values=_vrids(n))]),
        )

    @pytest.mark.asyncio
    async def test_the_index_setting_sizes_the_chunks_and_is_read_once(self) -> None:
        service, client = self._service({"idx-v1": {"settings": {"index.max_terms_count": "4"}}})
        for _ in range(3):
            await service.query_nearest_points("idx", [self._request(10)])
        assert client.indices.get_settings.await_count == 1
        assert client.indices.get_settings.await_args.kwargs["name"] == "index.max_terms_count"
        flt = client.search.await_args.kwargs["body"]["query"]["bool"]["filter"][0]
        assert [len(c) for c in _chunks(flt["bool"]["must"][0])] == [4, 4, 2]

    @pytest.mark.asyncio
    async def test_the_cluster_default_is_read_when_the_index_sets_none(self) -> None:
        service, _ = self._service({"idx": {"settings": {}, "defaults": {"index.max_terms_count": "9"}}})
        assert await service._max_terms_count("idx") == 9

    @pytest.mark.asyncio
    async def test_an_unreadable_setting_assumes_the_default_once(self, caplog) -> None:
        import logging

        from tests.support.log_capture import failure_line

        service, client = self._service(ConnectionError("node-7.internal:9200 refused"))
        with caplog.at_level(logging.DEBUG, logger="opensearch_service"):
            assert await service._max_terms_count("idx") == DEFAULT_MAX_TERMS_COUNT
            assert await service._max_terms_count("idx") == DEFAULT_MAX_TERMS_COUNT
        assert client.indices.get_settings.await_count == 1
        failure_line(caplog.records, "vector_db.opensearch.max_terms_count_unread", "unavailable", logging.WARNING, "node-7")

    @pytest.mark.asyncio
    async def test_over_the_cap_nothing_is_sent(self) -> None:
        service, client = self._service({"idx": {"settings": {}}})
        with pytest.raises(FilterTooLarge):
            await service.query_nearest_points("idx", [self._request(MAX_FILTER_TERMS + 1)])
        client.search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_read_is_tried_again_after_a_short_window(self, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        from app.services.vector_db.opensearch import opensearch as os_module

        service, client = self._service(ConnectionError("down"))
        assert await service._max_terms_count("idx") == DEFAULT_MAX_TERMS_COUNT
        client.indices.get_settings = AsyncMock(return_value={"idx": {"settings": {"index.max_terms_count": "1000"}}})
        assert await service._max_terms_count("idx") == DEFAULT_MAX_TERMS_COUNT  # inside the window: not asked again
        now = os_module.time.monotonic()
        monkeypatch.setattr(os_module.time, "monotonic", lambda: now + os_module._MAX_TERMS_RETRY_SECONDS + 1)
        assert await service._max_terms_count("idx") == 1000
        assert client.indices.get_settings.await_count == 1

    @pytest.mark.asyncio
    async def test_a_read_limit_is_read_again_after_a_while(self, monkeypatch) -> None:
        """An operator can lower the setting, or point the alias at an index with a lower one, without the process knowing."""
        from unittest.mock import AsyncMock

        from app.services.vector_db.opensearch import opensearch as os_module

        service, client = self._service({"idx-v1": {"settings": {"index.max_terms_count": "70000"}}})
        assert await service._max_terms_count("idx") == 70000
        client.indices.get_settings = AsyncMock(return_value={
            "idx-v1": {"settings": {"index.max_terms_count": "70000"}},
            "idx-v2": {"settings": {"index.max_terms_count": "5000"}},
        })
        assert await service._max_terms_count("idx") == 70000  # inside the window: not asked again
        now = os_module.time.monotonic()
        monkeypatch.setattr(os_module.time, "monotonic", lambda: now + os_module._MAX_TERMS_REREAD_SECONDS + 1)
        assert await service._max_terms_count("idx") == 5000

    @pytest.mark.asyncio
    async def test_a_failed_reread_keeps_the_limit_already_read(self, monkeypatch) -> None:
        """The default is larger than a lowered limit: falling back to it would send chunks the index refuses."""
        from unittest.mock import AsyncMock

        from app.services.vector_db.opensearch import opensearch as os_module

        service, client = self._service({"idx": {"settings": {"index.max_terms_count": "5000"}}})
        assert await service._max_terms_count("idx") == 5000
        client.indices.get_settings = AsyncMock(side_effect=ConnectionError("down"))
        now = os_module.time.monotonic()
        monkeypatch.setattr(os_module.time, "monotonic", lambda: now + os_module._MAX_TERMS_REREAD_SECONDS + 1)
        assert await service._max_terms_count("idx") == 5000
        assert await service._max_terms_count("idx") == 5000  # inside the retry window: not asked again
        assert client.indices.get_settings.await_count == 1
        client.indices.get_settings = AsyncMock(side_effect=ConnectionError("still down"))
        monkeypatch.setattr(
            os_module.time, "monotonic",
            lambda: now + os_module._MAX_TERMS_REREAD_SECONDS + os_module._MAX_TERMS_RETRY_SECONDS + 2,
        )
        assert await service._max_terms_count("idx") == 5000  # a second failure still keeps it
        assert client.indices.get_settings.await_count == 1

    @pytest.mark.asyncio
    async def test_a_read_that_finishes_after_the_index_changed_is_made_again(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock

        service, client = self._service({})
        started, release = asyncio.Event(), asyncio.Event()
        replies = iter([
            {"idx": {"settings": {"index.max_terms_count": "70000"}}},  # the index that is replaced while this read is out
            {"idx": {"settings": {"index.max_terms_count": "5000"}}},
        ])

        async def read(**_: object) -> dict:
            if not started.is_set():
                started.set()
                await release.wait()
            return next(replies)

        client.indices.get_settings = AsyncMock(side_effect=read)
        reading = asyncio.create_task(service._max_terms_count("idx"))
        await started.wait()
        service._forget_scope_mapping("idx")  # the index is deleted and created again while the read is out
        release.set()
        assert await reading == 5000
        assert await service._max_terms_count("idx") == 5000
        assert client.indices.get_settings.await_count == 2

    @pytest.mark.asyncio
    async def test_a_read_made_while_the_index_is_deleted_is_not_kept(self) -> None:
        from unittest.mock import AsyncMock

        service, client = self._service({"idx": {"settings": {"index.max_terms_count": "70000"}}})
        client.indices.exists = AsyncMock(return_value=True)

        async def delete(**_: object) -> None:
            await service._max_terms_count("idx")  # a search reads the old index's limit while the delete is out

        client.indices.delete = AsyncMock(side_effect=delete)
        await service.delete_collection("idx")
        client.indices.get_settings = AsyncMock(return_value={"idx": {"settings": {"index.max_terms_count": "5000"}}})
        assert await service._max_terms_count("idx") == 5000

    @pytest.mark.asyncio
    async def test_a_failed_reread_does_not_replace_a_newer_limit(self, monkeypatch) -> None:
        import asyncio
        from unittest.mock import AsyncMock

        from app.services.vector_db.opensearch import opensearch as os_module

        service, client = self._service({"idx": {"settings": {"index.max_terms_count": "70000"}}})
        assert await service._max_terms_count("idx") == 70000
        now = os_module.time.monotonic()
        monkeypatch.setattr(os_module.time, "monotonic", lambda: now + os_module._MAX_TERMS_REREAD_SECONDS + 1)
        started, release = asyncio.Event(), asyncio.Event()

        async def read(**_: object) -> dict:
            if not started.is_set():
                started.set()
                await release.wait()
                raise ConnectionError("down")
            return {"idx": {"settings": {"index.max_terms_count": "5000"}}}

        client.indices.get_settings = AsyncMock(side_effect=read)
        failing = asyncio.create_task(service._max_terms_count("idx"))
        await started.wait()
        assert await service._max_terms_count("idx") == 5000  # a second lookup reads the lowered limit first
        release.set()
        assert await failing == 5000
        assert await service._max_terms_count("idx") == 5000

    @pytest.mark.asyncio
    async def test_a_deleted_index_forgets_its_limit(self) -> None:
        from unittest.mock import AsyncMock

        service, client = self._service({"idx": {"settings": {}}})
        assert await service._max_terms_count("idx") == DEFAULT_MAX_TERMS_COUNT
        client.indices.exists = AsyncMock(return_value=True)
        await service.delete_collection("idx")
        client.indices.get_settings = AsyncMock(return_value={"idx": {"settings": {"index.max_terms_count": "5000"}}})
        assert await service._max_terms_count("idx") == 5000

    @pytest.mark.asyncio
    async def test_an_index_not_created_yet_uses_the_default_without_a_warning(self, caplog) -> None:
        import logging

        from opensearchpy.exceptions import NotFoundError

        service, _ = self._service(NotFoundError(404, "index_not_found_exception", {}))
        with caplog.at_level(logging.DEBUG, logger="opensearch_service"):
            assert await service._max_terms_count("idx") == DEFAULT_MAX_TERMS_COUNT
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    @pytest.mark.asyncio
    async def test_an_alias_over_several_indices_takes_the_smallest_limit(self) -> None:
        service, _ = self._service({
            "idx-v1": {"settings": {"index.max_terms_count": "70000"}},
            "idx-v2": {"settings": {}, "defaults": {"index.max_terms_count": "65536"}},
            "idx-v3": {"settings": {"index.max_terms_count": "5000"}},
        })
        assert await service._max_terms_count("idx") == 5000
