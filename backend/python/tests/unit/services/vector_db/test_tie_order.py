"""Equal scores come back in id order from every store, whatever order the store held them in.

``stable_ties`` on its own (a property over shuffled inputs), then through the OpenSearch and Redis providers with
a store that answers a tie in a different order each time. The negative control runs the same property against a
reader with the tie-break switched off: it must fail, or the property proves nothing.
"""

from __future__ import annotations

import random
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.vector_db.fusion import rrf, stable_ties
from app.services.vector_db.models import HybridSearchRequest, SearchResult
from app.services.vector_db.opensearch.config import OpenSearchConfig
from app.services.vector_db.opensearch.opensearch import OpenSearchService
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.redis_vector import RedisVectorService
from tests.support.redis_schema import with_schema

# Few distinct scores over many ids: almost every point is in a tie.
_scored = st.lists(
    st.tuples(st.uuids().map(str), st.sampled_from([0.9, 0.5, 0.5000001, 0.25, 0.1])),
    min_size=0, max_size=40, unique_by=lambda t: t[0],
)


def _contract(points: list[SearchResult]) -> list[str]:
    return [p.id for p in sorted(points, key=lambda p: (-p.score, p.id))]


def _as_a_store_answers(rows: list[tuple[str, float]], seed: int) -> list[SearchResult]:
    """Best score first, as every store answers, with each tie in an arbitrary order."""
    rng = random.Random(seed)
    shuffled = list(rows)
    rng.shuffle(shuffled)
    return [SearchResult(id=i, score=s) for i, s in sorted(shuffled, key=lambda r: -r[1])]


class TestStableTies:
    @settings(max_examples=200, deadline=None)
    @given(_scored, st.integers(0, 10_000), st.integers(0, 10_000))
    def test_any_order_the_store_chose_gives_the_id_order(self, rows, seed_a, seed_b) -> None:
        a = stable_ties(_as_a_store_answers(rows, seed_a))
        b = stable_ties(_as_a_store_answers(rows, seed_b))

        assert [p.id for p in a] == [p.id for p in b] == _contract(a)

    def test_nothing_but_equal_scores_moves(self) -> None:
        points = [SearchResult("z", 0.9), SearchResult("b", 0.5), SearchResult("a", 0.5), SearchResult("c", 0.1)]

        assert [p.id for p in stable_ties(points)] == ["z", "a", "b", "c"]

    @pytest.mark.timeout(5)
    def test_a_score_that_equals_nothing_is_its_own_run(self) -> None:
        """NaN is not equal to itself: it still ends its run, so the call returns, and the points around it keep their order."""
        nan = float("nan")
        points = [SearchResult("z", 0.9), SearchResult("n", nan), SearchResult("b", 0.5), SearchResult("a", 0.5), SearchResult("m", nan)]

        assert [p.id for p in stable_ties(points)] == ["z", "n", "a", "b", "m"]

    def test_the_direction_is_the_stores(self) -> None:
        """Lower is better in Euclid: runs are reordered in place, the run order is kept."""
        points = [SearchResult("y", 0.1), SearchResult("x", 0.1), SearchResult("a", 0.9)]

        assert [p.id for p in stable_ties(points)] == ["x", "y", "a"]

    def test_the_client_side_fusion_breaks_ties_by_id_too(self) -> None:
        assert rrf([["b", "a"], ["a", "b"]], 2) == [("a", pytest.approx(0.8333333)), ("b", pytest.approx(0.8333333))]


class TestNegativeControl:
    """NC: with the tie-break off (a stable sort on score alone) the property is falsified by a shuffled input."""

    def test_the_property_fails_without_the_tie_break(self) -> None:
        def without_tie_break(points: list[SearchResult]) -> list[SearchResult]:
            return sorted(points, key=lambda p: -p.score)

        @settings(max_examples=200, deadline=None, database=None, derandomize=True)
        @given(_scored, st.integers(0, 10_000), st.integers(0, 10_000))
        def property_(rows, seed_a, seed_b) -> None:
            a = without_tie_break(_as_a_store_answers(rows, seed_a))
            b = without_tie_break(_as_a_store_answers(rows, seed_b))
            assert [p.id for p in a] == [p.id for p in b]

        with pytest.raises(AssertionError):
            property_()


class TestProviderControls:
    """NC: with the helper switched to the identity, the provider cases fail, so they do test the provider's use of it."""

    async def test_opensearch_without_the_tie_break_keeps_the_stores_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.vector_db.opensearch.opensearch as module

        monkeypatch.setattr(module, "stable_ties", lambda points, *a, **k: points)
        service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="a", use_ssl=False, verify_certs=False))
        client = AsyncMock()
        client.transport = AsyncMock()
        service.client = client
        client.search = AsyncMock(return_value={"hits": {"hits": _hits(sorted(ROWS, key=lambda r: -r[1]))}})

        (found,) = await service.query_nearest_points("idx", [HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5)])

        assert [r.id for r in found] != EXPECTED

    async def test_redis_without_the_tie_break_keeps_the_stores_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.vector_db.redis.redis_vector as module

        monkeypatch.setattr(module, "stable_ties", lambda points, *a, **k: points)
        service = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
        client = AsyncMock()
        service.client = client
        ordered = sorted(ROWS, key=lambda r: -r[1])
        client.execute_command = AsyncMock(return_value=[b"total_results", len(ordered), b"results",
                                                          [[b"__key", f"coll:{i}".encode(), b"__score", str(s).encode()] for i, s in ordered], b"warnings", []])
        pipeline = MagicMock()
        pipeline.hgetall = MagicMock()
        pipeline.execute = AsyncMock(return_value=[{b"page_content": b"x"}] * len(ordered))
        client.pipeline = MagicMock(return_value=pipeline)

        (found,) = await service.query_nearest_points("coll", [HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5, with_payload=True)])

        assert [r.id for r in found] != EXPECTED


class TestRedisTextOnlyScores:
    def test_the_scores_of_a_withscores_reply_are_read(self) -> None:
        from app.services.vector_db.redis.utils import parse_ft_search_reply

        reply = [3, b"coll:a", b"2.5", [b"page_content", b"A"], b"coll:b", b"2.5", [b"page_content", b"B"], b"coll:c", b"0.5", [b"page_content", b"C"]]

        found = parse_ft_search_reply(reply, with_scores=True)

        assert [(r.id, r.score) for r in found] == [("a", 2.5), ("b", 2.5), ("c", 0.5)]

    @pytest.mark.parametrize(
        "reply",
        [
            # WITHSCORES dropped: key, fields, key, fields (the "score" slot is a field list)
            [2, b"coll:a", [b"page_content", b"A"], b"coll:b", [b"page_content", b"B"]],
            # a reply cut short: the last hit has no fields
            [2, b"coll:a", b"1.5", [b"page_content", b"A"], b"coll:b", b"1.0"],
            # a score that is not a number
            [1, b"coll:a", b"high", [b"page_content", b"A"]],
        ],
        ids=["no-scores", "truncated", "score-not-a-number"],
    )
    def test_a_reply_that_is_not_key_score_fields_raises_instead_of_returning_a_short_answer(self, reply: list) -> None:
        from app.services.vector_db.redis.utils import parse_ft_search_reply

        with pytest.raises((ValueError, TypeError)):
            parse_ft_search_reply(reply, with_scores=True)

    def test_without_scores_the_old_reply_shape_is_still_read(self) -> None:
        from app.services.vector_db.redis.utils import parse_ft_search_reply

        found = parse_ft_search_reply([1, b"coll:a", [b"page_content", b"A"]])

        assert [(r.id, r.score) for r in found] == [("a", 0.0)]

    async def test_ties_with_real_scores_are_in_id_order_and_the_rest_keep_their_relevance_order(self) -> None:
        service = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
        client = AsyncMock()
        service.client = client
        # Best first, as the store answers: z and m tie at 3.0 (z first), then c, then a and b tie at 0.5 (b first).
        rows = [(b"coll:z", b"3.0", b"Z"), (b"coll:m", b"3.0", b"M"), (b"coll:c", b"2.0", b"C"), (b"coll:b", b"0.5", b"B"), (b"coll:a", b"0.5", b"A")]
        reply: list = [len(rows)]
        for key, score, text in rows:
            reply += [key, score, [b"page_content", text]]
        client.execute_command = AsyncMock(return_value=reply)

        (found,) = await service.query_nearest_points("coll", [HybridSearchRequest(dense_query=None, text_query="q", limit=5)])

        assert [r.id for r in found] == ["m", "z", "c", "a", "b"]
        sent = client.execute_command.call_args.args
        assert "WITHSCORES" in sent


def _hits(order: list[tuple[str, float]]) -> list[dict]:
    return [{"_id": i, "_score": s, "_source": {"page_content": i, "metadata": {"orgId": "o"}}} for i, s in order]


ROWS = [("p-c", 0.5), ("p-a", 0.5), ("p-b", 0.5), ("p-top", 0.9), ("p-low", 0.1)]
EXPECTED = ["p-top", "p-a", "p-b", "p-c", "p-low"]


class TestOpenSearchProvider:
    async def test_equal_scores_come_back_in_id_order_whatever_the_index_held(self) -> None:
        service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="a", use_ssl=False, verify_certs=False))
        client = AsyncMock()
        client.transport = AsyncMock()
        service.client = client
        for held in (ROWS, list(reversed(ROWS))):
            ordered = sorted(held, key=lambda r: -r[1])
            client.search = AsyncMock(return_value={"hits": {"hits": _hits(ordered)}})

            (found,) = await service.query_nearest_points("idx", [HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5)])

            assert [r.id for r in found] == EXPECTED


class TestRedisProvider:
    async def test_equal_scores_come_back_in_id_order_whatever_the_index_held(self) -> None:
        service = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
        client = AsyncMock()
        service.client = client
        for held in (ROWS, list(reversed(ROWS))):
            ordered = sorted(held, key=lambda r: -r[1])
            reply = [b"total_results", len(ordered), b"results",
                     [[b"__key", f"coll:{i}".encode(), b"__score", str(s).encode()] for i, s in ordered], b"warnings", []]
            client.execute_command = AsyncMock(return_value=reply)
            pipeline = MagicMock()
            pipeline.hgetall = MagicMock()
            pipeline.execute = AsyncMock(return_value=[{b"page_content": b"x"}] * len(ordered))
            client.pipeline = MagicMock(return_value=pipeline)

            (found,) = await service.query_nearest_points(
                "coll", [HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5, with_payload=True)],
            )

            assert [r.id for r in found] == EXPECTED
