"""The first-turn prefetch reviews what it found before it renders anything, and keeps only what the review keeps.

The context, the record map, the tool records and the citation references all come from the kept records only,
not just the hits that end up shown. ``tests/support/retrieved_review_world.py`` stands in for retrieval.
"""

from __future__ import annotations

import dataclasses
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.chat_modes.prefetch import (
    PrefetchResult,
    prefetch_retrieval,
    review_notice_constraint,
)
from app.agents.chat_modes.setup import apply_prefetch
from app.modules.retrieval.retrieved_review import (
    DEFAULT_REVIEW_NOTICE,
    RetrievalReview,
    RetrievedResults,
    review_notice_due,
)
from app.utils.chat_helpers import CitationRefMapper
from tests.support.bound_org import bind_test_org
from tests.support.retrieved_review_world import (
    BUILDER,
    Rec,
    Rendering,
    World,
    search_state,
)
from tests.support.review_seam import ReviewClock, stamped


@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """Reviews run on a clock the test drives: a call waits for its deadline without really waiting."""
    return ReviewClock().install(monkeypatch)



@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    """The org the request is bound to; the world's records live there."""
    yield from bind_test_org("o1")


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARGETED_RETRIEVAL", "false")


def make_world() -> World:
    return World({
        "v0": Rec("v0", ("r-v0",), score=0.9),
        "v_old": Rec("v_old", ("r-old1", "r-old2"), score=0.8),
        "v1": Rec("v1", ("r-v1",), score=0.7),
    })


def install(monkeypatch: pytest.MonkeyPatch, review: Any = None) -> list[RetrievedResults]:  # noqa: ANN401
    seen: list[RetrievedResults] = []

    async def review_retrieved(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
        seen.append(results)
        if review is None:
            return None
        answer = review(results)
        return await answer if hasattr(answer, "__await__") else answer

    monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(review_retrieved))
    return seen


async def prefetch(
    world: World, state: dict[str, Any] | None, mapper: CitationRefMapper | None = None, **extra: Any,  # noqa: ANN401
) -> PrefetchResult:
    kwargs: dict[str, Any] = {
        **extra,
        "query": "q", "org_id": "o1", "user_id": "u1", "retrieval_service": SimpleNamespace(
            search_with_filters=world.search_with_filters,
        ),
        "graph_provider": AsyncMock(), "blob_store": MagicMock(), "filters": {"apps": ["app-1"], "kb": []},
        "limit": 10, "is_multimodal_llm": False, "previous_conversations": None, "logger": logging.getLogger("t"),
        "ref_mapper": mapper if mapper is not None else CitationRefMapper(),
    }
    if state is not None:
        kwargs["review_context"] = state
    with Rendering(), patch(f"{BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new=AsyncMock()):
        result = await prefetch_retrieval(**kwargs)
    assert result is not None
    return result


def holds(result: PrefetchResult, mapper: CitationRefMapper, needle: str) -> bool:
    """Whether ``needle`` is anywhere in what the prefetch hands on."""
    blob = " ".join(map(repr, [
        result.formatted_context, result.final_results, result.virtual_record_id_to_result, result.tool_records,
        result.ranked_results, mapper.ref_to_url,
    ]))
    return needle in blob


class TestOnlyKeptRecordsAreHeld:
    @pytest.mark.asyncio
    async def test_the_internals_hold_only_the_records_the_review_keeps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = install(monkeypatch, lambda r: RetrievalReview(keep_vrids=frozenset(set(r.vrids) - {"v_old"})))
        world, mapper = make_world(), CitationRefMapper()
        result = await prefetch(world, search_state(world), mapper)
        assert seen[0].ranked == ("v0", "v_old", "v1")
        assert set(result.virtual_record_id_to_result) == {"v0", "v1"}
        assert {r["virtualRecordId"] for r in result.tool_records} == {"v0", "v1"}
        assert {u["virtual_record_id"] for u in result.final_results} == {"v0", "v1"}
        for needle in ("v_old", "r-old1"):
            assert not holds(result, mapper, needle)

    @pytest.mark.asyncio
    async def test_no_reference_is_minted_for_a_dropped_record(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, lambda r: RetrievalReview(keep_vrids=frozenset({"v0"})))
        world = make_world()
        kept_only, full = CitationRefMapper(), CitationRefMapper()
        await prefetch(world, search_state(world), kept_only)
        monkeypatch.setattr(edition_services, "review_budget", lambda context: None)
        await prefetch(world, search_state(world), full)
        assert len(kept_only.ref_to_url) < len(full.ref_to_url)

    @pytest.mark.asyncio
    async def test_a_dropped_record_a_later_step_puts_back_in_the_record_map_is_dropped_again(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The record map can gain records after the hits are built (the tables a table points to).
        install(monkeypatch, lambda r: RetrievalReview(keep_vrids=frozenset({"v0", "v1"})))
        world = make_world()

        async def add_dropped(records: dict[str, Any], *_a: Any, **_k: Any) -> None:  # noqa: ANN401
            records["v_old"] = world.doc("v_old")

        kwargs = {
            "query": "q", "org_id": "o1", "user_id": "u1",
            "retrieval_service": SimpleNamespace(search_with_filters=world.search_with_filters),
            "graph_provider": AsyncMock(), "blob_store": MagicMock(), "filters": {"apps": ["app-1"], "kb": []},
            "limit": 10, "is_multimodal_llm": False, "previous_conversations": None,
            "logger": logging.getLogger("t"), "ref_mapper": CitationRefMapper(), "review_context": search_state(world),
        }
        with Rendering(), patch(f"{BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new=add_dropped):
            result = await prefetch_retrieval(**kwargs)
        assert result is not None
        assert set(result.virtual_record_id_to_result) == {"v0", "v1"}
        assert {r["virtualRecordId"] for r in result.tool_records} == {"v0", "v1"}


    @pytest.mark.asyncio
    async def test_a_table_the_review_left_out_does_not_come_back_as_a_kept_tables_relation(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The related tables of a kept SQL table are added with their DDL and sample rows; one the review left out is
        not among them. The enrichment is told which records the review left out, and adds what it adds otherwise."""
        install(monkeypatch, lambda r: RetrievalReview(keep_vrids=frozenset({"v0", "v1"})))
        world, mapper = make_world(), CitationRefMapper()
        told: list[set[str]] = []

        async def related(records: dict[str, Any], _blob: Any, _org: str, _graph: Any, ranked: list[dict[str, Any]],  # noqa: ANN401
                          *, withheld: Any = (), **_k: Any) -> None:  # noqa: ANN401
            told.append(set(withheld))
            if "v_old" not in withheld:  # as the enrichment adds a related table: its record and a DDL unit
                records["v_old"] = world.doc("v_old")
                ranked.append({**ranked[0], "virtual_record_id": "v_old", "content": "CANARY-DDL of the left-out table"})

        kwargs = {
            "query": "q", "org_id": "o1", "user_id": "u1",
            "retrieval_service": SimpleNamespace(search_with_filters=world.search_with_filters),
            "graph_provider": AsyncMock(), "blob_store": MagicMock(), "filters": {"apps": ["app-1"], "kb": []},
            "limit": 10, "is_multimodal_llm": False, "previous_conversations": None,
            "logger": logging.getLogger("t"), "ref_mapper": mapper, "review_context": search_state(world),
        }
        from app.modules.retrieval.context.builder import KnowledgeContextBuilder

        build, handed = KnowledgeContextBuilder.build, []

        async def build_seen(self: Any, *args: Any, withheld: Any = (), **kw: Any) -> Any:  # noqa: ANN401
            handed.append(set(withheld))
            return await build(self, *args, withheld=withheld, **kw)

        with Rendering(), patch(f"{BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new=related), \
                patch.object(KnowledgeContextBuilder, "build", build_seen):
            result = await prefetch_retrieval(**kwargs)
        assert result is not None
        # The context is built knowing what the review left out; a prefetch that adds no related tables
        # never runs the enrichment, and one that does tells it the same.
        assert handed == [{"v_old"}]
        assert all(t == {"v_old"} for t in told)
        for needle in ("CANARY-DDL", "v_old", "r-old1"):
            assert not holds(result, mapper, needle), needle


class TestTheChosenCopyIsCited:
    @pytest.mark.asyncio
    async def test_the_chosen_copy_is_the_one_in_the_context_and_the_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, lambda r: RetrievalReview(cite_as={"v_old": "r-old2"}))
        world, mapper = make_world(), CitationRefMapper()
        result = await prefetch(world, search_state(world), mapper)
        assert result.virtual_record_id_to_result["v_old"]["_key"] == "r-old2"
        assert "Record ID: r-old2" in result.formatted_context
        assert "Record ID: r-old1" not in result.formatted_context
        assert {r["_key"] for r in result.tool_records if r["virtualRecordId"] == "v_old"} == {"r-old2"}


class TestASecondSearch:
    @pytest.mark.asyncio
    async def test_the_chosen_records_are_searched_for_and_their_hits_reviewed_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = World({
            "v0": Rec("v0", ("r-v0",), score=0.9),
            "vc": Rec("vc", ("r-c1", "r-c2"), score=0.1),
            "vd": Rec("vd", ("r-d",), score=0.05),
        })
        world.cap = 1
        rounds: list[RetrievedResults] = []

        async def review(results: RetrievedResults) -> RetrievalReview:
            rounds.append(results)
            if results.allow_requery:
                await results.admission.admit(["vc", "vd"])
                return RetrievalReview(requery_record_ids=["r-c2"], cite_as={})
            return RetrievalReview(cite_as={"vc": "r-c2"})

        install(monkeypatch, review)
        mapper = CitationRefMapper()
        result = await prefetch(world, search_state(world), mapper)
        assert [r.allow_requery for r in rounds] == [True, False]
        assert rounds[1].ranked == ("vc",), "only the chosen record's hits are reviewed again"
        assert set(result.virtual_record_id_to_result) == {"v0", "vc"}
        assert result.virtual_record_id_to_result["vc"]["_key"] == "r-c2"
        assert world.calls[-1]["virtual_record_ids_from_tool"] == ["vc"]

    @staticmethod
    def _dropped_then_chosen(second: RetrievalReview | None) -> Any:  # noqa: ANN401
        """The first review keeps ``v0`` only and asks again for ``vb``, a hit it dropped; ``second`` answers the
        second search."""

        async def review(results: RetrievedResults) -> RetrievalReview | None:
            if results.allow_requery:
                await results.admission.admit(["vb"])
                return RetrievalReview(keep_vrids=frozenset({"v0"}), requery_record_ids=["r-b"])
            return second

        return review

    @pytest.mark.asyncio
    async def test_a_dropped_hit_the_second_review_accepts_is_shown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vb": Rec("vb", ("r-b",), score=0.8)})
        install(monkeypatch, self._dropped_then_chosen(None))
        result = await prefetch(world, search_state(world))
        assert world.calls[-1]["virtual_record_ids_from_tool"] == ["vb"]
        assert set(result.virtual_record_id_to_result) == {"v0", "vb"}
        assert {u["virtual_record_id"] for u in result.final_results} == {"v0", "vb"}

    @pytest.mark.asyncio
    async def test_a_dropped_hit_the_second_review_rejects_stays_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vb": Rec("vb", ("r-b",), score=0.8)})
        install(monkeypatch, self._dropped_then_chosen(RetrievalReview(keep_vrids=frozenset())))
        result = await prefetch(world, search_state(world))
        assert set(result.virtual_record_id_to_result) == {"v0"}
        assert {u["virtual_record_id"] for u in result.final_results} == {"v0"}

    @pytest.mark.asyncio
    async def test_the_second_search_keeps_the_code_vector_scope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vb": Rec("vb", ("r-b",), score=0.8)})
        install(monkeypatch, self._dropped_then_chosen(None))
        await prefetch(world, search_state(world), code_vector_scope="summary")
        assert [c.get("virtual_record_ids_from_tool") for c in world.calls] == [None, ["vb"]]
        assert [c.get("code_vector_scope") for c in world.calls] == ["summary", "summary"]

    @pytest.mark.asyncio
    async def test_the_first_reviews_cited_copy_stays_when_the_second_review_names_none(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vc": Rec("vc", ("r-c1", "r-c2"), score=0.8)})

        async def review(results: RetrievedResults) -> RetrievalReview | None:
            if results.allow_requery:
                await results.admission.admit(["vc"])
                return RetrievalReview(requery_record_ids=["r-c2"], cite_as={"vc": "r-c2"})
            return None

        install(monkeypatch, review)
        result = await prefetch(world, search_state(world))
        assert world.calls[-1]["virtual_record_ids_from_tool"] == ["vc"], "the second search found vc's default copy"
        assert result.virtual_record_id_to_result["vc"]["_key"] == "r-c2"
        assert "Record ID: r-c2" in result.formatted_context and "Record ID: r-c1" not in result.formatted_context

    @pytest.mark.asyncio
    async def test_a_failed_second_search_keeps_the_filter_and_says_so(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vc": Rec("vc", ("r-c",), score=0.1)})
        world.cap = 1

        async def review(results: RetrievedResults) -> RetrievalReview:
            await results.admission.admit(["vc"])
            return RetrievalReview(requery_record_ids=["r-c"])

        install(monkeypatch, review)
        original = world.search_with_filters

        async def failing(**kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("virtual_record_ids_from_tool"):
                return {"status_code": 503, "message": "down"}
            return await original(**kwargs)

        world.search_with_filters = failing  # type: ignore[method-assign]
        result = await prefetch(world, search_state(world))
        assert set(result.virtual_record_id_to_result) == {"v0"}
        assert result.review_notice == DEFAULT_REVIEW_NOTICE


class TestAStrictRequestWhoseReviewFails:
    @pytest.mark.asyncio
    async def test_the_whole_result_is_dropped_with_a_notice_the_answer_must_give(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(results: RetrievedResults) -> None:
            raise RuntimeError("down")

        install(monkeypatch, boom)
        world = make_world()
        state = search_state(world, review_strict=True)
        result = await prefetch(world, state)
        assert result.is_empty and result.formatted_context == "" and result.tool_records == []
        assert result.virtual_record_id_to_result == {} and result.final_results == []
        assert result.review_notice == DEFAULT_REVIEW_NOTICE
        assert review_notice_due(state), "the answer carries the notice whatever the model writes"
        goal = SimpleNamespace(constraints=[])
        apply_prefetch(SimpleNamespace(tool_state={}), goal, result, registry=MagicMock(), log=logging.getLogger("t"))
        assert goal.constraints == [review_notice_constraint(DEFAULT_REVIEW_NOTICE)]

    @pytest.mark.asyncio
    async def test_a_strict_request_with_no_review_budget_gets_nothing_and_the_notice(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = install(monkeypatch, None)
        monkeypatch.setattr(edition_services, "review_budget", lambda context: None)
        world = make_world()
        result = await prefetch(world, search_state(world, review_strict=True))
        assert result.is_empty and result.formatted_context == "" and result.tool_records == []
        assert result.virtual_record_id_to_result == {} and result.final_results == []
        assert result.review_notice == DEFAULT_REVIEW_NOTICE
        assert seen == []

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_strict_gets_the_unreviewed_result(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(results: RetrievedResults) -> None:
            raise RuntimeError("down")

        install(monkeypatch, boom)
        world = make_world()
        result = await prefetch(world, search_state(world))
        assert set(result.virtual_record_id_to_result) == {"v0", "v_old", "v1"}
        assert result.review_notice is None


class TestAnEmptySearch:
    """A search that answered with no hits (``EMPTY_RESPONSE`` is a 200, also when it ran out of time)."""

    @staticmethod
    def _empty() -> World:
        world = make_world()

        async def nothing(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            world.calls.append(kwargs)
            return {"status_code": 200, "status": "EMPTY_RESPONSE", "searchResults": [], "virtual_to_record_map": {}}

        world.search_with_filters = nothing  # type: ignore[method-assign]
        return world

    @pytest.mark.asyncio
    async def test_a_strict_request_whose_review_cannot_run_gets_the_notice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = install(monkeypatch, None)
        monkeypatch.setattr(edition_services, "review_budget", lambda context: None)
        world = self._empty()
        result = await prefetch(world, search_state(world, review_strict=True))
        assert result.is_empty and result.review_notice == DEFAULT_REVIEW_NOTICE and seen == []

    @pytest.mark.asyncio
    async def test_a_strict_request_whose_review_accepts_it_stays_empty_without_a_notice(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = install(monkeypatch, lambda r: RetrievalReview())
        world = self._empty()
        result = await prefetch(world, search_state(world, review_strict=True))
        assert result.is_empty and result.review_notice is None and len(seen) == 1

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_strict_is_not_reviewed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = install(monkeypatch, lambda r: RetrievalReview())
        world = self._empty()
        result = await prefetch(world, search_state(world))
        assert result.is_empty and result.review_notice is None and seen == []


class TestTheDefaultReviewChangesNothing:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["no state", "no review", "review returns None", "review keeps everything"])
    async def test_the_prefetch_equals_the_one_with_no_review(self, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
        world = make_world()
        plain_mapper = CitationRefMapper()
        plain = await prefetch(world, None, plain_mapper)
        mapper = CitationRefMapper()
        if mode == "review returns None":
            install(monkeypatch, None)
        elif mode == "review keeps everything":
            install(monkeypatch, lambda r: RetrievalReview())
        result = await prefetch(world, None if mode == "no state" else search_state(world), mapper)
        assert dataclasses.replace(result, citation_ref_mapper=None) == dataclasses.replace(  # type: ignore[arg-type]
            plain, citation_ref_mapper=None,
        )
        assert mapper.ref_to_url == plain_mapper.ref_to_url
        assert result.review_notice is None

    @pytest.mark.asyncio
    async def test_no_extra_argument_reaches_the_retrieval_service_when_nothing_is_reviewed(self) -> None:
        world = make_world()
        await prefetch(world, search_state(world))
        assert all("admission_sink" not in call for call in world.calls)


class TestTheTurnsStateReachesTheReview:
    """``start_prefetch`` hands the turn's own state to the review: it is what makes a request strict, and what the
    review reads the request from."""

    @staticmethod
    async def _started(world: World, state: dict[str, Any]) -> PrefetchResult | None:
        from app.agents.chat_modes.setup import start_prefetch

        setup = SimpleNamespace(
            query_info={"query": "q", "filters": {"apps": ["app-1"], "kb": []}, "limit": 10},
            blob_store=MagicMock(), ref_mapper=CitationRefMapper(),
        )
        context = SimpleNamespace(org_id="o1", user_id="u1", user_info={}, tool_state=state)
        with Rendering(), patch(f"{BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new=AsyncMock()):
            started = start_prefetch(
                setup, context, SimpleNamespace(prefetch_retrieval=True),  # type: ignore[arg-type]
                retrieval_service=SimpleNamespace(search_with_filters=world.search_with_filters),
                graph_provider=AsyncMock(), is_multimodal_llm=False, log=logging.getLogger("t"),
            )
            assert started is not None
            return await started

    @pytest.mark.asyncio
    async def test_the_review_is_given_the_turns_own_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        contexts: list[Any] = []

        async def review_retrieved(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
            contexts.append(context)
            return RetrievalReview(keep_vrids=frozenset(set(results.vrids) - {"v_old"}))

        monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
        monkeypatch.setattr(edition_services, "review_retrieved", stamped(review_retrieved))
        state: dict[str, Any] = {"org_id": "o1", "marker": object()}
        result = await self._started(make_world(), state)
        assert result is not None and "v_old" not in result.virtual_record_id_to_result
        assert len(contexts) == 1 and contexts[0] is state

    @pytest.mark.asyncio
    async def test_a_strict_turn_whose_review_fails_shows_nothing_of_what_it_found(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def review_retrieved(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
            raise RuntimeError("down")

        monkeypatch.setattr(edition_services, "review_budget", lambda context: 0.0)
        monkeypatch.setattr(edition_services, "review_retrieved", stamped(review_retrieved))
        result = await self._started(make_world(), {"org_id": "o1", "review_strict": True})
        assert result is not None and not result.final_results and not result.virtual_record_id_to_result
        assert result.review_notice == DEFAULT_REVIEW_NOTICE


class TestTheSecondSearchKeepsTheTurnsBoundsAndItsReviewsVerdict:
    @pytest.mark.asyncio
    async def test_the_second_search_keeps_the_turns_dates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from tests.support.retrieved_review_world import ms

        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vb": Rec("vb", ("r-b",), score=0.8)})
        install(monkeypatch, TestASecondSearch._dropped_then_chosen(None))
        dates = {"source_created_after_ms": ms("2026-01-01"), "source_created_before_ms": ms("2026-01-31")}
        await prefetch(world, search_state(world), time_range=dates)
        assert [c.get("virtual_record_ids_from_tool") for c in world.calls] == [None, ["vb"]]
        assert [c.get("time_range") for c in world.calls] == [dates, dates]

    @pytest.mark.asyncio
    async def test_a_record_only_the_second_review_rejected_is_withheld_from_the_enrichment(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        world = World({"v0": Rec("v0", ("r-v0",), score=0.9), "vc": Rec("vc", ("r-c",), score=0.1)})
        world.cap = 1

        async def review(results: RetrievedResults) -> RetrievalReview:
            if results.allow_requery:
                await results.admission.admit(["vc"])
                return RetrievalReview(requery_record_ids=["r-c"])
            return RetrievalReview(keep_vrids=frozenset())

        install(monkeypatch, review)
        from app.modules.retrieval.context.builder import KnowledgeContextBuilder

        build, handed = KnowledgeContextBuilder.build, []

        async def build_seen(self: Any, *args: Any, withheld: Any = (), **kw: Any) -> Any:  # noqa: ANN401
            handed.append(set(withheld))
            return await build(self, *args, withheld=withheld, **kw)

        with patch.object(KnowledgeContextBuilder, "build", build_seen):
            result = await prefetch(world, search_state(world))
        assert world.calls[-1]["virtual_record_ids_from_tool"] == ["vc"]
        assert set(result.virtual_record_id_to_result) == {"v0"}
        assert handed == [{"vc"}]
