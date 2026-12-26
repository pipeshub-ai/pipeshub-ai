"""Slot leases: never more calls in flight than slots, a conversation back on its slot, chat before background work,
and a dead holder's slot taken back."""

from __future__ import annotations

import asyncio
import random

import pytest

from app.ai_mode.slots import SlotLease, lease_for
from tests.support.eventually import until


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def _queued(lease: SlotLease, count: int = 1) -> None:
    """Until ``count`` calls wait in the queue with no slot granted yet."""
    assert await until(lambda: sum(not w.future.done() for w in lease._waiters) == count)


async def test_a_conversation_gets_its_slot_back_and_others_take_the_longest_free() -> None:
    clock = Clock()
    lease = SlotLease(2, ttl_s=60, clock=clock)
    x = await lease.acquire("x", interactive=True, timeout_s=1)
    clock.now = 1
    lease.release(x)
    y = await lease.acquire("y", interactive=True, timeout_s=1)
    assert y.slot != x.slot  # the slot free longest is the one x never used
    clock.now = 2
    lease.release(y)
    again = await lease.acquire("x", interactive=True, timeout_s=1)
    assert again.slot == x.slot
    assert not again.fresh
    assert y.fresh and x.fresh


async def test_affinity_beats_the_slot_free_longest() -> None:
    clock = Clock()
    lease = SlotLease(2, ttl_s=60, clock=clock)
    x = await lease.acquire("x", interactive=True, timeout_s=1)
    y = await lease.acquire("y", interactive=True, timeout_s=1)
    clock.now = 1
    lease.release(y)
    clock.now = 2
    lease.release(x)
    # y's slot has been free longer, but x's history is in its own slot.
    assert (await lease.acquire("x", interactive=True, timeout_s=1)).slot == x.slot


async def test_a_slot_another_conversation_used_is_fresh() -> None:
    lease = SlotLease(1, ttl_s=60)
    lease.release(await lease.acquire("x", interactive=True, timeout_s=1))
    y = await lease.acquire("y", interactive=True, timeout_s=1)
    assert y.fresh


async def test_never_more_holders_than_slots_and_chat_goes_first() -> None:
    lease = SlotLease(1, ttl_s=60)
    held = await lease.acquire("a", interactive=True, timeout_s=1)
    order: list[str] = []

    async def take(name: str, interactive: bool) -> None:
        got = await lease.acquire(name, interactive=interactive, timeout_s=5)
        order.append(name)
        assert lease.held() == 1
        lease.release(got)

    background = asyncio.create_task(take("indexing", False))
    await _queued(lease)
    chat = asyncio.create_task(take("chat", True))
    await _queued(lease, 2)
    lease.release(held)
    await asyncio.gather(background, chat)
    assert order == ["chat", "indexing"]


async def test_a_waiter_that_runs_out_of_time_leaves_the_queue() -> None:
    lease = SlotLease(1, ttl_s=60)
    held = await lease.acquire("a", interactive=True, timeout_s=1)
    with pytest.raises(TimeoutError):
        await lease.acquire("b", interactive=True, timeout_s=0.01)
    lease.release(held)
    assert (await lease.acquire("c", interactive=True, timeout_s=0.1)).slot == 0


async def test_a_lease_held_past_its_ttl_is_taken_back_and_its_late_release_does_nothing() -> None:
    clock = Clock()
    lease = SlotLease(1, ttl_s=10, clock=clock)
    dead = await lease.acquire("a", interactive=True, timeout_s=1)
    clock.now = 10
    taken = await lease.acquire("b", interactive=True, timeout_s=1)
    assert taken.slot == dead.slot
    lease.release(dead)
    assert lease.held() == 1
    lease.release(taken)
    assert lease.held() == 0


@pytest.mark.parametrize("timeout_s", [None, 30.0], ids=["no-deadline", "deadline"])
async def test_a_waiter_whose_grant_was_taken_back_before_it_ran_waits_again(timeout_s: float | None) -> None:
    """The waiter is granted the slot, but its lease expires and is taken back before its task resumes (a long loop
    stall). It must queue again and get the next free slot, not fail on a slot it no longer holds."""
    clock = Clock()
    lease = SlotLease(1, ttl_s=10, clock=clock)
    first = await lease.acquire("a", interactive=True, timeout_s=1)
    waiter = asyncio.create_task(lease.acquire("b", interactive=True, timeout_s=timeout_s))
    await _queued(lease)
    lease.release(first)  # granted to b, whose task has not run yet
    clock.now = 20  # b's grant is past its time to live
    other = await lease.acquire("c", interactive=True, timeout_s=1)  # takes it back, without yielding to b
    assert not waiter.done()

    await _queued(lease)  # b waits again behind c
    assert not waiter.done()
    clock.now = 21
    lease.release(other)
    got = await asyncio.wait_for(waiter, timeout=5)

    assert got.slot == 0 and lease.held() == 1
    assert got.waited_s == 21
    lease.release(got)
    assert lease.held() == 0


async def test_a_waiter_whose_grant_was_taken_back_after_its_deadline_times_out() -> None:
    clock = Clock()
    lease = SlotLease(1, ttl_s=10, clock=clock)
    first = await lease.acquire("a", interactive=True, timeout_s=1)
    waiter = asyncio.create_task(lease.acquire("b", interactive=True, timeout_s=5))
    await _queued(lease)
    lease.release(first)
    clock.now = 20
    await lease.acquire("c", interactive=True, timeout_s=1)

    # The lease's own deadline ends the wait, not a test's safety net.
    assert await until(waiter.done)
    with pytest.raises(TimeoutError):
        await waiter


async def test_a_slot_taken_back_from_a_dead_holder_reaches_the_queue_when_the_waiter_ahead_is_cancelled() -> None:
    """H dies holding the slot while A waits for its expiry. C arrives after the expiry, before A wakes: C takes the
    slot back and queues behind A. A is then cancelled. C must get the slot, though nothing will ever release H's."""
    clock = Clock()
    lease = SlotLease(1, ttl_s=10, clock=clock)
    await lease.acquire("h", interactive=True, timeout_s=1)  # never released
    a = asyncio.create_task(lease.acquire("a", interactive=True, timeout_s=None))
    await _queued(lease)
    clock.now = 11  # H's lease is past its time to live; A's real-time wake-up for it has not fired
    c = asyncio.create_task(lease.acquire("c", interactive=True, timeout_s=None))
    await asyncio.sleep(0)  # one turn of the loop: C queues; A is cancelled before it runs again
    assert any(w.conversation == "c" for w in lease._waiters)
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a

    assert await until(c.done, timeout=2), "the free slot never reached the next waiter"
    got = await c
    assert got.slot == 0 and lease.held() == 1
    lease.release(got)
    assert lease.held() == 0


async def test_try_take_never_jumps_a_waiting_call_nor_takes_a_used_slot() -> None:
    lease = SlotLease(1, ttl_s=60)
    held = await lease.acquire("a", interactive=True, timeout_s=1)
    waiter = asyncio.create_task(lease.acquire("b", interactive=True, timeout_s=1))
    await _queued(lease)
    assert lease.try_take(0) is None
    lease.release(held)
    lease.release(await waiter)
    assert lease.try_take(0) is None  # a conversation used it: a warm-up would replace its history
    assert lease.try_take(0, unused_only=False) is not None


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_many_conversations_on_few_slots_with_crashes_never_oversubscribe(seed: int) -> None:
    """M conversations on N slots (M much larger than N), some holders dying without a release. Each grant is checked
    against the grants the test itself saw active, so two calls on one slot fail here even where ``held()`` cannot
    tell. The schedule is the seed's: a live holder ends when the test says so, and a dead one's lease runs out only
    when the test moves the clock past it."""
    rng = random.Random(seed)
    slots, ttl = 3, 0.01
    clock = Clock()
    lease = SlotLease(slots, ttl_s=ttl, clock=clock)
    active: dict[int, str] = {}  # slot -> the conversation holding it, as this test saw the grants
    crashed: set[int] = set()
    live: dict[int, tuple[asyncio.Event, asyncio.Task[None]]] = {}

    async def turn(conversation: str, interactive: bool, crash: bool) -> None:
        got = await lease.acquire(conversation, interactive=interactive, timeout_s=None)
        assert got.slot not in active, f"slot {got.slot} granted to {conversation} while {active.get(got.slot)} holds it"
        active[got.slot] = conversation
        assert len(active) <= slots
        if crash:
            crashed.add(got.slot)
            return  # the holder died: no release
        finish = asyncio.Event()
        live[got.slot] = (finish, asyncio.current_task())  # type: ignore[assignment]
        await finish.wait()
        del active[got.slot], live[got.slot]
        lease.release(got)

    tasks = [
        asyncio.create_task(turn(f"c{rng.randrange(40)}", rng.random() < 0.7, rng.random() < 0.1)) for _ in range(120)
    ]

    def settled() -> bool:
        queued = sum(not w.future.done() for w in lease._waiters)
        return all(t.done() for t in tasks) or sum(not t.done() for t in tasks) == len(live) + queued

    while not all(t.done() for t in tasks):
        assert await until(settled)
        if live:
            finish, holder = live[rng.choice(sorted(live))]
            finish.set()
            await holder
            continue
        assert crashed, "calls wait while no slot is held"
        # Only dead holders are left: their leases run out, and the waiters take the slots back.
        clock.now += ttl
        for slot in crashed:
            del active[slot]
        crashed.clear()
        assert await until(lambda: all(t.done() for t in tasks) or bool(live) or bool(crashed))
    await asyncio.gather(*tasks)


async def test_each_lease_lives_for_its_own_holders_time_even_when_queued() -> None:
    """A pool first used by a call with a short time to live: a longer call on the same pool keeps its slot for its own
    time, whether it got the slot at once or after waiting."""
    clock = Clock()
    lease = SlotLease(1, ttl_s=120, clock=clock)
    long_call = await lease.acquire("a", interactive=True, timeout_s=1, ttl_s=900)
    clock.now = 200
    with pytest.raises(TimeoutError):
        await lease.acquire("b", interactive=True, timeout_s=0)
    lease.release(long_call)

    short = await lease.acquire("c", interactive=True, timeout_s=1)
    queued = asyncio.create_task(lease.acquire("d", interactive=True, timeout_s=None, ttl_s=900))
    assert await until(lambda: bool(lease._waiters))
    lease.release(short)
    granted = await queued
    clock.now = 600
    with pytest.raises(TimeoutError):
        await lease.acquire("e", interactive=True, timeout_s=0)
    lease.release(granted)


async def test_a_new_slot_count_keeps_the_leases_held() -> None:
    """A re-probe that finds more slots must not hand a held slot to a second call."""
    pool = lease_for("http://llm:8080", 1)
    first = await pool.acquire("a", interactive=True, timeout_s=1)
    grown = lease_for("http://llm:8080", 2)
    second = await grown.acquire("b", interactive=True, timeout_s=1)
    assert second.slot != first.slot
    assert grown.held() == 2


async def test_a_smaller_slot_count_admits_no_call_until_the_holders_fit() -> None:
    lease = SlotLease(2, ttl_s=60)
    a = await lease.acquire("a", interactive=True, timeout_s=1)
    b = await lease.acquire("b", interactive=True, timeout_s=1)
    lease.resize(1)
    waiter = asyncio.create_task(lease.acquire("c", interactive=True, timeout_s=None))
    assert await until(lambda: bool(lease._waiters))
    lease.release(b)
    assert lease.held() == 1 and not lease._waiters[0].future.done()  # a still holds: one call in flight already
    lease.release(a)
    got = await waiter
    assert got.slot == 0 and lease.held() == 1
