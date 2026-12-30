"""A 429 on a key without a configured limit pauses every indexing embedding call of the process, not just its own."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest

from app.services.llm_gateway import throttle_pause
from app.services.llm_gateway.embedding_gateway import (
    EmbeddingGateway,
    EmbeddingRateLimited,
)
from app.services.llm_gateway.throttle_pause import (
    ThrottlePause,
    forget_pauses,
    pause_of,
)
from app.services.spend_guard.retry_policy import RetryBudget
from tests.support.vectorstore_world import make_vectorstore

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.usefixtures("bound_org")


@pytest.fixture(autouse=True)
def _no_pauses() -> Iterator[None]:
    forget_pauses()
    yield
    forget_pauses()


def _refusal(retry_after: str | None = None) -> openai.RateLimitError:
    response = httpx.Response(
        429, headers={"Retry-After": retry_after} if retry_after else {}, request=httpx.Request("POST", "http://x/v1/embeddings"),
    )
    return openai.RateLimitError("slow down", response=response, body=None)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestLength:
    def test_a_refusal_that_names_no_wait_doubles_the_pause_up_to_a_minute(self) -> None:
        clock = _Clock()
        pause, lengths = ThrottlePause(clock=clock), []
        for _ in range(8):
            lengths.append(pause.note(None, sent_at=clock.now))
            clock.now += lengths[-1]
        assert lengths == [2, 4, 8, 16, 32, 60, 60, 60]

    def test_refusals_of_requests_already_on_their_way_do_not_lengthen_it(self) -> None:
        clock = _Clock()
        pause = ThrottlePause(clock=clock)
        sent = clock.now
        clock.now += 1
        for _ in range(30):
            pause.note(None, sent_at=sent)
        assert pause.remaining() == 2

    def test_the_providers_own_wait_is_used(self) -> None:
        clock = _Clock()
        pause = ThrottlePause(clock=clock)
        assert pause.note(17.0, sent_at=clock.now) == 17
        assert pause.note(40.0, sent_at=clock.now - 5) == 40, "a longer one from an earlier request counts too"

    def test_an_answer_ends_the_doubling_and_shortens_the_interval_until_the_key_is_unpaced(self) -> None:
        clock = _Clock()
        pause = ThrottlePause(clock=clock)
        for _ in range(3):
            clock.now += pause.note(None, sent_at=clock.now)
        assert pause._interval == 1.0
        pause.served(sent_at=clock.now - 100)
        assert pause._interval == 1.0, "an answer to a request from before the pause says nothing"
        for _ in range(50):
            pause.served(sent_at=clock.now)
        assert pause._interval == 0
        assert pause.note(None, sent_at=clock.now) == throttle_pause.BASE_S

    def test_turns_are_an_interval_apart_after_the_pause(self) -> None:
        clock = _Clock()
        pause = ThrottlePause(clock=clock)
        pause.note(None, sent_at=clock.now)
        assert [pause._turn(60)[0] for _ in range(3)] == [2.0, 2.25, 2.5]
        assert pause._turn(1.0)[2] is False, "a turn beyond what the call may wait is not taken"
        assert pause._turn(60)[0] == 2.75


class TestTurn:
    async def test_a_pause_longer_than_the_call_may_sleep_hands_the_work_back(self) -> None:
        pause = ThrottlePause()
        pause.note(300.0, sent_at=time.monotonic())
        with pytest.raises(EmbeddingRateLimited) as raised:
            await pause.wait_turn()
        assert 299 < raised.value.retry_after <= 375

    def test_two_credentials_do_not_share_a_pause(self) -> None:
        def client(key: str) -> object:
            made = type("Client", (), {})()
            made.model, made.api_key = "m", key
            return made

        assert pause_of(client("a")) is pause_of(client("a"))
        assert pause_of(client("a")) is not pause_of(client("b"))


async def test_a_paced_call_that_stays_refused_is_handed_back_with_a_wait(monkeypatch) -> None:
    monkeypatch.setattr(throttle_pause, "BASE_S", 0.01)
    pause, send = ThrottlePause(), AsyncMock(side_effect=_refusal())
    with pytest.raises(EmbeddingRateLimited):
        await EmbeddingGateway(retry_budget=RetryBudget()).call(send, pause=pause)
    assert send.await_count == 3


async def test_a_search_never_waits_for_the_pause() -> None:
    """``call`` without a pause is the search path: it is sent while indexing waits."""
    embedder = MagicMock()
    pause_of(embedder).note(50.0, sent_at=time.monotonic())
    started = time.monotonic()
    assert await EmbeddingGateway(retry_budget=RetryBudget()).call(AsyncMock(return_value=[0.1])) == [0.1]
    assert time.monotonic() - started < 1


class _Provider:
    """Refuses everything for ``closed_s``, then serves."""

    model = "m"

    def __init__(self, closed_s: float) -> None:
        self.opens, self.sent, self.refused = time.monotonic() + closed_s, 0, 0

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        self.sent += 1
        await asyncio.sleep(0.002)
        if time.monotonic() < self.opens:
            self.refused += 1
            raise _refusal()
        return [[0.1] for _ in texts]


async def test_thirty_batches_against_a_refusing_provider_do_not_storm_it(monkeypatch) -> None:
    """Each batch used to repeat its own request: 90 requests, and all 30 records failed an attempt."""
    monkeypatch.setattr(throttle_pause, "BASE_S", 0.1)
    monkeypatch.setattr(throttle_pause, "INTERVAL_FIRST_S", 0.01)
    vs = make_vectorstore()
    vs.embedding_provider, provider = "openAI", _Provider(closed_s=0.25)
    vs.dense_embeddings = provider

    async def batch(i: int) -> Any:  # noqa: ANN401
        await asyncio.sleep(i * 0.01)
        return await vs._embed_documents_with_retry([f"text {i}"], f"rec-{i}")

    results = await asyncio.gather(*(batch(i) for i in range(30)), return_exceptions=True)
    failed = [r for r in results if isinstance(r, BaseException) and not isinstance(r, EmbeddingRateLimited)]
    assert failed == [], "a refused batch waits; it is not a failed attempt of its record"
    assert sum(r == [[0.1]] for r in results) >= 25
    assert provider.refused <= 12
