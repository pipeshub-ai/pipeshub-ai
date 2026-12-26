"""The host's shortfall (``mem_host_short_bytes``) is room the host cannot give now, not memory this process holds.

The probe adds it to the working sets so every brake and every room figure acts on what the host can still give. Nothing the
governor learns from a reading may keep it: the idle footprint a record is refused against for good, the ratio the record tick
prices a record at, and what the committed-memory ledger learns a record costs and holds as another process's memory.
"""
from __future__ import annotations

import logging

import pytest

from app.services.resource_governor.committed_memory import ReservationLedger
from app.services.resource_governor.controller import ResourceGovernor
from app.services.resource_governor.models import Pool, ResourceSnapshot
from app.services.resource_governor.pod_memory import Mode, PodMemoryGuard
from app.services.resource_governor.record_memory import (
    DeclaredMemoryReader,
    MemorySample,
)
from tests.unit.services.resource_governor.pod_memory_fakes import (
    Clock,
    FakeDocling,
    FakeReclaimer,
    FakeView,
    FixedFootprint,
)

GIB = 1024 ** 3
LIGHT = Pool.INDEX_LIGHT


def _snap(own_gib: float, short_gib: float = 0.0, *, limit_gib: float = 8.0) -> ResourceSnapshot:
    """A reading as the probe writes it: the shortfall is in both working sets and on its own field."""
    used = int((own_gib + short_gib) * GIB)
    return ResourceSnapshot(
        cpu_quota=4.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0, mem_limit_bytes=int(limit_gib * GIB),
        mem_working_set_bytes=used, mem_working_set_raw_bytes=used, mem_host_short_bytes=int(short_gib * GIB), source="test",
    )


def test_the_own_reading_leaves_out_the_shortfall_and_never_goes_below_zero() -> None:
    assert _snap(2.0, 5.0).mem_own_bytes == 2 * GIB
    assert _snap(2.0).mem_own_bytes == 2 * GIB
    odd = ResourceSnapshot(
        cpu_quota=4.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0, mem_limit_bytes=8 * GIB,
        mem_working_set_bytes=GIB, mem_working_set_raw_bytes=GIB, mem_host_short_bytes=2 * GIB, source="test",
    )
    assert odd.mem_own_bytes == 0


def test_the_idle_figure_a_record_is_refused_against_leaves_out_the_hosts_shortfall() -> None:
    # A host short of memory at start-up: 2 GiB of this container's own, 5 GiB the host cannot give. A file that fits the 8 GiB
    # installation is refused for good against the idle figure, so that figure must be the 2 GiB, not the 7.
    snapshot = _snap(2.0, 5.0)

    class Probe:
        def snapshot(self) -> ResourceSnapshot:
            return snapshot

    governor = ResourceGovernor(logger=logging.getLogger("host-short-idle"), probe=Probe(), env_index=24, jitter=0.0)
    try:
        assert governor.refusal_memory() == (8 * GIB, 2 * GIB)
    finally:
        governor.close()


def _reader_sample(own_gib: float, short_gib: float = 0.0, light: int = 0) -> MemorySample:
    return MemorySample(_snap(own_gib, short_gib), {LIGHT: light}, worker_count=1)


def test_a_short_host_does_not_teach_the_record_tick_what_a_record_costs() -> None:
    short, clean = DeclaredMemoryReader(), DeclaredMemoryReader()
    for reader in (short, clean):
        reader.observe(_reader_sample(2.0))  # the idle reading: nothing in use
    short.observe(_reader_sample(3.0, 4.0, light=50))
    clean.observe(_reader_sample(3.0, light=50))
    during_short, during_clean = short.read(LIGHT, {}), clean.read(LIGHT, {})
    assert during_short is not None and during_clean is not None
    assert during_short.k_hat == pytest.approx(during_clean.k_hat)  # what a record costs is learned from what the records hold
    assert during_short.room < during_clean.room  # while the host is short there is less room: the brake still sees it
    for reader in (short, clean):
        reader.observe(_reader_sample(3.0, light=50))  # the host has room again
    after_short, after_clean = short.read(LIGHT, {}), clean.read(LIGHT, {})
    assert after_short is not None and after_clean is not None
    assert after_short.k_hat == pytest.approx(after_clean.k_hat)
    assert after_short.room == after_clean.room  # nothing of the short host is left once it recovers


def test_a_change_in_the_hosts_shortfall_teaches_the_committed_ledger_nothing() -> None:
    declared = {Pool.INDEX_HEAVY: 0.15, LIGHT: 0.02}
    short, clean = ReservationLedger(declared, worker_count=1), ReservationLedger(declared, worker_count=1)
    for ledger in (short, clean):
        ledger.observe(_snap(3.0), 0.0)
        ledger._sized = True
        ledger.reserve(Pool.INDEX_HEAVY, 201, 10.0)
        ledger.observe(_snap(3.0), 25.0)
    short.observe(_snap(3.4, 1.5), 60.0)  # the records add 0.4 GiB while the host falls 1.5 GiB short
    clean.observe(_snap(3.4), 60.0)
    assert short.ratio == pytest.approx(clean.ratio)
    assert short._room == pytest.approx(clean._room - 1.5 * GIB)  # the room keeps the shortfall: a short host still refuses
    short.observe(_snap(3.4), 70.0)  # the host has room again: the reading falls 1.5 GiB, and no process of the cgroup freed it
    clean.observe(_snap(3.4), 70.0)
    assert short._holds == clean._holds  # not held as memory another process may take back
    assert short._room == pytest.approx(clean._room)
    assert short.ratio == pytest.approx(clean.ratio)


# -- the parsing pod's memory guard --------------------------------------------------------------------------------------
MIB = 1024 ** 2


def test_the_guards_view_hands_over_the_pods_own_usage_beside_the_full_reading() -> None:
    import asyncio

    from app.services.resource_governor.pod_memory import ProbeMemoryView

    class Probe:
        def peek(self) -> ResourceSnapshot:
            return _snap(2.0, 5.0)

    reading = asyncio.run(ProbeMemoryView(Probe()).read())
    assert reading is not None
    assert (reading.used_bytes, reading.own) == (7 * GIB, 2 * GIB)


def _pod_guard(limit: int, used: int, own: int, price: int) -> tuple[PodMemoryGuard, FakeView]:
    view = FakeView(limit, used)
    view.own = own
    guard = PodMemoryGuard(view, FixedFootprint({"pdf": price}), FakeReclaimer(), FakeDocling(), mode=Mode.ENFORCE, clock=Clock())
    return guard, view


@pytest.mark.asyncio
async def test_a_short_host_does_not_hide_the_parses_already_admitted() -> None:
    from app.services.resource_governor.pod_memory import Full, Ticket

    # 2 GiB settled of the pod's own, 5 GiB the host cannot give: the first 550 MiB parse fits, but it has allocated
    # nothing yet, so the reading does not show it. The shortfall is added beside it, not instead of it.
    guard, _ = _pod_guard(8 * GIB, 7 * GIB, 2 * GIB, 550 * MIB)
    first = await guard.admit("pdf", 1, None)
    assert isinstance(first, Ticket)
    assert isinstance(await guard.admit("pdf", 1, None), Full)
    first.release()


@pytest.mark.asyncio
async def test_a_miss_only_the_host_causes_never_lets_a_parse_run_alone() -> None:
    from app.services.resource_governor.pod_memory import Full

    # A quiet pod that holds the file on its own, behind a short host: refused for as long as the host is short. The
    # five-minute rule that lets a measured parse run alone on a full pod is for the pod's own memory, not the host's.
    guard, _ = _pod_guard(2560 * MIB, 2436 * MIB, 900 * MIB, 1450 * MIB)
    clock = guard._clock
    for _ in range(8):
        assert isinstance(await guard.admit("pdf", 1, None), Full)
        clock.advance(60)
    assert guard.stats()["persistently_full"] is False


@pytest.mark.asyncio
async def test_a_short_host_never_makes_the_guard_refuse_a_file_for_good() -> None:
    from app.services.resource_governor.pod_memory import Full, NeverFits, Ticket

    # 900 MiB of the pod's own, 1.5 GiB the host cannot give: a 1450 MiB parse does not fit now, but a pod of this size
    # holds it once the host has room. That is a wait, never the terminal answer.
    guard, view = _pod_guard(2560 * MIB, 2436 * MIB, 900 * MIB, 1450 * MIB)
    refused = await guard.admit("pdf", 1, None)
    assert isinstance(refused, Full) and not isinstance(refused, NeverFits)
    assert guard.stats()["undersized"] is False
    view.used, view.own = 900 * MIB, None  # the host has room again
    assert isinstance(await guard.admit("pdf", 1, None), Ticket)


@pytest.mark.asyncio
async def test_the_guard_settles_on_the_pods_own_usage_so_a_recovered_host_admits_again() -> None:
    from app.services.resource_governor.pod_memory import Ticket

    # 8 GiB pod, 2 GiB its own, 5 GiB the host cannot give: one 550 MiB parse still fits and settles the pod's usage.
    guard, view = _pod_guard(8 * GIB, 7 * GIB, 2 * GIB, 550 * MIB)
    first = await guard.admit("pdf", 1, None)
    assert isinstance(first, Ticket)
    assert guard.stats()["settled_bytes"] == 2 * GIB
    view.used, view.own = 2 * GIB, None  # the host has room again while the first parse still runs
    assert isinstance(await guard.admit("pdf", 1, None), Ticket)
    first.release()


@pytest.mark.asyncio
async def test_a_wait_for_the_host_takes_no_place_in_line() -> None:
    from app.services.resource_governor.pod_memory import Full, Ticket

    # A request refused only for the host's shortfall keeps coming back for over a minute. Once the host has room, another
    # request that fits is admitted: the first one held no place that would make it give way.
    guard, view = _pod_guard(2560 * MIB, 2436 * MIB, 900 * MIB, 1450 * MIB)
    clock = guard._clock
    for _ in range(3):
        assert isinstance(await guard.admit("pdf", 1, None, request_key="waiting-for-host"), Full)
        clock.advance(35)
    view.used, view.own = 900 * MIB, None  # the host has room again
    assert isinstance(await guard.admit("pdf", 1, None, request_key="next"), Ticket)


@pytest.mark.asyncio
async def test_more_memory_only_the_host_lacks_is_a_wait_not_a_declined_fallback() -> None:
    from app.services.resource_governor.pod_memory import FallbackDeclined, Full, Ticket

    # A parse alone in an 8 GiB pod asks for 1 GiB more. The pod's own 2 GiB would hold it; the host's 5.5 GiB shortfall is
    # all that stands in the way. Waiting for the host helps, so the answer is Full (retry later), and nothing is charged.
    guard, view = _pod_guard(8 * GIB, 2 * GIB, 2 * GIB, 550 * MIB)
    ticket = await guard.admit("pdf", 1, None)
    assert isinstance(ticket, Ticket)
    view.used = int(7.5 * GIB)
    refused = await guard.extend(ticket, GIB)
    assert isinstance(refused, Full) and not isinstance(refused, FallbackDeclined)
    assert ticket.nbytes == 550 * MIB
    assert guard.refused["fallback_declined"] == 0
    ticket.release()
