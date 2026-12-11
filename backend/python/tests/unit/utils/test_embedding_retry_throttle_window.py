"""``await_with_retry``'s throttle window: a search's query embedding keeps retrying a 429 while an indexing run holds
the provider key at its quota, for a bounded time, instead of giving up after three quick attempts."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from app.services.vector_db.search_retry import (
    DEADLINE_RESERVE_SECONDS,
    MIN_DEADLINE_BUDGET_SECONDS,
)
from app.utils import embedding_retry, request_deadline
from app.utils.embedding_retry import await_with_retry
from app.utils.request_deadline import deadline_after


def _error(status: int) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "http://p/v1/embeddings"))
    cls = openai.RateLimitError if status == 429 else openai.InternalServerError
    return cls("refused", response=response, body=None)


class _Flaky:
    def __init__(self, failures: int, error: Exception) -> None:
        self.failures, self.error, self.calls = failures, error, 0

    async def __call__(self) -> list[float]:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return [0.1]


class _Seq:
    """Raises each error in ``errors`` in turn, then succeeds."""

    def __init__(self, errors: list[Exception]) -> None:
        self.errors, self.calls = errors, 0

    async def __call__(self) -> list[float]:
        self.calls += 1
        if self.calls <= len(self.errors):
            raise self.errors[self.calls - 1]
        return [0.1]


async def _run(
    monkeypatch: pytest.MonkeyPatch, fn: _Flaky, window: float | None,
) -> tuple[object, list[float]]:
    sleep = AsyncMock()
    with monkeypatch.context() as m:
        m.setattr(embedding_retry.asyncio, "sleep", sleep)
        try:
            result: object = await await_with_retry(
                fn, max_retries=3, operation="aembed_query", service_name="retrieval", throttle_window_s=window,
            )
        except Exception as exc:
            result = exc
    return result, [c.args[0] for c in sleep.await_args_list]


async def test_a_throttle_outlasting_three_attempts_is_waited_out_within_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(4, _error(429))

    result, slept = await _run(monkeypatch, fn, 20.0)

    assert result == [0.1]
    assert fn.calls == 5
    assert slept == [2.0, 4.0, 8.0, 6.0]  # backoff as before, the last wait cut to what is left of the window


async def test_a_throttle_that_never_lifts_stops_at_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(10**6, _error(429))

    result, slept = await _run(monkeypatch, fn, 20.0)

    assert isinstance(result, openai.RateLimitError)
    assert sum(slept) == 20.0


_SEARCH_RESERVE = DEADLINE_RESERVE_SECONDS + MIN_DEADLINE_BUDGET_SECONDS


async def test_the_request_deadline_cuts_the_window_short(monkeypatch: pytest.MonkeyPatch) -> None:
    """The window stops early enough that the vector search after the embed, and the attempt before it, still fit."""
    fn = _Flaky(10**6, _error(429))
    now = [1000.0]
    slept: list[float] = []
    left_at_last_attempt: list[float | None] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    async def attempt() -> list[float]:
        left_at_last_attempt[:] = [request_deadline.seconds_left()]
        return await fn()

    monkeypatch.setattr(request_deadline.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(embedding_retry.asyncio, "sleep", sleep)
    with deadline_after(_SEARCH_RESERVE + 3.0), pytest.raises(openai.RateLimitError):
        await await_with_retry(
            attempt, max_retries=3, operation="aembed_query", service_name="retrieval", throttle_window_s=20.0,
        )

    assert slept == [2.0]
    # The last attempt still has a second of its own before the search's reserve.
    assert left_at_last_attempt == [pytest.approx(_SEARCH_RESERVE + 1.0)]


async def test_a_retry_that_succeeds_leaves_the_vector_search_its_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    """25 s left, three quick 429s, then a success: the waits keep time for that last attempt, so the vector search
    after it still starts (before, the third wait ran to the reserve and a 0.125 s success left the search short)."""
    fn = _Flaky(3, _error(429))
    now = [1000.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    async def attempt() -> list[float]:
        now[0] += 0.125  # each provider round trip
        return await fn()

    monkeypatch.setattr(request_deadline.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(embedding_retry.asyncio, "sleep", sleep)
    with deadline_after(25.0):
        result = await await_with_retry(
            attempt, max_retries=3, operation="aembed_query", service_name="retrieval", throttle_window_s=20.0,
        )
        left_for_search = request_deadline.seconds_left()

    assert result == [0.1] and fn.calls == 4
    assert slept == [2.0, 4.0, pytest.approx(6.625)]
    assert left_for_search >= _SEARCH_RESERVE


async def test_a_deadline_inside_the_search_reserve_retries_no_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(10**6, _error(429))
    sleep = AsyncMock()

    monkeypatch.setattr(embedding_retry.asyncio, "sleep", sleep)
    with deadline_after(_SEARCH_RESERVE - 0.5), pytest.raises(openai.RateLimitError):
        await await_with_retry(
            fn, max_retries=3, operation="aembed_query", service_name="retrieval", throttle_window_s=20.0,
        )

    assert fn.calls == 1 and not sleep.await_args_list


async def test_a_transient_wait_after_throttle_waits_keeps_the_search_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    """429, 429, then 503s with 8 s past the search's reserve: the throttle waits take 6 s, and the 503's 2 s wait would
    leave the next attempt under its 1 s, so the 503 is raised rather than slept on (before, the 503s slept 2 s and
    4 s and a success left the vector search short of its reserve)."""
    fn = _Seq([_error(429), _error(429), _error(503), _error(503)])
    now = [1000.0]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(request_deadline.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(embedding_retry.asyncio, "sleep", sleep)
    with deadline_after(_SEARCH_RESERVE + 8.0), pytest.raises(openai.InternalServerError):
        await await_with_retry(
            fn, max_retries=3, operation="aembed_query", service_name="retrieval", throttle_window_s=20.0,
        )

    assert slept == [2.0, 4.0] and fn.calls == 3


class _ProviderThrottle(Exception):
    """A Cohere / Voyage / Bedrock style 429: not an OpenAI or google-genai error, only a ``status_code``."""

    status_code = 429


async def test_a_non_openai_429_gets_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(4, _ProviderThrottle("slow down"))

    result, slept = await _run(monkeypatch, fn, 20.0)

    assert result == [0.1]
    assert fn.calls == 5
    assert slept == [2.0, 4.0, 8.0, 6.0]


async def test_a_non_openai_429_without_a_window_is_raised_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(10**6, _ProviderThrottle("slow down"))

    result, slept = await _run(monkeypatch, fn, None)

    assert isinstance(result, _ProviderThrottle) and fn.calls == 1 and slept == []


async def test_a_transient_failure_keeps_its_three_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(10**6, _error(503))

    result, _ = await _run(monkeypatch, fn, 20.0)

    assert isinstance(result, openai.InternalServerError)
    assert fn.calls == 3


@pytest.mark.parametrize("error", [_error(429), _error(503)])
async def test_without_a_window_every_failure_keeps_three_attempts(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    fn = _Flaky(10**6, error)

    _, slept = await _run(monkeypatch, fn, None)

    assert fn.calls == 3
    assert slept == [2.0, 4.0]
