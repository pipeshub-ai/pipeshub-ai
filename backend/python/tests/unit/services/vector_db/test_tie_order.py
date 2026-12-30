"""Equal scores come back in id order from every store, whatever order the store held them in, and a cut inside a tie keeps the same points.

``stable_ties`` and ``read_leg`` on their own (properties over shuffled inputs), then through the OpenSearch and Redis providers with
a store that answers a tie in a different order each time and keeps only what it is asked for. The negative controls run the same
properties with the tie-break switched off: they must fail, or the properties prove nothing.
"""

from __future__ import annotations

import random
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.vector_db.fusion import (
    MAX_TIE_READ,
    TIE_MARGIN,
    read_leg,
    rrf,
    stable_ties,
)
from app.services.vector_db.models import HybridSearchRequest, SearchResult
from app.services.vector_db.opensearch.config import OpenSearchConfig
from app.services.vector_db.opensearch.opensearch import OpenSearchService
from app.services.vector_db.redis.config import RedisVectorConfig
from app.services.vector_db.redis.redis_vector import RedisVectorService
from tests.support.redis_schema import with_schema
from tests.unit.services.vector_db.redis_mocks import holding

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
    """NC: with the tie-break switched off in the legs and the fusion, the provider cases fail, so they do test the provider's use of it."""

    async def test_opensearch_without_the_tie_break_keeps_the_stores_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.vector_db.opensearch.opensearch as module

        _without_the_tie_break(monkeypatch, module)
        service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="a", use_ssl=False, verify_certs=False))
        client = AsyncMock()
        client.transport = AsyncMock()
        service.client = client
        client.search = AsyncMock(return_value={"hits": {"hits": _hits(sorted(ROWS, key=lambda r: -r[1]))}})

        (found,) = await service.query_nearest_points("idx", [HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5)])

        assert [r.id for r in found] != EXPECTED

    async def test_redis_without_the_tie_break_keeps_the_stores_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.vector_db.redis.redis_vector as module

        _without_the_tie_break(monkeypatch, module)
        service = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
        client = holding(AsyncMock())
        service.client = client
        _redis_legs(client, sorted(ROWS, key=lambda r: -r[1]))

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
        client = holding(AsyncMock())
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


def _redis_legs(client: AsyncMock, order: list[tuple[str, float]]) -> None:
    """Both FT.SEARCH legs answer ``order`` (best first): the lexical one with its scores, the KNN one with distances (lower is better)."""
    def reply(*cmd: object) -> list:
        shown = order[: int(cmd[cmd.index("LIMIT") + 2])]  # type: ignore[call-overload]
        out: list = [len(order)]
        for i, s in shown:
            out += [f"coll:{i}".encode(), str(s).encode() if "WITHSCORES" in cmd else [b"__knn_distance", str(1 - s).encode()]]
        return out

    client.execute_command = AsyncMock(side_effect=reply)
    pipeline = MagicMock()
    pipeline.hgetall = MagicMock()
    pipeline.execute = AsyncMock(side_effect=lambda: [{b"page_content": b"x"}] * len(pipeline.hgetall.call_args_list))
    client.pipeline = MagicMock(return_value=pipeline)


def _opensearch_answers(client: AsyncMock, order: list[tuple[str, float]]) -> None:
    """Every leg answers ``order`` (best first), cut at the size it is asked for, as the index would."""
    client.search = AsyncMock(side_effect=lambda **kw: {"hits": {"hits": _hits(order[: kw["body"]["size"]])}})


def _without_the_tie_break(monkeypatch: pytest.MonkeyPatch, module: object) -> None:
    """Each leg in the store's order and the fusion sorted on score alone: what the stores did before the legs were fused here."""
    import app.services.vector_db.fusion as fusion

    def by_score_alone(legs: list[list[str]], limit: int, constant: int = 1) -> list[tuple[str, float]]:
        scores: dict[str, float] = {}
        for leg in legs:
            for index, point_id in enumerate(leg):
                scores[point_id] = scores.get(point_id, 0.0) + 1.0 / (constant + 1 + index)
        return sorted(scores.items(), key=lambda kv: -kv[1])[:limit]

    monkeypatch.setattr(fusion, "stable_ties", lambda points, *a, **k: points)
    monkeypatch.setattr(module, "rrf", by_score_alone)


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
        client = holding(AsyncMock())
        service.client = client
        for held in (ROWS, list(reversed(ROWS))):
            _redis_legs(client, sorted(held, key=lambda r: -r[1]))

            (found,) = await service.query_nearest_points(
                "coll", [HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5, with_payload=True)],
            )

            assert [r.id for r in found] == EXPECTED


class TestReadLeg:
    """A store keeps an arbitrary subset of a tie that the cut falls inside; the leg reads past it, then cuts by id."""

    @staticmethod
    def _store(rows: list[tuple[str, float]], seed: int):  # noqa: ANN205
        held = _as_a_store_answers(rows, seed)

        async def fetch(n: int) -> list[SearchResult]:
            return held[:n]

        return fetch

    @settings(max_examples=200, deadline=None)
    @given(_scored, st.integers(1, 12), st.integers(0, 10_000), st.integers(0, 10_000))
    async def test_the_same_points_make_the_cut_whatever_the_store_kept(self, rows, depth, seed_a, seed_b) -> None:
        a = await read_leg(self._store(rows, seed_a), depth)
        b = await read_leg(self._store(rows, seed_b), depth)

        assert [p.id for p in a] == [p.id for p in b] == _contract([SearchResult(i, s) for i, s in rows])[:depth]

    async def test_without_reading_past_the_cut_the_store_picks_the_tie(self) -> None:
        """NC: cutting what the store returned for ``depth`` alone keeps the store's subset of the tie."""
        rows = [(f"p{i:02d}", 0.5) for i in range(10)]
        kept = [[p.id for p in stable_ties(await self._store(rows, seed)(3))] for seed in range(20)]

        assert len({tuple(k) for k in kept}) > 1

    async def test_a_tie_past_the_cap_stops_at_the_cap(self) -> None:
        asked: list[int] = []

        async def fetch(n: int) -> list[SearchResult]:
            asked.append(n)
            return [SearchResult(f"p{i:05d}", 0.5) for i in range(n)]

        await read_leg(fetch, 10)

        assert asked[-1] == MAX_TIE_READ and asked == sorted(asked)

    def test_the_rrf_constant_is_the_stores(self) -> None:
        assert rrf([["a", "b"], ["a"]], 2, constant=60) == [("a", pytest.approx(2 / 61)), ("b", pytest.approx(1 / 62))]


TIED = [("p-top", 0.9)] + [(f"p-{i:02d}", 0.5) for i in range(30)]
_REQUESTS = {
    "dense": HybridSearchRequest(dense_query=[0.1, 0.2], limit=3, with_payload=True),
    "hybrid": HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5, with_payload=True),
}


class TestTheCutInsideATie:
    """The store keeps whichever tied points come first in its index; both providers return the same ones on every copy."""

    @pytest.mark.parametrize("kind", list(_REQUESTS))
    async def test_opensearch(self, kind) -> None:
        service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="a", use_ssl=False, verify_certs=False))
        service.client = AsyncMock()
        service.client.indices.get_mapping = AsyncMock(return_value={})
        found = []
        for held in (TIED, [TIED[0], *reversed(TIED[1:])]):
            _opensearch_answers(service.client, held)
            (got,) = await service.query_nearest_points("idx", [_REQUESTS[kind]])
            found.append([r.id for r in got])

        assert found[0] == found[1] == [i for i, _ in TIED][: _REQUESTS[kind].limit]

    @pytest.mark.parametrize("kind", list(_REQUESTS))
    async def test_redis(self, kind) -> None:
        service = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
        service.client = holding(AsyncMock())
        found = []
        for held in (TIED, [TIED[0], *reversed(TIED[1:])]):
            _redis_legs(service.client, held)
            (got,) = await service.query_nearest_points("coll", [_REQUESTS[kind]])
            found.append([r.id for r in got])

        assert found[0] == found[1] == [i for i, _ in TIED][: _REQUESTS[kind].limit]


DISTINCT = [(f"p-{i:02d}", 1 - i / 100) for i in range(40)]


class TestTheDenseWindow:
    """A dense leg asks for ``max(2 * limit, 20)`` and the margin, with or without words, then the answer is cut to ``limit``. The graph search
    keeps that many candidates (Redis walks max(EF_RUNTIME, K), OpenSearch's ``k`` is its candidate count), so a smaller K would be a
    narrower search than the window these stores always had."""

    @pytest.mark.parametrize("limit", [1, 5, 10, 30])
    async def test_redis(self, limit) -> None:
        service = with_schema(RedisVectorService(RedisVectorConfig(host="localhost", port=6379)))
        service.client = holding(AsyncMock())
        _redis_legs(service.client, DISTINCT)

        (got,) = await service.query_nearest_points("coll", [HybridSearchRequest(dense_query=[0.1, 0.2], limit=limit, with_payload=True)])

        (knn,) = [list(c.args) for c in service.client.execute_command.await_args_list if c.args[0] == "FT.SEARCH"]
        window = str(max(2 * limit, 20) + TIE_MARGIN)
        assert knn[knn.index("k") + 1] == window and knn[knn.index("LIMIT") + 2] == window
        assert [r.id for r in got] == [i for i, _ in DISTINCT][:limit]

    @pytest.mark.parametrize("limit", [1, 5, 10, 30])
    async def test_opensearch(self, limit) -> None:
        service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="a", use_ssl=False, verify_certs=False))
        service.client = AsyncMock()
        service.client.indices.get_mapping = AsyncMock(return_value={})
        _opensearch_answers(service.client, DISTINCT)

        (got,) = await service.query_nearest_points("idx", [HybridSearchRequest(dense_query=[0.1, 0.2], limit=limit)])

        (call,) = service.client.search.await_args_list
        window = max(2 * limit, 20) + TIE_MARGIN
        assert call.kwargs["body"]["query"]["knn"]["dense_embedding"]["k"] == window and call.kwargs["body"]["size"] == window
        assert [r.id for r in got] == [i for i, _ in DISTINCT][:limit]
        assert got[0].score == DISTINCT[0][1]                                    # one leg: the store's own score


class TestOpenSearchRescore:
    """Lucene quantizes each segment on its own, so a quantized index's k-NN scores follow its write history: the dense leg is scored
    again on the stored vectors."""

    def test_the_dense_leg_of_a_quantized_index_is_rescored_exactly(self) -> None:
        from app.services.vector_db.opensearch.utils import OpenSearchUtils

        body = OpenSearchUtils.build_hybrid_query(HybridSearchRequest(dense_query=[0.1, 0.2], text_query="q", limit=5))
        lexical, dense = OpenSearchUtils.leg_bodies(body, 22, "cosinesimil")

        assert "rescore" not in lexical
        assert dense["query"]["knn"]["dense_embedding"]["k"] == 22 and dense["size"] == 22
        rescore = dense["rescore"]
        assert rescore["window_size"] == 22 and rescore["query"]["query_weight"] == 0
        script = rescore["query"]["rescore_query"]["script_score"]["script"]
        assert (script["source"], script["lang"]) == ("knn_score", "knn")
        assert script["params"] == {"field": "dense_embedding", "query_value": [0.1, 0.2], "space_type": "cosinesimil"}
        assert all("rescore" not in b for b in OpenSearchUtils.leg_bodies(body, 22))

    @pytest.mark.parametrize(("field", "space"), [
        ({"type": "knn_vector", "method": {"space_type": "innerproduct", "parameters": {"encoder": {"name": "sq"}}}}, "innerproduct"),
        ({"type": "knn_vector", "method": {"space_type": "l2", "parameters": {"m": 16}}}, None),
        ({"type": "knn_vector", "method": {"parameters": {"encoder": {"name": "sq"}}}}, "l2"),
        (None, None),
    ], ids=["quantized", "full-precision", "default-space", "no-dense-field"])
    async def test_the_space_is_read_from_the_mapping_once(self, field, space) -> None:
        service = OpenSearchService(OpenSearchConfig(host="localhost", port=9200, username="a", password="a", use_ssl=False, verify_certs=False))
        service.client = AsyncMock()
        props = {} if field is None else {"dense_embedding": field}
        service.client.indices.get_mapping = AsyncMock(return_value={"idx-v1": {"mappings": {"properties": props}}})

        assert await service._rescore_space("idx") == space
        assert await service._rescore_space("idx") == space
        assert service.client.indices.get_mapping.await_count == 1
        service._forget_scope_mapping("idx")                                    # a re-created index is read again
        await service._rescore_space("idx")
        assert service.client.indices.get_mapping.await_count == 2


class TestRedisScoredKeys:
    def test_both_reply_shapes_are_read_in_order(self) -> None:
        from app.services.vector_db.redis.utils import parse_ft_scored_keys

        assert parse_ft_scored_keys([2, b"coll:a", b"2.5", b"coll:b", b"1"]) == [("coll:a", 2.5), ("coll:b", 1.0)]
        assert parse_ft_scored_keys([1, b"coll:a", [b"__knn_distance", b"0.25"]], "__knn_distance") == [("coll:a", 0.25)]
        assert parse_ft_scored_keys([0]) == []

    @pytest.mark.parametrize("reply", [[2, b"coll:a", b"2.5", b"coll:b"], [1, b"coll:a", [b"other", b"1"]]], ids=["truncated", "no-distance"])
    def test_another_shape_raises(self, reply) -> None:
        from app.services.vector_db.redis.utils import parse_ft_scored_keys

        with pytest.raises((ValueError, KeyError)):
            parse_ft_scored_keys(reply, "__knn_distance" if isinstance(reply[2], list) else None)
