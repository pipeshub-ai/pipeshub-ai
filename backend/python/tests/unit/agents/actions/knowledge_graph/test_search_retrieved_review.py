"""The knowledge search and the timeline search review what they found before they show or remember any of it.

``edition_services.review_retrieved`` is stood in for here with small reviews. These run the real context
pipeline and renderer; only retrieval, blob loading and graph enrichment are stood in for
(``tests/support/retrieved_review_world.py``).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.agents.actions.knowledge_graph.ops.timeline import execute_timeline_search
from app.modules.retrieval import retrieved_review as rr
from app.modules.retrieval.retrieved_review import (
    DEFAULT_REVIEW_NOTICE,
    RetrievalReview,
    RetrievedResults,
)
from app.modules.retrieval.title_hits import UnindexedMatch
from tests.support.bound_org import bind_test_org
from tests.support.retrieved_review_world import (
    SEARCH,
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

DATES = {"created_after": "2026-01-01", "created_before": "2026-01-12"}


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TARGETED_RETRIEVAL", "false")


def install(monkeypatch: pytest.MonkeyPatch, review: Any = None, budget: float | None = 0.0) -> list[RetrievedResults]:  # noqa: ANN401
    """Give the request a review (``review(results)``, sync or async); returns what it was shown."""
    seen: list[RetrievedResults] = []

    async def review_retrieved(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
        seen.append(results)
        if review is None:
            return None
        answer = review(results)
        if hasattr(answer, "__await__"):
            answer = await answer
        return answer

    monkeypatch.setattr(edition_services, "review_budget", lambda context: budget)
    monkeypatch.setattr(edition_services, "review_retrieved", stamped(review_retrieved))
    return seen


def keep_all_but(*dropped: str) -> Any:  # noqa: ANN401
    return lambda results: RetrievalReview(keep_vrids=frozenset(set(results.vrids) - set(dropped)))


def world() -> World:
    return World({"v0": Rec("v0", ("r-v0",), score=0.9), "v_old": Rec("v_old", ("r-old",), score=0.8)})


def remembered(state: dict[str, Any]) -> str:
    """Everything the tool keeps about what it showed, as text."""
    plan = state.get("fetch_plan")
    return json.dumps({
        "refs": sorted(map(str, getattr(state.get("citation_ref_mapper"), "ref_to_url", {}).values())),
        "vr": sorted(state.get("virtual_record_id_to_result", {})),
        "tool_records": [r.get("virtualRecordId") for r in state.get("tool_records", [])],
        "final": [u.get("virtual_record_id") for u in state.get("final_results", [])],
        "known": sorted(state.get("known_record_ids", ())),
        "retrieved_by": sorted(state.get("retrieved_by", {})),
        "plan": repr(plan),
        "coverage": repr(state.get("fetch_coverage")),
    }, default=str)


class TestRankedHits:
    @pytest.mark.asyncio
    async def test_a_record_the_review_drops_is_nowhere_in_the_text_or_the_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, keep_all_but("v_old"))
        state = search_state(world())
        with Rendering():
            text = await execute_search(state, "q")
        assert "v0" in text
        for needle in ("v_old", "r-old"):
            assert needle not in text
            assert needle not in remembered(state)

    @pytest.mark.asyncio
    async def test_the_review_is_shown_every_record_before_anything_is_rendered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        refs_at_review: list[int] = []
        state = search_state(world())

        def review(results: RetrievedResults) -> None:
            mapper = state.get("citation_ref_mapper")
            refs_at_review.append(len(getattr(mapper, "ref_to_url", {}) or {}))
            state_at_review.append(dict(state))

        state_at_review: list[dict[str, Any]] = []
        seen = install(monkeypatch, review)
        with Rendering():
            await execute_search(state, "q")
        assert seen[0].ranked == ("v0", "v_old")
        assert refs_at_review == [0], "no reference was minted before the review"
        assert not state_at_review[0].get("tool_records")
        assert not state_at_review[0].get("virtual_record_id_to_result")


class TestEveryRecordNamingChannel:
    """A record only a keyword hint, a match outside the dates or a match by name names is reviewed too."""

    @pytest.mark.asyncio
    async def test_a_record_named_only_by_a_keyword_hint_is_dropped_everywhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = install(monkeypatch, keep_all_but("g_old"))
        state = search_state(world(), config_service=MagicMock())
        merged: list[list[str]] = []

        async def merge(**kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            raws = [raw["virtual_record_id"] for raw in kwargs["raw_records"]]
            merged.append(raws)
            for vrid in raws:
                kwargs["virtual_record_id_to_result"][vrid] = {
                    "_key": f"r-{vrid}", "recordName": f"Grep doc {vrid}", "virtualRecordId": vrid, "recordType": "FILE",
                }
            return [{"virtual_record_id": vrid, "source": "pattern_match"} for vrid in raws]

        grep = [{"virtual_record_id": "g_old"}, {"virtual_record_id": "g_ok"}]
        with Rendering(), patch(f"{SEARCH}.run_pattern_match_with_llm_grep", AsyncMock(return_value=grep)), \
                patch(f"{SEARCH}.merge_pattern_match_results", side_effect=merge):
            text = await execute_search(state, "q")
        assert seen[0].keyword == ("g_old", "g_ok")
        assert merged == [["g_ok"]], "the dropped record never reached the merge"
        assert "Grep doc g_ok" in text
        for needle in ("g_old", "r-g_old"):
            assert needle not in text
            assert needle not in remembered(state)

    @pytest.mark.asyncio
    async def test_a_record_named_only_by_a_match_by_name_is_dropped_everywhere(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen = install(monkeypatch, keep_all_but("u_old"))
        state = search_state(world(), entity_vector_store=object())
        titles = [
            UnindexedMatch("r-u_old", "Old plan", 0.9, "QUEUED", virtual_record_id="u_old"),
            UnindexedMatch("r-u_ok", "Plan", 0.9, "QUEUED", virtual_record_id="u_ok"),
        ]
        with Rendering(), patch(f"{SEARCH}.load_entity_access_context", AsyncMock(return_value=MagicMock())), \
                patch(f"{SEARCH}.find_title_matches", AsyncMock(return_value=titles)):
            text = await execute_search(state, "q")
        assert seen[0].unindexed == ("u_old", "u_ok")
        assert "r-u_ok" in text
        for needle in ("u_old", "r-u_old", "Old plan"):
            assert needle not in text
            assert needle not in remembered(state)

    @pytest.mark.asyncio
    async def test_a_record_named_only_by_a_match_outside_the_dates_is_dropped_everywhere(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        w = World({
            "v0": Rec("v0", ("r-v0",), created="2026-01-05", score=0.9),
            "o_old": Rec("o_old", ("r-o_old",), created="2025-06-01", score=0.8),
            "o_ok": Rec("o_ok", ("r-o_ok",), created="2025-07-01", score=0.7),
        })
        seen = install(monkeypatch, keep_all_but("o_old"))
        state = search_state(w)
        with Rendering():
            text = await execute_search(state, "q", **DATES)
        assert seen[0].ranked == ("v0",)
        assert seen[0].outside_dates == ("o_old", "o_ok")
        assert "r-o_ok" in text
        for needle in ("o_old", "r-o_old"):
            assert needle not in text
            assert needle not in remembered(state)

    @pytest.mark.asyncio
    async def test_a_record_with_no_virtual_record_id_is_not_one_a_review_can_name_and_stays(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = install(monkeypatch, keep_all_but())
        state = search_state(world(), entity_vector_store=object())
        titles = [UnindexedMatch("r-bare", "Bare record", 0.9, "QUEUED")]
        with Rendering(), patch(f"{SEARCH}.load_entity_access_context", AsyncMock(return_value=MagicMock())), \
                patch(f"{SEARCH}.find_title_matches", AsyncMock(return_value=titles)):
            text = await execute_search(state, "q")
        assert seen[0].unindexed == ()
        assert "r-bare" in text


class TestAutomaticTimelineRoute:
    @pytest.mark.asyncio
    async def test_a_dated_search_over_a_long_span_is_reviewed_and_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = World({
            "v0": Rec("v0", ("r-v0",), created="2026-03-05", score=0.9),
            "v_old": Rec("v_old", ("r-old",), created="2026-04-05", score=0.8),
        })
        seen = install(monkeypatch, keep_all_but("v_old"))
        state = search_state(w)
        with Rendering():
            text = await execute_search(state, "q", created_after="2026-01-01", created_before="2026-06-30")
        assert text.startswith("Timeline for")
        assert len(seen) == 1 and set(seen[0].ranked) == {"v0", "v_old"}
        assert "v_old" not in text and "r-old" not in text
        assert "v_old" not in remembered(state)

    @pytest.mark.asyncio
    async def test_the_timeline_tool_is_reviewed_and_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = World({
            "v0": Rec("v0", ("r-v0",), created="2026-03-05", score=0.9),
            "v_old": Rec("v_old", ("r-old",), created="2026-04-05", score=0.8),
        })
        seen = install(monkeypatch, keep_all_but("v_old"))
        state = search_state(w)
        with Rendering():
            text = await execute_timeline_search(state, "q", start="2026-01-01", end="2026-06-30")
        assert len(seen) == 1
        assert "v0" in text and "v_old" not in text and "r-old" not in text
        assert "v_old" not in remembered(state)

    @pytest.mark.asyncio
    async def test_a_match_outside_the_span_is_filtered_in_the_timeline_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = World({
            "v0": Rec("v0", ("r-v0",), created="2026-03-05", score=0.9),
            "o_old": Rec("o_old", ("r-o_old",), created="2025-01-01", score=0.8),
            "o_ok": Rec("o_ok", ("r-o_ok",), created="2025-02-01", score=0.7),
        })
        seen = install(monkeypatch, keep_all_but("o_old"))
        state = search_state(w)
        with Rendering():
            text = await execute_timeline_search(state, "q", start="2026-03-01", end="2026-04-30")
        assert seen[0].outside_dates == ("o_old", "o_ok")
        assert "r-o_ok" in text
        assert "o_old" not in text and "o_old" not in remembered(state)


class TestTheDefaultReviewChangesNothing:
    async def _search(self, mode: str) -> tuple[Any, dict[str, Any], int]:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("TARGETED_RETRIEVAL", "false")
            if mode == "no review":
                mp.setattr(edition_services, "review_budget", lambda context: None)
            elif mode == "review returns None":
                install(mp, None)
            elif mode == "review keeps everything":
                install(mp, lambda results: RetrievalReview())
            w = World({
                "v0": Rec("v0", ("r-v0", "r-v0b"), score=0.9), "v1": Rec("v1", ("r-v1",), score=0.8),
                "o1": Rec("o1", ("r-o1",), created="2025-06-01", score=0.5),
            })
            state = search_state(w)
            with Rendering():
                text = await execute_search(state, "q", **DATES)
            return text, state, len(w.calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["no review", "review returns None", "review keeps everything"])
    async def test_search_output_and_state_equal_the_seam_default(self, mode: str) -> None:
        base_text, base_state, base_calls = await self._search("seam default")
        text, state, calls = await self._search(mode)
        assert text == base_text
        assert remembered(state) == remembered(base_state)
        assert calls == base_calls

    @pytest.mark.asyncio
    async def test_the_default_seam_is_not_asked_for_a_budget_that_costs_anything(self) -> None:
        assert edition_services.review_budget({}) is None
        assert await edition_services.review_retrieved({}, "c", MagicMock(), 0.0) is None

    @pytest.mark.asyncio
    async def test_the_default_search_passes_no_extra_argument_to_the_retrieval_service(self) -> None:
        w = world()
        state = search_state(w)
        with Rendering():
            await execute_search(state, "q")
        assert all("admission_sink" not in call for call in w.calls)


class TestStrictRequests:
    @pytest.mark.asyncio
    async def test_a_failed_review_in_a_strict_request_drops_the_whole_call_and_shows_the_notice(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(results: RetrievedResults) -> None:
            raise RuntimeError("review down")

        install(monkeypatch, boom)
        state = search_state(world(), review_strict=True)
        with Rendering():
            text = await execute_search(state, "q")
        assert json.loads(text) == {
            "status": "success", "message": DEFAULT_REVIEW_NOTICE, "results": [], "result_count": 0,
        }
        assert not state.get("tool_records") and not state.get("virtual_record_id_to_result")
        assert not state.get("final_results")
        assert rr.review_notice_due(state), "the answer carries the notice whatever the model writes"

    @pytest.mark.asyncio
    async def test_a_strict_request_with_no_review_budget_drops_the_whole_call_and_shows_the_notice(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = install(monkeypatch, None, budget=None)
        state = search_state(world(), review_strict=True)
        with Rendering():
            text = await execute_search(state, "q")
        assert json.loads(text) == {
            "status": "success", "message": DEFAULT_REVIEW_NOTICE, "results": [], "result_count": 0,
        }
        assert seen == [], "no review was run, none could be"
        assert not state.get("tool_records") and not state.get("final_results")

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_strict_with_no_review_budget_shows_the_call_as_it_is(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        install(monkeypatch, None, budget=None)
        with Rendering():
            text = await execute_search(search_state(world()), "q")
        assert "Record ID: r-v0" in text

    @pytest.mark.asyncio
    async def test_a_failed_review_in_a_request_that_is_not_strict_shows_the_call_as_it_is(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def boom(results: RetrievedResults) -> None:
            raise RuntimeError("review down")

        install(monkeypatch, boom)
        state = search_state(world())
        with Rendering():
            text = await execute_search(state, "q")
        plain_state = search_state(world())
        monkeypatch.setattr(edition_services, "review_budget", lambda context: None)
        with Rendering():
            plain = await execute_search(plain_state, "q")
        assert text == plain
        assert remembered(state) == remembered(plain_state)


def copies_world() -> World:
    return World({
        "v0": Rec("v0", ("r-v0",), score=0.9),
        "va": Rec("va", ("r-a1", "r-a2"), score=0.8),
        "vc": Rec("vc", ("r-c",), score=0.1),
    })


class TestTheChosenCopyAndTheSecondSearch:
    @pytest.mark.asyncio
    async def test_the_chosen_copy_is_the_one_cited_and_remembered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def review(results: RetrievedResults) -> RetrievalReview:
            await results.admission.admit(["va"])
            return RetrievalReview(cite_as={"va": "r-a2"}, disclose=["r-a1"])

        install(monkeypatch, review)
        state = search_state(copies_world())
        with Rendering():
            text = await execute_search(state, "q")
        assert "Record ID: r-a2" in text and "Record ID: r-a1" not in text
        assert {r["_key"] for r in state["tool_records"] if r["virtualRecordId"] == "va"} == {"r-a2"}
        assert state["review_disclosed"] == ("r-a1",)

    @pytest.mark.asyncio
    async def test_a_chosen_record_the_search_did_not_return_is_searched_for_inside_the_call(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        w = copies_world()
        w.cap = 2

        async def review(results: RetrievedResults) -> RetrievalReview:
            if results.allow_requery:
                await results.admission.admit(["vc"])
                return RetrievalReview(requery_record_ids=["r-c"])
            return RetrievalReview()

        install(monkeypatch, review)
        state = search_state(w)
        with Rendering():
            text = await execute_search(state, "q")
        assert "Record ID: r-c" in text
        assert w.calls[-1]["virtual_record_ids_from_tool"] == ["vc"]
        assert w.calls[-1]["filter_groups"] == w.calls[0]["filter_groups"], "the call's own scope stays"

    @pytest.mark.asyncio
    async def test_a_failed_second_search_keeps_the_filter_and_puts_the_notice_in_the_result(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        w = copies_world()
        w.cap = 2

        async def review(results: RetrievedResults) -> RetrievalReview:
            await results.admission.admit(["vc"])
            return RetrievalReview(keep_vrids=frozenset({"v0"}), requery_record_ids=["r-c"])

        install(monkeypatch, review)
        original = w.search_with_filters

        async def failing(**kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("virtual_record_ids_from_tool") == ["vc"]:
                raise RuntimeError("down")
            return await original(**kwargs)

        w.search_with_filters = failing  # type: ignore[method-assign]
        state = search_state(w)
        with Rendering():
            text = await execute_search(state, "q")
        assert "Record ID: r-v0" in text and DEFAULT_REVIEW_NOTICE in text
        assert "r-a1" not in text and "r-c" not in text, "content of records the review did not keep is never shown"
        assert set(state["virtual_record_id_to_result"]) == {"v0"}

    @pytest.mark.asyncio
    async def test_the_timeline_searches_for_a_chosen_record_and_files_it_by_its_date(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        w = World({
            "v0": Rec("v0", ("r-v0",), created="2026-03-05", score=0.9),
            "vc": Rec("vc", ("r-c",), created="2026-04-20", score=0.1),
        })
        w.hidden = frozenset({"vc"})

        async def review(results: RetrievedResults) -> RetrievalReview:
            if results.allow_requery:
                await results.admission.admit(["vc"])
                return RetrievalReview(requery_record_ids=["r-c"])
            return RetrievalReview()

        install(monkeypatch, review)
        state = search_state(w)
        with Rendering():
            text = await execute_timeline_search(state, "q", start="2026-03-01", end="2026-04-30")
        assert "Record ID: r-c" in text
        assert text.index("March 2026") < text.index("Record ID: r-v0") < text.index("April 2026") < text.index("Record ID: r-c")

    @pytest.mark.asyncio
    async def test_a_strict_timeline_with_no_review_budget_drops_it_with_the_notice(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen = install(monkeypatch, None, budget=None)
        w = World({"v0": Rec("v0", ("r-v0",), created="2026-03-05")})
        state = search_state(w, review_strict=True)
        with Rendering():
            text = await execute_timeline_search(state, "q", start="2026-03-01", end="2026-04-30")
        assert json.loads(text)["message"] == DEFAULT_REVIEW_NOTICE
        assert seen == []
        assert not state.get("tool_records") and not state.get("final_results")

    @pytest.mark.asyncio
    async def test_a_failed_review_in_a_strict_timeline_drops_it_with_the_notice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(results: RetrievedResults) -> None:
            raise RuntimeError("down")

        install(monkeypatch, boom)
        w = World({"v0": Rec("v0", ("r-v0",), created="2026-03-05")})
        state = search_state(w, review_strict=True)
        with Rendering():
            text = await execute_timeline_search(state, "q", start="2026-03-01", end="2026-04-30")
        assert json.loads(text)["message"] == DEFAULT_REVIEW_NOTICE
        assert not state.get("tool_records") and not state.get("final_results")
        assert rr.review_notice_due(state), "the answer carries the notice whatever the model writes"


class TestTheSearchCallKeepsEveryOption:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["summary", None])
    @pytest.mark.parametrize("reviewing", [True, False])
    async def test_the_code_scope_and_the_review_sink_reach_the_retrieval_call(
        self, monkeypatch: pytest.MonkeyPatch, scope: str | None, reviewing: bool,
    ) -> None:
        if reviewing:
            install(monkeypatch, None)
        w = World({"v0": Rec("v0", ("r-v0",), score=0.9), "v1": Rec("v1", ("r-v1",), score=0.8)})
        state = search_state(w, **({"code_vector_scope": scope} if scope else {}))
        with Rendering():
            await execute_search(state, "q")
        assert w.calls
        for call in w.calls:
            assert call.get("code_vector_scope") == scope
            assert ("admission_sink" in call) is reviewing


BUILDER = "app.modules.retrieval.context.builder"


def _resolving(state: dict[str, Any], vrid_of: dict[str, str]) -> None:
    state["graph_provider"].get_virtual_record_ids_for_record_ids = AsyncMock(
        side_effect=lambda ids, *_a, **_k: {rid: vrid_of[rid] for rid in ids if rid in vrid_of},
    )


class TestWhatTheReviewLeftOutIsNotNamedInsideAKeptRecord:
    """A kept record's header names its parent, its relations and the records that link to it: none of them is one
    the review left out, though the person could read it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["search", "timeline"])
    async def test_no_enrichment_admits_a_record_the_review_dropped(self, monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
        w = World({
            "v0": Rec("v0", ("r-v0",), created="2026-03-05", score=0.9),
            "v_old": Rec("v_old", ("r-old",), created="2026-03-06", score=0.8),
        })
        install(monkeypatch, keep_all_but("v_old"))
        state = search_state(w)
        _resolving(state, {"r-v0": "v0", "r-old": "v_old"})
        links, graph = AsyncMock(), AsyncMock()
        with Rendering(), patch(f"{BUILDER}.enrich_records_with_address_links", links), \
                patch(f"{BUILDER}.enrich_records_with_graph_context", graph):
            if tool == "search":
                await execute_search(state, "q")
            else:
                await execute_timeline_search(state, "q", start="2026-03-01", end="2026-04-30")
        for enrich in (links, graph):
            admit = enrich.await_args.kwargs["admit_ids"]
            assert await admit({"r-old", "r-v0", "folder-1"}) == {"r-v0", "folder-1"}

    @pytest.mark.asyncio
    async def test_a_record_that_cannot_be_resolved_fails_the_enrichment_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, keep_all_but("v_old"))
        state = search_state(world())
        state["graph_provider"].get_virtual_record_ids_for_record_ids = AsyncMock(side_effect=RuntimeError("down"))
        links = AsyncMock()
        with Rendering(), patch(f"{BUILDER}.enrich_records_with_address_links", links):
            await execute_search(state, "q")
        with pytest.raises(RuntimeError):
            await links.await_args.kwargs["admit_ids"]({"r-v0"})

    @pytest.mark.asyncio
    async def test_a_record_the_second_review_rejected_is_withheld_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = copies_world()
        w.cap = 2

        async def review(results: RetrievedResults) -> RetrievalReview:
            if results.allow_requery:
                await results.admission.admit(["vc"])
                return RetrievalReview(requery_record_ids=["r-c"])
            return RetrievalReview(keep_vrids=frozenset())

        install(monkeypatch, review)
        state = search_state(w)
        _resolving(state, {"r-v0": "v0", "r-a1": "va", "r-c": "vc"})
        links = AsyncMock()
        with Rendering(), patch(f"{BUILDER}.enrich_records_with_address_links", links):
            text = await execute_search(state, "q")
        assert "r-c" not in text
        assert await links.await_args.kwargs["admit_ids"]({"r-c", "r-v0"}) == {"r-v0"}


class TestTheChosenCopyInEveryChannel:
    @pytest.mark.asyncio
    async def test_a_keyword_only_match_is_merged_as_the_copy_the_review_chose(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = World({"v0": Rec("v0", ("r-v0",), score=0.9), "g": Rec("g", ("r-g1", "r-g2"))}, hidden=frozenset({"g"}))
        install(monkeypatch, lambda results: RetrievalReview(cite_as={"g": "r-g2"}))
        state = search_state(w, config_service=MagicMock())
        asked: list[Any] = []

        async def merge(**kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            asked.append(kwargs.get("cite_as"))
            return []

        with Rendering(), patch(f"{SEARCH}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[{"virtual_record_id": "g"}])), \
                patch(f"{SEARCH}.merge_pattern_match_results", side_effect=merge):
            await execute_search(state, "q")
        assert asked and asked[0].get("g") == "r-g2"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("searchable", [False, True])
    async def test_a_match_by_name_shows_the_copy_the_review_chose(self, monkeypatch: pytest.MonkeyPatch, searchable: bool) -> None:
        w = World({"v0": Rec("v0", ("r-v0",), score=0.9), "u": Rec("u", ("r-u1", "r-u2"))}, hidden=frozenset({"u"}))
        install(monkeypatch, lambda results: RetrievalReview(cite_as={"u": "r-u2"}))
        state = search_state(w, entity_vector_store=object())
        read = state["graph_provider"].get_records_by_record_ids

        async def with_status(record_ids: list[str], org_id: str, *a: Any, **k: Any) -> list[dict]:  # noqa: ANN401
            docs = await read(record_ids, org_id, *a, **k)
            return [{**d, "indexingStatus": "COMPLETED" if searchable else "QUEUED"} for d in docs]

        state["graph_provider"].get_records_by_record_ids = with_status
        titles = [UnindexedMatch("r-u1", "Plan one", 0.9, "QUEUED", virtual_record_id="u")]
        with Rendering(), patch(f"{SEARCH}.load_entity_access_context", AsyncMock(return_value=MagicMock())), \
                patch(f"{SEARCH}.find_title_matches", AsyncMock(return_value=titles)):
            text = await execute_search(state, "q")
        assert "r-u1" not in text and "Plan one" not in text
        # A copy whose content is searchable is no match by name only.
        assert ("r-u2" in text) is not searchable


class TestWhatTheReviewLeftOutIsNotPending:
    @pytest.mark.asyncio
    async def test_a_picked_record_the_review_dropped_is_not_named_as_still_indexing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, keep_all_but("u_old"))
        state = search_state(world(), entity_vector_store=object())
        titles = [UnindexedMatch("r-u_old", "Old plan", 0.9, "QUEUED", virtual_record_id="u_old")]
        pending = AsyncMock(return_value=[])
        with Rendering(), patch(f"{SEARCH}.load_entity_access_context", AsyncMock(return_value=MagicMock())), \
                patch(f"{SEARCH}.find_title_matches", AsyncMock(return_value=titles)), \
                patch(f"{SEARCH}.targeted_records", return_value=["r-u_old", "r-pick"]), \
                patch(f"{SEARCH}.pending_records", pending):
            await execute_search(state, "q")
        assert pending.await_args_list
        assert all(call.args[1] == ["r-pick"] for call in pending.await_args_list)


class TestAFailedSecondSearchKeepsTheMatchesOutsideTheDates:
    def _world(self) -> World:
        return World({
            "v0": Rec("v0", ("r-v0",), created="2026-03-05", score=0.9),
            "o_ok": Rec("o_ok", ("r-o_ok",), created="2025-02-01", score=0.7),
        })

    def _install(self, monkeypatch: pytest.MonkeyPatch, w: World) -> None:
        async def review(results: RetrievalReview) -> RetrievalReview:
            await results.admission.admit(["v0"])
            return RetrievalReview(keep_vrids=frozenset({"o_ok"}), requery_record_ids=["r-v0"])

        install(monkeypatch, review)
        original = w.search_with_filters

        async def failing(**kwargs: Any) -> Any:  # noqa: ANN401
            if kwargs.get("virtual_record_ids_from_tool") == ["v0"]:
                raise RuntimeError("down")
            return await original(**kwargs)

        w.search_with_filters = failing  # type: ignore[method-assign]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["search", "timeline"])
    async def test_the_kept_match_is_shown_with_the_notice(self, monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
        w = self._world()
        self._install(monkeypatch, w)
        state = search_state(w)
        with Rendering():
            if tool == "search":
                text = await execute_search(state, "q", created_after="2026-03-01", created_before="2026-03-10")
            else:
                text = await execute_timeline_search(state, "q", start="2026-03-01", end="2026-04-30")
        assert "r-o_ok" in text
        assert DEFAULT_REVIEW_NOTICE in text
        assert "r-v0" not in text


class TestALocationNamesNoParentTheReviewLeftOut:
    @staticmethod
    async def _located(records: dict[str, Any], admit: Any) -> dict[str, Any]:  # noqa: ANN401
        from app.modules.retrieval.context.builder import keep_locations_not_withheld

        await keep_locations_not_withheld(records.values(), admit)
        return records

    @staticmethod
    def _records() -> dict[str, Any]:
        return {
            "va": {"context_metadata": "Record ID: r-a\nLocation: Parent B (Record ID: r-b)\nName: A"},
            "vc": {"context_metadata": "Record ID: r-c\nLocation: Docs (Record Group ID: g-1)\nName: C"},
        }

    @pytest.mark.asyncio
    async def test_a_withheld_parent_leaves_the_location_and_a_folder_stays(self) -> None:
        from app.modules.retrieval.context.builder import withholding

        graph = AsyncMock()
        graph.get_virtual_record_ids_for_record_ids = AsyncMock(return_value={"r-b": "vb"})
        records = await self._located(self._records(), withholding(None, frozenset({"vb"}), graph))
        assert "r-b" not in records["va"]["context_metadata"] and "Name: A" in records["va"]["context_metadata"]
        assert "Location: Docs (Record Group ID: g-1)" in records["vc"]["context_metadata"]

    @pytest.mark.asyncio
    async def test_when_the_ids_cannot_be_resolved_no_location_stays(self) -> None:
        from app.modules.retrieval.context.builder import withholding

        graph = AsyncMock()
        graph.get_virtual_record_ids_for_record_ids = AsyncMock(side_effect=RuntimeError("down"))
        records = await self._located(self._records(), withholding(None, frozenset({"vb"}), graph))
        assert all("Location:" not in r["context_metadata"] for r in records.values())

    @pytest.mark.asyncio
    async def test_the_search_drops_the_location_naming_a_record_the_review_left_out(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.support.retrieved_review_world import flatten_world

        async def located(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            units = await flatten_world(*args, **kwargs)
            vr_map = args[4]
            if "v0" in vr_map:
                vr_map["v0"]["context_metadata"] += "\nLocation: Old plan (Record ID: r-old)"
            return units

        install(monkeypatch, keep_all_but("v_old"))
        state = search_state(world())
        _resolving(state, {"r-v0": "v0", "r-old": "v_old"})
        with Rendering(), patch(f"{BUILDER}.get_flattened_results", side_effect=located):
            text = await execute_search(state, "q")
        assert "Record ID: r-v0" in text
        assert "r-old" not in text
