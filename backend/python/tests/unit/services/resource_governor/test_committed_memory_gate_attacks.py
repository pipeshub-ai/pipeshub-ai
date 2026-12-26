"""Attacks on the gate <-> ledger wiring (promoted from the QA probe of the committed-memory ledger): cancel, leak, foreign and double
release, a refusal that persists over intervals, no reading, threads, and the worker share."""
from __future__ import annotations

import asyncio
import threading

import pytest

from app.services.resource_governor.committed_memory import (
    LEAK_SECONDS,
    LINE,
    ReservationLedger,
)
from app.services.resource_governor.gate import AdmissionGate
from app.services.resource_governor.models import Limits, Pool, ResourceSnapshot
from app.services.resource_governor.registry import LimitRegistry
from tests.support.eventually import until

GIB = 1024 ** 3
LIMIT = 6.5
HEAVY, LIGHT = Pool.INDEX_HEAVY, Pool.INDEX_LIGHT
DECLARED = {HEAVY: 0.15, LIGHT: 0.02}
PROGRESS_OPS = 500  # operations each worker of the concurrency test must complete before it is stopped


def _snap(used_gib: float | None, *, limit: float = LIMIT) -> ResourceSnapshot:
    used = None if used_gib is None else int(used_gib * GIB)
    return ResourceSnapshot(
        cpu_quota=4.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0, mem_limit_bytes=int(limit * GIB),
        mem_working_set_bytes=used, mem_working_set_raw_bytes=used, source="test",
    )


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class _Rechecks:
    """Counts the admission checks a gate makes of its ledger, and what the last one answered: a negative assertion ("nothing more was
    admitted") waits for the check that follows a wake instead of a delay."""

    def __init__(self, ledger: ReservationLedger) -> None:
        self.calls, self.last = 0, True
        original = ledger.admits

        def admits(pool: Pool, now: float) -> bool:
            self.last = original(pool, now)
            self.calls += 1
            return self.last

        ledger.admits = admits  # type: ignore[method-assign]


def _ledger(first: float = 3.0, workers: int = 1) -> ReservationLedger:
    ledger = ReservationLedger(DECLARED, worker_count=workers)
    ledger.observe(_snap(first), 0.0)
    return ledger


def _gate(ledger: ReservationLedger, *, pool: Pool = HEAVY, limit: int = 8, floor: int = 0, clock: Clock | None = None) -> AdmissionGate:
    kw = {} if clock is None else {"clock": clock}
    return AdmissionGate(pool, LimitRegistry(Limits(values=dict.fromkeys(Pool, limit))), committed=ledger, floor=floor, **kw)


# 1. A record that crashes / is cancelled / fails before land(): its release ends the reservation at once.
@pytest.mark.asyncio
async def test_a_record_that_fails_before_landing_gives_its_reservation_back_at_release() -> None:
    ledger = _ledger()
    gate = _gate(ledger)
    permit = await gate.acquire()
    assert ledger.outstanding_bytes() > 0
    gate.release(permit=permit)  # the handler's finally (crash, cancel, failure) without land()
    assert ledger.outstanding_bytes() == 0
    assert ledger._open == {}


# 2. An acquire cancelled while it waits (memory-refused) reserves nothing.
@pytest.mark.asyncio
async def test_a_waiter_cancelled_while_memory_refused_leaves_no_reservation() -> None:
    ledger = _ledger(first=LINE * LIMIT - 0.2)
    gate = _gate(ledger, floor=0)
    task = asyncio.ensure_future(gate.acquire())
    assert await until(lambda: gate.head_block == "memory")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ledger._open == {} and ledger.outstanding_bytes() == 0 and gate.in_use == 0


# 3. A permit that is never released (a leak elsewhere): it stops counting at the horizon and is dropped at LEAK_SECONDS.
def test_a_permit_never_released_stops_counting_and_is_forgotten() -> None:
    ledger = _ledger()
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(3.0), 1.0)
    assert ledger.outstanding_bytes() > 0
    ledger.observe(_snap(3.0), 241.0)
    assert ledger.outstanding_bytes() == 0
    ledger.observe(_snap(3.0), LEAK_SECONDS + 1)
    assert ledger._open == {}


# 4. Release of another gate's permit on an index gate: nothing of this gate's ledger entries is ended by it, and the
#    other gate's reservation is not ended either (keys are per pool).
@pytest.mark.asyncio
async def test_a_foreign_permit_is_refused_and_ends_nothing() -> None:
    ledger = _ledger()
    heavy, light = _gate(ledger), _gate(ledger, pool=LIGHT)
    hp = await heavy.acquire()
    await light.acquire()
    before = ledger.outstanding_bytes()
    with pytest.raises(TypeError):
        light.release(permit=hp)  # wrong gate: refused before the slot is returned
    assert ledger.outstanding_bytes() == before
    assert light.in_use == 1 and heavy.in_use == 1


# 5. Released twice: the second release must not end someone else's reservation (ids are unique per gate).
@pytest.mark.asyncio
async def test_a_double_release_is_refused_and_does_not_return_another_holders_slot() -> None:
    ledger = _ledger()
    gate = _gate(ledger)
    a = await gate.acquire()
    await gate.acquire()
    gate.release(permit=a)
    after_one = ledger.outstanding_bytes()
    with pytest.raises(TypeError):
        gate.release(permit=a)
    assert gate.in_use == 1  # the second holder's slot is still its own
    assert ledger.outstanding_bytes() == after_one


# 7. A reading without a working set (a probe error) says nothing: the last room stays; before any reading nothing is refused.
def test_a_reading_without_a_working_set_keeps_the_last_room() -> None:
    ledger = _ledger(first=LINE * LIMIT - 0.2)
    ledger.reserve(HEAVY, 1, 0.0)
    assert not ledger.admits(HEAVY, 0.0)
    ledger.observe(_snap(None), 1.0)
    assert not ledger.admits(HEAVY, 1.0)
    assert ReservationLedger(DECLARED).admits(HEAVY, 0.0)  # no reading yet: nothing is refused


@pytest.mark.asyncio
async def test_a_blind_reading_does_not_open_a_pool_whose_limit_has_risen() -> None:
    ledger = _ledger(first=LINE * LIMIT - 0.3)
    gate = _gate(ledger, limit=60, floor=2)  # the limit the policy inflated while the gate refused
    checks = _Rechecks(ledger)
    waiters = [asyncio.ensure_future(gate.acquire()) for _ in range(40)]
    assert await until(lambda: gate.in_use == 2 and gate.waiting == 38 and gate.head_block == "memory")
    seen = checks.calls
    ledger.observe(_snap(None), 1.0)  # the probe could not read the working set
    gate.wake()
    assert await until(lambda: checks.calls > seen)  # the head asked again after the blind reading
    assert checks.last is False
    assert gate.in_use == 2 and gate.waiting == 38
    for w in waiters:
        w.cancel()


# 8. Thread safety: the sampler thread observes while gates reserve/settle/admit on another thread.
def test_the_ledger_survives_concurrent_readers_and_writers() -> None:
    ledger = _ledger()
    errors: list[BaseException] = []
    stop = threading.Event()

    def gate_side(progress: threading.Event) -> None:
        try:
            k = 0
            while not stop.is_set():
                k += 1
                if k >= PROGRESS_OPS:
                    progress.set()
                ledger.reserve(HEAVY, k, k * 0.001)
                ledger.admits(HEAVY, k * 0.001)
                if k % 3 == 0:
                    ledger.settle(HEAVY, k, k * 0.001)
                if k % 2 == 0:
                    ledger.settle(HEAVY, k - 1, k * 0.001, released=True)
                ledger.outstanding_bytes(ratio=1.5)
        except BaseException as exc:
            errors.append(exc)

    def sampler(progress: threading.Event) -> None:
        try:
            i = 0
            while not stop.is_set():
                i += 1
                if i >= PROGRESS_OPS:
                    progress.set()
                ledger.observe(_snap(3.0 + (i % 7) * 0.05), i * 0.01)
        except BaseException as exc:
            errors.append(exc)

    progress = [threading.Event() for _ in range(3)]
    threads = [
        threading.Thread(target=gate_side, args=(progress[0],)), threading.Thread(target=gate_side, args=(progress[1],)),
        threading.Thread(target=sampler, args=(progress[2],)),
    ]
    try:
        for t in threads:
            t.start()
        # Each worker runs until it has done real work (waits on its own event, never a fixed run time), or the bound says it is stuck.
        assert all(p.wait(30.0) for p in progress), "a worker made no progress"
    finally:
        stop.set()
        for t in threads:
            t.join(10.0)
    assert not any(t.is_alive() for t in threads)
    assert errors == []


# 9. Two workers: a worker's own unlanded records are charged in full against its share of the room.
def test_two_workers_charge_their_own_outstanding_in_full_against_their_share() -> None:
    # 2.0 GiB of room under the line for the cgroup: 1.0 GiB per worker. This worker holds one record just admitted (0.45 GiB at
    # the prior) and asks for another (0.45): 0.45 + 0.45 = 0.9 <= 1.0 admits; with two records held (0.9) a third (0.45) does not fit.
    ledger = _ledger(first=LINE * LIMIT - 2.0, workers=2)
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.reserve(HEAVY, 2, 0.0)
    assert not ledger.admits(HEAVY, 0.0), "own outstanding 0.9 GiB + 0.45 > the worker's 1.0 GiB share, yet admitted"
    single = _ledger(first=LINE * LIMIT - 2.0, workers=2)
    single.reserve(HEAVY, 1, 0.0)
    assert single.admits(HEAVY, 0.0)  # 0.45 + 0.45 fits the 1.0 GiB share


# 10. The room is the raw limit: a baseline credited to growth is memory the cgroup really holds.
def test_the_line_sits_on_the_raw_limit_whatever_the_baseline() -> None:
    def snap(baseline: int | None) -> ResourceSnapshot:
        used = int(5.0 * GIB)
        return ResourceSnapshot(
            cpu_quota=4.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0, mem_limit_bytes=int(LIMIT * GIB),
            mem_working_set_bytes=used - (baseline or 0), mem_working_set_raw_bytes=used, mem_baseline_bytes=baseline, source="test",
        )

    plain, credited = ReservationLedger(DECLARED), ReservationLedger(DECLARED)
    plain.observe(snap(None), 0.0)
    credited.observe(snap(int(3.0 * GIB)), 0.0)
    assert plain._room == credited._room == pytest.approx(LINE * LIMIT * GIB - 5.0 * GIB)
    assert plain.admits(HEAVY, 0.0) == credited.admits(HEAVY, 0.0)


# 12. The limit may rise while the gate refuses (a refusal is a blocked acquire like any other): safe because the gate, not the limit, holds
#     the pool to the memory. Many waiters refused for a long time, then memory frees suddenly: no burst beyond the room.
@pytest.mark.asyncio
async def test_memory_that_frees_suddenly_after_a_long_refusal_admits_no_more_than_the_room_holds() -> None:
    clock = Clock()
    ledger = _ledger(first=LINE * LIMIT - 0.3)  # 0.3 GiB under the line: nothing but the floor goes in
    gate = _gate(ledger, limit=60, floor=2, clock=clock)  # a limit the policy inflated while the gate refused; one clock for gate and readings
    checks = _Rechecks(ledger)
    waiters = [asyncio.ensure_future(gate.acquire()) for _ in range(40)]
    assert await until(lambda: gate.in_use == 2 and gate.waiting == 38 and gate.head_block == "memory")  # the floor, and the rest refused
    for t in range(15, 300, 15):  # a long refusal: readings change nothing
        clock.t = float(t)
        ledger.observe(_snap(LINE * LIMIT - 0.3), float(t))
    freed = 2.0  # another process lets go of 2 GiB at once
    clock.t = 300.0
    ledger.observe(_snap(LINE * LIMIT - 0.3 - freed), 300.0)
    seen = checks.calls
    gate.wake()
    assert await until(lambda: checks.calls > seen)  # the head asked again, and the hold refused it
    assert checks.last is False
    assert gate.in_use == 2  # memory another process let go is held for the relief hold: nothing is admitted into it at once
    clock.t = 361.0
    ledger.observe(_snap(LINE * LIMIT - 0.3 - freed), 361.0)
    reservation = 0.15 * ledger.ratio  # GiB per record
    room_for = int((freed + 0.3 - ledger.outstanding_bytes() / GIB) / reservation)  # what the room holds, before anything is admitted into it
    gate.wake()
    assert await until(lambda: gate.in_use > 2 and checks.last is False)  # admitted one at a time until a check finds the room used up
    admitted_after = gate.in_use - 2
    assert 0 < admitted_after <= room_for, f"{admitted_after} admitted after the free, the room held {room_for}"
    assert gate.waiting == 38 - admitted_after
    for w in waiters:
        w.cancel()
