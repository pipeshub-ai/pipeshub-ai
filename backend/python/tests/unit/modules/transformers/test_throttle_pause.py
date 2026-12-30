"""A 429 on a key without a configured limit pauses every indexing embedding call of the process, not just its own."""

from __future__ import annotations

import asyncio
import time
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
    pause_of,
)
from app.services.spend_guard.retry_policy import RetryBudget
from harness_core.testing.virtual_time import on_virtual_time
from tests.support.vectorstore_world import make_vectorstore

pytestmark = pytest.mark.usefixtures("bound_org")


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


async def test_a_search_never_waits_for_the_pause(monkeypatch) -> None:
    """``call`` without a pause is the search path: it is sent while indexing on the same key waits."""
    embedder, sleep = MagicMock(), AsyncMock()
    pause_of(embedder).note(50.0, sent_at=time.monotonic())
    monkeypatch.setattr("app.services.llm_gateway.embedding_gateway.asyncio.sleep", sleep)
    assert await EmbeddingGateway(retry_budget=RetryBudget()).call(AsyncMock(return_value=[0.1])) == [0.1]
    sleep.assert_not_awaited()


class _Provider:
    """Refuses everything until ``opens`` on the loop's clock, then serves."""

    model = "m"

    def __init__(self, opens: float) -> None:
        self.opens, self.refused = opens, 0

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        await asyncio.sleep(0.2)
        if asyncio.get_running_loop().time() < self.opens:
            self.refused += 1
            raise _refusal()
        return [[0.1] for _ in texts]


@on_virtual_time
async def test_thirty_batches_against_a_refusing_provider_do_not_storm_it(monkeypatch) -> None:
    """Each batch used to repeat its own request: 90 requests, and all 30 records failed an attempt."""
    clock = asyncio.get_running_loop().time
    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(throttle_pause, "ThrottlePause", lambda: ThrottlePause(clock=clock))
    vs = make_vectorstore()
    vs.embedding_provider, provider = "openAI", _Provider(opens=clock() + 10)
    vs.dense_embeddings = provider

    results = await asyncio.gather(
        *(vs._embed_documents_with_retry([f"text {i}"], f"rec-{i}") for i in range(30)), return_exceptions=True,
    )
    # The first two to ask again are refused a third time and handed back: their records come again, with no attempt counted.
    handed_back = [r for r in results if isinstance(r, EmbeddingRateLimited)]
    assert len(handed_back) <= 2 and sum(r == [[0.1]] for r in results) == 30 - len(handed_back)
    # All 30 were on their way when the first was refused; after that only a request or two found out that it was not over.
    assert 30 < provider.refused <= 40


@on_virtual_time
async def test_a_longer_wait_named_by_an_earlier_request_holds_the_calls_that_wait_already() -> None:
    clock = asyncio.get_running_loop().time
    pause, started = ThrottlePause(clock=clock), clock()
    pause.note(None, sent_at=started)
    turn = asyncio.create_task(pause.wait_turn())
    await asyncio.sleep(1)
    pause.note(40.0, sent_at=started - 5)
    await turn
    assert clock() - started >= 41
