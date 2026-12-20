"""A Redis search leg sends its own TIMEOUT, and a reply the server cut short is never read as complete (``_search_once``)."""
from __future__ import annotations

import asyncio
import logging

import pytest
from redis.exceptions import ResponseError

from app.modules.retrieval import degraded_notice
from app.services.vector_db import search_retry
from app.services.vector_db.models import (
    HybridSearchRequest,
    SearchFailureKind,
    SearchResult,
)
from app.services.vector_db.redis import redis_vector
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.errors import (
    SearchTimedOut,
    classify_redis_search_error,
)
from app.services.vector_db.redis.utils import (
    ft_search_warnings,
    parse_ft_scored_keys,
    parse_ft_search_reply,
)
from app.utils.request_deadline import deadline_after, seconds_left

CUT = {b"attributes": [], b"format": b"STRING", b"total_results": 99, b"warning": [b"Timeout limit was reached"],
       b"results": [{b"id": b"p:c:1", b"score": 7.5, b"values": []}, {b"id": b"p:c:2", b"score": 7.0, b"values": []}]}


def test_a_resp3_reply_is_read_as_its_resp2_twin_and_its_warning_is_heard() -> None:
    assert parse_ft_scored_keys(CUT) == parse_ft_scored_keys([99, b"p:c:1", b"7.5", b"p:c:2", b"7.0"]) == [("p:c:1", 7.5), ("p:c:2", 7.0)]
    knn = {b"results": [{b"id": b"p:c:3", b"extra_attributes": {b"__knn_distance": b"0.25"}, b"values": []}], b"warning": []}
    assert parse_ft_scored_keys(knn, "__knn_distance") == [("p:c:3", 0.25)]
    text = {b"results": [{b"id": b"p:c:4", b"score": 2.0, b"extra_attributes": {b"page_content": b"hello"}}], b"warning": []}
    [hit] = parse_ft_search_reply(text, with_scores=True)
    assert (hit.id, hit.score, hit.payload.get("page_content")) == ("4", 2.0, "hello")
    assert ft_search_warnings(CUT) == ["Timeout limit was reached"]
    assert ft_search_warnings(knn) == [] and ft_search_warnings([0]) == []          # RESP2 carries none


def test_the_legs_timeout_leaves_room_for_the_cut_reply_before_the_deadline_and_is_never_zero() -> None:
    assert redis_vector._search_timeout() == ("TIMEOUT", str(redis_vector._SEARCH_TIMEOUT_MS))
    with deadline_after(2.0):
        assert 1500 < int(redis_vector._search_timeout()[1]) <= 2000 - redis_vector._REPLY_MARGIN_MS
    with deadline_after(0.0001):
        assert redis_vector._search_timeout() == ("TIMEOUT", "1")


async def test_the_search_retry_gives_the_store_its_attempts_deadline_not_only_the_requests() -> None:
    """The leg's TIMEOUT is read from ``seconds_left``: under the retry it must be the attempt's end, which comes before the request's
    deadline, or ``wait_for`` cancels the leg before the server's flagged partial reply arrives."""
    seen: list[float | None] = []

    class Store:
        async def query_nearest_points(self, collection_name: str, requests: list) -> list[list[SearchResult]]:
            seen.append(seconds_left())
            return [[] for _ in requests]

    budget = 20.0
    with deadline_after(60.0):
        await search_retry.query_nearest_points_with_retry(Store(), "records", [HybridSearchRequest()], logger=logging.getLogger("t"),
                                                           budget_seconds=budget)
    [left] = seen
    assert left is not None and left <= search_retry._first_attempt_seconds(budget)


def test_a_server_that_fails_a_query_past_its_timeout_is_a_timeout() -> None:
    for text in ("Timeout limit was reached", "Search operation cancelled due to timeout"):
        assert classify_redis_search_error(ResponseError(text)) is SearchFailureKind.TIMEOUT, text
    assert classify_redis_search_error(ResponseError("Unknown field at offset 0 near x")) is None


def test_a_cut_leg_flags_its_hits_and_notes_the_reason() -> None:
    hits = [SearchResult(id="1", score=0.5)]
    with degraded_notice.collect() as noted:
        flagged = redis_vector.RedisVectorService._flag_cut(hits, {"lexical": "timeout"}, decisive="dense")
    assert [h.degraded for h in flagged] == ["timeout"] and noted == ["timeout"]
    with degraded_notice.collect() as noted:
        assert redis_vector.RedisVectorService._flag_cut(hits, {}, decisive="dense") == hits and noted == []


def test_an_empty_answer_from_a_cut_deciding_leg_is_a_timeout_not_no_match() -> None:
    with degraded_notice.collect() as noted, pytest.raises(SearchTimedOut) as raised:
        redis_vector.RedisVectorService._flag_cut([], {"dense": "timeout"}, decisive="dense")
    assert noted == ["timeout"] and classify_redis_search_error(raised.value) is SearchFailureKind.TIMEOUT
    assert redis_vector.RedisVectorService._flag_cut([], {"lexical": "timeout"}, decisive="dense") == []   # the KNN leg saw every candidate


def _bare_service() -> redis_vector.RedisVectorService:
    svc = redis_vector.RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    svc.client = object()  # the search legs are stubbed; only the None check reads it

    async def _checked(*_args: object) -> None:
        return None

    svc._require_indexed = _checked  # type: ignore[method-assign]
    svc._require_complete_for_read = _checked  # type: ignore[method-assign]
    svc._confirm_complete_after_read = _checked  # type: ignore[method-assign]
    return svc


async def test_a_reread_that_completes_clears_the_cut_of_the_read_it_replaced() -> None:
    """A leg read again for a tie answers from its last reply only, so the earlier reply's timeout says nothing about that answer."""
    svc = _bare_service()
    asked: list[int] = []

    async def text_only(idx: str, query: str, limit: int, *, heard: object = None) -> list[SearchResult]:
        asked.append(limit)
        heard({b"warning": [b"Timeout limit was reached"]} if len(asked) == 1 else {b"warning": []})  # type: ignore[operator]
        if len(asked) == 1:      # all tied at the cut: read again, deeper
            return [SearchResult(id=str(i), score=1.0) for i in range(limit)]
        return [SearchResult(id=str(i), score=1.0 - i / 100) for i in range(limit)]

    svc._text_only_search = text_only  # type: ignore[method-assign]
    with degraded_notice.collect() as noted:
        found = await svc._search_once("idx", "c", HybridSearchRequest(text_query="hello", limit=1), 1)
    assert len(asked) == 2
    assert [h.degraded for h in found] == [None] and noted == []


async def test_a_scoped_search_reports_only_the_cut_of_the_candidates_it_returns() -> None:
    """The widening loop drops a candidate set the exact rule refused; that set's timeout is not the answer's."""
    svc = _bare_service()
    calls: list[int] = []

    async def search_once(idx: str, collection: str, req: HybridSearchRequest, limit: int, **_: object) -> list[SearchResult]:
        calls.append(limit)
        if len(calls) == 1:
            return svc._flag_cut([SearchResult(id="refused", score=1.0)], {"dense": "timeout"}, decisive="dense")
        return [SearchResult(id="refused", score=1.0), SearchResult(id="kept", score=0.9)]

    svc._search_once = search_once  # type: ignore[method-assign]
    svc._exact_scope = staticmethod(  # type: ignore[method-assign]
        lambda req, results, count=True: [r for r in results if r.id != "refused"])
    req = HybridSearchRequest(dense_query=[0.1], limit=1, scope_filter=object())  # type: ignore[arg-type]
    with degraded_notice.collect() as noted:
        found = await svc._run_single_hybrid_query("idx", "c", req)
    assert calls == [1, 2] and [h.id for h in found] == ["kept"] and noted == []


async def test_a_scoped_search_still_reports_the_cut_of_the_answer_it_returns() -> None:
    svc = _bare_service()

    async def search_once(idx: str, collection: str, req: HybridSearchRequest, limit: int, **_: object) -> list[SearchResult]:
        return svc._flag_cut([SearchResult(id="kept", score=1.0)], {"lexical": "timeout"}, decisive="dense")

    svc._search_once = search_once  # type: ignore[method-assign]
    svc._exact_scope = staticmethod(lambda req, results, count=True: results)  # type: ignore[method-assign]
    req = HybridSearchRequest(dense_query=[0.1], limit=1, scope_filter=object())  # type: ignore[arg-type]
    with degraded_notice.collect() as noted:
        found = await svc._run_single_hybrid_query("idx", "c", req)
    assert [h.degraded for h in found] == ["timeout"] and noted == ["timeout"]


def _scoped_answer(svc: redis_vector.RedisVectorService, cut: dict[str, str]) -> None:
    """``_search_once`` answers one hit the exact rule refuses, from legs cut as ``cut`` says; fewer hits than asked, so the loop stops."""

    async def search_once(idx: str, collection: str, req: HybridSearchRequest, limit: int, *,
                          decisive_cut: set[str] | None = None) -> list[SearchResult]:
        return svc._flag_cut([SearchResult(id="refused", score=1.0)], cut, decisive="dense", seen=decisive_cut)

    svc._search_once = search_once  # type: ignore[method-assign]
    svc._exact_scope = staticmethod(  # type: ignore[method-assign]
        lambda req, results, count=True: [r for r in results if r.id != "refused"])


async def test_a_scoped_answer_the_exact_rule_empties_after_the_deciding_leg_was_cut_is_a_timeout() -> None:
    svc = _bare_service()

    async def scope_query(idx: str, scope_filter: object) -> str:
        return "@connector:{c1}"

    async def text_only(idx: str, query: str, limit: int, *, heard: object = None) -> list[SearchResult]:
        heard({b"warning": [b"Timeout limit was reached"]})  # type: ignore[operator]
        return [SearchResult(id="refused", score=1.0)]

    svc._scope_query = scope_query  # type: ignore[method-assign]
    svc._text_only_search = text_only  # type: ignore[method-assign]
    svc._exact_scope = staticmethod(  # type: ignore[method-assign]
        lambda req, results, count=True: [r for r in results if r.id != "refused"])
    req = HybridSearchRequest(text_query="hello", limit=5, scope_filter=object())  # type: ignore[arg-type]
    with degraded_notice.collect() as noted, pytest.raises(SearchTimedOut) as raised:
        await svc._run_single_hybrid_query("idx", "c", req)
    assert classify_redis_search_error(raised.value) is SearchFailureKind.TIMEOUT
    assert noted == []      # as for a cut leg with no hits: the retry answers it, this attempt publishes nothing


async def test_a_scoped_answer_emptied_after_only_the_lexical_leg_was_cut_is_empty() -> None:
    """The KNN leg saw every candidate, so nothing passing the rule is a real answer, flagged by the lexical leg's cut."""
    svc = _bare_service()
    _scoped_answer(svc, {"lexical": "timeout"})
    req = HybridSearchRequest(dense_query=[0.1], limit=5, scope_filter=object())  # type: ignore[arg-type]
    with degraded_notice.collect() as noted:
        assert await svc._run_single_hybrid_query("idx", "c", req) == []
    assert noted == ["timeout"]


async def test_search_once_reports_a_cut_deciding_leg_to_its_caller() -> None:
    svc = _bare_service()

    async def text_only(idx: str, query: str, limit: int, *, heard: object = None) -> list[SearchResult]:
        heard({b"warning": [b"Timeout limit was reached"]})  # type: ignore[operator]
        return [SearchResult(id="1", score=1.0)]

    svc._text_only_search = text_only  # type: ignore[method-assign]
    seen: set[str] = set()
    with degraded_notice.collect():
        await svc._search_once("idx", "c", HybridSearchRequest(text_query="hello", limit=1), 1, decisive_cut=seen)
    assert seen == {"text"}


async def test_the_text_legs_timeout_is_read_after_the_schema_checks_not_before() -> None:
    """The checks before a text-only search can make round trips of their own; a TIMEOUT read before them is what the deadline
    left earlier, so the server would answer after the caller gave up."""
    svc = redis_vector.RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    sent: list[tuple] = []

    class Client:
        async def execute_command(self, *cmd: object) -> dict:
            sent.append(cmd)
            return {b"results": [], b"warning": []}

    svc.client = Client()  # type: ignore[assignment]
    clock = {"left": 10.0}

    async def slow_check(*_args: object) -> None:
        clock["left"] = 0.3        # the checks used most of what the deadline left

    svc._require_indexed = slow_check  # type: ignore[method-assign]

    async def checked(*_args: object) -> None:
        return None

    svc._require_complete_for_read = checked  # type: ignore[method-assign]
    svc._confirm_complete_after_read = checked  # type: ignore[method-assign]
    redis_vector.seconds_left, real = (lambda: clock["left"]), redis_vector.seconds_left
    try:
        await svc._text_only_search("idx", "hello", 5)
    finally:
        redis_vector.seconds_left = real
    [cmd] = sent
    assert cmd[cmd.index("TIMEOUT") + 1] == str(300 - redis_vector._REPLY_MARGIN_MS)


def _two_leg_service(lexical_error: BaseException) -> tuple[redis_vector.RedisVectorService, dict[str, bool]]:
    """A service whose lexical leg fails at once while its KNN leg is still waiting on the server."""
    svc = _bare_service()
    dense = {"started": False, "finished": False}

    class Client:
        async def execute_command(self, *cmd: object) -> object:
            if "WITHSCORES" in cmd:
                await asyncio.sleep(0)
                raise lexical_error
            dense["started"] = True
            try:
                await asyncio.sleep(30)
            finally:
                dense["finished"] = True
            return {b"results": [], b"warning": []}

    svc.client = Client()  # type: ignore[assignment]
    return svc, dense


async def test_a_failed_leg_stops_the_other_before_its_search_slot_is_freed() -> None:
    svc, dense = _two_leg_service(ResponseError("Timeout limit was reached"))
    slots = svc._search_slots.get()
    free = slots._value
    req = HybridSearchRequest(text_query="hello", dense_query=[0.1, 0.2], limit=3)
    with pytest.raises(ResponseError):
        await svc.query_nearest_points("c", [req])
    assert dense["started"] and dense["finished"]          # cancelled and awaited, not left running on the server's capacity
    assert slots._value == free


async def test_a_failed_request_stops_its_siblings_before_the_batch_raises() -> None:
    svc = _bare_service()
    sibling = {"finished": False}

    async def run(idx: str, collection: str, req: HybridSearchRequest) -> list[SearchResult]:
        if req.limit == 1:
            await asyncio.sleep(0)
            raise SearchTimedOut("cut")
        try:
            await asyncio.sleep(30)
        finally:
            sibling["finished"] = True
        return []

    svc._run_single_hybrid_query = run  # type: ignore[method-assign]
    with pytest.raises(SearchTimedOut):
        await svc.query_nearest_points("c", [HybridSearchRequest(limit=1), HybridSearchRequest(limit=2)])
    assert sibling["finished"]
