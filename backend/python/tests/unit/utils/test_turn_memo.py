from __future__ import annotations

import asyncio
import gc
import weakref
from typing import TYPE_CHECKING

import pytest

from app.utils import turn_memo
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable


@pytest.mark.asyncio
async def test_concurrent_callers_in_a_turn_share_one_call() -> None:
    calls = 0

    async def compute() -> dict:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return {"n": calls}

    async def turn() -> list:
        turn_memo.begin_turn()
        return await asyncio.gather(*(turn_memo.memo("k", compute) for _ in range(5)))

    results = await asyncio.create_task(turn())
    assert calls == 1
    assert all(r == {"n": 1} for r in results)


@pytest.mark.asyncio
async def test_nothing_survives_into_the_next_turn() -> None:
    calls = 0

    async def compute() -> int:
        nonlocal calls
        calls += 1
        return calls

    async def turn() -> int:
        turn_memo.begin_turn()
        return await turn_memo.memo("k", compute)

    assert await asyncio.create_task(turn()) == 1
    assert await asyncio.create_task(turn()) == 2


@pytest.mark.asyncio
async def test_a_failed_call_is_retried_not_cached() -> None:
    attempts = 0

    async def compute() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("graph down")
        return "ok"

    async def turn() -> str:
        turn_memo.begin_turn()
        with pytest.raises(RuntimeError):
            await turn_memo.memo("k", compute)
        return await turn_memo.memo("k", compute)

    assert await asyncio.create_task(turn()) == "ok"
    assert attempts == 2


@pytest.mark.asyncio
async def test_outside_a_turn_every_call_computes() -> None:
    calls = 0

    async def compute() -> int:
        nonlocal calls
        calls += 1
        return calls

    async def no_turn() -> list:
        return [await turn_memo.memo("k", compute), await turn_memo.memo("k", compute)]

    assert await asyncio.create_task(no_turn()) == [1, 2]


@pytest.mark.asyncio
async def test_ending_the_turn_stops_a_lookup_still_running() -> None:
    started = asyncio.Event()
    cancelled = False

    async def compute() -> None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled = True
            raise

    async def turn() -> None:
        lookups = turn_memo.begin_turn()
        waiter = asyncio.ensure_future(turn_memo.memo("k", compute))
        await started.wait()
        waiter.cancel()
        await turn_memo.end_turn(lookups)

    await asyncio.create_task(turn())
    assert cancelled


@pytest.mark.asyncio
async def test_closing_the_stream_early_stops_lookups_after_the_inner_stream_ends() -> None:
    order: list[str] = []
    started = asyncio.Event()

    async def compute() -> None:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            order.append("lookup cancelled")
            raise

    @turn_memo.per_turn_lookups
    async def stream() -> AsyncGenerator[str, None]:
        try:
            lookup = asyncio.ensure_future(turn_memo.memo("k", compute))
            await started.wait()
            lookup.cancel()
            yield "first"
            yield "never reached"
        finally:
            order.append("inner finished")

    chunks = stream()
    assert await chunks.__anext__() == "first"
    await chunks.aclose()
    assert order == ["inner finished", "lookup cancelled"]


@pytest.mark.asyncio
async def test_a_timer_made_in_a_turn_does_not_keep_its_answers_after_it() -> None:
    class Answer: ...

    answers: list[weakref.ref[Answer]] = []
    timers: list[asyncio.TimerHandle] = []

    async def compute() -> Answer:
        answer = Answer()
        answers.append(weakref.ref(answer))
        return answer

    @turn_memo.per_turn_lookups
    async def stream() -> AsyncGenerator[str, None]:
        await turn_memo.memo("k", compute)
        # A database driver's idle timer: it holds a copy of the turn's context until it fires.
        timers.append(asyncio.get_running_loop().call_later(300, int))
        gc.collect()
        yield "kept" if answers[0]() is not None else "lost"

    async def turn() -> list[str]:
        return [chunk async for chunk in stream()]

    assert await asyncio.create_task(turn()) == ["kept"]
    gc.collect()
    assert answers[0]() is None
    timers[0].cancel()


@pytest.mark.asyncio
async def test_memo_each_asks_only_for_keys_nobody_has_asked_about() -> None:
    asked: list[list[str]] = []
    release = asyncio.Event()

    async def compute(keys: list[str]) -> dict:
        asked.append(keys)
        await release.wait()
        return {k: k.upper() for k in keys if k != "gone"}

    async def turn() -> list:
        turn_memo.begin_turn()
        first = asyncio.ensure_future(turn_memo.memo_each("ns", ["a", "b"], compute))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(turn_memo.memo_each("ns", ["b", "c", "gone"], compute))
        await asyncio.sleep(0)
        release.set()
        return [await first, await second, await turn_memo.memo_each("ns", ["a", "c"], compute)]

    first, second, third = await asyncio.create_task(turn())
    assert asked == [["a", "b"], ["c", "gone"]]
    assert first == {"a": "A", "b": "B"}
    assert second == {"b": "B", "c": "C", "gone": None}
    assert third == {"a": "A", "c": "C"}


@pytest.mark.asyncio
async def test_memo_each_retries_a_failed_batch_and_keeps_turns_apart() -> None:
    asked: list[list[str]] = []

    async def compute(keys: list[str]) -> dict:
        asked.append(keys)
        if len(asked) == 1:
            raise RuntimeError("graph down")
        return dict.fromkeys(keys, 1)

    async def turn() -> dict:
        turn_memo.begin_turn()
        if not asked:
            with pytest.raises(RuntimeError):
                await turn_memo.memo_each("ns", ["a"], compute)
        await turn_memo.memo_each("ns", ["a"], compute)
        return await turn_memo.memo_each("ns", ["a"], compute)

    assert await asyncio.create_task(turn()) == {"a": 1}
    assert await asyncio.create_task(turn()) == {"a": 1}
    assert asked == [["a"], ["a"], ["a"]]
    assert await turn_memo.memo_each("ns", ["a", "a"], compute) == {"a": 1}


@pytest.mark.asyncio
async def test_memo_if_asks_again_for_an_answer_it_may_not_keep() -> None:
    answers = [None, None, "u"]

    async def compute() -> str | None:
        return answers.pop(0)

    async def turn() -> list:
        turn_memo.begin_turn()
        return [await turn_memo.memo_if("k", compute, bool) for _ in range(4)]

    assert await asyncio.create_task(turn()) == [None, None, "u", "u"]
    answers.append("outside")
    assert await turn_memo.memo_if("k", compute, bool) == "outside"
    answers.append(None)
    assert await turn_memo.memo_if("k", compute, bool) is None


class TestOneCall:
    """``call_memo``: one answer for the uses inside one tool call, read again by the next."""

    @staticmethod
    def _counter() -> tuple[list[int], Callable[[], Awaitable[int]]]:
        reads: list[int] = []

        async def compute() -> int:
            reads.append(len(reads) + 1)
            await asyncio.sleep(0)
            return len(reads)

        return reads, compute

    async def test_uses_inside_one_call_share_a_read_and_the_next_call_reads_again(self) -> None:
        reads, compute = self._counter()
        with turn_memo.one_call():
            assert await asyncio.gather(*(turn_memo.call_memo("k", compute) for _ in range(3))) == [1, 1, 1]
            with turn_memo.one_call():
                assert await turn_memo.call_memo("k", compute) == 1
        with turn_memo.one_call():
            assert await turn_memo.call_memo("k", compute) == 2
        assert reads == [1, 2]

    async def test_outside_a_call_every_use_reads_even_inside_a_chat_turn(self) -> None:
        reads, compute = self._counter()

        async def turn() -> None:
            turn_memo.begin_turn()
            await turn_memo.call_memo("k", compute)
            await turn_memo.call_memo("k", compute)

        await asyncio.create_task(turn())
        assert len(reads) == 2

    async def test_calls_running_together_do_not_share(self) -> None:
        reads, compute = self._counter()

        async def call() -> None:
            with turn_memo.one_call():
                await turn_memo.call_memo("k", compute)

        await asyncio.gather(call(), call())
        assert len(reads) == 2

    async def test_a_failed_read_is_raised_and_read_again(self) -> None:
        outcomes: list[Exception | str] = [RuntimeError("down"), "ok"]

        async def compute() -> str:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with turn_memo.one_call():
            with pytest.raises(RuntimeError):
                await turn_memo.call_memo("k", compute)
            assert await turn_memo.call_memo("k", compute) == "ok"

    async def test_a_read_the_call_left_running_is_stopped(self) -> None:
        stopped = asyncio.Event()

        async def compute() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise

        with turn_memo.one_call():
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(turn_memo.call_memo("k", compute), timeout=0.01)
            assert not stopped.is_set()
        await settle(stopped.wait())
