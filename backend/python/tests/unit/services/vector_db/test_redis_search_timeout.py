"""A Redis search leg sends its own TIMEOUT, and a reply the server cut short is never read as complete (``_search_once``)."""
from __future__ import annotations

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
