"""The deadline of a call's review: taken by the caller when the call's results are known, handed to the review,
which stamps its answer; the call waits until the deadline whatever happens, uses an answer only when it was stamped
by then, and never waits on a review past it.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app import edition_services
from app.modules.retrieval import retrieved_review as rr
from app.modules.retrieval.retrieved_review import (
    CallReview,
    RetrievalReview,
    RetrievedResults,
    ReviewAdmission,
    ReviewUnusedError,
    requery_chosen,
    review_call,
    with_review_notice,
)
from tests.support.bound_org import bind_test_org
from tests.support.retrieved_review_world import Rec, World, _Admission
from tests.support.review_seam import ReviewClock
from tests.support.settle import settle

BUDGET = 0.5


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    yield from bind_test_org("o1")


@pytest.fixture(autouse=True)
def _failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rr, "_failures", rr.Counter())


def make_world() -> World:
    return World({
        "v0": Rec("v0", ("r-v0",)),
        "va": Rec("va", ("r-a1", "r-a2")),
        "vb": Rec("vb", ("r-b",)),
    })


def results_for(world: World, ranked: tuple[str, ...] = ("v0", "va", "vb")) -> RetrievedResults:
    return RetrievedResults(
        ranked=ranked, admission=ReviewAdmission([_Admission(world, {})], {v: min(world.records[v].copies) for v in ranked}),
    )


def is_plain(review: CallReview) -> bool:
    return review.keep is None and not review.cite_docs and not review.requery_vrids and not review.dropped


def install(monkeypatch: pytest.MonkeyPatch, review: Any, budget: float = BUDGET) -> None:  # noqa: ANN401
    """``review`` as the seam itself: ``(context, call_id, results, deadline) -> (answer, completed_at) | None``."""
    monkeypatch.setattr(edition_services, "review_budget", lambda context: budget)
    monkeypatch.setattr(edition_services, "review_retrieved", review)


async def call(context: dict[str, Any], results: RetrievedResults | None = None, **kw: Any) -> CallReview:  # noqa: ANN401
    return await review_call(context, "c", results or results_for(make_world()), rr.review_deadline(context), **kw)


class StalledCaller(ReviewClock):
    """A clock whose waits end ``lag`` seconds late: the caller's loop was busy elsewhere when its time came."""

    def __init__(self, lag: float) -> None:
        super().__init__()
        self.lag = lag

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds)
        if seconds > 0:
            self.now += self.lag


def caller_clock_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule this contract replaces: an answer counts only when the caller, looking on its own clock, is still
    inside the budget (what ``asyncio.wait_for`` on the caller's loop does)."""
    real = rr.stamped_answer

    async def on_caller_clock(task: asyncio.Future[Any], deadline: float) -> Any:  # noqa: ANN401
        answer = await real(task, deadline)
        if rr.review_clock() > deadline:
            raise ReviewUnusedError("timeout")
        return answer

    monkeypatch.setattr(rr, "stamped_answer", on_caller_clock)


class TestAStalledCallerStillUsesAnAnswerGivenInTime:
    """The caller's loop is held for 200 ms; the review answered 10 ms after the results were known."""

    @staticmethod
    def quick_review(monkeypatch: pytest.MonkeyPatch) -> None:
        async def review(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
            rr._monotonic.now += 0.010  # type: ignore[attr-defined] - the fake clock: its own work
            return RetrievalReview(keep_vrids=frozenset({"v0"})), rr.review_clock()

        install(monkeypatch, review, budget=0.05)

    @pytest.mark.asyncio
    async def test_on_a_shared_fake_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = StalledCaller(lag=0.2).install(monkeypatch)
        self.quick_review(monkeypatch)
        start = clock.now
        review = await call({})
        assert review.keep == {"v0"} and rr.review_failures() == {}
        assert clock.now - start >= 0.2, "the caller really woke late"

    @pytest.mark.asyncio
    async def test_negative_control_the_caller_clock_rule_drops_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        StalledCaller(lag=0.2).install(monkeypatch)
        self.quick_review(monkeypatch)
        caller_clock_rule(monkeypatch)
        assert is_plain(await call({}))
        assert rr.review_failures() == {"timeout": 1}

    @staticmethod
    def threaded_review(monkeypatch: pytest.MonkeyPatch, clock: ReviewClock, answered: asyncio.Event) -> None:
        def work() -> Any:  # noqa: ANN401
            clock.now += 0.010  # its own work, on the clock both threads read
            return RetrievalReview(keep_vrids=frozenset({"v0"})), rr.review_clock()

        async def review(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
            answer = await asyncio.get_running_loop().run_in_executor(None, work)
            answered.set()
            return answer

        install(monkeypatch, review, budget=0.05)

    @staticmethod
    def held_caller(monkeypatch: pytest.MonkeyPatch, answered: asyncio.Event) -> StalledCaller:
        """A caller that wakes 200 ms late, and only once the review's thread has answered, however slow that thread is."""
        clock = StalledCaller(lag=0.2)
        stalled = clock.sleep

        async def sleep(seconds: float) -> None:
            if seconds > 0:
                await settle(answered.wait())
            await stalled(seconds)

        clock.sleep = sleep  # type: ignore[method-assign]
        return clock.install(monkeypatch)

    @pytest.mark.asyncio
    async def test_with_the_review_on_another_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        answered = asyncio.Event()
        clock = self.held_caller(monkeypatch, answered)
        self.threaded_review(monkeypatch, clock, answered)
        start = clock.now
        review = await call({})
        assert review.keep == {"v0"} and rr.review_failures() == {}
        assert clock.now - start >= 0.2, "the caller really woke late"

    @pytest.mark.asyncio
    async def test_negative_control_with_the_review_on_another_thread_the_caller_clock_rule_drops_it(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        answered = asyncio.Event()
        clock = self.held_caller(monkeypatch, answered)
        self.threaded_review(monkeypatch, clock, answered)
        caller_clock_rule(monkeypatch)
        assert is_plain(await call({}))
        assert rr.review_failures() == {"timeout": 1}


OUTCOMES = ["reviewed", "none", "invalid", "error", "late", "still_running", "strict_failure", "strict_none"]


def outcome_review(outcome: str, clock: ReviewClock) -> Any:  # noqa: ANN401
    async def review(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
        clock.now += 0.05  # the review's own work, on the clock both sides read
        if outcome in ("reviewed",):
            return RetrievalReview(keep_vrids=frozenset({"v0"})), rr.review_clock()
        if outcome in ("none", "strict_none"):
            return None
        if outcome == "invalid":
            return RetrievalReview(keep_vrids=frozenset({"nope"})), rr.review_clock()
        if outcome in ("error", "strict_failure"):
            raise RuntimeError("down")
        if outcome == "late":
            return RetrievalReview(), deadline + 0.001
        await asyncio.sleep(60)  # still running at the deadline
        return None

    return review


class TestEveryOutcomeWaitsForTheDeadline:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", OUTCOMES)
    async def test_the_call_goes_on_at_the_deadline(self, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review(outcome, clock))
        context = {"review_strict": True} if outcome.startswith("strict") else {}
        start = clock.now
        review = await call(context)
        assert clock.now - start == pytest.approx(BUDGET)
        assert review.keep == {"v0"} if outcome == "reviewed" else not review.keep
        assert review.dropped is outcome.startswith("strict")

    @pytest.mark.asyncio
    async def test_negative_control_returning_when_the_review_is_done_is_caught(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An implementation that pads failures but returns a good answer as soon as it is in fails the check above."""
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review("reviewed", clock))

        async def no_success_pad(task: asyncio.Future[Any], deadline: float) -> Any:  # noqa: ANN401
            answer, _ = await task
            return answer

        monkeypatch.setattr(rr, "stamped_answer", no_success_pad)
        start = clock.now
        await call({})
        assert clock.now - start != pytest.approx(BUDGET)

    @pytest.mark.asyncio
    async def test_the_deadline_counts_from_when_the_results_were_known(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Building what the review is shown happens inside the deadline, not before it."""
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review("reviewed", clock))
        known = clock.now
        deadline = rr.review_deadline({})
        clock.now += 0.2  # the caller builds the results
        await review_call({}, "c", results_for(make_world()), deadline)
        assert clock.now - known == pytest.approx(BUDGET)

    @pytest.mark.asyncio
    async def test_a_late_stamp_is_not_used_even_when_the_caller_looks_in_time(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review("late", clock))
        assert is_plain(await call({}))
        assert rr.review_failures() == {"late": 1}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["just an answer", (RetrievalReview(),), (RetrievalReview(), "now"),
                                       (RetrievalReview(), float("nan")), (RetrievalReview(), True)])
    async def test_an_answer_without_a_stamp_is_invalid(self, monkeypatch: pytest.MonkeyPatch, value: Any) -> None:  # noqa: ANN401
        ReviewClock().install(monkeypatch)

        async def review(*_a: Any) -> Any:  # noqa: ANN401
            return value

        install(monkeypatch, review)
        assert is_plain(await call({}))
        assert rr.review_failures() == {"invalid": 1}


class TestNoReviewNoWait:
    @pytest.mark.asyncio
    async def test_with_no_budget_nothing_is_started_and_nothing_waited(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = ReviewClock().install(monkeypatch)
        asked: list[Any] = []

        async def review(*a: Any) -> None:  # noqa: ANN401
            asked.append(a)

        install(monkeypatch, review, budget=None)  # type: ignore[arg-type]
        assert is_plain(await call({}))
        assert asked == [] and clock.slept == []


class TestCancellation:
    @pytest.mark.asyncio
    async def test_a_review_that_ignores_its_cancellation_cannot_hold_the_call(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release = asyncio.Event()
        finished = asyncio.Event()

        async def stubborn(*_a: Any) -> None:  # noqa: ANN401
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
            finished.set()

        install(monkeypatch, stubborn, budget=0.05)
        assert is_plain(await call({}))
        # The call went on while the review was still ignoring its cancellation: it ends only when released.
        assert not finished.is_set()
        assert rr.review_failures() == {"timeout": 1}
        release.set()
        await settle(finished.wait())

    @pytest.mark.asyncio
    async def test_a_cancelled_call_cancels_its_review_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        running = asyncio.Event()
        cancelled = asyncio.Event()

        async def review(*_a: Any) -> None:  # noqa: ANN401
            running.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        install(monkeypatch, review, budget=30.0)
        task = asyncio.ensure_future(call({}))
        await running.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await settle(cancelled.wait())


class TestTheCallReadsNothing:
    @pytest.mark.asyncio
    async def test_a_chosen_copy_is_read_by_the_review_and_only_checked_by_the_call(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        ReviewClock().install(monkeypatch)
        world = make_world()
        results = results_for(world)

        async def review(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
            await results.admission.read_cited(context, {"va": "r-a2"})

            async def nothing_more(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
                raise AssertionError("the call read the graph after the review answered")

            world.get_records_by_record_ids = nothing_more  # type: ignore[method-assign]
            monkeypatch.setattr(results.admission, "admit", nothing_more)
            return RetrievalReview(cite_as={"va": "r-a2"}), rr.review_clock()

        install(monkeypatch, review)
        review = await call({"graph_provider": world}, results, records={"va": world.doc("va")})
        assert review.cite_docs["va"]["_key"] == "r-a2" and rr.review_failures() == {}

    @pytest.mark.asyncio
    async def test_a_copy_the_review_did_not_read_is_refused_without_a_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ReviewClock().install(monkeypatch)
        world = make_world()

        async def no_read(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
            raise AssertionError("the call read the graph")

        world.get_records_by_record_ids = no_read  # type: ignore[method-assign]

        async def review(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
            await results.admission.admit(["va"])
            return RetrievalReview(cite_as={"va": "r-a2"}), rr.review_clock()

        install(monkeypatch, review)
        assert is_plain(await call({"graph_provider": world}, records={"va": world.doc("va")}))
        assert rr.review_failures() == {"invalid": 1}


class TestAStrictFailureReachesTheAnswer:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["error", "invalid", "late", "still_running", "none"])
    async def test_the_answer_carries_the_notice_whatever_the_model_writes(
        self, monkeypatch: pytest.MonkeyPatch, outcome: str,
    ) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review(outcome, clock))
        state: dict[str, Any] = {"review_strict": True}
        assert (await call(state)).dropped
        answer = with_review_notice("The model's answer, which says nothing of it.", state)
        assert answer.endswith(rr.review_notice())
        assert with_review_notice(answer, state) == answer, "never twice"

    @pytest.mark.asyncio
    async def test_with_no_budget_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        install(monkeypatch, outcome_review("error", ReviewClock()), budget=None)  # type: ignore[arg-type]
        state: dict[str, Any] = {"review_strict": True}
        assert (await call(state)).dropped
        assert rr.review_notice_due(state)

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_strict_is_not_marked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review("error", clock))
        state: dict[str, Any] = {}
        assert is_plain(await call(state))
        assert not rr.review_notice_due(state)

    @pytest.mark.asyncio
    async def test_under_strict_a_review_that_answers_nothing_does_not_show_every_copy(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_review("none", clock))
        assert (await call({"review_strict": True})).dropped
        assert rr.review_failures() == {"empty": 1}
        assert is_plain(await call({})), "outside strict, no answer is no review"


class TestTheSecondSearchHasADeadlineOfItsOwn:
    @staticmethod
    async def first(monkeypatch: pytest.MonkeyPatch, clock: ReviewClock, second: str) -> tuple[World, CallReview]:
        world = make_world()
        calls: list[int] = []

        async def review(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
            calls.append(1)
            if len(calls) == 1:
                await results.admission.admit(["vb"])
                return RetrievalReview(requery_record_ids=["r-b"]), rr.review_clock()
            return await outcome_review(second, clock)(context, call_id, results, deadline)

        install(monkeypatch, review)
        return world, await call({}, results_for(world, ("v0", "va")))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("second", ["none", "error", "still_running", "late"])
    async def test_its_review_answers_by_the_moment_its_hits_were_known_plus_the_budget(
        self, monkeypatch: pytest.MonkeyPatch, second: str,
    ) -> None:
        clock = ReviewClock().install(monkeypatch)
        world, review = await self.first(monkeypatch, clock, second)

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            clock.now += 0.3  # the second search
            return [{"virtual_record_id": "vb", "metadata": {"virtualRecordId": "vb"}}], {"vb": world.doc("vb")}

        start = clock.now
        again = await requery_chosen({}, "c", review, fetch, narrowing=None)
        assert clock.now - start == pytest.approx(0.3 + BUDGET)
        assert [h["virtual_record_id"] for h in again.hits] == ["vb"]

    @pytest.mark.asyncio
    async def test_no_hits_of_the_chosen_records_still_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = ReviewClock().install(monkeypatch)
        _, review = await self.first(monkeypatch, clock, "none")

        async def fetch(vrids: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            clock.now += 0.1
            return [], {}

        start = clock.now
        again = await requery_chosen({}, "c", review, fetch, narrowing=None)
        assert again.called and again.hits == []
        assert clock.now - start == pytest.approx(0.1 + BUDGET)


class TestAnIntegerPastAFloatsRangeIsAFailedReviewNotAnError:
    @pytest.mark.asyncio
    async def test_a_stamp_past_a_floats_range_is_late(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ReviewClock().install(monkeypatch)

        async def review(*_a: Any) -> Any:  # noqa: ANN401
            return RetrievalReview(), 10**1000

        install(monkeypatch, review)
        assert is_plain(await call({}))
        assert rr.review_failures() == {"late": 1}

    @pytest.mark.asyncio
    async def test_a_budget_past_a_floats_range_is_a_failed_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ReviewClock().install(monkeypatch)
        install(monkeypatch, AsyncMockReview(), budget=10**1000)  # type: ignore[arg-type]
        assert rr.review_deadline({}).failure == "budget"
        assert is_plain(await call({}))
        assert rr.review_failures() == {"budget": 1}


class AsyncMockReview:
    async def __call__(self, *_a: Any) -> None:  # noqa: ANN401
        raise AssertionError("not started")


class TestACancelledCallReadsWhatItsReviewRaised:
    @pytest.mark.asyncio
    async def test_a_review_that_raises_as_it_is_cancelled_is_not_reported_as_never_retrieved(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import gc

        running, raised = asyncio.Event(), asyncio.Event()
        reported: list[str] = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: reported.append(str(ctx.get("message"))))

        async def review(*_a: Any) -> None:  # noqa: ANN401
            running.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raised.set()
                raise RuntimeError("cleanup failed") from None

        try:
            install(monkeypatch, review, budget=30.0)
            task = asyncio.ensure_future(call({}))
            await settle(running.wait())
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await settle(raised.wait())
            for _ in range(5):
                await asyncio.sleep(0)
            del task
            gc.collect()
            assert not [m for m in reported if "never retrieved" in m], reported
        finally:
            loop.set_exception_handler(previous)
