"""Unit tests for app.api.routes.search module."""

import asyncio
import json
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from langchain_core.runnables import RunnableLambda
from pydantic import ValidationError

# The route module only loads cleanly once app.edition_config is imported first.
import app.edition_config  # noqa: F401
from app.agents.actions.knowledge_graph.ops.outside_dates import (
    DATE_FILTER_SAFETY_NET_ENV_VAR,
)
from app.api.routes.search import (
    SearchQuery,
    SearchRequest,
    SimilarDocumentQuery,
    get_config_service,
    get_graph_provider,
    get_retrieval_service,
    health_check,
    search,
)
from app.utils.user_messages import action_failed
from tests.support.ai_mode_config import cloud_mode


@pytest.fixture(autouse=True)
def _one_search_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    # These read the one search a request runs; the search without dates that
    # runs beside a dated one is tested in test_search_outside_dates.py.
    monkeypatch.setenv(DATE_FILTER_SAFETY_NET_ENV_VAR, "false")


@pytest.fixture(autouse=True)
def _no_lookup_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    # The lookup of records found by name has its own tests
    # (test_search_unindexed_matches.py); here it must not add to the request's logs.
    monkeypatch.setattr("app.api.routes.search._unindexed_matches", AsyncMock(return_value=[]))


# ---------------------------------------------------------------------------
# Pydantic model validation tests
# ---------------------------------------------------------------------------
def _retrieval_with_llm() -> MagicMock:
    """A retrieval service whose LLM is found both ways an LLM resolver may look:
    by reading `.llm` or by awaiting `get_llm_instance()`. The awaited path reads
    `.llm` when called, so a test that swaps `.llm` later is seen either way."""
    retrieval = MagicMock()
    retrieval.llm = MagicMock()
    retrieval.get_llm_instance = AsyncMock(side_effect=lambda *_a, **_k: retrieval.llm)
    return retrieval


class TestSearchQueryModel:
    """Tests for SearchQuery pydantic model."""

    def test_valid_query_minimal(self):
        sq = SearchQuery(query="hello world")
        assert sq.query == "hello world"
        assert sq.limit == 10
        assert sq.filters == {}

    def test_valid_query_with_all_fields(self):
        sq = SearchQuery(
            query="test",
            limit=10,
            filters={"kb": ["kb1", "kb2"]},
        )
        assert sq.query == "test"
        assert sq.limit == 10
        assert sq.filters == {"kb": ["kb1", "kb2"]}

    def test_limit_none_uses_default(self):
        sq = SearchQuery(query="q", limit=None)
        assert sq.limit is None

    @pytest.mark.parametrize("limit", [0, 101])
    def test_limit_out_of_range_raises(self, limit) -> None:
        with pytest.raises(ValidationError):
            SearchQuery(query="q", limit=limit)

    def test_filters_none(self):
        sq = SearchQuery(query="q", filters=None)
        assert sq.filters is None

    def test_missing_query_raises(self):
        with pytest.raises(ValidationError):
            SearchQuery()

    def test_empty_query_allowed(self):
        sq = SearchQuery(query="")
        assert sq.query == ""


class TestSimilarDocumentQueryModel:
    """Tests for SimilarDocumentQuery pydantic model."""

    def test_valid_minimal(self):
        sdq = SimilarDocumentQuery(document_id="doc123")
        assert sdq.document_id == "doc123"
        assert sdq.limit == 5
        assert sdq.filters is None

    def test_all_fields(self):
        sdq = SimilarDocumentQuery(
            document_id="doc1", limit=20, filters={"type": ["pdf"]}
        )
        assert sdq.limit == 20
        assert sdq.filters == {"type": ["pdf"]}

    def test_missing_document_id_raises(self):
        with pytest.raises(ValidationError):
            SimilarDocumentQuery()


class TestSearchRequestModel:
    """Tests for SearchRequest pydantic model."""

    def test_valid(self):
        sr = SearchRequest(
            query="test", topK=10, filtersV1=[{"source": ["google"]}]
        )
        assert sr.query == "test"
        assert sr.topK == 10
        assert sr.filtersV1 == [{"source": ["google"]}]

    def test_default_topK(self):
        sr = SearchRequest(query="q", filtersV1=[])
        assert sr.topK == 20

    def test_missing_required_fields(self):
        with pytest.raises(ValidationError):
            SearchRequest(query="q")  # missing filtersV1

        with pytest.raises(ValidationError):
            SearchRequest(filtersV1=[])  # missing query


# ---------------------------------------------------------------------------
# Dependency provider tests
# ---------------------------------------------------------------------------
class TestDependencyProviders:
    """Tests for dependency injection helper functions."""

    @pytest.mark.asyncio
    async def test_get_retrieval_service(self):
        mock_retrieval = MagicMock()
        mock_container = MagicMock()
        mock_container.retrieval_service = AsyncMock(return_value=mock_retrieval)

        mock_request = MagicMock()
        mock_request.app.container = mock_container

        result = await get_retrieval_service(mock_request)
        assert result is mock_retrieval

    @pytest.mark.asyncio
    async def test_get_graph_provider(self):
        mock_graph = MagicMock()
        mock_container = MagicMock()
        mock_container.graph_provider = AsyncMock(return_value=mock_graph)

        mock_request = MagicMock()
        mock_request.app.container = mock_container

        result = await get_graph_provider(mock_request)
        assert result is mock_graph

    @pytest.mark.asyncio
    async def test_get_config_service(self):
        mock_config = MagicMock()
        mock_container = MagicMock()
        mock_container.config_service.return_value = mock_config

        mock_request = MagicMock()
        mock_request.app.container = mock_container

        result = await get_config_service(mock_request)
        assert result is mock_config


# ---------------------------------------------------------------------------
# Health check endpoint test
# ---------------------------------------------------------------------------
class TestHealthCheck:
    """Tests for the /health endpoint."""

    @pytest.mark.asyncio
    async def test_health_check_returns_healthy(self):
        result = await health_check()
        assert result == {"status": "healthy"}


# ---------------------------------------------------------------------------
# Search endpoint tests
# ---------------------------------------------------------------------------
class TestSearchEndpoint:
    """Tests for the POST /search endpoint."""

    def _build_request(self, user_id="user1", org_id="org1"):
        """Create a mock request with user state and container."""
        mock_request = MagicMock()
        mock_request.state.user = {"userId": user_id, "orgId": org_id}

        mock_logger = MagicMock()
        mock_container = MagicMock()
        mock_container.logger.return_value = mock_logger
        mock_request.app.container = mock_container
        return mock_request

    def _make_chain(self, return_value):
        """Create a mock chain whose .ainvoke() returns the given value."""
        chain = MagicMock()
        chain.ainvoke = AsyncMock(return_value=return_value)
        return chain

    @pytest.mark.asyncio
    async def test_search_no_kb_filters(self):
        """Search without KB filtering should skip KB access validation."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )

        mock_graph = MagicMock()
        body = SearchQuery(query="hello", filters={})

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("rewritten hello"),
                self._make_chain("expanded hello"),
            )

            response = await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        assert isinstance(response, JSONResponse)
        assert response.status_code == 200
        mock_graph.validate_user_kb_access.assert_not_called()

    @pytest.mark.asyncio
    async def test_search_with_kb_filter_all_accessible(self):
        """Search with KB filter - all KBs accessible."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": ["r1"], "status_code": 200}
        )

        mock_graph = MagicMock()
        mock_graph.validate_user_kb_access = AsyncMock(
            return_value={"accessible": ["kb1", "kb2"], "inaccessible": []}
        )

        body = SearchQuery(query="hello", filters={"kb": ["kb1", "kb2"]})

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("rewritten"),
                self._make_chain("expanded1\nexpanded2"),
            )

            response = await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        assert response.status_code == 200
        # Verify the filter_groups passed to search_with_filters use accessible KBs
        call_kwargs = mock_retrieval.search_with_filters.call_args
        assert call_kwargs.kwargs["filter_groups"]["kb"] == ["kb1", "kb2"]

    @pytest.mark.asyncio
    async def test_search_without_chat_model_searches_query_as_typed(self):
        """No chat model configured: the search runs on the typed query, not a 500."""
        request = self._build_request()

        mock_retrieval = MagicMock()
        mock_retrieval.llm = None
        mock_retrieval.get_llm_instance = AsyncMock(return_value=None)
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )

        with patch("app.api.routes.search.setup_query_transformation") as mock_setup:
            response = await search(
                request=request,
                body=SearchQuery(query="  hello  "),
                retrieval_service=mock_retrieval,
                graph_provider=MagicMock(),
            )

        assert response.status_code == 200
        mock_setup.assert_not_called()
        assert mock_retrieval.search_with_filters.call_args.kwargs["queries"] == ["hello"]

    @pytest.mark.asyncio
    async def test_search_http_exception_keeps_its_status(self):
        """An HTTPException raised inside the route is not re-wrapped as a 500."""
        request = self._build_request()

        with patch(
            "app.api.routes.search.resolve_llm_for_search",
            new_callable=AsyncMock,
            side_effect=HTTPException(status_code=401, detail="Organization context required"),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await search(
                    request=request,
                    body=SearchQuery(query="hello"),
                    retrieval_service=MagicMock(),
                    graph_provider=MagicMock(),
                )

        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == "Organization context required"

    @pytest.mark.asyncio
    async def test_search_llm_none_then_initialised(self):
        """When LLM is initially None but get_llm_instance succeeds."""
        request = self._build_request()
        new_llm = MagicMock()

        mock_retrieval = MagicMock()
        mock_retrieval.llm = None
        mock_retrieval.get_llm_instance = AsyncMock(return_value=new_llm)
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )

        mock_graph = MagicMock()
        body = SearchQuery(query="test")

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("rewritten"),
                self._make_chain("exp"),
            )

            response = await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        assert response.status_code == 200
        mock_setup.assert_called_once_with(new_llm)
        assert mock_retrieval.search_with_filters.call_args.kwargs["queries"] == [
            "test", "rewritten", "exp",
        ]

    @pytest.mark.asyncio
    async def test_search_exception_raises_http_500(self):
        """An unexpected exception becomes a 500 with fixed text; its own text goes to the log."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()

        mock_graph = MagicMock()
        body = SearchQuery(query="test")

        error = RuntimeError("boom")
        with patch(
            "app.api.routes.search.setup_query_transformation",
            side_effect=error,
        ):
            with pytest.raises(HTTPException) as exc_info:
                await search(
                    request=request,
                    body=body,
                    retrieval_service=mock_retrieval,
                    graph_provider=mock_graph,
                )
            assert exc_info.value.status_code == 500
            assert exc_info.value.detail == action_failed("run this search")
            assert "boom" not in exc_info.value.detail
            assert exc_info.value.__cause__ is error
            log_call = request.app.container.logger.return_value.error.call_args
            assert log_call.kwargs["exc_info"] is True
            assert error in log_call.args

    @pytest.mark.asyncio
    async def test_search_query_transformation_deduplicates(self):
        """Expanded queries already in rewritten are not duplicated."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )
        mock_graph = MagicMock()
        body = SearchQuery(query="test")

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            # rewritten and first expanded are same
            mock_setup.return_value = (
                self._make_chain("same query"),
                self._make_chain("same query\ndifferent query"),
            )

            await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        call_kwargs = mock_retrieval.search_with_filters.call_args
        queries = call_kwargs.kwargs["queries"]
        assert queries == ["test", "same query", "different query"]

    @pytest.mark.asyncio
    async def test_search_empty_rewritten_query(self):
        """A blank rewrite adds nothing; the typed query and the expansions are searched."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )
        mock_graph = MagicMock()
        body = SearchQuery(query="test")

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("   "),
                self._make_chain("q1\nq2"),
            )

            await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        call_kwargs = mock_retrieval.search_with_filters.call_args
        queries = call_kwargs.kwargs["queries"]
        assert queries == ["test", "q1", "q2"]

    @pytest.mark.asyncio
    async def test_search_custom_status_code_from_results(self):
        """The status code from search results is forwarded in the response."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 206}
        )
        mock_graph = MagicMock()
        body = SearchQuery(query="test")

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("r"),
                self._make_chain("e"),
            )

            response = await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        assert response.status_code == 206

    @pytest.mark.asyncio
    async def test_search_default_status_code_when_missing(self):
        """When results lack status_code, default to 500."""
        request = self._build_request()

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": []}
        )
        mock_graph = MagicMock()
        body = SearchQuery(query="test")

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("r"),
                self._make_chain("e"),
            )

            response = await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        assert response.status_code == 500

    @pytest.mark.asyncio
    async def test_search_passes_correct_params_to_retrieval(self):
        """Verify org_id, user_id, limit, knowledge_search are forwarded."""
        request = self._build_request(user_id="u42", org_id="o99")

        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )
        mock_graph = MagicMock()
        body = SearchQuery(query="q", limit=7, filters={"records": ["file"]})

        with patch(
            "app.api.routes.search.setup_query_transformation"
        ) as mock_setup:
            mock_setup.return_value = (
                self._make_chain("r"),
                self._make_chain("e"),
            )

            await search(
                request=request,
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=mock_graph,
            )

        call_kwargs = mock_retrieval.search_with_filters.call_args.kwargs
        assert call_kwargs["org_id"] == "o99"
        assert call_kwargs["user_id"] == "u42"
        assert call_kwargs["limit"] == 7
        assert call_kwargs["knowledge_search"] is True
        assert call_kwargs["filter_groups"] == {"records": ["file"]}
        assert call_kwargs["time_range"] is None

    async def _search_with(self, body: SearchQuery) -> MagicMock:
        mock_retrieval = _retrieval_with_llm()
        mock_retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 200}
        )
        with patch("app.api.routes.search.setup_query_transformation") as mock_setup:
            mock_setup.return_value = (self._make_chain("r"), self._make_chain("e"))
            await search(
                request=self._build_request(),
                body=body,
                retrieval_service=mock_retrieval,
                graph_provider=MagicMock(),
            )
        return mock_retrieval

    @pytest.mark.asyncio
    async def test_date_bounds_reach_the_retrieval_service(self) -> None:
        """The retrieval service already filters by date; the route used to drop it."""
        body = SearchQuery(
            query="q", modifiedAfter="2026-09-01", modifiedBefore="2026-09-30T12:00:00Z",
            createdAfter="2026-01-01", timeline="off",
        )

        retrieval = await self._search_with(body)

        assert retrieval.search_with_filters.call_args.kwargs["time_range"] == {
            "source_updated_after_ms": 1788220800000,  # 2026-09-01T00:00:00Z
            "source_updated_before_ms": 1790769600000,  # 2026-09-30T12:00:00Z
            "source_created_after_ms": 1767225600000,  # 2026-01-01T00:00:00Z
        }

    @pytest.mark.asyncio
    async def test_a_date_only_upper_bound_takes_in_the_whole_day(self) -> None:
        retrieval = await self._search_with(SearchQuery(query="q", createdBefore="2026-03-31"))

        assert retrieval.search_with_filters.call_args.kwargs["time_range"] == {
            "source_created_before_ms": 1775001599999,  # 2026-03-31T23:59:59.999Z
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("field", "value", "said"), [
        ("modifiedAfter", "last week", "modifiedAfter: 'last week' is not a valid ISO 8601 date"),
        ("createdBefore", "2026-01-15T08:00:00", "createdBefore: '2026-01-15T08:00:00' has no timezone"),
        ("modifiedAfter", "2999-01-01", "modifiedAfter cannot be in the future"),
    ])
    async def test_a_bad_date_is_a_400_that_names_the_request_field(
        self, field: str, value: str, said: str
    ) -> None:
        retrieval = MagicMock()
        retrieval.search_with_filters = AsyncMock()

        with pytest.raises(HTTPException) as caught:
            await search(
                request=self._build_request(),
                body=SearchQuery(query="q", **{field: value}),
                retrieval_service=retrieval,
                graph_provider=MagicMock(),
            )

        assert caught.value.status_code == 400
        assert said in caught.value.detail
        assert "invalid_call" not in caught.value.detail
        retrieval.search_with_filters.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_rejected_value_is_quoted_as_sent(self) -> None:
        """Only the parser's label is renamed, never the caller's own text."""
        with pytest.raises(HTTPException) as caught:
            await self._search_with(SearchQuery(query="q", modifiedAfter="modified_after"))

        assert caught.value.status_code == 400
        assert caught.value.detail.startswith(
            "modifiedAfter: 'modified_after' is not a valid ISO 8601 date"
        )

    @pytest.mark.asyncio
    async def test_an_inverted_range_is_a_400(self) -> None:
        with pytest.raises(HTTPException) as caught:
            await self._search_with(
                SearchQuery(query="q", modifiedAfter="2026-09-30", modifiedBefore="2026-09-01")
            )

        assert caught.value.status_code == 400
        assert caught.value.detail == (
            "modifiedAfter must be on or before modifiedBefore — got an inverted range."
        )


class TestSearchEditionSeam:
    """Search resolves its LLM through ``app.edition_config``, the seam an edition replaces."""

    def test_search_uses_the_edition_resolver(self) -> None:
        import app.api.routes.search as search_route
        import app.edition_config as edition_config

        assert search_route.resolve_llm_for_search is edition_config.resolve_llm_for_search


# ---------------------------------------------------------------------------
# Query rewrite/expansion failures must not cost the search
# ---------------------------------------------------------------------------
QUERY_TEXT = "quarterly revenue forecast"
FILTER_MESSAGE = (
    "Invalid prompt: we've limited access to this content for safety reasons."
)


def _content_filter_error() -> openai.BadRequestError:
    """What Azure OpenAI raises when its content filter rejects a prompt."""
    response = httpx.Response(
        400, request=httpx.Request("POST", "https://example.invalid/chat/completions")
    )
    return openai.BadRequestError(
        f"Error code: 400 - {FILTER_MESSAGE} Prompt: {QUERY_TEXT}",
        response=response,
        body={"error": {"code": "invalid_prompt", "message": FILTER_MESSAGE}},
    )


def _hits(n_records: int, per_record: int) -> dict:
    """A retrieval response of ``n_records * per_record`` passages, best first."""
    hits = [
        {"content": f"r{r}p{p}", "score": 1.0 - (r * per_record + p) / 1000,
         "metadata": {"recordId": f"rec{r}"}}
        for r in range(n_records) for p in range(per_record)
    ]
    return {
        "searchResults": hits,
        "records": [{"_key": f"rec{r}"} for r in range(n_records)],
        "virtual_to_record_map": {f"v{r}": {"_key": f"rec{r}"} for r in range(n_records)},
        "status_code": 200,
    }


class TestSearchHonoursLimit:
    """`limit` caps `searchResults` however many queries and expansions ran."""

    async def _run(self, body: SearchQuery, response: dict) -> dict:
        request = MagicMock()
        request.state.user = {"userId": "u", "orgId": "o"}
        request.app.container.logger.return_value = MagicMock()
        retrieval = _retrieval_with_llm()
        retrieval.search_with_filters = AsyncMock(return_value=response)
        chain = lambda v: MagicMock(ainvoke=AsyncMock(return_value=v))  # noqa: E731
        with patch("app.api.routes.search.setup_query_transformation") as setup:
            # The typed query, the rewrite and three expansions: five queries, each adding hits.
            setup.return_value = (chain("rewritten"), chain("e1\ne2\ne3"))
            res = await search(request=request, body=body, retrieval_service=retrieval, graph_provider=MagicMock())
        assert len(retrieval.search_with_filters.call_args.kwargs["queries"]) == 5
        return json.loads(res.body)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [1, 10, 50])
    async def test_response_never_exceeds_limit(self, limit) -> None:
        out = await self._run(SearchQuery(query="q", limit=limit), _hits(40, 3))
        assert len(out["searchResults"]) == min(limit, 120)
        kept = {h["metadata"]["recordId"] for h in out["searchResults"]}
        assert {r["_key"] for r in out["records"]} == kept
        assert {r["_key"] for r in out["virtual_to_record_map"].values()} == kept

    @pytest.mark.asyncio
    async def test_default_limit_applies_when_omitted(self) -> None:
        out = await self._run(SearchQuery(query="q"), _hits(40, 3))
        assert len(out["searchResults"]) == 10

    @pytest.mark.asyncio
    async def test_ranking_is_kept_and_cut_passages_are_counted(self) -> None:
        out = await self._run(SearchQuery(query="q", limit=2), _hits(1, 5))
        assert [h["content"] for h in out["searchResults"]] == ["r0p0", "r0p1"]
        assert out["omittedPassages"] == {"rec0": 3}

    @pytest.mark.asyncio
    async def test_a_cut_inside_a_section_keeps_the_match_before_its_context(self) -> None:
        # One expanded section: equal scores, neighbours listed before the match.
        hits = [
            {"content": f"p{i}", "score": 0.5, "distanceFromMatch": d, "metadata": {"recordId": "rec0"}}
            for i, d in enumerate([2, 1, 0, 1, 2])
        ]
        response = {"searchResults": hits, "records": [{"_key": "rec0"}], "status_code": 200}
        for limit, expected in [(1, ["p2"]), (3, ["p2", "p1", "p3"])]:
            out = await self._run(SearchQuery(query="q", limit=limit), {**response, "searchResults": list(hits)})
            assert [h["content"] for h in out["searchResults"]] == expected

    @pytest.mark.asyncio
    async def test_fewer_hits_than_limit_are_untouched(self) -> None:
        response = _hits(2, 2)
        out = await self._run(SearchQuery(query="q", limit=10), response)
        assert len(out["searchResults"]) == 4 and "omittedPassages" not in out

    @pytest.mark.asyncio
    async def test_a_passage_with_the_typed_code_survives_the_cut(self) -> None:
        # Hybrid scores are ranks within each query, so generic passages that
        # rank well for every rewrite outscore the one keyword match for a code.
        hits = [
            {"content": f"A test note with a search identifier, part {i}.", "score": 0.83,
             "metadata": {"recordId": "note"}}
            for i in range(12)
        ] + [
            {"content": "Final Customer is at 1 Last Rd, code “gravelpont9014.”", "score": 0.59,
             "metadata": {"recordId": "csv"}},
        ]
        response = {
            "searchResults": hits,
            "records": [{"_key": "note"}, {"_key": "csv"}],
            "virtual_to_record_map": {"vn": {"_key": "note"}, "vc": {"_key": "csv"}},
            "status_code": 200,
        }
        out = await self._run(SearchQuery(query="gravelpont9014", limit=10), response)
        kept = [h["metadata"]["recordId"] for h in out["searchResults"]]
        assert len(kept) == 10 and "csv" in kept
        assert kept[-1] == "csv", "the kept passages are still listed best score first"
        assert {r["_key"] for r in out["records"]} == {"note", "csv"}
        assert out["omittedPassages"] == {"note": 3}

    @pytest.mark.asyncio
    async def test_the_typed_text_must_match_whole_words(self) -> None:
        hits = [
            {"content": f"generic {i}", "score": 0.9, "metadata": {"recordId": "a"}} for i in range(3)
        ] + [{"content": "gravelpont90145 is another code", "score": 0.1, "metadata": {"recordId": "b"}}]
        response = {"searchResults": hits, "records": [{"_key": "a"}, {"_key": "b"}], "status_code": 200}
        out = await self._run(SearchQuery(query="gravelpont9014", limit=3), response)
        assert {h["metadata"]["recordId"] for h in out["searchResults"]} == {"a"}

    @pytest.mark.asyncio
    async def test_a_typed_neighbour_does_not_push_out_its_match(self) -> None:
        # One expanded section (shared score); only a neighbour holds the code.
        section = [
            {"content": "neighbour with gravelpont9014", "score": 0.5, "distanceFromMatch": 1,
             "metadata": {"recordId": "s"}},
            {"content": "the matched passage", "score": 0.5, "distanceFromMatch": 0,
             "metadata": {"recordId": "s"}},
        ]
        generic = [{"content": "generic", "score": 0.9, "metadata": {"recordId": "g"}}]
        response = {"searchResults": section + generic, "records": [{"_key": "s"}, {"_key": "g"}], "status_code": 200}
        out = await self._run(SearchQuery(query="gravelpont9014", limit=2), response)
        assert [h["content"] for h in out["searchResults"]] == ["the matched passage", "neighbour with gravelpont9014"]
        out = await self._run(SearchQuery(query="gravelpont9014", limit=1), {**response, "searchResults": section + generic})
        assert [h["content"] for h in out["searchResults"]] == ["the matched passage"]

    @pytest.mark.asyncio
    async def test_only_the_typed_neighbours_own_section_is_promoted(self) -> None:
        # Two tables of one workbook with the same RRF score; only table 2 holds the code.
        def passage(content: str, group: int, distance: int) -> dict:
            return {"content": content, "score": 0.5, "distanceFromMatch": distance,
                    "block_group_index": group, "metadata": {"recordId": "book"}}

        hits = [
            passage("table 1 match", 1, 0),
            passage("table 2 match", 2, 0),
            passage("table 2 row with gravelpont9014", 2, 1),
            {"content": "generic", "score": 0.9, "metadata": {"recordId": "g"}},
        ]
        response = {"searchResults": hits, "records": [{"_key": "book"}, {"_key": "g"}], "status_code": 200}
        out = await self._run(SearchQuery(query="gravelpont9014", limit=2), response)
        assert [h["content"] for h in out["searchResults"]] == ["table 2 match", "table 2 row with gravelpont9014"]


class TestSearchSurvivesQueryTransformationFailure:
    """The query the user typed is searched whether the rewrite and expansion work or fail."""

    RESULTS = {"searchResults": [{"content": "hit"}], "status_code": 200}

    def _build_request(self) -> MagicMock:
        request = MagicMock()
        request.state.user = {"userId": "user1", "orgId": "org1"}
        request.app.container.logger.return_value = MagicMock()
        return request

    def _retrieval(self) -> MagicMock:
        retrieval = _retrieval_with_llm()
        retrieval.search_with_filters = AsyncMock(return_value=dict(self.RESULTS))
        return retrieval

    def _chain(self, *, returns: str | None = None, raises: BaseException | None = None) -> MagicMock:
        chain = MagicMock()
        chain.ainvoke = AsyncMock(return_value=returns, side_effect=raises)
        return chain

    async def _search(self, request: MagicMock, retrieval: MagicMock, rewrite: MagicMock, expansion: MagicMock) -> JSONResponse:
        with patch(
            "app.api.routes.search.setup_query_transformation",
            return_value=(rewrite, expansion),
        ):
            return await search(
                request=request,
                body=SearchQuery(query=QUERY_TEXT),
                retrieval_service=retrieval,
                graph_provider=MagicMock(),
            )

    def _warnings(self, request: MagicMock) -> list[str]:
        logger = request.app.container.logger.return_value
        return [call.args[0] % call.args[1:] for call in logger.warning.call_args_list]

    @pytest.mark.asyncio
    async def test_provider_error_searches_with_the_original_query(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()
        down = ConnectionError("provider unreachable")

        response = await self._search(
            request, retrieval, self._chain(raises=down), self._chain(raises=down)
        )

        assert response.status_code == 200
        assert json.loads(response.body) == self.RESULTS
        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [QUERY_TEXT]

    @pytest.mark.asyncio
    async def test_content_filter_error_searches_with_the_original_query(self) -> None:
        """Through the real chains, with the error the provider's SDK raises."""
        request, retrieval = self._build_request(), self._retrieval()

        async def rejected(_prompt: object) -> None:
            raise _content_filter_error()

        retrieval.llm = RunnableLambda(rejected)

        response = await search(
            request=request,
            body=SearchQuery(query=QUERY_TEXT),
            retrieval_service=retrieval,
            graph_provider=MagicMock(),
        )

        assert response.status_code == 200
        assert json.loads(response.body) == self.RESULTS
        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [QUERY_TEXT]

    @pytest.mark.asyncio
    async def test_failure_is_logged_by_kind_without_any_content(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        await self._search(
            request,
            retrieval,
            self._chain(raises=_content_filter_error()),
            self._chain(returns="other angle"),
        )

        warnings = self._warnings(request)
        assert len(warnings) == 1
        assert "rewrite" in warnings[0]
        assert "BadRequestError" in warnings[0]
        assert "invalid_request" in warnings[0]
        assert QUERY_TEXT not in warnings[0]
        assert "limited access" not in warnings[0]
        logger = request.app.container.logger.return_value
        assert not logger.warning.call_args.kwargs.get("exc_info")
        logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_rewrite_keeps_the_expansions(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        await self._search(
            request,
            retrieval,
            self._chain(raises=TimeoutError()),
            self._chain(returns="angle one\nangle two"),
        )

        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [
            QUERY_TEXT,
            "angle one",
            "angle two",
        ]

    @pytest.mark.asyncio
    async def test_a_rewrite_that_never_answers_does_not_hold_the_search(self) -> None:
        """A stalled LLM call gives up at the route's bound, not at the LLM's own timeout of minutes."""
        request, retrieval = self._build_request(), self._retrieval()
        async def never(_query: str, **_kwargs: object) -> str:
            await asyncio.Event().wait()
            return "unreachable"

        stalled = MagicMock()
        stalled.ainvoke = never

        with patch("app.api.routes.search.QUERY_TRANSFORM_TIMEOUT_SECONDS", 0.05):
            response = await asyncio.wait_for(
                self._search(request, retrieval, stalled, self._chain(returns="angle one")),
                timeout=5,
            )

        assert response.status_code == 200
        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [QUERY_TEXT, "angle one"]
        assert any("rewrite" in w and "TimeoutError" in w for w in self._warnings(request))

    @pytest.mark.asyncio
    async def test_the_tracing_config_reaches_both_transformations(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()
        rewrite, expansion = self._chain(returns="rewritten"), self._chain(returns="angle one")
        tracing = {"callbacks": [MagicMock(name="tracer")]}

        with patch("app.api.routes.search.get_llm_invoke_config", return_value=tracing):
            await self._search(request, retrieval, rewrite, expansion)

        assert rewrite.ainvoke.call_args.kwargs == {"config": tracing}
        assert expansion.ainvoke.call_args.kwargs == {"config": tracing}

    @pytest.mark.asyncio
    async def test_an_expansion_repeated_by_the_model_is_searched_once(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        await self._search(
            request,
            retrieval,
            self._chain(returns="rewritten"),
            self._chain(returns="angle one\nangle one\nangle two"),
        )

        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [
            QUERY_TEXT,
            "rewritten",
            "angle one",
            "angle two",
        ]

    @pytest.mark.asyncio
    async def test_failed_expansion_keeps_the_rewrite(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        await self._search(
            request,
            retrieval,
            self._chain(returns="rewritten"),
            self._chain(raises=TimeoutError()),
        )

        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [QUERY_TEXT, "rewritten"]

    @pytest.mark.asyncio
    async def test_a_rewrite_that_drops_an_identifier_still_searches_it(self) -> None:
        """A code found in one file only must reach the keyword leg as typed."""
        request, retrieval = self._build_request(), self._retrieval()

        with patch(
            "app.api.routes.search.setup_query_transformation",
            return_value=(
                self._chain(returns="Marrow Gale financial workbook details"),
                self._chain(returns="marrow gale spreadsheet\nfinance workbook 2026"),
            ),
        ):
            await search(
                request=request, body=SearchQuery(query="marrowgale4406"),
                retrieval_service=retrieval, graph_provider=MagicMock(),
            )

        assert retrieval.search_with_filters.call_args.kwargs["queries"][0] == "marrowgale4406"

    @pytest.mark.asyncio
    async def test_a_rewrite_identical_to_the_query_is_searched_once(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        await self._search(
            request, retrieval, self._chain(returns=f"  {QUERY_TEXT} "), self._chain(returns="angle one")
        )

        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [QUERY_TEXT, "angle one"]

    @pytest.mark.asyncio
    async def test_blank_output_from_both_steps_searches_with_the_original_query(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        await self._search(
            request, retrieval, self._chain(returns="  "), self._chain(returns="\n")
        )

        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [QUERY_TEXT]

    @pytest.mark.asyncio
    async def test_retrieval_error_still_fails_the_search(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()
        error = RuntimeError("vector store unreachable")
        retrieval.search_with_filters = AsyncMock(side_effect=error)

        with pytest.raises(HTTPException) as exc_info:
            await self._search(
                request, retrieval, self._chain(returns="r"), self._chain(returns="e")
            )

        assert exc_info.value.status_code == 500
        assert exc_info.value.detail == action_failed("run this search")
        assert exc_info.value.__cause__ is error

    @pytest.mark.asyncio
    async def test_retrieval_error_after_a_failed_rewrite_still_fails_the_search(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()
        retrieval.search_with_filters = AsyncMock(
            return_value={"searchResults": [], "status_code": 500}
        )

        response = await self._search(
            request,
            retrieval,
            self._chain(raises=ConnectionError()),
            self._chain(raises=ConnectionError()),
        )

        assert response.status_code == 500

    @pytest.mark.asyncio
    async def test_cancellation_during_the_rewrite_propagates(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()

        with pytest.raises(asyncio.CancelledError):
            await self._search(
                request,
                retrieval,
                self._chain(raises=asyncio.CancelledError()),
                self._chain(returns="e"),
            )

        retrieval.search_with_filters.assert_not_called()
        assert self._warnings(request) == []

    @pytest.mark.asyncio
    async def test_http_exception_from_the_rewrite_keeps_its_status(self) -> None:
        request, retrieval = self._build_request(), self._retrieval()
        denied = HTTPException(status_code=403, detail="Not allowed to use this model")

        with pytest.raises(HTTPException) as exc_info:
            await self._search(
                request, retrieval, self._chain(raises=denied), self._chain(returns="e")
            )

        assert exc_info.value is denied
        retrieval.search_with_filters.assert_not_called()


class TestSearchWithoutQueryRewrite:
    """`rewriteQuery: false` searches the query as sent, with no model call."""

    RESULTS = {"searchResults": [{"content": "hit"}], "status_code": 200}

    def _request(self) -> MagicMock:
        request = MagicMock()
        request.state.user = {"userId": "user1", "orgId": "org1"}
        request.app.container.logger.return_value = MagicMock()
        return request

    def _retrieval(self) -> MagicMock:
        retrieval = MagicMock()
        retrieval.llm = MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value=dict(self.RESULTS))
        return retrieval

    def _chain(self, returns: str) -> MagicMock:
        chain = MagicMock()
        chain.ainvoke = AsyncMock(return_value=returns)
        return chain

    async def _search(
        self, body: SearchQuery, retrieval: MagicMock, request: MagicMock | None = None
    ) -> tuple[JSONResponse, MagicMock, MagicMock]:
        rewrite, expansion = self._chain("rewritten q"), self._chain("variant a\nvariant b")
        # The model comes from the search LLM extension point, whichever resolver it holds.
        with patch(
            "app.api.routes.search.resolve_llm_for_search",
            new=AsyncMock(return_value=retrieval.llm),
        ), patch(
            "app.api.routes.search.setup_query_transformation",
            return_value=(rewrite, expansion),
        ) as setup:
            response = await search(
                request=request or self._request(),
                body=body,
                retrieval_service=retrieval,
                graph_provider=MagicMock(),
            )
        return response, setup, rewrite

    def test_the_rewrite_stays_on_when_the_field_is_left_out(self) -> None:
        assert SearchQuery(query="q").rewriteQuery is True
        assert SearchQuery(query="q", rewriteQuery=False).rewriteQuery is False

    @pytest.mark.asyncio
    async def test_left_out_the_query_is_rewritten_and_expanded_as_before(self) -> None:
        retrieval = self._retrieval()

        response, setup, rewrite = await self._search(SearchQuery(query="q"), retrieval)

        assert response.status_code == 200
        setup.assert_called_once()
        rewrite.ainvoke.assert_awaited_once()
        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [
            "q", "rewritten q", "variant a", "variant b",
        ]

    @pytest.mark.asyncio
    async def test_off_searches_only_the_query_as_sent(self) -> None:
        retrieval = self._retrieval()

        response, setup, rewrite = await self._search(
            SearchQuery(query="  billing retry policy  ", rewriteQuery=False), retrieval
        )

        assert response.status_code == 200
        assert json.loads(response.body) == self.RESULTS
        setup.assert_not_called()
        rewrite.ainvoke.assert_not_called()
        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [
            "billing retry policy",
        ]

    @pytest.mark.asyncio
    async def test_off_needs_no_chat_model(self) -> None:
        """Retrieval needs only the embedding model, so no LLM is looked up."""
        retrieval = self._retrieval()
        retrieval.llm = None
        retrieval.get_llm_instance = AsyncMock(return_value=None)

        response, _, _ = await self._search(SearchQuery(query="q", rewriteQuery=False), retrieval)

        assert response.status_code == 200
        retrieval.get_llm_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_off_keeps_filters_dates_and_limit(self) -> None:
        retrieval = self._retrieval()
        body = SearchQuery(
            query="q", rewriteQuery=False, limit=7,
            filters={"apps": ["c1"], "kb": []}, modifiedAfter="2026-09-01", timeline="off",
        )

        await self._search(body, retrieval)

        kwargs = retrieval.search_with_filters.call_args.kwargs
        assert kwargs["limit"] == 7
        assert kwargs["filter_groups"] == {"apps": ["c1"], "kb": []}
        assert kwargs["time_range"] == {"source_updated_after_ms": 1788220800000}

    @pytest.mark.asyncio
    async def test_the_timing_line_says_whether_the_rewrite_ran(self) -> None:
        request = self._request()

        with patch.dict("os.environ", {"PIPESHUB_CHAT_TIMING": "true"}):
            await self._search(SearchQuery(query="q", rewriteQuery=False), self._retrieval(), request)

        logger = request.app.container.logger.return_value
        lines = [
            call.args[0] % call.args[1:]
            for call in logger.info.call_args_list
            if call.args and str(call.args[0]).startswith("%s total=")
        ]
        assert len(lines) == 1
        assert lines[0].startswith("search total=")
        assert "query_transform=" in lines[0] and "retrieval=" in lines[0]
        assert lines[0].endswith("| rewrite=off queries=1")


class TestSearchLogsNoQueryText:
    @pytest.mark.asyncio
    async def test_rewritten_and_expanded_queries_are_not_logged(self) -> None:
        request = TestSearchEndpoint()._build_request()
        logger = request.app.container.logger.return_value
        retrieval = _retrieval_with_llm()
        retrieval.search_with_filters = AsyncMock(return_value={"searchResults": [], "status_code": 200})
        chain = TestSearchEndpoint()._make_chain

        with patch("app.api.routes.search.setup_query_transformation") as setup:
            setup.return_value = (chain("rewritten nightjar merger"), chain("nightjar terms\nnightjar price"))
            await search(
                request=request, body=SearchQuery(query="nightjar merger", filters={}, timeline="off"),
                retrieval_service=retrieval, graph_provider=MagicMock(),
            )

        assert retrieval.search_with_filters.call_args.kwargs["queries"] == [
            "nightjar merger", "rewritten nightjar merger", "nightjar terms", "nightjar price",
        ]
        logged = " ".join(str(c) for c in logger.mock_calls)
        assert "nightjar" not in logged


@pytest.fixture(autouse=True)
def _cloud_mode() -> Iterator[None]:
    """These tests are about the route, not AI modes: the org reads as cloud (`tests/support/ai_mode_config`)."""
    with cloud_mode():
        yield
