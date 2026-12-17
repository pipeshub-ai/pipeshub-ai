"""The pre-run question check under the same deadline as a review of retrieved results: the deadline is taken when the
check starts (its inputs are known), the check answers ``(questions, completed_at)``, the turn goes on at the deadline
whatever happened, an answer counts only when stamped by then (however late the caller wakes up), the question is
checked against the records the check's own search admitted (nothing is read to check it), and a cancelled turn
cancels the check.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

# Loaded here, not on the check's first search, so the real-clock tests measure the check and not an import.
import app.agents.actions.knowledge_graph.ops.search  # noqa: F401
from app import edition_services
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.pre_run_questions import PreRunContext, pre_run_question
from app.modules.retrieval import retrieved_review as rr
from app.modules.retrieval.retrieved_review import ReviewUnusedError
from tests.support.bound_org import bind_test_org
from tests.support.review_seam import ReviewClock
from tests.support.settle import settle

BUDGET = 0.5


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    yield from bind_test_org("org-1")


def _retrieval(*record_ids: str) -> Any:  # noqa: ANN401
    async def search(**_kw: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"searchResults": [{"metadata": {"recordId": r, "virtualRecordId": f"v-{r}"}} for r in record_ids]}

    service = MagicMock()
    service.search_with_filters = search
    return service


def _request(**state: Any) -> AgentContext:  # noqa: ANN401
    return AgentContext.from_chat_state(
        {"org_id": "org-1", "user_id": "user-1", "query": "q", "retrieval_service": _retrieval("r1", "r2"), **state},
        event_sink=MagicMock(), protocol="legacy",
    )


def _card(*ids: str) -> list[dict[str, Any]]:
    return [{"question": "Several documents match. Which one should I use?", "options": [{"id": i, "label": f"Option {n}", "kind": "record"} for n, i in enumerate(ids, 1)]}]


def install(monkeypatch: pytest.MonkeyPatch, check: Any, budget: float = BUDGET) -> None:  # noqa: ANN401
    """``check`` as the seam itself: ``(context, prefetch_result, deadline) -> (questions, completed_at) | None``."""
    monkeypatch.setattr(edition_services, "pre_run_questions", check, raising=False)
    monkeypatch.setattr(edition_services, "pre_run_questions_budget", lambda context: budget, raising=False)


def asking(clock: ReviewClock | None = None, spend: float = 0.0) -> Any:  # noqa: ANN401
    """A check that runs its one search and asks about the two records it admitted, stamped when built."""

    async def check(context: PreRunContext, prefetch: Any, deadline: float) -> Any:  # noqa: ANN401
        await context.search(None)
        if clock is not None:
            clock.now += spend
        return _card("r1", "r2"), rr.review_clock()

    return check


class StalledCaller(ReviewClock):
    """A clock whose waits end ``lag`` seconds late: the turn's loop was busy elsewhere when its time came."""

    def __init__(self, lag: float) -> None:
        super().__init__()
        self.lag = lag

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds)
        if seconds > 0:
            self.now += self.lag


def caller_clock_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rule this contract replaces: the answer counts only when the caller, on its own clock, is in time."""
    real = rr.stamped_answer

    async def on_caller_clock(task: asyncio.Future[Any], deadline: float) -> Any:  # noqa: ANN401
        answer = await real(task, deadline)
        if rr.review_clock() > deadline:
            raise ReviewUnusedError("timeout")
        return answer

    monkeypatch.setattr(rr, "stamped_answer", on_caller_clock)


class TestAStalledTurnStillUsesAQuestionGivenInTime:
    @pytest.mark.asyncio
    async def test_on_a_shared_fake_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = StalledCaller(lag=0.2).install(monkeypatch)
        install(monkeypatch, asking(clock, spend=0.010), budget=0.05)
        start = clock.now
        asked = await pre_run_question(_request(), "q", None)
        assert asked is not None and [o["id"] for o in asked[0]["options"]] == ["r1", "r2"]
        assert clock.now - start >= 0.2, "the turn really woke late"

    @pytest.mark.asyncio
    async def test_negative_control_the_caller_clock_rule_asks_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = StalledCaller(lag=0.2).install(monkeypatch)
        install(monkeypatch, asking(clock, spend=0.010), budget=0.05)
        caller_clock_rule(monkeypatch)
        assert await pre_run_question(_request(), "q", None) is None

    @staticmethod
    def threaded(monkeypatch: pytest.MonkeyPatch, stamped: threading.Event, deadlines: list[float]) -> None:
        def work() -> Any:  # noqa: ANN401
            stamp = rr.review_clock()
            stamped.set()
            return stamp

        async def check(context: PreRunContext, prefetch: Any, deadline: float) -> Any:  # noqa: ANN401
            deadlines.append(deadline)
            await context.search(None)
            stamp = await asyncio.get_running_loop().run_in_executor(None, work)
            return _card("r1", "r2"), stamp

        install(monkeypatch, check, budget=0.1)

    @staticmethod
    async def stalled_turn(stamped: threading.Event, deadlines: list[float]) -> Any:  # noqa: ANN401
        """Run the turn, and once the worker has stamped its answer hold the turn's loop until the deadline has passed:
        the turn wakes late."""
        task = asyncio.ensure_future(pre_run_question(_request(), "q", None))
        await asyncio.to_thread(stamped.wait, 5)
        assert stamped.is_set(), "the check's worker never stamped"
        while rr.review_clock() <= deadlines[0]:
            time.sleep(0.005)  # blocks the loop on purpose: the turn is held, the condition is the deadline
        return await settle(task)

    @pytest.mark.asyncio
    async def test_on_the_real_clock_with_the_check_on_another_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stamped, deadlines = threading.Event(), []
        self.threaded(monkeypatch, stamped, deadlines)
        assert await self.stalled_turn(stamped, deadlines) is not None

    @pytest.mark.asyncio
    async def test_negative_control_on_the_real_clock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stamped, deadlines = threading.Event(), []
        self.threaded(monkeypatch, stamped, deadlines)
        caller_clock_rule(monkeypatch)
        assert await self.stalled_turn(stamped, deadlines) is None


def outcome_check(outcome: str, clock: ReviewClock) -> Any:  # noqa: ANN401
    async def check(context: PreRunContext, prefetch: Any, deadline: float) -> Any:  # noqa: ANN401
        await context.search(None)
        clock.now += 0.05  # the check's own work, on the clock both sides read
        if outcome == "asks":
            return _card("r1", "r2"), rr.review_clock()
        if outcome == "nothing":
            return None
        if outcome == "unadmitted":
            return _card("r1", "not-admitted"), rr.review_clock()
        if outcome == "raises":
            raise RuntimeError("down")
        if outcome == "late":
            return _card("r1", "r2"), deadline + 0.001
        if outcome == "unstamped":
            return _card("r1", "r2")
        await asyncio.sleep(60)  # still running at the deadline
        return None

    return check


OUTCOMES = ["asks", "nothing", "unadmitted", "raises", "late", "unstamped", "still_running"]


class TestEveryOutcomeWaitsForTheDeadline:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", OUTCOMES)
    async def test_the_turn_goes_on_at_the_deadline(self, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_check(outcome, clock))
        start = clock.now
        asked = await pre_run_question(_request(), "q", None)
        assert clock.now - start == pytest.approx(BUDGET)
        assert (asked is not None) is (outcome == "asks")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["unadmitted", "raises", "late", "unstamped", "still_running"])
    async def test_a_failed_check_in_a_strict_request_marks_it(self, monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_check(outcome, clock))
        request = _request(review_strict=True)
        assert await pre_run_question(request, "q", None) is None
        assert rr.review_notice_due(request.tool_state)

    @pytest.mark.asyncio
    async def test_negative_control_returning_when_the_check_is_done_is_caught(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_check("asks", clock))

        async def no_success_pad(task: asyncio.Future[Any], deadline: float) -> Any:  # noqa: ANN401
            answer, _ = await task
            return answer

        monkeypatch.setattr(rr, "stamped_answer", no_success_pad)
        start = clock.now
        await pre_run_question(_request(), "q", None)
        assert clock.now - start != pytest.approx(BUDGET)

    @pytest.mark.asyncio
    async def test_the_deadline_counts_from_when_the_inputs_were_known(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = ReviewClock().install(monkeypatch)
        install(monkeypatch, outcome_check("asks", clock))
        known = clock.now
        clock.now += 0.2  # the turn prepared the check
        await pre_run_question(_request(), "q", None, known_at=known)
        assert clock.now - known == pytest.approx(BUDGET)

    @pytest.mark.asyncio
    async def test_the_deadline_is_handed_to_the_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = ReviewClock().install(monkeypatch)
        seen: list[float] = []

        async def check(context: PreRunContext, prefetch: Any, deadline: float) -> Any:  # noqa: ANN401
            seen.append(deadline)

        install(monkeypatch, check)
        start = clock.now
        await pre_run_question(_request(), "q", None)
        assert seen == [pytest.approx(start + BUDGET)]


class TestCancellation:
    @pytest.mark.asyncio
    async def test_a_cancelled_turn_cancels_its_check_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        running, cancelled = asyncio.Event(), asyncio.Event()

        async def check(*_a: Any) -> None:  # noqa: ANN401
            running.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        install(monkeypatch, check, budget=30.0)
        task = asyncio.ensure_future(pre_run_question(_request(), "q", None))
        await running.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await settle(cancelled.wait())

    @pytest.mark.asyncio
    async def test_a_check_that_ignores_its_cancellation_cannot_hold_the_turn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        release, finished = asyncio.Event(), asyncio.Event()

        async def stubborn(*_a: Any) -> None:  # noqa: ANN401
            try:
                while not release.is_set():
                    with contextlib.suppress(asyncio.CancelledError):
                        await release.wait()
            finally:
                finished.set()

        install(monkeypatch, stubborn, budget=0.05)
        try:
            assert await pre_run_question(_request(), "q", None) is None
            # The turn went on while the check was still ignoring its cancellation.
            assert not finished.is_set()
        finally:
            release.set()
            await settle(finished.wait())

    @pytest.mark.asyncio
    async def test_a_check_that_cancels_itself_is_a_failed_check_not_a_cancelled_turn(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clock = ReviewClock().install(monkeypatch)

        async def cancels(*_a: Any) -> None:  # noqa: ANN401
            raise asyncio.CancelledError

        install(monkeypatch, cancels)
        request = _request(review_strict=True)
        start = clock.now
        assert await pre_run_question(request, "q", None) is None
        assert clock.now - start == pytest.approx(BUDGET)
        assert rr.review_notice_due(request.tool_state)


class TestTheQuestionIsCheckedWithoutReading:
    @pytest.mark.asyncio
    async def test_a_record_admitted_only_after_the_answer_was_given_does_not_count(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The check is held to the records its own search admitted when it answered."""
        clock = ReviewClock().install(monkeypatch)

        async def check(context: PreRunContext, prefetch: Any, deadline: float) -> Any:  # noqa: ANN401
            return _card("r1", "r2"), rr.review_clock()  # it never searched

        install(monkeypatch, check)
        assert await pre_run_question(_request(), "q", None) is None
        assert clock.slept, "and it still waited for the deadline"
