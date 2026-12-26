"""A request that is strict about its review (``review_strict``) is told when its pre-run question check failed.

The check never decides the turn: a failure asks nothing and the turn runs. In a strict request the person is told
that something they chose could not be used, the same way a failed review of what a search found tells them: the
request is marked (``review_notice_due``) and its answer ends with the review notice, once. A request that is not
strict, a check that worked, and a request that never ran a check are all left as they were.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.pre_run_questions import PreRunContext, pre_run_question
from app.agents.agent_loop.respond import AnswerFinalizer
from app.modules.retrieval.retrieved_review import (
    DEFAULT_REVIEW_NOTICE,
    REVIEW_NOTICE_DUE_STATE_KEY,
    register_review_notice,
    review_notice_due,
    with_review_notice,
)
from tests.support.bound_org import bind_test_org
from tests.support.review_seam import ReviewClock, stamped_check
from tests.unit.agents.adapter.conftest import make_context


@pytest.fixture(autouse=True)
def _bound_org():  # noqa: ANN202 - a pytest fixture
    yield from bind_test_org("org-1")


@pytest.fixture(autouse=True)
def _default_notice() -> Any:  # noqa: ANN401
    register_review_notice(DEFAULT_REVIEW_NOTICE)
    yield
    register_review_notice(DEFAULT_REVIEW_NOTICE)


def _request(**state: Any) -> AgentContext:  # noqa: ANN401
    service = MagicMock()
    service.search_with_filters = AsyncMock(return_value={"searchResults": [{"metadata": {"recordId": "r1"}}]})
    return AgentContext.from_chat_state(
        {"org_id": "org-1", "user_id": "user-1", "query": "q", "retrieval_service": service,
         "graph_provider": MagicMock(), **state},
        event_sink=MagicMock(), protocol="legacy",
    )


def _card(*ids: str) -> list[dict[str, Any]]:
    return [{
        "question": "Several documents match. Which one should I use?",
        "options": [{"id": i, "label": f"Option {n}", "kind": "record"} for n, i in enumerate(ids, 1)],
    }]



@pytest.fixture(autouse=True)
def _review_clock(monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
    """Checks and reviews run on a clock the test drives: a deadline is waited for without really waiting."""
    return ReviewClock().install(monkeypatch)


async def _raises(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
    raise RuntimeError("down")


async def _hangs(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
    await asyncio.sleep(30)


async def _unadmitted(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
    await ctx.search(None)
    return _card("r1", "not-admitted")


async def _asks_nothing(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
    return None


async def _check(request: AgentContext, impl: Any, *, budget: float = 0.05) -> Any:  # noqa: ANN401
    with patch.object(edition_services, "pre_run_questions", stamped_check(impl), create=True):
        return await pre_run_question(request, "q", None, budget=budget)


FAILURES = pytest.mark.parametrize("impl", [_raises, _hangs, _unadmitted], ids=lambda f: f.__name__)


class TestTheRequestIsMarked:
    @FAILURES
    @pytest.mark.asyncio
    async def test_a_failed_check_in_a_strict_request_marks_it(self, impl: Any) -> None:  # noqa: ANN401
        request = _request(review_strict=True)
        assert await _check(request, impl, budget=0.02) is None
        assert review_notice_due(request.tool_state)

    @FAILURES
    @pytest.mark.asyncio
    async def test_a_failed_check_in_a_request_that_is_not_strict_leaves_it_as_it_was(self, impl: Any) -> None:  # noqa: ANN401
        request = _request(review_strict=False)
        assert await _check(request, impl, budget=0.02) is None
        assert not review_notice_due(request.tool_state)

    @pytest.mark.asyncio
    async def test_a_check_that_asks_nothing_does_not_mark_a_strict_request(self) -> None:
        request = _request(review_strict=True)
        assert await _check(request, _asks_nothing) is None
        assert not review_notice_due(request.tool_state)

    @pytest.mark.asyncio
    async def test_a_strict_request_with_no_check_budget_runs_no_check_and_is_not_marked(self) -> None:
        request = _request(review_strict=True)
        assert await _check(request, _raises, budget=0.0) is None
        assert not review_notice_due(request.tool_state)

    @pytest.mark.asyncio
    async def test_a_cancelled_turn_propagates_and_marks_nothing(self) -> None:
        running = asyncio.Event()

        async def waits(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
            running.set()
            await asyncio.sleep(60)

        request = _request(review_strict=True)
        task = asyncio.ensure_future(_check(request, waits, budget=30.0))
        await running.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not review_notice_due(request.tool_state)

    @pytest.mark.asyncio
    async def test_a_check_that_cancels_itself_is_a_failed_check(self) -> None:
        async def cancelled(ctx: PreRunContext, prefetch: Any) -> Any:  # noqa: ANN401
            raise asyncio.CancelledError

        request = _request(review_strict=True)
        assert await _check(request, cancelled) is None
        assert review_notice_due(request.tool_state)


class _Sink:
    async def write(self, event: dict[str, Any]) -> bool:
        return True


async def _finalized(**state_marks: Any) -> dict[str, Any]:  # noqa: ANN401
    context = make_context()
    context.tool_state.update(state_marks)
    return await AnswerFinalizer(context, CitationCollector(context)).run(
        agent_success=True, agent_error=None, event_sink=_Sink(), agent_output="The answer.", streamed_answer="The answer.",
    )


class TestTheAnswerSaysSo:
    @pytest.mark.asyncio
    async def test_a_marked_request_ends_its_answer_with_the_notice(self) -> None:
        plain = await _finalized()
        marked = await _finalized(**{REVIEW_NOTICE_DUE_STATE_KEY: True})
        assert plain["answer"] == "The answer."
        assert marked["answer"] == f"The answer.\n\n{DEFAULT_REVIEW_NOTICE}"
        assert {k: v for k, v in marked.items() if k != "answer"} == {k: v for k, v in plain.items() if k != "answer"}

    @pytest.mark.asyncio
    async def test_a_request_that_is_not_marked_answers_byte_identically(self) -> None:
        assert await _finalized(**{REVIEW_NOTICE_DUE_STATE_KEY: False}) == await _finalized()

    @pytest.mark.asyncio
    async def test_a_replaced_notice_is_the_one_shown(self) -> None:
        register_review_notice("Another sentence.")
        assert (await _finalized(**{REVIEW_NOTICE_DUE_STATE_KEY: True}))["answer"] == "The answer.\n\nAnother sentence."

    @pytest.mark.asyncio
    async def test_a_failed_check_in_a_strict_request_reaches_the_answer(self) -> None:
        request = _request(review_strict=True)
        await _check(request, _raises, budget=0.02)
        finalized = await AnswerFinalizer(request, CitationCollector(request)).run(
            agent_success=True, agent_error=None, event_sink=_Sink(), agent_output="The answer.",
            streamed_answer="The answer.",
        )
        assert finalized["answer"] == f"The answer.\n\n{DEFAULT_REVIEW_NOTICE}"

    @pytest.mark.parametrize("value", [False, None, "true", 1, 0])
    def test_only_a_true_mark_adds_the_notice(self, value: Any) -> None:  # noqa: ANN401
        assert with_review_notice("A.", {REVIEW_NOTICE_DUE_STATE_KEY: value}) == "A."

    def test_an_empty_answer_is_the_notice(self) -> None:
        assert with_review_notice("", {REVIEW_NOTICE_DUE_STATE_KEY: True}) == DEFAULT_REVIEW_NOTICE


class TestAStrictKnowledgeCallThatFailsItsReview:
    """The same notice when a strict request's review of a knowledge call fails: the call marks the request's own
    state, so the answer says so whatever the model wrote from the tool's message."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("budget", [None, 0.02])
    async def test_its_answer_ends_with_the_notice(self, monkeypatch: pytest.MonkeyPatch, budget: Any) -> None:  # noqa: ANN401
        from app.modules.retrieval.retrieved_review import (
            RetrievedResults,
            ReviewAdmission,
            review_call,
            review_deadline,
        )

        async def down(*_a: Any) -> None:  # noqa: ANN401
            raise RuntimeError("down")

        monkeypatch.setattr(edition_services, "review_budget", lambda context: budget)
        monkeypatch.setattr(edition_services, "review_retrieved", down)
        request = _request(review_strict=True)
        results = RetrievedResults(ranked=("v1",), admission=ReviewAdmission([], {"v1": "r1"}))
        assert (await review_call(request.tool_state, "c", results, review_deadline(request.tool_state))).dropped
        finalized = await AnswerFinalizer(request, CitationCollector(request)).run(
            agent_success=True, agent_error=None, event_sink=_Sink(), agent_output="The answer.",
            streamed_answer="The answer.",
        )
        assert finalized["answer"] == f"The answer.\n\n{DEFAULT_REVIEW_NOTICE}"

    @pytest.mark.asyncio
    async def test_a_model_that_already_gave_the_notice_does_not_get_it_twice(self) -> None:
        marked = await _finalized(**{REVIEW_NOTICE_DUE_STATE_KEY: True})
        context = make_context()
        context.tool_state[REVIEW_NOTICE_DUE_STATE_KEY] = True
        again = await AnswerFinalizer(context, CitationCollector(context)).run(
            agent_success=True, agent_error=None, event_sink=_Sink(), agent_output=marked["answer"],
            streamed_answer=marked["answer"],
        )
        assert again["answer"] == marked["answer"]
