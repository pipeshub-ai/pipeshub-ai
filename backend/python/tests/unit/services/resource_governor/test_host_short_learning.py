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
from app.services.resource_governor.record_memory import (
    DeclaredMemoryReader,
    MemorySample,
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
