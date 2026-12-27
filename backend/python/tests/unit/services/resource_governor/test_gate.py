from __future__ import annotations

import asyncio

import pytest

from app.services.resource_governor.gate import AdmissionGate
from app.services.resource_governor.models import Limits, Pool, PoolDemand
from app.services.resource_governor.registry import LimitRegistry
from harness_core.testing.virtual_time import run_on_virtual_time
from tests.support.loop_clock import virtual_loop_time


def _registry(limit: int, pool: Pool = Pool.HEAVY_PARSE) -> LimitRegistry:
    return LimitRegistry(Limits(values={p: (limit if p == pool else 1) for p in Pool}))


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
class TestAdmissionGateBasics:
    async def test_weighted_acquire_and_release(self) -> None:
        registry = _registry(limit=3)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)

        assert await gate.acquire(cost=2) is not None
        assert gate.in_use == 2
        assert await gate.acquire(cost=1) is not None
        assert gate.in_use == 3
        # No room left for a 3rd.
        assert await gate.acquire(cost=1, timeout=0.01) is None

        gate.release(cost=2)
        assert gate.in_use == 1
        assert await gate.acquire(cost=1) is not None
        assert gate.in_use == 2

    async def test_timeout_returns_false_not_an_exception(self) -> None:
        registry = _registry(limit=1)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)
        await gate.acquire(cost=1)

        result = await gate.acquire(cost=1, timeout=0.05)
        assert result is None
        # A failed acquire must not have consumed a permit.
        assert gate.in_use == 1

    async def test_oversized_cost_admitted_only_when_idle(self) -> None:
        registry = _registry(limit=1)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)

        # Nothing in flight -> an oversized (cost > limit) request is still
        # admitted alone, preventing a permanent deadlock.
        assert await gate.acquire(cost=5) is not None
        assert gate.in_use == 5

        # Now something is in flight; a second oversized request must wait.
        assert await gate.acquire(cost=5, timeout=0.02) is None

    async def test_shrink_does_not_revoke_in_flight_permits(self) -> None:
        registry = _registry(limit=4)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)
        await gate.acquire(cost=4)
        assert gate.in_use == 4

        registry.set(Pool.HEAVY_PARSE, 1)  # shrink below in_use

        assert gate.in_use == 4  # nothing revoked
        assert await gate.acquire(cost=1, timeout=0.02) is None  # but no new admission either

        gate.release(cost=4)
        assert await gate.acquire(cost=1) is not None  # now within the new, smaller limit

    async def test_slot_context_manager_releases_on_exit(self) -> None:
        registry = _registry(limit=1)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)

        async with gate.slot() as admitted:
            assert admitted is True
            assert gate.in_use == 1
        assert gate.in_use == 0

    async def test_slot_context_manager_does_not_release_when_not_admitted(self) -> None:
        registry = _registry(limit=1)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)
        await gate.acquire(cost=1)  # occupy the only slot

        async with gate.slot(timeout=0.02) as admitted:
            assert admitted is False
        assert gate.in_use == 1  # unaffected by the failed nested acquire

    async def test_over_release_cannot_mint_permits(self) -> None:
        registry = _registry(limit=4)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)
        await gate.acquire(cost=1)

        gate.release(cost=3)
        assert gate.in_use == 0


class TestAdmissionGateWaking:
    """A waiter is woken by the release or the rise itself, not by its 1 s safety-net poll: on a virtual-time loop
    the poll is a timer, so the loop's clock still reads the moment of the wake when the waiter is admitted."""

    def test_waiters_wake_promptly_when_limit_rises(self) -> None:
        async def main() -> None:
            loop = asyncio.get_running_loop()
            registry = _registry(limit=1)
            gate = AdmissionGate(Pool.HEAVY_PARSE, registry, clock=loop.time)
            await gate.acquire(cost=1)  # occupy the only slot
            task = asyncio.create_task(gate.acquire(cost=1, timeout=5.0))
            await asyncio.sleep(0.05)
            assert not task.done()

            raised_at = loop.time()
            registry.set(Pool.HEAVY_PARSE, 2)

            assert await task is not None
            assert loop.time() == raised_at

        run_on_virtual_time(main)

    def test_waiters_wake_on_release(self) -> None:
        async def main() -> None:
            loop = asyncio.get_running_loop()
            gate = AdmissionGate(Pool.HEAVY_PARSE, _registry(limit=1), clock=loop.time)
            await gate.acquire(cost=1)
            task = asyncio.create_task(gate.acquire(cost=1, timeout=5.0))
            await asyncio.sleep(0.05)

            released_at = loop.time()
            gate.release(cost=1)

            assert await task is not None
            assert loop.time() == released_at

        run_on_virtual_time(main)


@pytest.mark.asyncio
class TestAdmissionGateCrossLoop:
    async def test_second_loop_raises_runtime_error(self) -> None:
        registry = _registry(limit=2)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry)
        await gate.acquire(cost=1)  # binds to the currently-running (pytest-asyncio) loop

        other_loop = asyncio.new_event_loop()
        coro = gate.acquire(cost=1)
        try:
            with pytest.raises(RuntimeError, match="event loop"):
                other_loop.run_until_complete(coro)
        finally:
            coro.close()
            other_loop.close()


class TestAdmissionGateDemandAccounting:
    def test_drain_resets_accumulators(self) -> None:
        clock = FakeClock()
        registry = _registry(limit=2)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry, clock=clock)

        async def scenario() -> None:
            await gate.acquire(cost=1)
            clock.advance(1.0)
            gate.release(cost=1)

        asyncio.run(scenario())

        demand = gate.drain_demand()
        assert demand.permit_seconds == pytest.approx(1.0)
        assert demand.completions == 1

        demand_again = gate.drain_demand()
        assert demand_again.permit_seconds == 0.0
        assert demand_again.completions == 0

    def test_permit_seconds_matches_analytic_integral(self) -> None:
        clock = FakeClock()
        registry = _registry(limit=3)
        gate = AdmissionGate(Pool.HEAVY_PARSE, registry, clock=clock)

        async def scenario() -> None:
            await gate.acquire(cost=1)   # in_use: 0 -> 1 at t=0
            clock.advance(2.0)           # holds 1 permit for 2s
            await gate.acquire(cost=2)   # in_use: 1 -> 3 at t=2
            clock.advance(3.0)           # holds 3 permits for 3s
            gate.release(cost=2)         # in_use: 3 -> 1 at t=5
            clock.advance(1.0)           # holds 1 permit for 1s
            gate.release(cost=1)         # in_use: 1 -> 0 at t=6

        asyncio.run(scenario())

        # integral of in_use*dt = 1*2 + 3*3 + 1*1 = 12
        demand = gate.drain_demand()
        assert demand.permit_seconds == pytest.approx(12.0)

    def test_massively_concurrent_short_holds_are_visible_to_demand(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The aliasing regression (plan section 4.1): 300 concurrent
        ~5ms acquisitions against a limit of 2 must show blocked_acquires
        and high utilisation even though in_use is back to 0 by the time
        the controller drains — proving demand is not point-sampled.
        """

        # On a loop clock the test controls: on the wall clock a busy runner's delay between a release and the next
        # admission counted as idle permit time (the same test in test_demand_accounting.py failed at 0.34).
        async def scenario() -> tuple[AdmissionGate, PoolDemand, float]:
            virtual_loop_time(monkeypatch)
            loop = asyncio.get_running_loop()
            gate = AdmissionGate(Pool.HEAVY_PARSE, _registry(limit=2), clock=loop.time)

            async def worker() -> None:
                async with gate.slot(timeout=30.0) as admitted:
                    assert admitted
                    await asyncio.sleep(0.005)

            start = loop.time()
            await asyncio.gather(*(worker() for _ in range(300)))
            elapsed = loop.time() - start
            return gate, gate.drain_demand(), elapsed

        gate, demand, elapsed = asyncio.run(scenario())
        assert gate.in_use == 0  # point-in-time read would see no contention at all
        assert demand.blocked_acquires == 298
        # Fully back-to-back at limit=2 for the whole run: both permits held all the time.
        assert elapsed == pytest.approx(300 * 0.005 / 2)
        assert demand.utilisation(limit=2, interval=elapsed) == pytest.approx(1.0)
        # A controller sampling once at the end still sees demand: with 300
        # tasks and a limit of 2, the large majority had to wait.
        assert demand.blocked_acquires >= 290


class TestRecentHoldTimes:
    """The hold times a holder reports on release, kept per sample for the
    pool's median (``PoolDemand.hold_seconds_by_sample``)."""

    @staticmethod
    def _gate() -> AdmissionGate:
        return AdmissionGate(Pool.INDEX_LIGHT, _registry(limit=64, pool=Pool.INDEX_LIGHT))

    def test_reported_holds_reach_the_demand(self) -> None:
        gate = self._gate()

        async def scenario() -> None:
            for held in (17.6, 18.0, 600.0):
                await gate.acquire()
                gate.release(held_seconds=held)
            await gate.acquire()
            gate.release()  # nothing reported: not a sample

        asyncio.run(scenario())
        demand = gate.drain_demand()
        assert demand.hold_seconds_by_sample == ((17.6, 18.0, 600.0),)
        assert demand.completions == 4

    def test_earlier_samples_are_kept_newest_last(self) -> None:
        gate = self._gate()

        async def scenario() -> tuple[tuple[float, ...], ...]:
            for held in (1.0, 2.0, 3.0, 4.0, 5.0, 6.0):
                await gate.acquire()
                gate.release(held_seconds=held)
                gate.drain_demand()
            return gate.drain_demand().hold_seconds_by_sample

        # The last four drained samples, then this (empty) one.
        assert asyncio.run(scenario()) == ((3.0,), (4.0,), (5.0,), (6.0,), ())

    def test_one_sample_keeps_a_bounded_number_of_holds(self) -> None:
        gate = self._gate()

        async def scenario() -> tuple[float, ...]:
            for i in range(1100):
                await gate.acquire()
                gate.release(held_seconds=float(i))
            return gate.drain_demand().hold_seconds_by_sample[-1]

        holds = asyncio.run(scenario())
        assert len(holds) == 1024
        assert holds[-1] == 1099.0


class TestArrivalOrder:
    """Waiters are admitted in the order they arrived. With every waiter
    woken at once they raced for the permit, and one could lose that race
    for the whole of its processing budget while newer arrivals went ahead."""

    @staticmethod
    def _gate(limit: int) -> tuple[AdmissionGate, LimitRegistry]:
        registry = LimitRegistry(Limits(values=dict.fromkeys(Pool, limit)))
        return AdmissionGate(Pool.LIGHT_PARSE, registry), registry

    @pytest.mark.asyncio
    async def test_waiters_are_admitted_first_come_first_served(self) -> None:
        gate, _ = self._gate(1)
        assert await gate.acquire()
        admitted: list[str] = []

        async def waiter(name: str) -> None:
            assert await gate.acquire()
            admitted.append(name)

        tasks = []
        for name in ("a", "b", "c"):
            tasks.append(asyncio.create_task(waiter(name)))
            await asyncio.sleep(0)
        assert admitted == []

        for expected in (["a"], ["a", "b"], ["a", "b", "c"]):
            gate.release()
            await asyncio.sleep(0.01)
            assert admitted == expected
        await asyncio.gather(*tasks)

    @pytest.mark.asyncio
    async def test_a_new_arrival_cannot_overtake_the_queue(self) -> None:
        gate, _ = self._gate(1)
        assert await gate.acquire()
        first = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0)
        gate.release()  # room exists now, but `first` is queued for it
        assert not first.done()
        late = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0.01)
        assert first.done() and first.result() is not None
        assert not late.done()
        gate.release()
        await asyncio.sleep(0.01)
        assert late.done()

    @pytest.mark.asyncio
    async def test_a_limit_increase_admits_the_queue_one_after_another(self) -> None:
        gate, registry = self._gate(1)
        assert await gate.acquire()
        waiters = [asyncio.create_task(gate.acquire()) for _ in range(3)]
        await asyncio.sleep(0)
        registry.set(Pool.LIGHT_PARSE, 4)
        await asyncio.sleep(0.02)
        assert all(w.done() and w.result() for w in waiters)
        assert gate.in_use == 4

    @pytest.mark.asyncio
    async def test_a_waiter_that_gives_up_does_not_block_those_behind_it(self) -> None:
        gate, _ = self._gate(1)
        assert await gate.acquire()
        impatient = asyncio.create_task(gate.acquire(timeout=0.02))
        await asyncio.sleep(0)
        patient = asyncio.create_task(gate.acquire())
        await asyncio.sleep(0.05)
        assert impatient.done() and impatient.result() is None
        gate.release()
        await asyncio.sleep(0.01)
        assert patient.done() and patient.result() is not None


@pytest.mark.asyncio
async def test_a_cap_admits_past_a_shrunk_limit_but_not_past_the_cap() -> None:
    gate = AdmissionGate(Pool.HEAVY_PARSE, _registry(limit=1))
    assert await gate.acquire(cost=1)
    # The braked limit is full; work already braked in this memory is bounded by the cap.
    assert await gate.acquire(cost=1, timeout=0.01) is None
    assert await gate.acquire(cost=1, timeout=0.01, cap=3)
    assert await gate.acquire(cost=1, timeout=0.01, cap=3)
    assert await gate.acquire(cost=1, timeout=0.01, cap=3) is None
    assert gate.in_use == 3


@pytest.mark.asyncio
async def test_an_acquire_woken_after_its_deadline_returns_none_not_a_permit() -> None:
    """The deadline is re-checked after the wait: a wake that comes late, with room free, must not grant a permit to a caller that gave up."""
    from tests.support.eventually import until

    clock = FakeClock()
    gate = AdmissionGate(Pool.HEAVY_PARSE, _registry(limit=1), clock=clock)
    held = await gate.acquire()
    assert held is not None
    waiter = asyncio.ensure_future(gate.acquire(timeout=5.0))
    assert await until(lambda: gate.waiting == 1)
    clock.advance(10.0)  # past the deadline, while still waiting
    gate.release(permit=held)  # room frees and the head is woken
    assert await asyncio.wait_for(waiter, 3) is None
    assert gate.in_use == 0
