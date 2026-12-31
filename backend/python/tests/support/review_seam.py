"""Stand-ins for ``edition_services.review_retrieved`` and ``pre_run_questions`` in tests, on a clock the test drives.

A review answers ``(answer, completed_at)`` stamped with ``retrieved_review.review_clock``, and the call waits until
its deadline before it looks. ``ReviewClock`` replaces that clock and that wait: a wait first lets every review that
is already running finish what it can do at this moment, then moves the clock on to the time asked for. Nothing
really waits, and a review that does real waiting (``asyncio.sleep`` with a positive time) is still running when the
call looks, as a slow review is.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.modules.retrieval import retrieved_review as rr

if TYPE_CHECKING:
    import pytest

#: How many turns of the event loop a wait gives the reviews already running before the clock moves.
_TURNS = 50


class ReviewClock:
    """``now`` is the time on ``review_clock``; ``slept`` the waits asked for, in order."""

    def __init__(self, now: float = 100.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        target = self.now + max(seconds, 0.0)
        for _ in range(_TURNS):
            await asyncio.sleep(0)
        # A review that moved the clock on while the caller waited (its own work) is not waited for twice.
        self.now = max(self.now, target)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> ReviewClock:
        monkeypatch.setattr(rr, "_monotonic", self)
        monkeypatch.setattr(rr, "_sleep", self.sleep)
        return self


Review = Callable[[Any, str, Any], Awaitable[Any]]


def stamped(review: Review, *, read_cited: bool = True) -> Callable[..., Awaitable[Any]]:
    """``review`` (``(context, call_id, results) -> answer``) as the seam answers: ``(answer, completed_at)``, stamped
    once the answer is built; ``None`` stays ``None``. A copy the answer names to cite is read first
    (``ReviewAdmission.read_cited``), as a real review does; one that cannot be read is left in the answer, for the
    call's own check to refuse."""

    async def review_retrieved(context: Any, call_id: str, results: Any, deadline: float) -> Any:  # noqa: ANN401
        answer = await review(context, call_id, results)
        if answer is None:
            return None
        cite_as = getattr(answer, "cite_as", None)
        if read_cited and isinstance(cite_as, dict) and cite_as and hasattr(results.admission, "read_cited"):
            with contextlib.suppress(rr.ReviewInvalidError):
                await results.admission.read_cited(context, cite_as)
        return answer, rr.review_clock()

    return review_retrieved


def stamped_check(check: Callable[[Any, Any], Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """A pre-run question check written as ``(context, prefetch_result) -> questions`` as the seam answers:
    ``(questions, completed_at)``, stamped once the answer is built; ``None`` stays ``None``."""

    async def pre_run_questions(context: Any, prefetch_result: Any, deadline: float) -> Any:  # noqa: ANN401
        questions = await check(context, prefetch_result)
        return None if questions is None else (questions, rr.review_clock())

    return pre_run_questions


__all__ = ["ReviewClock", "stamped", "stamped_check"]
