"""What ``review_call`` does with the answer of ``edition_services.review_retrieved``: it applies a valid answer
whole, and anything else (an error, a late answer, an answer that does not hold up) it treats as no review, counted,
or, in a strict request, as a reason to drop the call's results. Every outcome waits for the call's deadline.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from app import edition_services
from app.modules.retrieval import retrieved_review as rr
from app.modules.retrieval.retrieved_review import (
    DEFAULT_REVIEW_NOTICE,
    MAX_DISCLOSED,
    CallReview,
    Requeried,
    RetrievalReview,
    RetrievedResults,
    ReviewAdmission,
    merge_requeried,
    requery_chosen,
    review_call,
)
from tests.support.bound_org import bind_test_org
from tests.support.log_capture import assert_text_free
from tests.support.retrieved_review_world import Rec, World, _Admission
from tests.support.review_seam import ReviewClock, stamped


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    """The org the request is bound to; the world's records live there."""
    yield from bind_test_org("o1")

BUDGET = 0.5
Seam = Callable[..., None]


def make_world() -> World:
    return World({
        "v0": Rec("v0", ("r-v0",), score=0.9),
        "va": Rec("va", ("r-a1", "r-a2"), score=0.8),
        "vb": Rec("vb", ("r-b",), score=0.7),
        "vx": Rec("vx", ("r-x",), score=0.6),
    })


def results_for(world: World, ranked: tuple[str, ...] = ("v0", "va", "vb"), **kwargs: Any) -> RetrievedResults:  # noqa: ANN401
    admission = ReviewAdmission(
        [_Admission(world, {})], {v: min(world.records[v].copies) for v in ranked},
    )
    return RetrievedResults(ranked=ranked, admission=admission, **kwargs)


async def call_review(context: Any, call_id: str, results: RetrievedResults, **kwargs: Any) -> CallReview:  # noqa: ANN401
    """``review_call`` as a caller makes it: the deadline taken when the results are known, i.e. now."""
    return await review_call(context, call_id, results, rr.review_deadline(context), **kwargs)


@pytest.fixture
def seam(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Install a review: ``seam(answer)`` where answer is a value, an exception to raise or an async function. A
    review that names a copy to cite reads it first (``read_cited``), as a real one must."""
    monkeypatch.setattr(edition_services, "review_budget", lambda context: BUDGET)

    def install(answer: Any, *, budget: Any = BUDGET) -> None:  # noqa: ANN401
        monkeypatch.setattr(edition_services, "review_budget", lambda context: budget)

        async def review(context: Any, call_id: str, results: RetrievedResults) -> Any:  # noqa: ANN401
            if isinstance(answer, BaseException):
                raise answer
            if callable(answer):
                return await answer(context, results)
            if isinstance(answer, RetrievalReview) and isinstance(answer.cite_as, dict) and answer.cite_as:
                # A copy it cannot read is left for the call to refuse: the call's own check is what is tested.
                with contextlib.suppress(rr.ReviewInvalidError):
                    await results.admission.read_cited(context, answer.cite_as)
            return answer

        monkeypatch.setattr(edition_services, "review_retrieved", stamped(review, read_cited=False))

    return install


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """A fake clock: nothing really waits, and the waits asked for are recorded."""
    monkeypatch.setattr(rr, "_failures", rr.Counter())
    return ReviewClock().install(monkeypatch)


def after_admitting(vrids: list[str], **answer: Any) -> Callable[..., Any]:  # noqa: ANN401
    """A review that asks the admission about ``vrids`` first, as a real one learns the records it names."""

    async def review(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
        await results.admission.admit(vrids)
        return RetrievalReview(**answer)

    return review


def is_plain(review: CallReview) -> bool:
    return review.keep is None and not review.cite_docs and not review.requery_vrids and not review.dropped


class TestAValidAnswerIsApplied:
    @pytest.mark.asyncio
    async def test_the_keep_list_and_the_chosen_copy_are_applied(self, seam: Seam) -> None:
        world = make_world()
        seam(RetrievalReview(keep_vrids=frozenset({"v0", "va"}), cite_as={"va": "r-a2"}))
        review = await call_review({"graph_provider": world, "org_id": "o"}, "c", results_for(world), records={
            "va": world.doc("va"),
        })
        assert review.keep == {"v0", "va"}
        assert review.cite_docs["va"]["_key"] == "r-a2"
        assert not review.keeps("vb") and review.keeps("v0") and review.keeps(None)

    @pytest.mark.asyncio
    async def test_none_is_no_review(self, seam: Seam) -> None:
        seam(None)
        assert is_plain(await call_review({}, "c", results_for(make_world())))

    @pytest.mark.asyncio
    async def test_a_request_with_no_budget_is_not_reviewed_at_all(self, seam: Seam) -> None:
        asked: list[Any] = []

        async def answer(context: Any, results: Any) -> None:  # noqa: ANN401
            asked.append(results)

        seam(answer, budget=None)
        assert is_plain(await call_review({}, "c", results_for(make_world())))
        assert asked == []

    @pytest.mark.asyncio
    async def test_records_to_disclose_are_kept_in_the_request_only_once_the_answer_holds(self, seam: Seam) -> None:
        world, context = make_world(), {}
        seam(after_admitting(["va"], disclose=["r-a1", "r-a2"]))
        await call_review(context, "c", results_for(world))
        assert context[rr.REVIEW_DISCLOSED_STATE_KEY] == ("r-a1", "r-a2")


INVALID = {
    "keep names a record the call did not find": RetrievalReview(keep_vrids=frozenset({"v0", "nope"})),
    "keep that is not a set of ids": RetrievalReview(keep_vrids=frozenset({1})),  # type: ignore[arg-type]
    "requery of a record that was never admitted": RetrievalReview(requery_record_ids=["r-unknown"]),
    "requery given as one string": RetrievalReview(requery_record_ids="r-a1"),
    "disclose of a record that was never admitted": RetrievalReview(disclose=["r-unknown"]),
    "disclose that is too long": RetrievalReview(disclose=[f"r-{i}" for i in range(MAX_DISCLOSED + 1)]),
    "cite_as of a record that is not a copy of it": RetrievalReview(cite_as={"va": "r-b"}),
    "cite_as of a virtual record id the call did not find": RetrievalReview(cite_as={"vx": "r-x"}),
    "cite_as that is not a mapping": RetrievalReview(cite_as=["va"]),  # type: ignore[arg-type]
    "an answer that is not a review": {"keep_vrids": ["v0"]},
}


class TestAnythingElseIsNoReview:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", list(INVALID))
    async def test_an_invalid_answer_leaves_the_call_as_it_is_and_is_counted(self, seam: Seam, name: str) -> None:
        world, context = make_world(), {}
        seam(INVALID[name])
        review = await call_review(context, "c", results_for(world), records={"va": world.doc("va")})
        assert is_plain(review)
        assert rr.review_failures() == {"invalid": 1}
        assert rr.REVIEW_DISCLOSED_STATE_KEY not in context

    async def one_bad_field(self, seam: Seam) -> None:
        # Nothing is applied before everything is checked: no keep list, no disclosed records, no chosen copy.
        world, context = make_world(), {}
        seam(RetrievalReview(
            keep_vrids=frozenset({"v0"}), disclose=["r-a1"], cite_as={"va": "r-a2"}, requery_record_ids=["r-unknown"],
        ))
        review = await call_review(context, "c", results_for(world), records={"va": world.doc("va")})
        assert is_plain(review)
        assert rr.REVIEW_DISCLOSED_STATE_KEY not in context

    @pytest.mark.asyncio
    async def test_one_bad_field_discards_the_good_ones(self, seam: Seam) -> None:
        await self.one_bad_field(seam)

    @pytest.mark.asyncio
    async def test_the_negative_control_that_applies_then_checks_is_caught(
        self, seam: Seam, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An implementation that disclosed records before it had checked the rest of the answer fails the same
        check as ``test_one_bad_field_discards_the_good_ones``."""
        real = rr._checked

        def apply_then_check(context: Any, answer: Any, *args: Any) -> CallReview:  # noqa: ANN401
            context[rr.REVIEW_DISCLOSED_STATE_KEY] = tuple(answer.disclose)  # applied first ...
            return real(context, answer, *args)  # ... then the check raises

        monkeypatch.setattr(rr, "_checked", apply_then_check)
        with pytest.raises(AssertionError):
            await self.one_bad_field(seam)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [RuntimeError("boom"), ValueError("bad"), OSError("down")])
    async def test_a_review_that_raises_leaves_the_call_as_it_is_and_is_counted(self, seam: Seam, error: Exception) -> None:
        seam(error)
        review = await call_review({}, "c", results_for(make_world()))
        assert is_plain(review)
        assert rr.review_failures() == {"error": 1}

    @pytest.mark.asyncio
    async def test_a_review_that_takes_longer_than_its_budget_is_a_timeout(self, seam: Seam) -> None:
        async def slow(context: Any, results: Any) -> None:  # noqa: ANN401
            await asyncio.sleep(5)

        seam(slow, budget=0.01)
        review = await call_review({}, "c", results_for(make_world()))
        assert is_plain(review)
        assert rr.review_failures() == {"timeout": 1}

    @pytest.mark.asyncio
    async def test_a_timeout_returns_at_the_budget_like_any_other_failure(self, seam: Seam, _clock: ReviewClock) -> None:
        """Time is the same whatever failed: the timeout is the budget, not the budget and a margin on top."""
        async def slow(context: Any, results: Any) -> None:  # noqa: ANN401
            await asyncio.sleep(30)

        seam(slow, budget=0.3)
        started = _clock.now
        await call_review({}, "c", results_for(make_world()))
        assert _clock.now - started == pytest.approx(0.3)

    @pytest.mark.asyncio
    async def test_a_budget_that_raises_is_a_failed_review(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(context: Any) -> float:  # noqa: ANN401
            raise RuntimeError("no budget")

        monkeypatch.setattr(edition_services, "review_budget", broken)
        assert is_plain(await call_review({}, "c", results_for(make_world())))
        assert rr.review_failures() == {"budget": 1}
        assert (await call_review({"review_strict": True}, "c", results_for(make_world()))).dropped


class TestABudgetThatIsNotASecondCount:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("budget", ["5", float("inf"), float("nan"), -1.0, True, 10**9, object()])
    async def test_it_is_a_failed_review_not_an_error_and_not_a_wait_without_end(
        self, seam: Seam, _clock: ReviewClock, budget: Any,  # noqa: ANN401
    ) -> None:
        seam(RetrievalReview(keep_vrids=frozenset({"v0"})), budget=budget)
        review = await call_review({}, "c", results_for(make_world()))
        assert is_plain(review) and rr.review_failures() == {"budget": 1}
        assert _clock.slept == [], "nothing is padded to a budget that is no number"
        assert (await call_review({"review_strict": True}, "c", results_for(make_world()))).dropped

    @pytest.mark.asyncio
    @pytest.mark.parametrize("budget", [0, 0.0, 0.5, 1, 60.0])
    async def test_a_number_of_seconds_in_range_is_a_budget(self, seam: Seam, budget: float) -> None:
        seam(RetrievalReview(keep_vrids=frozenset({"v0"})), budget=budget)
        review = await call_review({}, "c", results_for(make_world()))
        assert review.keep == {"v0"} and rr.review_failures() == {}


class TestCancellationPropagates:
    @pytest.mark.asyncio
    async def test_a_review_that_cancels_itself_is_a_failed_review_and_the_call_goes_on(self, seam: Seam) -> None:
        """Only the caller's own cancellation stops the call; a review that ends cancelled gave no answer."""
        seam(asyncio.CancelledError())
        assert is_plain(await call_review({}, "c", results_for(make_world())))
        assert rr.review_failures() == {"error": 1}

    @pytest.mark.asyncio
    async def test_a_review_that_cancels_itself_in_a_strict_request_drops_the_call_with_the_notice(self, seam: Seam) -> None:
        seam(asyncio.CancelledError())
        state: dict[str, Any] = {"review_strict": True}
        review = await call_review(state, "c", results_for(make_world()))
        assert review.dropped and review.notice == DEFAULT_REVIEW_NOTICE and review.keep is None
        assert rr.review_notice_due(state)

    @pytest.mark.asyncio
    async def test_cancelling_the_call_while_the_review_runs_cancels_it(self, seam: Seam) -> None:
        started = asyncio.Event()

        async def hang(context: Any, results: Any) -> None:  # noqa: ANN401
            started.set()
            await asyncio.sleep(60)

        seam(hang, budget=30.0)
        task = asyncio.ensure_future(call_review({}, "c", results_for(make_world())))
        await started.wait()
        reviews = [t for t in asyncio.all_tasks() if t.get_name() == "retrieval.review"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert reviews and all(t.cancelled() for t in reviews), "the review is cancelled with the call"

    @pytest.mark.asyncio
    async def test_cancelling_while_a_failure_is_padded_is_not_swallowed(
        self, seam: Seam, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def cancelled_sleep(seconds: float) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(rr, "_sleep", cancelled_sleep)
        seam(RuntimeError("boom"))
        with pytest.raises(asyncio.CancelledError):
            await call_review({}, "c", results_for(make_world()))


class TestAFailureTakesAsLongAsTheBudget:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["raise", "invalid"])
    async def test_a_quick_failure_waits_out_the_rest_of_the_budget(
        self, seam: Seam, _clock: ReviewClock, failure: str,
    ) -> None:
        async def fails(context: Any, results: Any) -> Any:  # noqa: ANN401
            _clock.now += 0.1  # the review's own work
            if failure == "raise":
                raise RuntimeError("boom")
            return RetrievalReview(keep_vrids=frozenset({"nope"}))

        seam(fails)
        start = _clock.now
        await call_review({}, "c", results_for(make_world()))
        assert _clock.now - start == pytest.approx(BUDGET), "hits known + the budget, whatever failed"

    @pytest.mark.asyncio
    async def test_a_failure_that_took_the_whole_budget_waits_no_longer(self, seam: Seam, _clock: ReviewClock) -> None:
        async def fails(context: Any, results: Any) -> None:  # noqa: ANN401
            _clock.now += BUDGET + 0.2
            raise RuntimeError("boom")

        seam(fails)
        start = _clock.now
        assert is_plain(await call_review({}, "c", results_for(make_world())))
        assert _clock.now - start == pytest.approx(BUDGET + 0.2), "its own end, the later of the two"

    @pytest.mark.asyncio
    async def test_a_review_that_works_waits_for_the_deadline_too(self, seam: Seam, _clock: ReviewClock) -> None:
        seam(RetrievalReview(keep_vrids=frozenset({"v0"})))
        start = _clock.now
        review = await call_review({}, "c", results_for(make_world()))
        assert review.keep == {"v0"}
        assert _clock.now - start == pytest.approx(BUDGET), "a quick answer is not told apart by its time"


class TestStrictRequests:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [RuntimeError("boom"), RetrievalReview(keep_vrids=frozenset({"nope"}))])
    async def test_a_failure_drops_the_whole_call_with_the_notice(self, seam: Seam, failure: Any) -> None:  # noqa: ANN401
        seam(failure)
        review = await call_review({"review_strict": True}, "c", results_for(make_world()))
        assert review.dropped and review.notice == DEFAULT_REVIEW_NOTICE
        assert review.keep is None, "dropped is the whole call, not a filter"

    @pytest.mark.asyncio
    async def test_a_strict_failure_is_padded_like_any_other(self, seam: Seam, _clock: ReviewClock) -> None:
        seam(RuntimeError("boom"))
        start = _clock.now
        await call_review({"review_strict": True}, "c", results_for(make_world()))
        assert _clock.now - start == pytest.approx(BUDGET)

    @pytest.mark.asyncio
    async def test_a_review_that_works_in_a_strict_request_is_applied_not_dropped(self, seam: Seam) -> None:
        seam(RetrievalReview(keep_vrids=frozenset({"v0"})))
        review = await call_review({"review_strict": True}, "c", results_for(make_world()))
        assert not review.dropped and review.keep == {"v0"}

    @pytest.mark.asyncio
    async def test_a_strict_request_with_no_review_budget_drops_the_call_with_the_notice(self, seam: Seam) -> None:
        asked: list[Any] = []

        async def answer(context: Any, results: Any) -> None:  # noqa: ANN401
            asked.append(results)

        seam(answer, budget=None)
        review = await call_review({"review_strict": True}, "c", results_for(make_world()))
        assert review.dropped and review.notice == DEFAULT_REVIEW_NOTICE
        assert asked == [], "with no budget there is nothing to ask"
        assert rr.review_failures() == {"budget": 1}

    @pytest.mark.asyncio
    async def test_a_strict_request_with_no_review_budget_is_not_padded(
        self, seam: Seam, _clock: ReviewClock,
    ) -> None:
        seam(None, budget=None)
        await call_review({"review_strict": True}, "c", results_for(make_world()))
        assert _clock.slept == []

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_strict_with_no_review_budget_is_not_counted_as_a_failure(
        self, seam: Seam,
    ) -> None:
        seam(None, budget=None)
        assert is_plain(await call_review({"review_strict": False}, "c", results_for(make_world())))
        assert rr.review_failures() == {}

    @pytest.mark.parametrize(("state", "budget", "expected"), [
        ({"review_strict": True}, None, True),
        ({"review_strict": True}, BUDGET, True),
        ({"review_strict": False}, None, False),
        ({}, None, False),
        ({}, BUDGET, True),
    ])
    def test_a_strict_request_always_reviews(
        self, seam: Seam, state: dict[str, Any], budget: float | None, expected: bool,
    ) -> None:
        seam(None, budget=budget)
        assert rr.reviewing(state) is expected

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_strict_shows_the_call_as_it_is(self, seam: Seam) -> None:
        seam(RuntimeError("boom"))
        assert is_plain(await call_review({"review_strict": False}, "c", results_for(make_world())))

    @pytest.mark.asyncio
    async def test_the_notice_can_be_replaced_at_startup(self, seam: Seam, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rr, "_notice", DEFAULT_REVIEW_NOTICE)
        rr.register_review_notice("  Another text.  ")
        seam(RuntimeError("boom"))
        assert (await call_review({"review_strict": True}, "c", results_for(make_world()))).notice == "Another text."
        rr.register_review_notice("   ")
        assert rr.review_notice() == DEFAULT_REVIEW_NOTICE


class TestTheChosenCopyIsCited:
    @pytest.mark.asyncio
    async def test_the_chosen_copy_is_read_back_and_replaces_the_cited_one(self, seam: Seam) -> None:
        world = make_world()
        seam(RetrievalReview(cite_as={"va": "r-a2"}))
        review = await call_review({"graph_provider": world, "org_id": "o"}, "c", results_for(world), records={
            "va": world.doc("va"),
        })
        assert review.cite_docs["va"]["_key"] == "r-a2"
        assert rr.with_cited_docs(review, {"va": world.doc("va"), "v0": world.doc("v0")})["va"]["_key"] == "r-a2"

    @pytest.mark.asyncio
    async def test_with_no_org_bound_the_chosen_copy_is_never_read_and_the_call_stays_plain(
        self, seam: Seam, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import app.core.org_context as org_context

        world = make_world()
        seam(RetrievalReview(cite_as={"va": "r-a2"}))
        monkeypatch.setattr(org_context, "bound_org_id", lambda: None)
        review = await call_review({"graph_provider": world, "org_id": "o"}, "c", results_for(world), records={
            "va": world.doc("va"),
        })
        assert review.cite_docs == {}

    @pytest.mark.asyncio
    async def test_naming_the_copy_already_cited_reads_nothing_and_keeps_the_choice(self, seam: Seam) -> None:
        """No read, and the choice stands: a call holding other copies of the record cites this one everywhere."""
        world = make_world()

        async def own_copy(context: Any, results: Any) -> RetrievalReview:  # noqa: ANN401
            return RetrievalReview(cite_as={"va": "r-a1"})

        seam(own_copy)

        class NoGraph:
            def __getattr__(self, name: str) -> Any:  # noqa: ANN401
                raise AssertionError("no read expected")

        review = await call_review({"graph_provider": NoGraph()}, "c", results_for(world), records={"va": world.doc("va")})
        assert review.cite_docs == {"va": world.doc("va")} and not review.dropped and rr.review_failures() == {}

    @pytest.mark.asyncio
    async def test_a_chosen_copy_that_cannot_be_read_back_is_an_invalid_answer(self, seam: Seam) -> None:
        world = make_world()

        class Mismatch:
            async def get_records_by_record_ids(self, ids: list[str], org: str, **_k: Any) -> list[dict]:  # noqa: ANN401
                return [{**world.doc("va", "r-a2"), "virtualRecordId": "someone-else"}]

        seam(RetrievalReview(cite_as={"va": "r-a2"}))
        review = await call_review({"graph_provider": Mismatch()}, "c", results_for(world), records={"va": world.doc("va")})
        assert is_plain(review) and rr.review_failures() == {"invalid": 1}


class TestASecondSearchThatFails:
    async def reviewed(self, seam: Seam, **answer: Any) -> tuple[World, CallReview]:  # noqa: ANN401
        world = make_world()
        seam(after_admitting(["vb"], requery_record_ids=["r-b"], **answer))
        review = await call_review({}, "c", results_for(world, ("v0", "va")))
        assert review.requery_vrids == ("vb",)
        return world, review

    @pytest.mark.asyncio
    async def test_the_filter_stays_and_the_notice_is_added(self, seam: Seam) -> None:
        _, review = await self.reviewed(seam, keep_vrids=frozenset({"v0"}))

        async def fetch(vrids: list[str]) -> Any:  # noqa: ANN401
            raise RuntimeError("search down")

        again = await requery_chosen({}, "c", review, fetch, narrowing=None)
        assert again == Requeried(hits=[], records={}, notice=DEFAULT_REVIEW_NOTICE, called=True)
        assert review.keep == {"v0"}, "the first review's filter is untouched"
        assert rr.review_failures() == {"requery": 1}

    @pytest.mark.asyncio
    async def test_the_failure_is_padded_to_the_budget(self, seam: Seam, _clock: ReviewClock) -> None:
        _, review = await self.reviewed(seam)

        async def fetch(vrids: list[str]) -> Any:  # noqa: ANN401
            _clock.now += 0.2
            raise RuntimeError("search down")

        start, context = _clock.now, {}
        await requery_chosen(context, "c", review, fetch, narrowing=None)
        assert _clock.now - start == pytest.approx(0.2 + BUDGET), "known (failed) at 0.2, then the budget"
        assert rr.review_notice_due(context), "the answer carries the notice whatever the model writes"

    @pytest.mark.asyncio
    async def test_cancellation_of_the_second_search_propagates(self, seam: Seam) -> None:
        _, review = await self.reviewed(seam)

        async def fetch(vrids: list[str]) -> Any:  # noqa: ANN401
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await requery_chosen({}, "c", review, fetch, narrowing=None)

    @pytest.mark.asyncio
    async def test_a_review_of_the_second_searchs_hits_that_fails_in_a_strict_request_drops_those_hits(
        self, seam: Seam,
    ) -> None:
        world = make_world()
        calls: list[int] = []

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
            calls.append(1)
            if len(calls) == 1:
                await results.admission.admit(["vb"])
                return RetrievalReview(requery_record_ids=["r-b"])
            raise RuntimeError("second review down")

        seam(answer)
        context = {"review_strict": True}
        review = await call_review(context, "c", results_for(world, ("v0", "va")))

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            return [{"virtual_record_id": "vb", "metadata": {"virtualRecordId": "vb"}}], {"vb": world.doc("vb")}

        again = await requery_chosen(context, "c", review, fetch, narrowing=None)
        assert again.hits == [] and again.records == {} and again.notice == DEFAULT_REVIEW_NOTICE

    @pytest.mark.asyncio
    async def test_the_second_search_may_not_ask_for_a_third(self, seam: Seam) -> None:
        world = make_world()
        calls: list[int] = []

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
            calls.append(1)
            await results.admission.admit(["vb"])
            return RetrievalReview(requery_record_ids=["r-b"])

        seam(answer)
        review = await call_review({}, "c", results_for(world, ("v0", "va")))
        fetched: list[list[str]] = []

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            fetched.append(vrids)
            return [{"virtual_record_id": "vb", "metadata": {"virtualRecordId": "vb"}}], {"vb": world.doc("vb")}

        again = await requery_chosen({}, "c", review, fetch, narrowing=None)
        assert fetched == [["vb"]], "one second search, no more"
        assert len(calls) == 2
        assert [hit["virtual_record_id"] for hit in again.hits] == ["vb"], "plain: the chosen record's own hit"
        assert rr.review_failures() == {"invalid": 1}


class TestTheSecondReviewIsGivenTheSecondSearchsAdmission:
    @pytest.mark.asyncio
    async def test_it_sees_the_second_searchs_review_answer_and_admits_only_what_that_search_admits(
        self, seam: Seam,
    ) -> None:
        world = make_world()
        first = _Admission(world, {})
        first.review = SimpleNamespace(answer="first search's answer")  # type: ignore[attr-defined]
        sink: list[Any] = [first]
        seen: list[tuple[tuple[Any, ...], set[str]]] = []

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview | None:  # noqa: ANN401
            admitted = await results.admission.admit(list(world.records))
            seen.append((results.admission.search_reviews(), set(admitted.records)))
            return RetrievalReview(requery_record_ids=["r-b"]) if results.allow_requery else None

        seam(answer)
        review = await call_review({}, "c", RetrievedResults(
            ranked=("v0", "va"), admission=ReviewAdmission(sink, {"v0": "r-v0", "va": "r-a1"}),
        ))

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            second = _Admission(world, {"virtual_record_ids_from_tool": vrids})
            second.review = SimpleNamespace(answer="second search's answer")  # type: ignore[attr-defined]
            sink.append(second)
            return [{"virtual_record_id": "vb", "metadata": {"virtualRecordId": "vb"}}], {"vb": world.doc("vb")}

        again = await requery_chosen({}, "c", review, fetch, narrowing=None)
        assert [h["virtual_record_id"] for h in again.hits] == ["vb"]
        assert seen == [
            (("first search's answer",), set(world.records)),
            (("second search's answer",), {"vb"}),
        ]


class TestMergingASecondSearch:
    def test_a_record_already_there_keeps_its_copy_unless_the_second_review_chose_one(self) -> None:
        world = make_world()
        hits = [{"virtual_record_id": "va", "block_index": 0}]
        records = {"va": world.doc("va", "r-a2")}
        default = Requeried(
            hits=[{"virtual_record_id": "va", "block_index": 1}, {"virtual_record_id": "vb", "block_index": 0}],
            records={"va": world.doc("va", "r-a1"), "vb": world.doc("vb")}, called=True,
        )
        merged_hits, merged = merge_requeried(hits, records, default)
        assert [h["virtual_record_id"] for h in merged_hits] == ["va", "va", "vb"]
        assert list(merged) == ["va", "vb"] and merged["va"]["_key"] == "r-a2"
        chosen = dataclasses.replace(default, cited={"va": world.doc("va", "r-a1")})
        assert merge_requeried(hits, records, chosen)[1]["va"]["_key"] == "r-a1"


class _OnlyFirstCopies:
    """An admission that admits one copy of each record only, as the person's own access allows."""

    def __init__(self, world: World) -> None:
        self.world = world

    async def admit(self, vrids: Any) -> Any:  # noqa: ANN401
        from app.modules.retrieval.search_admission import Admitted

        ok = [v for v in dict.fromkeys(vrids) if v in self.world.records]
        first = {v: min(self.world.records[v].copies) for v in ok}
        return Admitted(records=first, copies={v: (rid,) for v, rid in first.items()})


class TestOnlyAnAdmittedCopyIsCited:
    @pytest.mark.asyncio
    async def test_another_copy_of_the_same_record_that_the_person_was_not_admitted_is_refused(self, seam: Seam) -> None:
        """``r-a2`` is a copy of ``va`` in the graph (the same virtual record id) and is read back as one, but the
        admission never returned it: it is not a copy this request may cite."""
        world = make_world()
        reads: list[list[str]] = []
        real = world.get_records_by_record_ids

        async def counting(ids: list[str], org: str, *a: Any, **k: Any) -> list[dict]:  # noqa: ANN401
            reads.append(list(ids))
            return await real(ids, org, *a, **k)

        world.get_records_by_record_ids = counting  # type: ignore[method-assign]

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
            await results.admission.admit(["va"])
            return RetrievalReview(cite_as={"va": "r-a2"})

        seam(answer)
        results = RetrievedResults(
            ranked=("v0", "va"), admission=ReviewAdmission([_OnlyFirstCopies(world)], {"v0": "r-v0", "va": "r-a1"}),
        )
        review = await call_review({"graph_provider": world}, "c", results, records={"va": world.doc("va")})
        assert is_plain(review) and rr.review_failures() == {"invalid": 1}
        assert reads == [], "a copy that was not admitted is not even read back"

    @pytest.mark.asyncio
    async def test_a_review_cannot_read_a_copy_the_person_was_not_admitted(self, seam: Seam) -> None:
        """The review's own read (``read_cited``) refuses ``r-a2``, a copy of ``va`` the admission never returned, before
        reading it; nothing is kept for the call, so naming it is refused too."""
        world = make_world()
        reads: list[list[str]] = []
        real = world.get_records_by_record_ids

        async def counting(ids: list[str], org: str, *a: Any, **k: Any) -> list[dict]:  # noqa: ANN401
            reads.append(list(ids))
            return await real(ids, org, *a, **k)

        world.get_records_by_record_ids = counting  # type: ignore[method-assign]
        refused: list[bool] = []

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
            try:
                await results.admission.read_cited(context, {"va": "r-a2"})
            except rr.ReviewInvalidError:
                refused.append(True)
            return RetrievalReview(cite_as={"va": "r-a2"})

        seam(answer)
        results = RetrievedResults(
            ranked=("v0", "va"), admission=ReviewAdmission([_OnlyFirstCopies(world)], {"v0": "r-v0", "va": "r-a1"}),
        )
        review = await call_review({"graph_provider": world}, "c", results, records={"va": world.doc("va")})
        assert refused == [True] and reads == []
        assert is_plain(review) and rr.review_failures() == {"invalid": 1}

    @pytest.mark.asyncio
    async def test_the_admitted_copy_is_cited(self, seam: Seam) -> None:
        """Negative control: the same review naming the admitted copy is applied."""
        world = make_world()
        seam(RetrievalReview(cite_as={"va": "r-a1"}))
        results = RetrievedResults(
            ranked=("v0", "va"), admission=ReviewAdmission([_OnlyFirstCopies(world)], {"v0": "r-v0", "va": "r-a1"}),
        )
        review = await call_review({"graph_provider": world}, "c", results, records={"va": world.doc("va")})
        assert not review.dropped and rr.review_failures() == {}


class TestTheSecondSearchStaysInsideTheFirstsNarrowing:
    @pytest.mark.asyncio
    async def test_a_requery_of_a_copy_the_review_was_never_told_of_is_invalid(self, seam: Seam) -> None:
        world = make_world()

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
            return RetrievalReview(keep_vrids=frozenset({"v0"}), requery_record_ids=("r-a2",))

        seam(answer)
        review = await call_review({}, "c", results_for(world))
        assert review.keep is None and not review.requery_vrids

    @pytest.mark.asyncio
    @pytest.mark.parametrize("narrowing", [[], ["v-other"]])
    async def test_an_empty_or_disjoint_narrowing_runs_no_second_search(self, seam: Seam, narrowing: list[str]) -> None:
        world = make_world()

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview:  # noqa: ANN401
            await results.admission.admit(["va"])
            return RetrievalReview(requery_record_ids=("r-a2",))

        seam(answer)
        review = await call_review({}, "c", results_for(world))
        asked: list[list[str]] = []

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            asked.append(vrids)
            return [], {}

        again = await requery_chosen({}, "c", review, fetch, narrowing=narrowing)
        assert not again.called and asked == []

    @pytest.mark.asyncio
    async def test_hits_outside_the_chosen_records_are_dropped(self, seam: Seam) -> None:
        world = make_world()

        async def answer(context: Any, results: RetrievedResults) -> RetrievalReview | None:  # noqa: ANN401
            if not results.allow_requery:
                return None
            await results.admission.admit(["va"])
            return RetrievalReview(requery_record_ids=("r-a2",))

        seam(answer)
        review = await call_review({}, "c", results_for(world))

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            return (
                [{"virtual_record_id": "va"}, {"virtual_record_id": "vx"}],
                {"va": world.doc("va", "r-a2"), "vx": world.doc("vx")},
            )

        again = await requery_chosen({}, "c", review, fetch, narrowing=None)
        assert [h["virtual_record_id"] for h in again.hits] == ["va"] and set(again.records) == {"va"}


class TestAFailureLogsNoText:
    @pytest.mark.asyncio
    async def test_the_error_text_of_a_review_is_not_logged(self, seam: Seam, caplog: pytest.LogCaptureFixture) -> None:
        secret = "Board minutes Q3 SECRET-TITLE"
        seam(RuntimeError(secret))
        caplog.set_level("DEBUG")
        await call_review({}, "call-1", results_for(make_world()))
        warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert warned == ["retrieval_review.unavailable reason=error call=call-1"]
        assert_text_free(caplog.records, secret)
