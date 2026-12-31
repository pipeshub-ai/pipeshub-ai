"""The shared budget of a chat model: chat is counted and never waits, indexing goes before classification, across processes."""

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import fakeredis
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from app.agent_loop_lib.core.streaming import StreamCompleteEvent
from app.agents.agent_loop.spend_callbacks import (
    CountedTransport,
    with_spend_callbacks,
)
from app.services.llm_gateway import fleet_breaker, model_budget, rate_bucket, wire
from app.services.llm_gateway.fleet_redis import FleetRedis, bind_fleet_redis
from app.services.llm_gateway.gateway import LLMGateway, RateLimited
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from tests.support.provider_errors import openai_error


def _entry(limit: dict[str, int] | None = None, key: str = "k1") -> dict[str, Any]:
    return {"provider": "openAI", "configuration": {"model": "m", "apiKey": key, "rateLimit": limit}}


@pytest.fixture
async def redis():  # noqa: ANN201
    """One store for the whole deployment; the breaker is off, so that a call meets the budget alone."""
    client = fakeredis.FakeAsyncRedis()
    before = fleet_breaker._install_secret
    fleet_breaker.bind_install_secret("test-secret")
    bind_fleet_redis(FleetRedis(lambda: client))
    model_budget.forget_budgets()
    with patch.object(LLMGateway, "_fleet", lambda _self: None):
        yield client
    bind_fleet_redis(None)
    fleet_breaker._install_secret = before
    model_budget.forget_budgets()
    await client.aclose()


def _process(entry: dict[str, Any]) -> model_budget.ModelBudget:
    """The budget as another process holds it: built from the same stored entry, sharing nothing in memory."""
    model_budget.forget_budgets()
    return model_budget.budget_for("openAI", entry, None)


def _model(answers: int = 50) -> GenericFakeChatModel:
    usage = {"input_tokens": 30, "output_tokens": 12, "total_tokens": 42}
    return GenericFakeChatModel(messages=iter([AIMessage(content="ok", usage_metadata=usage) for _ in range(answers)]))


async def _state(redis: Any) -> dict[str, str]:  # noqa: ANN401
    keys = [k async for k in redis.scan_iter("*:s")]
    assert len(keys) <= 1, "one model on one credential is one bucket"
    return {k.decode(): v.decode() for k, v in (await redis.hgetall(keys[0])).items()} if keys else {}


async def test_a_chat_call_is_counted_and_an_indexing_process_sees_it(redis) -> None:
    chat = _process(_entry())
    model = _model()
    model.callbacks = [model_budget.BudgetTap(chat)]
    indexing = _process(_entry())
    assert not (await indexing.admit("classify", 10)).queries
    await model.ainvoke("hello")
    await chat.drain()
    assert (await indexing.admit("classify", 10)).queries


async def test_a_restarted_process_goes_on_where_the_others_are(redis) -> None:
    """What was used, who is asking and when classification last went are the store's, not the process's."""
    before = _process(_entry({"requestsPerMinute": 60}))
    for _ in range(20):
        before.count("query", rate_bucket.Cost(1, 0))
    await before.drain()
    assert (await before.admit("classify", 1)).go  # the one call that always goes
    restarted = _process(_entry({"requestsPerMinute": 60}))
    answer = await restarted.admit("classify", 1)
    assert not answer.go
    assert answer.queries


async def test_the_tokens_of_a_chat_count_against_a_configured_limit(redis) -> None:
    chat = _process(_entry({"tokensPerMinute": 6000}))
    model = _model()
    model.callbacks = [model_budget.BudgetTap(chat)]
    await model.ainvoke("hello")
    await chat.drain()
    assert float((await _state(redis))["qk"]) == pytest.approx(4.2, rel=0.05)


async def test_two_credentials_do_not_share(redis) -> None:
    one, other = _process(_entry(key="a")), _process(_entry(key="b"))
    one.count("query", rate_bucket.Cost(1, 0))
    await one.drain()
    assert not (await other.admit("index", 1)).queries


async def test_a_store_that_is_down_delays_no_chat_and_stops_no_call(redis) -> None:
    budget = _process(_entry())
    await budget.admit("index", 1)
    calls = 0

    class Hanging:
        batch_writes = False

        async def call(self, *_: object) -> None:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.2)
            raise ConnectionError

    budget._bucket.engine = Hanging()
    model = _model()
    model.callbacks = [model_budget.BudgetTap(budget)]
    started = time.perf_counter()
    for _ in range(20):
        await model.ainvoke("hello")
    assert time.perf_counter() - started < 0.2  # not one of them waited for the store
    await budget.drain()
    seen = calls
    assert (await budget.admit("classify", 1)).go
    assert calls == seen  # and the store is left alone for a while


async def test_no_secret_or_store_yet_means_no_counting_and_no_waiting() -> None:
    bind_fleet_redis(None)
    budget = _process(_entry())
    budget.count("query", rate_bucket.Cost(1, 0))
    await budget.drain()
    assert (await budget.admit("classify", 1)).go


async def _call(gateway: LLMGateway, budget: model_budget.ModelBudget, site: str, order: list[str], seconds: float = 0.01) -> None:
    async def send() -> None:
        order.append(site)
        await asyncio.sleep(seconds)

    await gateway.call(send, provider="p", call_site=site, budget=budget)


async def test_indexing_calls_take_a_free_slot_before_classification(redis) -> None:
    gateway, budget, order = LLMGateway(1), _process(_entry()), []
    first = asyncio.create_task(_call(gateway, budget, "table_summary", order, 0.05))
    await asyncio.sleep(0.03)
    late = [asyncio.create_task(_call(gateway, budget, s, order)) for s in ("classify", "classify", "table_summary", "table_summary")]
    await asyncio.gather(first, *late)
    assert order == ["table_summary"] * 3 + ["classify"] * 2


async def test_a_refused_chat_pauses_the_lower_classes_of_another_process(redis) -> None:
    chat, indexing = _process(_entry()), _process(_entry())
    tap = model_budget.BudgetTap(chat)
    tap.begin("r")
    wire.note_response(429, 3.0)  # inside the SDK, which will try again and tell nobody
    tap.end("r", 5)
    await chat.drain()
    answer = await indexing.admit("index", 1)
    assert not answer.go
    assert answer.refused


async def test_a_refused_indexing_call_pauses_the_other_replica(redis) -> None:
    mine, other = _process(_entry()), _process(_entry())

    async def refused() -> None:
        raise openai_error(429)

    with patch("app.services.llm_gateway.gateway.RATE_LIMIT_ATTEMPTS", 1), pytest.raises(Exception):  # noqa: B017
        await LLMGateway(2).call(refused, provider="p", call_site="table_summary", budget=mine)
    await mine.drain()
    assert (await other.admit("classify", 1)).refused


async def test_a_chat_takes_the_calls_in_flight_back_to_the_start_and_a_quiet_minute_gives_them_back(redis) -> None:
    gateway, budget, order = LLMGateway(2, ceiling=6), _process(_entry()), []
    gateway.limiter.set_limit(6)
    budget.count("query", rate_bucket.Cost(1, 0))
    await budget.drain()
    await _call(gateway, budget, "table_summary", order)
    assert gateway.limiter.limit == 2
    with patch.object(budget, "admit", return_value=model_budget.Admission(go=True)):
        await _call(gateway, budget, "table_summary", order)
    assert gateway.limiter.limit == 6


async def test_with_a_configured_limit_the_shares_leave_the_room_not_the_calls_in_flight(redis) -> None:
    gateway, budget = LLMGateway(2, ceiling=6), _process(_entry({"requestsPerMinute": 6000}))
    gateway.limiter.set_limit(6)
    budget.count("query", rate_bucket.Cost(1, 0))
    await budget.drain()
    await _call(gateway, budget, "table_summary", [])
    assert gateway.limiter.limit == 6


async def test_a_waiting_classify_call_holds_no_slot_and_is_put_back_after_a_while(redis) -> None:
    gateway, budget, order = LLMGateway(1), _process(_entry({"requestsPerMinute": 60})), []
    await budget.admit("classify", 1)
    for _ in range(30):
        budget.count("query", rate_bucket.Cost(1, 0))
    await budget.drain()
    with patch("app.services.llm_gateway.gateway.BUDGET_WAIT_MAX_S", 1.0):
        waiting = asyncio.create_task(_call(gateway, budget, "classify", order))
        await asyncio.sleep(0.3)
        assert gateway.limiter.in_use == 0
        with pytest.raises(RateLimited) as put_back:
            await waiting
    assert put_back.value.sent is False  # no attempt of the document is used
    assert order == []
    assert budget.line("classify").in_use == 0


async def test_a_cancelled_waiter_leaves_the_line(redis) -> None:
    gateway, budget = LLMGateway(1), _process(_entry({"requestsPerMinute": 60}))
    with patch.object(budget, "admit", return_value=model_budget.Admission(go=False, wait_s=5)):
        waiting = asyncio.create_task(_call(gateway, budget, "classify", []))
        await asyncio.sleep(0.05)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    assert budget.line("classify").in_use == 0
    assert gateway.limiter.in_use == 0


async def test_an_admitted_call_is_charged_once_and_squared_with_its_usage(redis) -> None:
    budget, model = _process(_entry({"tokensPerMinute": 60_000})), _model()
    model.callbacks = [model_budget.BudgetTap(budget)]
    with patch("app.services.llm_gateway.gateway.wire.is_observable", return_value=False):
        await LLMGateway(1).invoke(model, "hello", provider="p", call_site="table_summary")
    await budget.drain()
    state = await _state(redis)
    assert "ql" not in state  # indexing is not mistaken for a person
    assert float(state["uk"]) == pytest.approx(4.2, rel=0.05)


async def test_every_call_leaves_one_line_with_its_times(redis, caplog) -> None:
    budget, model = _process(_entry()), _model()
    model.callbacks = [model_budget.BudgetTap(budget)]
    with caplog.at_level(logging.INFO, logger=model_budget.logger.name):
        await model.ainvoke("hello")
        await LLMGateway(1).invoke(model, "hello", provider="p", call_site="classify")
        await LLMGateway(1).invoke(model, "hello", provider="p", call_site="table_summary")
    lines = [r for r in caplog.records if r.message == "model_budget.call"]
    assert [r.call_class for r in lines] == ["query", "classify", "index"]
    for r in lines:
        assert r.outcome == "ok"
        assert r.used_units == 42
        assert r.waited_ms <= r.sent_ms <= r.answered_ms


def test_the_budget_is_found_through_what_wraps_the_model() -> None:
    model = model_budget.attach_budget(_model(), "openAI", None, _entry())
    budget = model_budget.budget_of(model)
    assert budget is not None
    assert model_budget.budget_of(model | RunnableLambda(str)) is budget
    assert model_budget.budget_of(model.bind(stop=["x"])) is budget
    assert model_budget.budget_of(SimpleNamespace(_llm=model)) is budget
    assert model_budget.budget_of(with_spend_callbacks(SimpleNamespace(provider="p"), model)) is budget
    assert model_budget.budget_of({"raw": model} | RunnableLambda(str)) is budget  # a structured call that keeps the raw answer
    assert model_budget.budget_of(object()) is None


def test_the_switch_turns_all_of_it_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_BUDGET_PRIORITY", "false")
    assert model_budget.budget_of(model_budget.attach_budget(_model(), "openAI", None, _entry())) is None
    assert rate_bucket.indexing_share_ppm() == 0


def test_a_model_that_runs_here_has_no_provider_to_share() -> None:
    assert model_budget.budget_of(model_budget.attach_budget(_model(), "huggingFace", None, _entry())) is None


class _Direct:
    provider = "p"

    def __init__(self, events: list[object]) -> None:
        self.events = events

    async def stream(self, *_: object, **__: object):  # noqa: ANN202
        for event in self.events:
            yield event


async def test_a_direct_transport_is_counted_without_looking_at_the_messages() -> None:
    seen: list[tuple[str, int]] = []
    budget = SimpleNamespace(tag="t", count=lambda kind, cost: seen.append((kind, cost.requests, cost.tokens)), refused=lambda *_: None)
    done = StreamCompleteEvent.model_construct(response=SimpleNamespace(usage=SimpleNamespace(input_tokens=7, output_tokens=5)))
    transport = CountedTransport(_Direct([done]), model_budget.BudgetTap(budget))
    unreadable: Any = object()
    assert [e async for e in transport.stream(unreadable)] == [done]
    assert seen == [("query", 1, 0), ("query", 0, 12)]


async def test_a_semaphore_serves_the_last_after_all_others() -> None:
    gate, order = CrossLoopSemaphore(1), []
    await gate.acquire()

    async def ask(name: str, *, last: bool) -> None:
        async with gate.slot(last=last):
            order.append(name)

    tasks = [asyncio.create_task(ask(n, last=n.startswith("c"))) for n in ("c1", "c2", "i1", "i2")]
    await asyncio.sleep(0)
    assert gate.waiting == 4
    gate.release()
    await asyncio.gather(*tasks)
    assert order == ["i1", "i2", "c1", "c2"]
    assert gate.in_use == 0


async def test_a_waiter_that_lets_others_first_gets_a_permit_after_ten_seconds_however_many_others_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr("app.services.llm_gateway.limiter.time.monotonic", lambda: now[0])
    gate, order = CrossLoopSemaphore(1), []
    await gate.acquire()

    async def ask(name: str) -> None:
        await gate.acquire(last=name == "c")
        order.append(name)

    tasks = [asyncio.create_task(ask("c")), asyncio.create_task(ask("c"))]
    for _ in range(24):  # indexing never has fewer than one call waiting, each takes a second
        tasks.append(asyncio.create_task(ask("i")))
        await asyncio.sleep(0)
        now[0] += 1
        gate.release()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert [i for i, name in enumerate(order) if name == "c"] == [9, 19]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
