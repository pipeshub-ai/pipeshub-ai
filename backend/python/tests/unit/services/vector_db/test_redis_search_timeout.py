"""A Redis search leg sends its own TIMEOUT, and a reply the server cut short is never read as complete: it is flagged, never dropped."""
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
from app.services.vector_db.redis.errors import classify_redis_search_error
from app.services.vector_db.redis.utils import (
    ft_search_cut,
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


def test_an_empty_answer_from_a_cut_deciding_leg_is_empty_and_flagged_not_raised() -> None:
    """As OpenSearch answers a search some shards failed: the request is flagged, the answer stands."""
    with degraded_notice.collect() as noted:
        assert redis_vector.RedisVectorService._flag_cut([], {"dense": "timeout"}, decisive="dense") == []
    assert noted == ["timeout"]


def test_each_redisearch_warning_is_read_as_what_it_says_about_the_matches() -> None:
    def reply(*warnings: bytes) -> dict:
        return {b"results": [], b"warning": list(warnings)}

    assert ft_search_cut(reply(b"Timeout limit was reached")) == "timeout"
    assert ft_search_cut(reply(b"Max prefix expansions limit was reached")) == "partial"
    assert ft_search_cut(reply(b"Shard failed to execute the query due to insufficient memory")) == "partial"
    assert ft_search_cut(reply(b"Max prefix expansions limit was reached", b"Timeout limit was reached")) == "timeout"
    # The TIMEOUT sent was above the server's foreground maximum and was lowered to it: the query still ran to its end.
    capped = (b"Query TIMEOUT exceeded the configured maximum (search-_max-foreground-timeout-limit) while search-workers is disabled;"
              b" effective timeout was capped")
    assert ft_search_cut(reply(capped)) is None
    assert ft_search_cut(reply(capped, b"Timeout limit was reached")) == "timeout"
    assert ft_search_cut(reply()) is None and ft_search_cut([0]) is None


def _bare_service() -> redis_vector.RedisVectorService:
    svc = redis_vector.RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    svc.client = object()  # the search legs are stubbed; only the None check reads it

    async def _checked(*_args: object) -> None:
        return None

    svc._require_indexed = _checked  # type: ignore[method-assign]
    svc._require_complete_for_read = _checked  # type: ignore[method-assign]
    svc._confirm_complete_after_read = _checked  # type: ignore[method-assign]
    return svc


class _SearchClient:
    """A search client as redis-py's: ``execute_command`` takes a pool connection first (``acquire``), and ``client()`` is a client that
    holds one for its block, taking it on entry."""

    def __init__(self, run: object, acquire: object = None, health_check: object = None) -> None:
        self._run, self._acquire = run, acquire
        outer = self

        class _Connection:
            async def check_health(self) -> None:
                if health_check is not None:
                    await health_check()  # type: ignore[operator]

        class _Held:
            connection = _Connection()

            async def __aenter__(self) -> "_Held":
                await outer._take()
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def execute_command(self, *cmd: object) -> object:
                return await outer._run(*cmd)  # type: ignore[operator]

        self._held = _Held

    async def _take(self) -> None:
        if self._acquire is not None:
            await self._acquire()  # type: ignore[operator]

    def client(self) -> object:
        return self._held()

    async def execute_command(self, *cmd: object) -> object:
        await self._take()
        return await self._run(*cmd)  # type: ignore[operator]


def _hit_reply(*warnings: bytes) -> dict:
    return {b"results": [{b"id": b"p:c:1", b"score": 1.0, b"extra_attributes": {b"__knn_distance": b"0.1"}}], b"warning": list(warnings)}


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

    async def search_once(idx: str, collection: str, req: HybridSearchRequest, limit: int) -> list[SearchResult]:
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

    async def search_once(idx: str, collection: str, req: HybridSearchRequest, limit: int) -> list[SearchResult]:
        return svc._flag_cut([SearchResult(id="kept", score=1.0)], {"lexical": "timeout"}, decisive="dense")

    svc._search_once = search_once  # type: ignore[method-assign]
    svc._exact_scope = staticmethod(lambda req, results, count=True: results)  # type: ignore[method-assign]
    req = HybridSearchRequest(dense_query=[0.1], limit=1, scope_filter=object())  # type: ignore[arg-type]
    with degraded_notice.collect() as noted:
        found = await svc._run_single_hybrid_query("idx", "c", req)
    assert [h.degraded for h in found] == ["timeout"] and noted == ["timeout"]


async def test_a_scoped_answer_the_exact_rule_empties_after_the_deciding_leg_was_cut_is_empty_and_flagged() -> None:
    svc = _bare_service()

    async def scope_query(idx: str, scope_filter: object, held: frozenset[str], **_: object) -> str:
        return "@connector:{c1}"

    async def connectors_held(idx: str, scope_filter: object) -> frozenset[str]:
        return frozenset()

    async def word_weights(*_: object) -> dict[str, float]:
        return {"hello": 1.0}

    async def text_only(idx: str, query: str, limit: int, *_: str, heard: object = None) -> list[SearchResult]:
        heard({b"warning": [b"Timeout limit was reached"]})  # type: ignore[operator]
        return [SearchResult(id="refused", score=1.0)]

    svc._connectors_held = connectors_held  # type: ignore[method-assign]
    svc._word_weights = word_weights  # type: ignore[method-assign]
    svc._scope_query = scope_query  # type: ignore[method-assign]
    svc._text_only_search = text_only  # type: ignore[method-assign]
    svc._exact_scope = staticmethod(  # type: ignore[method-assign]
        lambda req, results, count=True: [r for r in results if r.id != "refused"])
    req = HybridSearchRequest(text_query="hello", limit=5, scope_filter=object())  # type: ignore[arg-type]
    with degraded_notice.collect() as noted:
        assert await svc._run_single_hybrid_query("idx", "c", req) == []
    assert noted == ["timeout"]


async def test_a_cut_query_with_no_hits_leaves_the_other_queries_of_its_batch_their_answers() -> None:
    """One ``query_nearest_points`` call answers or fails as a whole, so a query the server cut short to nothing must not raise: the other
    queries' answers are usable, and the cut one is flagged."""
    svc = _bare_service()

    async def run(*cmd: object) -> dict:
        if "lonely" in cmd[2]:      # type: ignore[operator]
            return {b"results": [], b"warning": [b"Timeout limit was reached"]}
        return _hit_reply()

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    with degraded_notice.collect() as noted:
        cut, whole = await svc.query_nearest_points(
            "c", [HybridSearchRequest(text_query="lonely", limit=3), HybridSearchRequest(dense_query=[0.1, 0.2], limit=3, with_payload=False)],
        )
    assert cut == [] and [(h.id, h.degraded) for h in whole] == [("1", None)]
    assert noted == ["timeout"]


async def test_a_leg_cut_by_another_limit_keeps_its_hits_marked_partial() -> None:
    svc = _bare_service()

    async def run(*cmd: object) -> dict:
        return _hit_reply(b"Max prefix expansions limit was reached")

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    with degraded_notice.collect() as noted:
        [hits] = await svc.query_nearest_points("c", [HybridSearchRequest(dense_query=[0.1, 0.2], limit=3, with_payload=False)])
    assert [(h.id, h.degraded) for h in hits] == [("1", "partial")] and noted == ["partial"]


async def test_a_capped_timeout_is_not_a_cut() -> None:
    svc = _bare_service()
    capped = (b"Query TIMEOUT exceeded the configured maximum (search-_max-foreground-timeout-limit) while search-workers is disabled;"
              b" effective timeout was capped")

    async def run(*cmd: object) -> dict:
        return _hit_reply(capped) if "KNN" in cmd[2] else {b"results": [], b"warning": [capped]}  # type: ignore[operator]

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    with degraded_notice.collect() as noted:
        [hits] = await svc.query_nearest_points("c", [HybridSearchRequest(dense_query=[0.1, 0.2], limit=3, with_payload=False)])
        [empty] = await svc.query_nearest_points("c", [HybridSearchRequest(text_query="hello", limit=3)])
    assert [(h.id, h.degraded) for h in hits] == [("1", None)] and empty == [] and noted == []


def _slow_pool(sent: list[tuple], clock: dict[str, float]) -> _SearchClient:
    """A client whose pool connection takes most of what the deadline left to get."""

    async def acquire() -> None:
        clock["left"] = 0.3

    async def run(*cmd: object) -> dict:
        sent.append(cmd)
        return {b"results": [], b"warning": []}

    return _SearchClient(run, acquire)


async def _with_clock(clock: dict[str, float], call: object) -> None:
    redis_vector.seconds_left, real = (lambda: clock["left"]), redis_vector.seconds_left
    try:
        await call  # type: ignore[misc]
    finally:
        redis_vector.seconds_left = real


async def test_the_text_legs_timeout_is_read_after_the_schema_checks_not_before() -> None:
    """The checks before a text-only search can make round trips of their own; a TIMEOUT read before them is what the deadline
    left earlier, so the server would answer after the caller gave up."""
    svc = redis_vector.RedisVectorService(RedisVectorConfig(host="localhost", port=6379))
    sent: list[tuple] = []

    async def run(*cmd: object) -> dict:
        sent.append(cmd)
        return {b"results": [], b"warning": []}

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    clock = {"left": 10.0}

    async def slow_check(*_args: object) -> None:
        clock["left"] = 0.3        # the checks used most of what the deadline left

    svc._require_indexed = slow_check  # type: ignore[method-assign]

    async def checked(*_args: object) -> None:
        return None

    svc._require_complete_for_read = checked  # type: ignore[method-assign]
    svc._confirm_complete_after_read = checked  # type: ignore[method-assign]
    await _with_clock(clock, svc._text_only_search("idx", "hello", 5))
    [cmd] = sent
    assert cmd[cmd.index("TIMEOUT") + 1] == str(300 - redis_vector._REPLY_MARGIN_MS)


async def test_every_legs_timeout_is_read_once_a_connection_is_held() -> None:
    """Waiting for a pool connection (or opening one) spends the deadline too, and the server starts the TIMEOUT clock only when it runs
    the command: a TIMEOUT read before the wait would let the server's flagged partial reply arrive after the caller gave up."""
    for req in (HybridSearchRequest(text_query="hello", limit=3), HybridSearchRequest(text_query="hello", dense_query=[0.1], limit=3)):
        svc = _bare_service()
        sent: list[tuple] = []
        clock = {"left": 10.0}
        svc.client = _slow_pool(sent, clock)  # type: ignore[assignment]
        await _with_clock(clock, svc.query_nearest_points("c", [req]))
        assert sent and {cmd[cmd.index("TIMEOUT") + 1] for cmd in sent} == {str(300 - redis_vector._REPLY_MARGIN_MS)}, req


async def test_every_legs_timeout_is_read_after_the_held_connections_health_check() -> None:
    """redis-py PINGs a connection whose health check is due before it sends the next command; made inside ``execute_command`` that
    round trip would come after the TIMEOUT was read, and spend the reply margin the same way a slow pool does."""
    for req in (HybridSearchRequest(text_query="hello", limit=3), HybridSearchRequest(text_query="hello", dense_query=[0.1], limit=3)):
        svc = _bare_service()
        sent: list[tuple] = []
        clock = {"left": 10.0}

        async def ping(clock: dict[str, float] = clock) -> None:
            clock["left"] = 0.3

        async def run(*cmd: object, sent: list[tuple] = sent) -> dict:
            sent.append(cmd)
            return {b"results": [], b"warning": []}

        svc.client = _SearchClient(run, health_check=ping)  # type: ignore[assignment]
        await _with_clock(clock, svc.query_nearest_points("c", [req]))
        assert sent and {cmd[cmd.index("TIMEOUT") + 1] for cmd in sent} == {str(300 - redis_vector._REPLY_MARGIN_MS)}, req


class _Leg:
    """A leg waiting on the server until it is cancelled, which it must be: its wait never ends on its own. Its cancellation cleanup
    takes a step of its own, so a caller that did not await it would return before ``cleaned``."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False
        self.cleaned = False

    async def wait(self) -> object:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            await asyncio.sleep(0)
            self.cleaned = True
            raise
        raise AssertionError("unreachable")


async def test_a_failed_leg_cancels_the_other_and_awaits_its_cleanup_before_its_search_slot_is_freed() -> None:
    svc = _bare_service()
    dense = _Leg()

    async def run(*cmd: object) -> object:
        if "WITHSCORES" in cmd:
            await dense.started.wait()
            raise ResponseError("Timeout limit was reached")
        return await dense.wait()

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    slots = svc._search_slots.get()
    free = slots._value
    req = HybridSearchRequest(text_query="hello", dense_query=[0.1, 0.2], limit=3)
    with pytest.raises(ResponseError):
        await asyncio.wait_for(svc.query_nearest_points("c", [req]), timeout=5)
    assert dense.cancelled and dense.cleaned          # cancelled and awaited, not left running on the server's capacity
    assert slots._value == free


async def test_a_failed_request_cancels_its_siblings_and_awaits_their_cleanup_before_the_batch_raises() -> None:
    svc = _bare_service()
    sibling = _Leg()

    async def run(idx: str, collection: str, req: HybridSearchRequest) -> list[SearchResult]:
        if req.limit == 1:
            await sibling.started.wait()
            raise ResponseError("Timeout limit was reached")
        return await sibling.wait()  # type: ignore[return-value]

    svc._run_single_hybrid_query = run  # type: ignore[method-assign]
    with pytest.raises(ResponseError):
        await asyncio.wait_for(svc.query_nearest_points("c", [HybridSearchRequest(limit=1), HybridSearchRequest(limit=2)]), timeout=5)
    assert sibling.cancelled and sibling.cleaned


@pytest.mark.parametrize("warning", [b"Timeout limit was reached", b"Max prefix expansions limit was reached"])
async def test_an_exact_search_whose_dense_leg_was_cut_is_refused_as_busy(warning: bytes) -> None:
    from app.services.vector_db.errors import EXACT_BUSY, ExactSearchRefused

    svc = _bare_service()

    async def run(*cmd: object) -> dict:
        return _hit_reply(warning) if "KNN" in str(cmd[2]) else _hit_reply()

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    exact = HybridSearchRequest(dense_query=[0.1, 0.2], text_query="hello", limit=3, with_payload=False, exact=True)
    with pytest.raises(ExactSearchRefused) as refused:
        await svc.query_nearest_points("c", [exact])
    assert refused.value.reason == EXACT_BUSY


async def test_an_exact_search_whose_lexical_leg_alone_was_cut_answers_flagged() -> None:
    svc = _bare_service()

    async def run(*cmd: object) -> dict:
        return _hit_reply() if "KNN" in str(cmd[2]) else _hit_reply(b"Timeout limit was reached")

    svc.client = _SearchClient(run)  # type: ignore[assignment]
    exact = HybridSearchRequest(dense_query=[0.1, 0.2], text_query="hello", limit=3, with_payload=False, exact=True)
    with degraded_notice.collect():
        [hits] = await svc.query_nearest_points("c", [exact])
    assert [h.degraded for h in hits] == ["timeout"]
