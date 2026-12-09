"""POST /search lists records found by name whose content is not indexed yet.

The field is additive: ``searchResults`` and ``records`` are what the content
search returns, as before. ``unindexedMatches`` holds records that match the
query by name and have no indexed text, each with its status and a note. A
search that found no indexed content at all (404) answers 200 when there are
such records. ``/retrieve`` is unchanged.
"""
from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# The route module only loads cleanly once app.edition_config is imported first.
import app.edition_config  # noqa: F401
from app.agents.actions.knowledge_graph.ops.outside_dates import (
    DATE_FILTER_SAFETY_NET_ENV_VAR,
)
from app.api.routes import search as search_route
from app.api.routes.search import RetrieveQuery, SearchQuery, retrieve, search
from app.modules.retrieval.selection_scope import SelectionScope
from app.modules.retrieval.title_hits import UnindexedMatch
from app.services.graph_db.interface.graph_db_provider import STRICT_SCOPE_FILTER_KEY
from app.utils.not_indexed import not_indexed_note
from tests.support.log_capture import assert_text_free, failure_line
from tests.support.provider_errors import MARK, SENTINELS, openai_error
from tests.support.settle import settle

ROUTE = "app.api.routes.search"


@pytest.fixture(autouse=True)
def _one_search_per_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DATE_FILTER_SAFETY_NET_ENV_VAR, "false")
    # A request always runs inside the caller's org context.
    monkeypatch.setattr(search_route, "current_org_id", lambda: "org1")


def _match(record_id: str = "r2", name: str = "Quarterly planning") -> UnindexedMatch:
    return UnindexedMatch(
        record_id=record_id, name=name, score=0.9, indexing_status="QUEUED",
        connector="Confluence", connector_id="conf-1", record_type="FILE",
    )


def _content() -> dict[str, Any]:
    return {
        "searchResults": [{
            "content": "a passage", "score": 0.8, "virtual_record_id": "vr1", "block_index": 0,
            "metadata": {"recordId": "r1", "virtualRecordId": "vr1"},
        }],
        "records": [{"_key": "r1", "recordName": "Pricing"}],
        "status": "success",
        "status_code": 200,
        "message": "ok",
        "virtual_to_record_map": {"vr1": {"_key": "r1"}},
    }


def _nothing_indexed() -> dict[str, Any]:
    return {
        "searchResults": [], "records": [], "status": "accessible_records_not_found",
        "status_code": 404, "message": "No documents are available for you to search yet.",
    }


def _empty_200() -> dict[str, Any]:
    return {
        "searchResults": [], "records": [], "status": "empty_response",
        "status_code": 200, "message": "No relevant documents found for your search query.",
    }


def _request(user: dict | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = user or {"userId": "user1", "orgId": "org1"}
    request.app.container.logger.return_value = MagicMock()
    return request


async def _search(
    content: dict[str, Any], by_name: list[UnindexedMatch] | None, **body: Any,  # noqa: ANN401
) -> tuple[int, dict[str, Any], AsyncMock]:
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value=dict(content))
    lookup = AsyncMock(return_value=by_name)
    with patch(f"{ROUTE}._unindexed_matches", lookup):
        response = await search(
            request=_request(), body=SearchQuery(query="quarterly planning", rewriteQuery=False, **body),
            retrieval_service=retrieval, graph_provider=MagicMock(),
        )
    return response.status_code, json.loads(response.body), lookup


class TestTheAdditiveField:
    @pytest.mark.asyncio
    async def test_matches_are_added_and_the_content_fields_are_unchanged(self) -> None:
        status, plain, _ = await _search(_content(), [])
        status_with, body, _ = await _search(_content(), [_match()])

        assert status == status_with == 200
        assert body.pop("unindexedMatches") == [{
            "recordId": "r2", "recordName": "Quarterly planning", "connector": "Confluence",
            "connectorId": "conf-1", "recordType": "FILE", "indexingStatus": "QUEUED",
            "note": not_indexed_note("QUEUED"),
        }]
        assert body == plain
        assert "unindexedMatches" not in plain
        assert "searchIncomplete" not in plain

    @pytest.mark.asyncio
    async def test_a_record_the_passages_already_cite_is_not_listed_again(self) -> None:
        _, body, _ = await _search(_content(), [_match("r1", "Pricing"), _match("r2")])
        assert [m["recordId"] for m in body["unindexedMatches"]] == ["r2"]

    @pytest.mark.asyncio
    async def test_nothing_to_add_leaves_the_response_as_it_was(self) -> None:
        _, body, _ = await _search(_content(), [])
        assert "unindexedMatches" not in body
        assert "searchIncomplete" not in body

    @pytest.mark.asyncio
    async def test_a_failed_lookup_adds_gap_note_and_preserves_content(self) -> None:
        _, plain, _ = await _search(_content(), [])
        status, body, lookup = await _search(_content(), None)
        lookup.assert_awaited_once()
        assert status == 200
        assert body.pop("searchIncomplete") == search_route._TITLE_LOOKUP_GAP_NOTE
        assert body == plain

        # Existing searchIncomplete text is preserved alongside the title-lookup gap note.
        partial = {**_content(), "searchIncomplete": "1 of 2 parts could not be searched."}
        _, partial_body, _ = await _search(partial, None)
        assert partial_body["searchIncomplete"] == (
            f"1 of 2 parts could not be searched. {search_route._TITLE_LOOKUP_GAP_NOTE}"
        )


class TestNothingIndexedMatched:
    @pytest.mark.asyncio
    async def test_matches_by_name_turn_the_404_into_an_answer(self) -> None:
        status, body, _ = await _search(_nothing_indexed(), [_match()])
        assert status == 200
        assert body["status"] == "success" and body["status_code"] == 200
        assert body["searchResults"] == [] and body["records"] == []
        assert "unindexedMatches" in body["message"]
        assert [m["recordId"] for m in body["unindexedMatches"]] == ["r2"]

    @pytest.mark.asyncio
    async def test_a_name_only_match_after_an_empty_200_is_a_success(self) -> None:
        status, body, _ = await _search(_empty_200(), [_match()])
        assert status == 200 and body["status"] == "success"
        assert body["message"].startswith("No indexed content matched; 1 record(s) matched by name only")
        assert [m["recordId"] for m in body["unindexedMatches"]] == ["r2"]

    @pytest.mark.asyncio
    async def test_an_empty_200_without_matches_stays_empty(self) -> None:
        _, body, _ = await _search(_empty_200(), [])
        assert body["status"] == "empty_response" and "unindexedMatches" not in body

    @pytest.mark.asyncio
    async def test_without_matches_the_404_stays(self) -> None:
        status, body, _ = await _search(_nothing_indexed(), [])
        assert status == 404
        assert "unindexedMatches" not in body

    @pytest.mark.asyncio
    async def test_a_failed_lookup_keeps_the_404(self) -> None:
        status, body, _ = await _search(_nothing_indexed(), None)
        assert status == 404 and "unindexedMatches" not in body
        assert body["searchIncomplete"] == search_route._TITLE_LOOKUP_GAP_NOTE

    @pytest.mark.asyncio
    async def test_an_error_is_never_turned_into_an_answer(self) -> None:
        failed = {"searchResults": [], "records": [], "status": "search_index_unavailable",
                  "status_code": 503, "message": "down"}
        status, body, _ = await _search(failed, [_match()])
        assert status == 503 and "unindexedMatches" not in body


class TestWhenTheLookupRuns:
    @pytest.mark.asyncio
    async def test_it_gets_the_query_and_the_filters_the_search_ran_with(self) -> None:
        _, _, lookup = await _search(_content(), [], filters={"apps": ["wiki"]})
        args = lookup.await_args.args
        assert args[2] == {"apps": ["wiki"]} and args[3] == "quarterly planning"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [
        {"createdAfter": "2026-01-01"},
        {"modifiedBefore": "2026-12-01"},
        {"timeline": "created", "createdAfter": "2026-01-01"},
        {"filters": {"entityFilters": {"people": ["p1"]}}},
        {"filters": {"topics": ["pricing"]}},
    ])
    async def test_no_lookup_when_dates_or_entities_narrow_the_search(self, body: dict) -> None:
        """Names are not dated or tagged, so a lookup would list records outside the search."""
        _, response, lookup = await _search(_content(), [_match()], **body)
        lookup.assert_not_awaited()
        assert "unindexedMatches" not in response

    @pytest.mark.asyncio
    async def test_retrieve_never_looks_up_names(self) -> None:
        retrieval = MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value=_content())
        lookup = AsyncMock(return_value=[_match()])
        with patch(f"{ROUTE}._unindexed_matches", lookup), patch(f"{ROUTE}.setup_query_transformation"):
            response = await retrieve(
                request=_request(), body=RetrieveQuery(query="quarterly planning"),
                retrieval_service=retrieval, graph_provider=MagicMock(),
            )
        lookup.assert_not_awaited()
        assert "unindexedMatches" not in json.loads(response.body)


class TestTheLookupItself:
    """``_unindexed_matches`` resolves the caller's access like the entity tools do."""

    @staticmethod
    def _patches(store: Any = "store", matches: Any = None) -> tuple[dict[str, Any], MagicMock]:  # noqa: ANN401
        context = MagicMock()
        mocks = {
            "load_entity_vector_store": AsyncMock(return_value=store),
            "get_entity_access_context": AsyncMock(return_value=context),
            "demo_exclusions_for_run": AsyncMock(return_value=frozenset({"demo-1"})),
            "find_unindexed_matches": AsyncMock(return_value=[_match()] if matches is None else matches),
        }
        return mocks, context

    async def _run(self, filter_groups: dict, mocks: dict[str, Any], scopes: Any = None) -> Any:  # noqa: ANN401
        request = _request({"userId": "user1", "orgId": "org1"})
        graph = MagicMock(name="graph")
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        resolved = AsyncMock(return_value=(None, scopes or []))
        with patch.multiple(ROUTE, **mocks), patch(f"{ROUTE}.resolve_request_scopes", resolved):
            return await search_route._unindexed_matches(
                request, graph, filter_groups, "quarterly planning", MagicMock(),
            )

    @pytest.mark.asyncio
    async def test_it_uses_the_callers_sources_limits_and_demo_exclusions(self) -> None:
        mocks, context = self._patches()
        filter_groups = {"apps": ["wiki"], "kb": ["kb-1"], STRICT_SCOPE_FILTER_KEY: True, "connectionApps": ["wiki"]}

        found = await self._run(filter_groups, mocks)

        assert [m.record_id for m in found] == ["r2"]
        kwargs = mocks["get_entity_access_context"].await_args.kwargs
        assert mocks["get_entity_access_context"].await_args.args[0] is None
        assert (kwargs["org_id"], kwargs["user_id"]) == ("org1", "user1")
        assert kwargs["source_ids"] == ["wiki", "kb-1"]
        assert kwargs["strict"] is True
        assert kwargs["exclude_app_ids"] == frozenset({"demo-1"})
        assert kwargs["filters"] is filter_groups
        assert mocks["find_unindexed_matches"].await_args.args[2] is context

    @pytest.mark.asyncio
    async def test_without_an_entity_store_there_is_nothing_to_add(self) -> None:
        mocks, _ = self._patches(store=None)
        assert await self._run({}, mocks) == []
        mocks["get_entity_access_context"].assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["get_entity_access_context", "find_unindexed_matches", "demo_exclusions_for_run"])
    async def test_a_failure_is_none_and_never_raised(self, failing: str) -> None:
        mocks, _ = self._patches()
        mocks[failing].side_effect = RuntimeError("down")
        assert await self._run({}, mocks) is None

    @pytest.mark.asyncio
    async def test_a_selection_only_scope_reaches_its_apps_and_keeps_the_limit(self) -> None:
        """A limit naming only folders has no ``apps``; its apps still make the context."""
        mocks, _ = self._patches()
        scope = SelectionScope(groups={"g1": "conf-1"}, records={"r9": ("vr9", "jira-1")})
        filter_groups = {"connectionRecordGroups": ["g1"], "connectionRecords": ["r9"], STRICT_SCOPE_FILTER_KEY: True}

        await self._run(filter_groups, mocks, scopes=[scope])

        kwargs = mocks["get_entity_access_context"].await_args.kwargs
        assert sorted(kwargs["source_ids"]) == ["conf-1", "jira-1"]
        assert kwargs["strict"] is True
        assert kwargs["filters"] is filter_groups  # the context still narrows to the selection

    @pytest.mark.asyncio
    async def test_an_unresolvable_selection_fails_closed(self) -> None:
        mocks, _ = self._patches()
        graph = MagicMock()
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        with patch.multiple(ROUTE, **mocks), patch(
            f"{ROUTE}.resolve_request_scopes", AsyncMock(side_effect=RuntimeError("down")),
        ):
            found = await search_route._unindexed_matches(
                _request(), graph, {"recordGroups": ["g1"], STRICT_SCOPE_FILTER_KEY: True}, "q", MagicMock(),
            )
        assert found is None
        mocks["find_unindexed_matches"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "error_class", "level"),
    [(lambda: openai_error(429), "rate_limited", logging.WARNING), (lambda: KeyError(MARK), "internal", logging.ERROR)],
    ids=["provider-429", "our-bug"],
)
async def test_a_failed_name_lookup_is_one_text_free_line(caplog: pytest.LogCaptureFixture, error, error_class, level) -> None:
    """A provider's error (the title check's dense similarity is not wrapped) stays a WARNING without its text;
    a bug of ours is an ERROR whose frames remain."""
    caplog.set_level(logging.DEBUG)
    mocks, _ = TestTheLookupItself._patches()
    mocks["find_unindexed_matches"].side_effect = error()

    with patch.multiple(ROUTE, **mocks):
        found = await search_route._unindexed_matches(
            _request({"userId": "user1", "orgId": "org1"}), MagicMock(name="graph"), {}, "quarterly planning",
            logging.getLogger("f24b.search"),
        )

    assert found is None
    failure_line(caplog.records, "title_lookup.failed", error_class, level, *SENTINELS)
    if level == logging.ERROR:
        (line,) = [r for r in caplog.records if r.getMessage() == "title_lookup.failed"]
        assert "Traceback" in line.exc_text and "KeyError: <message omitted>" in line.exc_text
    assert_text_free(caplog.records, *SENTINELS)


@pytest.mark.asyncio
async def test_hung_access_context_in_unindexed_matches_times_out_within_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio
    import logging
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import search as search_route
    from app.core.org_context import for_org
    from tests.support.log_capture import assert_text_free, failure_line

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.app.container.config_service = MagicMock(return_value=MagicMock())
    logger = logging.getLogger("test.unindexed_matches.timeout")
    started = asyncio.Event()
    blocked = asyncio.Event()
    cancelled = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def hung_access(*_args: object, **_kwargs: object) -> object:
        started.set()
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await allow_cleanup.wait()
            raise
        raise AssertionError("hung_access should not complete without cancellation")

    real_wait = asyncio.wait
    injected_timeout = False

    async def _expire_load_access_after_start(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        nonlocal injected_timeout
        if not injected_timeout and timeout is not None and timeout <= 5.0:
            waiter = asyncio.create_task(started.wait())
            try:
                done, _ = await real_wait({*fs, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if waiter in done and not any(t in done for t in fs):
                    injected_timeout = True
                    return set(), set(fs)
                return {t for t in fs if t in done}, {t for t in fs if t not in done}
            finally:
                if not waiter.done():
                    waiter.cancel()
        return await real_wait(fs, timeout=timeout, return_when=return_when)

    try:
        with (
            caplog.at_level(logging.WARNING, logger=logger.name),
            for_org("o1", job="t"),
            patch.object(search_route, "_UNINDEXED_ACCESS_TIMEOUT_SECONDS", 5.0),
            patch("app.api.routes.search.load_entity_vector_store", AsyncMock(return_value=object())),
            patch("app.api.routes.search.resolve_request_scopes", AsyncMock(return_value=(None, []))),
            patch("app.api.routes.search.demo_exclusions_for_run", AsyncMock(return_value=frozenset())),
            patch("app.api.routes.search.get_entity_access_context", side_effect=hung_access),
            patch("app.utils.request_deadline.asyncio.wait", side_effect=_expire_load_access_after_start),
        ):
            out = await settle(search_route._unindexed_matches(req, MagicMock(), {}, "pricing", logger))
        await settle(cancelled.wait())
        assert len(search_route._BACKGROUND_TITLE_TASKS) == 1
    finally:
        allow_cleanup.set()
        if search_route._BACKGROUND_TITLE_TASKS:
            await settle(asyncio.gather(*list(search_route._BACKGROUND_TITLE_TASKS), return_exceptions=True))

    assert search_route._BACKGROUND_TITLE_TASKS == set()
    assert started.is_set()
    assert injected_timeout is True
    assert out is None
    assert cancelled.is_set()
    failure_line(caplog.records, "title_lookup.failed", "timeout", logging.WARNING)
    assert_text_free(caplog.records)


@pytest.mark.asyncio
async def test_unindexed_matches_marks_failure_when_entity_store_probe_fails() -> None:
    from app.core.org_context import for_org

    req = _request({"userId": "u1", "orgId": "o1"})
    bad_store = MagicMock()
    bad_store.collection_exists = AsyncMock(side_effect=RuntimeError("qdrant probe failed"))
    req.app.container.entity_vector_store = AsyncMock(return_value=bad_store)

    with for_org("o1", job="t"):
        out = await search_route._unindexed_matches(req, MagicMock(), {}, "pricing", MagicMock())
    assert out is None

    # Absent collection remains a quiet empty list, not a lookup failure.
    absent_store = MagicMock()
    absent_store.collection_exists = AsyncMock(return_value=False)
    req.app.container.entity_vector_store = AsyncMock(return_value=absent_store)
    with for_org("o1", job="t"):
        out_empty = await search_route._unindexed_matches(req, MagicMock(), {}, "pricing", MagicMock())
    assert out_empty == []


@pytest.mark.asyncio
async def test_hung_by_name_task_never_triggers_search_timed_out() -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import search as search_route

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.app.container.logger.return_value = MagicMock()

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(
        return_value={
            "status_code": 200,
            "status": "success",
            "searchResults": [{"virtual_record_id": "vr1", "block_index": 0, "content": "ok", "score": 0.9, "metadata": {"recordId": "r1"}}],
            "records": [],
            "virtual_to_record_map": {},
        }
    )

    blocked = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_by_name(*_args: object, **_kwargs: object) -> None:
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with (
        patch.object(search_route, "_UNINDEXED_POST_SEARCH_WAIT_SECONDS", 0.05),
        patch.object(search_route, "_unindexed_matches", side_effect=slow_by_name),
    ):
        response = await settle(search_route.search(
            request=req,
            body=search_route.SearchQuery(query="pricing", rewriteQuery=False, limit=10),
            retrieval_service=retrieval,
            graph_provider=MagicMock(),
        ))

    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["status"] == "success"
    assert body["searchIncomplete"] == search_route._TITLE_LOOKUP_GAP_NOTE
    await settle(cancelled.wait())


@pytest.mark.asyncio
async def test_failed_content_search_cancels_by_name_task_immediately() -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import search as search_route

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.app.container.logger.return_value = MagicMock()

    started = asyncio.Event()
    blocked = asyncio.Event()
    cancelled = asyncio.Event()

    async def fail_fast(*_args: object, **_kwargs: object) -> dict[str, object]:
        await started.wait()
        return {
            "status_code": 503,
            "status": "permission_check_unavailable",
            "message": "Permissions could not be checked right now.",
        }

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=fail_fast)

    async def slow_by_name(*_args: object, **_kwargs: object) -> None:
        started.set()
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with (
        patch.object(search_route, "_UNINDEXED_POST_SEARCH_WAIT_SECONDS", 5.0),
        patch.object(search_route, "_unindexed_matches", side_effect=slow_by_name),
    ):
        response = await settle(search_route.search(
            request=req,
            body=search_route.SearchQuery(query="pricing", rewriteQuery=False, limit=10),
            retrieval_service=retrieval,
            graph_provider=MagicMock(),
        ))

    assert response.status_code == 503
    assert json.loads(response.body)["status"] == "permission_check_unavailable"
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_hung_by_name_cleanup_stops_at_budget_and_returns_failed_content_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import search as search_route

    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "2.0")

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.app.container.logger.return_value = MagicMock()

    started = asyncio.Event()
    blocked = asyncio.Event()
    cancelled = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def fail_after_lookup_starts(*_args: object, **_kwargs: object) -> dict[str, object]:
        await started.wait()
        return {
            "status_code": 503,
            "status": "permission_check_unavailable",
            "message": "Permissions could not be checked right now.",
        }

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=fail_after_lookup_starts)

    async def slow_cleanup_by_name(*_args: object, **_kwargs: object) -> None:
        started.set()
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await allow_cleanup.wait()
            raise

    try:
        with (
            patch.object(search_route, "_BY_NAME_CLEANUP_WAIT_SECONDS", 0.05),
            patch.object(search_route, "_unindexed_matches", side_effect=slow_cleanup_by_name),
        ):
            response = await settle(search_route.search(
                request=req,
                body=search_route.SearchQuery(query="pricing", rewriteQuery=False, limit=10),
                retrieval_service=retrieval,
                graph_provider=MagicMock(),
            ))
        await settle(cancelled.wait())
        assert len(search_route._BACKGROUND_TITLE_TASKS) == 1
    finally:
        allow_cleanup.set()
        if search_route._BACKGROUND_TITLE_TASKS:
            await settle(asyncio.gather(*list(search_route._BACKGROUND_TITLE_TASKS), return_exceptions=True))

    assert search_route._BACKGROUND_TITLE_TASKS == set()
    assert response.status_code == 503
    assert json.loads(response.body)["status"] == "permission_check_unavailable"


@pytest.mark.asyncio
async def test_hung_by_name_cleanup_after_success_returns_200_and_detaches_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import search as search_route

    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "2.0")

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.app.container.logger.return_value = MagicMock()

    started = asyncio.Event()
    blocked = asyncio.Event()
    cancelled = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def succeed_after_lookup_starts(*_args: object, **_kwargs: object) -> dict[str, object]:
        await started.wait()
        return {
            "status_code": 200,
            "status": "success",
            "searchResults": [{"content": "hit", "score": 0.9}],
            "records": [{"id": "rec1"}],
        }

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=succeed_after_lookup_starts)

    async def slow_cleanup_by_name(*_args: object, **_kwargs: object) -> None:
        started.set()
        try:
            await blocked.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await allow_cleanup.wait()
            raise

    try:
        with (
            patch.object(search_route, "_UNINDEXED_POST_SEARCH_WAIT_SECONDS", 0.05),
            patch.object(search_route, "_BY_NAME_CLEANUP_WAIT_SECONDS", 0.05),
            patch.object(search_route, "_unindexed_matches", side_effect=slow_cleanup_by_name),
        ):
            response = await settle(search_route.search(
                request=req,
                body=search_route.SearchQuery(query="pricing", rewriteQuery=False, limit=10),
                retrieval_service=retrieval,
                graph_provider=MagicMock(),
            ))
        await settle(cancelled.wait())
        assert len(search_route._BACKGROUND_TITLE_TASKS) == 1
    finally:
        allow_cleanup.set()
        if search_route._BACKGROUND_TITLE_TASKS:
            await settle(asyncio.gather(*list(search_route._BACKGROUND_TITLE_TASKS), return_exceptions=True))

    assert search_route._BACKGROUND_TITLE_TASKS == set()
    assert response.status_code == 200
    payload = json.loads(response.body)
    assert payload["status"] == "success"
    assert payload["searchIncomplete"] == search_route._TITLE_LOOKUP_GAP_NOTE


@pytest.mark.asyncio
async def test_external_route_cancellation_during_by_name_cleanup_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.api.routes import search as search_route

    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "5.0")

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    req.app.container.logger.return_value = MagicMock()

    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()

    async def fail_after_lookup_starts(*_args: object, **_kwargs: object) -> dict[str, object]:
        await started.wait()
        return {
            "status_code": 503,
            "status": "permission_check_unavailable",
            "message": "Permissions could not be checked right now.",
        }

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=fail_after_lookup_starts)

    async def slow_cleanup_by_name(*_args: object, **_kwargs: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await allow_cleanup.wait()
            raise

    try:
        with patch.object(search_route, "_unindexed_matches", side_effect=slow_cleanup_by_name):
            route_task = asyncio.create_task(search_route.search(
                request=req,
                body=search_route.SearchQuery(query="pricing", rewriteQuery=False, limit=10),
                retrieval_service=retrieval,
                graph_provider=MagicMock(),
            ))
            await settle(cleanup_started.wait())
            route_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await settle(route_task)
    finally:
        allow_cleanup.set()
        if search_route._BACKGROUND_TITLE_TASKS:
            await settle(asyncio.gather(*list(search_route._BACKGROUND_TITLE_TASKS), return_exceptions=True))
    assert search_route._BACKGROUND_TITLE_TASKS == set()
