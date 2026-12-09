"""POST /api/v1/search answers inside its deadline (SEARCH_DEADLINE_SECONDS), so
a caller that stops waiting (the MCP server, after 60 s by default) hears why
instead of timing out; and its log line says which step the time went to."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

import app.edition_config  # noqa: F401
from app.api.routes.search import SEARCH_TIMED_OUT_MESSAGE, SearchQuery, search
from app.utils.request_deadline import seconds_left
from app.utils.stage_timer import span

pytestmark = pytest.mark.asyncio

_FOUND = {
    "searchResults": [], "records": [], "status": "success", "status_code": 200,
    "message": "Query processed successfully. Relevant records retrieved.",
}


def _request() -> tuple[MagicMock, MagicMock]:
    request = MagicMock()
    request.state.user = {"userId": "user1", "orgId": "org1"}
    logger = MagicMock()
    request.app.container.logger.return_value = logger
    return request, logger


async def _search(search_with_filters: Any) -> tuple[int, dict[str, Any], MagicMock]:  # noqa: ANN401
    retrieval = MagicMock()
    retrieval.search_with_filters = search_with_filters
    request, logger = _request()
    response = await search(
        request=request, body=SearchQuery(query="rollout", rewriteQuery=False),
        retrieval_service=retrieval, graph_provider=MagicMock(),
    )
    return response.status_code, json.loads(response.body), logger


def _timing_line(logger: MagicMock) -> str:
    for call in logger.info.call_args_list:
        if call.args and str(call.args[0]).startswith("%s total="):
            return call.args[0] % call.args[1:]
    raise AssertionError("no timing line logged")


async def test_a_search_past_its_deadline_answers_with_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "0.2")

    stopped = asyncio.Event()

    async def stuck(**_: Any) -> dict[str, Any]:  # noqa: ANN401
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise
        return _FOUND

    status, body, logger = await _search(stuck)

    assert stopped.is_set()
    assert status == 503
    assert body["status"] == "search_timed_out"
    assert body["message"] == SEARCH_TIMED_OUT_MESSAGE
    assert body["searchResults"] == []
    assert "timed_out=0.2s" in _timing_line(logger)


async def test_retrieval_sees_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "30")
    seen: list[float | None] = []

    async def found(**_: Any) -> dict[str, Any]:  # noqa: ANN401
        seen.append(seconds_left())
        return _FOUND

    status, _, _ = await _search(found)

    assert status == 200
    assert seen and seen[0] is not None and 0 < seen[0] <= 30


async def test_no_deadline_when_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "0")
    seen: list[float | None] = []

    async def found(**_: Any) -> dict[str, Any]:  # noqa: ANN401
        seen.append(seconds_left())
        return _FOUND

    status, _, _ = await _search(found)

    assert status == 200
    assert seen == [None]


@pytest.mark.parametrize("deadline", ["30", "0"])
async def test_a_steps_own_timeout_is_not_reported_as_the_deadline(
    monkeypatch: pytest.MonkeyPatch, deadline: str,
) -> None:
    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", deadline)

    async def times_out(**_: Any) -> dict[str, Any]:  # noqa: ANN401
        raise TimeoutError("the embedding call timed out")

    with pytest.raises(HTTPException) as raised:
        await _search(times_out)

    assert raised.value.status_code == 500


async def test_the_timing_line_says_what_retrieval_was_made_of(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_CHAT_TIMING", raising=False)

    async def found(**_: Any) -> dict[str, Any]:  # noqa: ANN401
        with span("embed"):
            await asyncio.sleep(0)
        # A timeline's periods search side by side and add to the same names.
        async def one_vector_search() -> None:
            with span("vector"):
                await asyncio.sleep(0)

        await asyncio.gather(one_vector_search(), one_vector_search())
        return _FOUND

    _, _, logger = await _search(found)

    line = _timing_line(logger)
    assert "retrieval=" in line
    assert "(embed=" in line
    assert "vector=" in line and "ms/2" in line


def test_the_timed_out_sentence_is_one_node_passes_on() -> None:
    # Node keeps a 503's message only when READER_WRITTEN_MESSAGES lists it word
    # for word; otherwise the caller is told something generic instead.
    from pathlib import Path

    allowlist = Path(__file__).resolve().parents[5] / "nodejs/apps/src/libs/errors/reader-friendly.ts"
    assert SEARCH_TIMED_OUT_MESSAGE in allowlist.read_text(encoding="utf-8")


async def test_slow_access_budget_returns_permission_unavailable_before_route_deadline(
    monkeypatch: pytest.MonkeyPatch,
    mock_config_service: MagicMock,
    mock_vector_db_service: MagicMock,
    mock_graph_provider: MagicMock,
    mock_blob_store: MagicMock,
) -> None:
    from unittest.mock import AsyncMock, patch

    from app.api.routes import search as search_route
    from app.modules.retrieval import retrieval_service as retrieval_mod
    from app.modules.retrieval.retrieval_service import RetrievalService
    from tests.support.settle import settle

    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "15.0")
    monkeypatch.setenv("SEARCH_ACCESS_DEADLINE_SECONDS", "5.0")
    retrieval_mod._user_cache.clear()

    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1"}
    logger = MagicMock()
    req.app.container.logger.return_value = logger
    req.app.container.config_service.return_value = mock_config_service

    never = asyncio.Event()
    access_blocked = asyncio.Event()
    access_cancelled = asyncio.Event()

    async def blocked_containers(*_args: object, **_kwargs: object) -> object:
        access_blocked.set()
        try:
            await never.wait()
        except asyncio.CancelledError:
            access_cancelled.set()
            raise
        raise AssertionError("unreachable")

    mock_graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1", "email": "u1@example.com"})
    mock_graph_provider.get_accessible_containers = AsyncMock(side_effect=blocked_containers)

    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        registry = MagicMock()
        registry.strategy_name = "single"
        registry.resolve_for_query = AsyncMock(return_value=["records"])
        retrieval = RetrievalService(
            logger=logger,
            config_service=mock_config_service,
            collection_registry=registry,
            vector_db_service=mock_vector_db_service,
            graph_provider=mock_graph_provider,
            blob_store=mock_blob_store,
        )

    real_wait = asyncio.wait
    timed_out_once = False
    observed_access_timeout: float | None = None

    async def _wait_until_access_blocked(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.FIRST_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        nonlocal timed_out_once, observed_access_timeout
        if not timed_out_once and timeout is not None:
            gate = asyncio.create_task(access_blocked.wait())
            try:
                done, _ = await real_wait({*fs, gate}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not gate.done():
                    gate.cancel()
            if gate in done and not (done & set(fs)):
                assert 0 < timeout <= 5.0
                observed_access_timeout = timeout
                timed_out_once = True
                return set(), set(fs)
            return done & set(fs), set(fs) - done
        return await real_wait(fs, timeout=timeout, return_when=return_when)

    try:
        with (
            patch.object(search_route, "_unindexed_matches", AsyncMock(return_value=[])),
            patch.object(asyncio, "wait", side_effect=_wait_until_access_blocked),
        ):
            response = await settle(search_route.search(
                request=req,
                body=search_route.SearchQuery(query="how to roll back", rewriteQuery=False, limit=10),
                retrieval_service=retrieval,
                graph_provider=mock_graph_provider,
            ))
        assert access_blocked.is_set()
        assert timed_out_once is True
        assert observed_access_timeout is not None and 0 < observed_access_timeout <= 5.0
        assert response.status_code == 503
        payload = json.loads(response.body)
        assert payload["status"] == "permission_check_unavailable"
        timing = _timing_line(logger)
        assert "access=" in timing
        assert mock_vector_db_service.query_nearest_points.await_count == 0
    finally:
        never.set()
        pending = list(retrieval_mod._BACKGROUND_ACCESS_TASKS)
        if pending:
            await settle(asyncio.gather(*pending, return_exceptions=True))
        retrieval_mod._user_cache.clear()
    assert access_cancelled.is_set()
    assert retrieval_mod._BACKGROUND_ACCESS_TASKS == set()
