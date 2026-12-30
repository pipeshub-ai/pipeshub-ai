"""Edge cases of ``await_with_retry``'s throttle window (search query embedding): bounds, classification, callers."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import openai
import pytest
from google.genai import errors as genai_errors
from langchain_google_genai._common import GoogleGenerativeAIError

from app.modules.retrieval import query_embed_rate
from app.services.vector_db.search_retry import (
    DEADLINE_RESERVE_SECONDS,
    MIN_DEADLINE_BUDGET_SECONDS,
)
from app.utils import embedding_retry, request_deadline
from app.utils.embedding_retry import await_with_retry
from app.utils.request_deadline import deadline_after

_REQ = httpx.Request("POST", "http://p/v1/embeddings")


def _openai(status: int, body: object = None) -> openai.APIStatusError:
    cls = {429: openai.RateLimitError, 503: openai.InternalServerError, 400: openai.BadRequestError}[status]
    return cls("refused", response=httpx.Response(status, request=_REQ), body=body)


def _gemini_429(wrapped: bool) -> Exception:
    body = {"error": {"code": 429, "message": "You exceeded your current quota.", "status": "RESOURCE_EXHAUSTED"}}
    inner = genai_errors.ClientError(429, body)
    if not wrapped:
        return inner
    try:
        try:
            raise inner
        except genai_errors.APIError as e:
            raise GoogleGenerativeAIError(f"Error embedding content: {e}") from e
    except GoogleGenerativeAIError as w:
        return w


class _Seq:
    """Raises each error in ``errors`` in turn (None = succeed), then succeeds."""

    def __init__(self, errors: list[Exception | None]) -> None:
        self.errors, self.calls = list(errors), 0

    async def __call__(self) -> list[float]:
        self.calls += 1
        if self.calls <= len(self.errors) and (e := self.errors[self.calls - 1]) is not None:
            raise e
        return [0.1]


class _Clock:
    def __init__(self) -> None:
        self.now, self.slept = 1000.0, []

    async def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


async def _run(
    monkeypatch: pytest.MonkeyPatch, fn: object, window: float | None, deadline: float | None = None,
    max_retries: int = 3,
) -> tuple[object, list[float]]:
    clock = _Clock()
    with monkeypatch.context() as m:
        m.setattr(request_deadline.time, "monotonic", lambda: clock.now)
        m.setattr(embedding_retry.asyncio, "sleep", clock.sleep)
        with deadline_after(deadline):
            try:
                result: object = await await_with_retry(
                    fn, max_retries=max_retries, operation="aembed_query", service_name="retrieval",
                    throttle_window_s=window,
                )
            except Exception as exc:
                result = exc
    return result, clock.slept


async def test_total_sleep_never_exceeds_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 that never lifts sleeps exactly the window, no more, for several window sizes."""
    for window in (0.5, 1.0, 3.0, 7.5, 20.0, 45.0, 100.0):
        result, slept = await _run(monkeypatch, _Seq([_openai(429)] * 1000), window)
        assert isinstance(result, openai.RateLimitError)
        assert sum(slept) == pytest.approx(window)
        assert all(s > 0 for s in slept)


async def test_a_deadline_shorter_than_the_window_caps_the_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """With 5 s of a request deadline past the search's reserve and a 20 s window, sleep stops 1 s short of those 5 s:
    the time kept for the next attempt."""
    deadline = 5.0 + DEADLINE_RESERVE_SECONDS + MIN_DEADLINE_BUDGET_SECONDS
    result, slept = await _run(monkeypatch, _Seq([_openai(429)] * 1000), 20.0, deadline=deadline)
    assert isinstance(result, openai.RateLimitError)
    assert sum(slept) == pytest.approx(4.0)


async def test_a_deadline_already_passed_does_not_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deadline already past: the first 429 is raised at once, with no sleep."""
    clock = _Clock()
    fn = _Seq([_openai(429)] * 10)
    monkeypatch.setattr(request_deadline.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(embedding_retry.asyncio, "sleep", clock.sleep)
    with deadline_after(1.0):
        clock.now += 5.0
        with pytest.raises(openai.RateLimitError):
            await await_with_retry(fn, max_retries=3, operation="q", service_name="retrieval", throttle_window_s=20.0)
    assert fn.calls == 1 and clock.slept == []


async def test_without_a_deadline_the_window_alone_bounds_the_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """No deadline set: the window alone bounds the 429 retries (2/4/8 then trimmed)."""
    result, slept = await _run(monkeypatch, _Seq([_openai(429)] * 1000), 20.0)
    assert isinstance(result, openai.RateLimitError)
    assert slept == [2.0, 4.0, 8.0, 6.0]


async def test_success_after_several_429s_returns_the_vector(monkeypatch: pytest.MonkeyPatch) -> None:
    """Success after 4 throttles inside the window returns the vector."""
    fn = _Seq([_openai(429)] * 4)
    result, slept = await _run(monkeypatch, fn, 20.0)
    assert result == [0.1] and fn.calls == 5 and sum(slept) == 20.0


async def test_429_then_503_then_429_keep_separate_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    """429, 503, 429 then success: the 503 is the first of its own three attempts and waits its first backoff."""
    fn = _Seq([_openai(429), _openai(503), _openai(429)])
    result, slept = await _run(monkeypatch, fn, 20.0)
    assert result == [0.1] and fn.calls == 4 and slept == [2.0, 2.0, 8.0]


async def test_a_503_after_window_retried_429s_keeps_its_own_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 503 after three window-retried 429s still gets its own retry budget (429s don't use it up)."""
    fn = _Seq([_openai(429)] * 3 + [_openai(503)] * 3)
    result, slept = await _run(monkeypatch, fn, 20.0)
    assert isinstance(result, openai.InternalServerError)
    assert fn.calls == 6 and slept == [2.0, 4.0, 8.0, 2.0, 4.0]


async def test_non_throttle_errors_keep_three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """503s with a window set still stop after max_retries attempts."""
    fn = _Seq([_openai(503)] * 10)
    result, slept = await _run(monkeypatch, fn, 20.0)
    assert isinstance(result, openai.InternalServerError) and fn.calls == 3 and slept == [2.0, 4.0]


async def test_a_non_retriable_error_is_raised_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 400 and an insufficient_quota 429 are raised after one attempt even with a window."""
    for exc in (_openai(400), _openai(429, {"error": {"code": "insufficient_quota"}})):
        fn = _Seq([exc] * 10)
        result, slept = await _run(monkeypatch, fn, 20.0)
        assert result is exc and fn.calls == 1 and slept == []


@pytest.mark.parametrize("wrapped", [False, True])
async def test_a_gemini_resource_exhausted_error_gets_the_window(wrapped: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Gemini 429 (raw or wrapped by langchain) is treated as a throttle like OpenAI's."""
    fn = _Seq([_gemini_429(wrapped)] * 1000)
    result, slept = await _run(monkeypatch, fn, 20.0)
    assert fn.calls == 5 and sum(slept) == 20.0
    assert isinstance(result, Exception)


async def test_a_bare_api_status_error_429_gets_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy's 429 surfaced as a bare openai.APIStatusError(429) also gets the window."""
    exc = openai.APIStatusError("proxy", response=httpx.Response(429, request=_REQ), body=None)
    fn = _Seq([exc] * 1000)
    _, slept = await _run(monkeypatch, fn, 20.0)
    assert sum(slept) == 20.0


async def test_an_httpx_429_gets_the_window_only_when_one_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """An httpx 429 (as a provider client raises it) is a throttle: the window retries it; without one it is raised
    after one attempt, as before."""
    exc = httpx.HTTPStatusError("429", request=_REQ, response=httpx.Response(429, request=_REQ))
    fn = _Seq([exc] * 1000)
    result, slept = await _run(monkeypatch, fn, 20.0)
    assert result is exc and fn.calls == 5 and sum(slept) == 20.0
    fn = _Seq([exc] * 10)
    result, slept = await _run(monkeypatch, fn, None)
    assert result is exc and fn.calls == 1 and slept == []


async def test_without_a_window_a_429_keeps_three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without throttle_window_s a 429 still gets exactly three attempts (indexing callers)."""
    fn = _Seq([_openai(429)] * 10)
    result, slept = await _run(monkeypatch, fn, None)
    assert isinstance(result, openai.RateLimitError) and fn.calls == 3 and slept == [2.0, 4.0]


@pytest.mark.parametrize("window", [0.0, -5.0])
async def test_a_zero_or_negative_window_raises_the_first_429(window: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """A window of 0 or less retries no 429 at all (fewer than the old three attempts)."""
    fn = _Seq([_openai(429)] * 10)
    result, slept = await _run(monkeypatch, fn, window)
    assert isinstance(result, openai.RateLimitError) and fn.calls == 1 and slept == []


async def test_cancellation_during_the_sleep_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the task while it sleeps between 429s raises CancelledError and stops calling."""
    fn = _Seq([_openai(429)] * 1000)
    started = asyncio.Event()
    real_sleep = asyncio.sleep

    async def sleep(_s: float) -> None:
        started.set()
        await real_sleep(3600)

    monkeypatch.setattr(embedding_retry.asyncio, "sleep", sleep)
    task = asyncio.create_task(
        await_with_retry(fn, max_retries=3, operation="q", service_name="retrieval", throttle_window_s=20.0)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fn.calls == 1


async def test_max_retries_zero_makes_one_attempt_and_never_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_retries=0 still makes one attempt and returns or raises, never None."""
    fn = _Seq([None])
    assert (await _run(monkeypatch, fn, 20.0, max_retries=0))[0] == [0.1]
    fn = _Seq([_openai(503)] * 10)
    result, _ = await _run(monkeypatch, fn, 20.0, max_retries=0)
    assert isinstance(result, openai.InternalServerError) and fn.calls == 1


async def test_the_query_throttle_is_reported_once_per_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """note_query_throttle runs once per 429 attempt: five times over the 20 s window, not a storm."""
    seen: list[BaseException] = []
    fn = _Seq([_openai(429)] * 1000)

    async def attempt() -> list[float]:
        return await query_embed_rate.reporting_throttles(object(), fn())

    monkeypatch.setattr(query_embed_rate, "note_query_throttle", lambda _e, exc: seen.append(exc))
    await _run(monkeypatch, attempt, 20.0)
    assert len(seen) == fn.calls == 5


def test_only_the_query_path_passes_a_window() -> None:
    """Every await_with_retry caller in app/: only retrieval_service passes throttle_window_s."""
    root = Path(__file__).resolve().parents[3] / "app"
    callers: dict[str, int] = {}
    for path in root.rglob("*.py"):
        text = path.read_text()
        for m in re.finditer(r"await_with_retry\(", text):
            if text[max(0, m.start() - 10):m.start()].endswith("def "):
                continue
            call = text[m.start():m.start() + 1200]
            callers[f"{path.relative_to(root)}:{text.count(chr(10), 0, m.start()) + 1}"] = "throttle_window_s" in call
    assert callers, "no callers found"
    windowed = {k for k, v in callers.items() if v}
    assert windowed and all(k.startswith("modules/retrieval/retrieval_service.py") for k in windowed), callers
