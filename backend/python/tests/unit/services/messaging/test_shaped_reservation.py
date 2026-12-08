"""A spooled record's memory reservation follows the measured shape of its content .

Run through the real helpers and a real governor. Densities and sizes are the measured shapes of the report
(docs/parse-memory-estimate.md, "Held-out and mixed shapes"); the file scan itself is tested in ``test_shape_scan.py``.
"""
# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.services.messaging import consumer_concurrency as cc
from app.services.resource_governor.memory_budget import (
    _assumed_bytes,
    record_memory_cost,
)
from app.services.resource_governor.models import ParseTier
from app.services.resource_governor.shape_estimate import (
    Basis,
    RecordNeedsMoreMemory,
    RecordShape,
)
from app.services.resource_governor.shape_estimate import estimate as table_estimate
from tests.support.eventually import until
from tests.support.settle import settle
from tests.unit.services.messaging.governor_test_helpers import make_test_governor

GIB = 2**30
MIB = 2**20
IDLE = 248 * MIB
LIGHT_ASSUMED = _assumed_bytes(ParseTier.LIGHT)
HEAVY_ASSUMED = _assumed_bytes(ParseTier.HEAVY)


@pytest.fixture
def governor():
    gov = make_test_governor(logger_name="test.shaped", env_parse=4)
    gov.memory_budget.limit = 8 * GIB
    gov._idle_bytes = IDLE
    yield gov
    gov.close()


@pytest.fixture
def host(governor):
    return SimpleNamespace(governor=governor, logger=logging.getLogger("test.shaped"))


def _download(reader: str = "csv") -> RecordShape:
    return RecordShape(reader, "download")


def _parse(reader: str = "csv", density: float | None = None, reason: str | None = None, *, spooled: bool = True):
    return RecordShape(reader, "parse", spooled, density, reason)


async def _reserve(host, size, shape, **kw):
    return await cc.reserve_record_memory(host, ParseTier.LIGHT, size, timeout=1, shape=shape, **kw)


async def test_without_a_shape_nothing_changes(host, governor) -> None:
    memory = await cc.reserve_record_memory(host, ParseTier.LIGHT, 190 * MIB, timeout=1)
    assert memory.cost == record_memory_cost(ParseTier.LIGHT, 190 * MIB) == 190 * MIB * 4
    assert "estimates" not in governor.memory_budget.stats()


async def test_below_the_spool_threshold_the_reservation_is_the_flat_one(host, governor) -> None:
    size = 15 * MIB
    memory = await _reserve(host, size, _download())
    assert memory.cost == record_memory_cost(ParseTier.LIGHT, size)
    assert governor.memory_budget.stats()["estimates"][0]["basis"] == "unshaped"
    cc.release_admission(memory)
    # A body that was not spooled (it fell back to memory, or is below the threshold) keeps the flat figure at parse time.
    again = await _reserve(host, size, _parse(spooled=False, density=0.5))
    assert again.cost == record_memory_cost(ParseTier.LIGHT, size)


async def test_before_the_download_a_large_csv_reserves_the_median_shape_figure(host, governor) -> None:
    size = 60 * MIB
    memory = await _reserve(host, size, _download())
    median = table_estimate("csv", size, basis=Basis.SIZE_ONLY).reservation_bytes - LIGHT_ASSUMED
    assert memory.cost == pytest.approx(median, abs=1)
    assert memory.cost > record_memory_cost(ParseTier.LIGHT, size)
    info = governor.memory_budget.stats()["estimates"][0]
    assert (info["reader"], info["basis"], info["sizeBytes"]) == ("csv", "size_only", size)
    assert info["reservedBytes"] == memory.cost == governor.memory_budget.stats()["reserved_bytes"]


async def test_the_upgrade_to_the_shaped_figure_never_gives_back_first(host, governor) -> None:
    budget = governor.memory_budget
    size = 60 * MIB
    first = await _reserve(host, size, _download())
    before = first.cost
    seen: list[int] = []
    real_release = budget.release
    budget.release = lambda n, **k: (seen.append(budget.stats()["reserved_bytes"]), real_release(n, **k))  # type: ignore[method-assign]
    dense = _parse(density=0.0235)
    reserved_blocking: list[int] = []
    real_reserve = budget.reserve

    async def spy_reserve(n, *a, **k):
        reserved_blocking.append(n)
        return await real_reserve(n, *a, **k)

    budget.reserve = spy_reserve  # type: ignore[method-assign]
    second = await _reserve(host, size, dense, downloaded=True, current=first)
    assert second is first, "the same admission is resized, never released and taken again"
    assert not seen, "nothing was given back"
    assert reserved_blocking == [], "it fit now: one atomic step, no queueing"
    assert second.cost > before
    assert budget.stats()["reserved_bytes"] == second.cost
    cc.release_admission(second)
    assert budget.stats()["reserved_bytes"] == 0 and "estimates" not in budget.stats()


async def test_a_record_that_turns_out_sparse_gives_back_only_the_difference(host, governor) -> None:
    budget = governor.memory_budget
    size = 60 * MIB
    first = await _reserve(host, size, _download())
    before = first.cost
    sparse = await _reserve(host, size, _parse(density=0.0013), downloaded=True, current=first)
    assert sparse is first and sparse.cost < before
    assert budget.stats()["reserved_bytes"] == sparse.cost
    cc.release_admission(sparse)
    assert budget.stats()["reserved_bytes"] == 0


async def test_a_denser_file_reserves_more_at_the_same_size(host, governor) -> None:
    costs = []
    for density in (0.0013, 0.0089, 0.0148):
        memory = await _reserve(host, 30 * MIB, _parse(density=density))
        costs.append(memory.cost)
        cc.release_admission(memory)
    assert costs == sorted(costs) and len(set(costs)) == 3


@pytest.mark.parametrize(("reader", "density"), [("csv", 0.0312), ("csv", 0.0148), ("md", 0.0321), ("json", 0.0716), ("html", 0.0363)])
async def test_a_file_no_installation_of_this_size_can_parse_is_refused_with_the_reason(host, governor, reader, density) -> None:
    size = 190 * MIB
    with pytest.raises(RecordNeedsMoreMemory) as caught:
        await _reserve(host, size, _parse(reader, density))
    assert "190 MiB" in str(caught.value) and "8.0 GiB" in str(caught.value)
    assert governor.memory_budget.stats()["reserved_bytes"] == 0
    # Not retried: it is a NonRetryableError, so the classifier ends the record.
    from app.exceptions.non_retryable import NonRetryableError

    assert isinstance(caught.value, NonRetryableError)


async def test_the_refusal_uses_the_governors_idle_baseline_and_limit(host, governor) -> None:
    size = 190 * MIB
    shape = _parse("csv", 0.0089)  # fits alone at 8 GiB with the bench's 248 MiB idle
    memory = await _reserve(host, size, shape)
    assert memory is not None
    cc.release_admission(memory)
    governor._idle_bytes = 2 * GIB  # a service that idles at 2 GiB leaves less to the record
    with pytest.raises(RecordNeedsMoreMemory):
        await _reserve(host, size, shape)
    governor._idle_bytes = None  # unknown idle: nothing is refused on a guess
    memory = await _reserve(host, size, shape)
    cc.release_admission(memory)


async def test_a_failed_scan_reserves_the_dense_end_and_is_never_refused(host, governor) -> None:  # a refusal needs a completed scan
    size = 190 * MIB
    memory = await _reserve(host, size, _parse("csv", None, "timeout"))
    assert memory is not None
    assert governor.memory_budget.stats()["estimates"][0]["basis"] == "dense_end"
    assert memory.cost >= governor.memory_budget.limit and memory.exclusive  # the dense end is above the budget: it runs alone
    cc.release_admission(memory)


async def test_a_reader_the_table_does_not_cover_is_unshaped_and_never_refused(host, governor) -> None:
    size = 190 * MIB
    memory = await _reserve(host, size, _parse("code", 0.9))
    assert memory.cost == record_memory_cost(ParseTier.LIGHT, size)
    assert governor.memory_budget.stats()["estimates"][0]["basis"] == "unshaped"


async def test_a_record_above_half_the_budget_runs_alone(host, governor) -> None:  # exclusivity
    budget = governor.memory_budget
    size = 150 * MIB
    big = await _reserve(host, size, _parse("csv", 0.0089), downloaded=True)
    assert big.exclusive and budget.limit / 2 < big.cost < budget.limit, "above 0.5 of the budget: it runs alone"
    assert budget.stats()["reserved_bytes"] == big.cost, "it holds what it is estimated to need, not the limit"
    # Even a record with no reservation of its own to make waits: a small reserving record queues behind it.
    small = asyncio.ensure_future(cc.reserve_record_memory(host, ParseTier.LIGHT, 30 * MIB, timeout=None))
    assert await until(lambda: budget.stats()["waiting"] == 1)
    assert not small.done()
    cc.release_admission(big)
    got = await settle(small)
    assert got is not None
    cc.release_admission(got)
    assert budget.stats()["reserved_bytes"] == 0


async def test_a_raised_limit_does_not_let_anything_in_beside_an_exclusive_record(host, governor) -> None:
    """The limit is resampled from free memory while the record parses: a higher one must not admit a second record
    beside a record that was admitted to run alone (it charged the old limit, so the new one had room)."""
    budget = governor.memory_budget
    big = await _reserve(host, 150 * MIB, _parse("csv", 0.0089), downloaded=True)
    assert big.exclusive
    budget.limit = 2 * budget.limit
    small = asyncio.ensure_future(cc.reserve_record_memory(host, ParseTier.LIGHT, 30 * MIB, timeout=None))
    assert await until(lambda: budget.stats()["waiting"] == 1)
    assert not small.done()
    cc.release_admission(big)
    got = await settle(small)
    assert got is not None
    cc.release_admission(got)
    assert budget.stats()["reserved_bytes"] == 0


async def test_an_exclusive_record_waits_for_everything_else_to_be_released(host, governor) -> None:
    budget = governor.memory_budget
    one = await _reserve(host, 30 * MIB, _parse("csv", 0.0089))
    big = asyncio.ensure_future(_reserve(host, 150 * MIB, _parse("csv", 0.0089), downloaded=True))
    assert await until(lambda: budget.stats()["waiting"] == 1)
    assert not big.done()
    cc.release_admission(one)
    got = await settle(big)
    assert got.exclusive
    cc.release_admission(got)
    assert budget.stats()["reserved_bytes"] == 0


async def test_an_exclusive_upgrade_takes_the_budget_only_once_it_is_the_only_holder(host, governor) -> None:
    """The size-only figure before the download is not exclusive; the shaped one after it is. The upgrade keeps the held
    figure (never gives it back first) when nothing else is reserved, and becomes exclusive in the same step."""
    budget = governor.memory_budget
    first = await _reserve(host, 80 * MIB, _download())
    assert not first.exclusive
    second = await _reserve(host, 80 * MIB, _parse("csv", 0.0148), downloaded=True, current=first)
    assert second is first and second.exclusive
    other = asyncio.ensure_future(cc.reserve_record_memory(host, ParseTier.LIGHT, 30 * MIB, timeout=None))
    assert await until(lambda: budget.stats()["waiting"] == 1)
    # Sparse after all: a smaller, non-exclusive figure gives back the difference and the exclusivity at once.
    third = await _reserve(host, 80 * MIB, _parse("csv", 0.0013), downloaded=True, current=second)
    assert third is first and not third.exclusive
    got = await settle(other)
    cc.release_admission(got)
    cc.release_admission(third)
    assert budget.stats()["reserved_bytes"] == 0


async def test_two_records_that_fit_together_are_admitted_together(host, governor) -> None:
    one = await _reserve(host, 30 * MIB, _parse("csv", 0.0089))
    two = await _reserve(host, 30 * MIB, _parse("csv", 0.0089))
    assert one.cost + two.cost <= governor.memory_budget.limit
    assert governor.memory_budget.stats()["reserved_bytes"] == one.cost + two.cost
    cc.release_admission(one)
    cc.release_admission(two)


async def test_lane_charged_workers_take_the_parent_column_for_admission_only(host, governor) -> None:
    from app.services.resource_governor import policy

    size = 30 * MIB
    tree = await _reserve(host, size, _parse("csv", 0.0089))
    cc.release_admission(tree)
    governor._heavy_ws = policy.HeavyWorkingSet(0.25, "measured")
    parent = await _reserve(host, size, _parse("csv", 0.0089))
    assert parent.cost < tree.cost
    cc.release_admission(parent)
    md_tree = await _reserve(host, size, _parse("md", 0.0037))
    cc.release_admission(md_tree)
    governor._heavy_ws = policy.HeavyWorkingSet(1.5, "default")
    md_default = await _reserve(host, size, _parse("md", 0.0037))
    assert md_tree.cost == md_default.cost, "md is admitted on the tree column in lanes mode too"
    cc.release_admission(md_default)
    governor._heavy_ws = policy.HeavyWorkingSet(0.25, "measured")
    with pytest.raises(RecordNeedsMoreMemory):  # the refusal reads the tree in every mode
        await _reserve(host, 190 * MIB, _parse("csv", 0.0312))


async def test_a_binary_reader_reserves_its_cold_row_and_is_never_refused(host, governor) -> None:
    size = 30 * MIB
    memory = await cc.reserve_record_memory(host, ParseTier.HEAVY, size, timeout=1, shape=_parse("pdf"))
    assert memory.cost >= table_estimate("pdf", size).reservation_bytes - HEAVY_ASSUMED - 1
    assert memory.cost > record_memory_cost(ParseTier.HEAVY, size)
    cc.release_admission(memory)


def test_record_shape_reads_the_event_then_the_labels() -> None:
    payload = {"mimeType": "text/csv", "extension": "csv"}
    assert cc.record_shape(payload, None, "download") == RecordShape("csv", "download")
    data = SimpleNamespace(reader="md", spooled=True, density=0.01, scan_reason=None)
    assert cc.record_shape(payload, data, "parse") == RecordShape("md", "parse", True, 0.01, None)
    assert cc.record_shape({}, None, "download").reader is None


async def test_two_upgrades_that_each_need_the_others_share_both_finish_in_order(host, governor) -> None:
    """Holding the old figure while waiting for the rest would leave each waiting on the other for ever; instead the
    record that cannot upgrade now gives everything back and queues for the full figure, so they run one after the other."""
    size = 60 * MIB
    a = await _reserve(host, size, _download())
    b = await _reserve(host, size, _download())
    dense = _parse(density=0.0235)  # each needs more than the budget minus the other's pre-download figure
    budget = governor.memory_budget
    ta = asyncio.ensure_future(cc.reserve_record_memory(host, ParseTier.LIGHT, size, shape=dense, downloaded=True, current=a))
    assert await until(lambda: budget.stats()["waiting"] == 1), "the first gave its figure back and queued for the whole"
    tb = asyncio.ensure_future(cc.reserve_record_memory(host, ParseTier.LIGHT, size, shape=dense, downloaded=True, current=b))
    first = await settle(ta)
    assert await until(lambda: budget.stats()["waiting"] == 1)
    assert not tb.done(), "the second waits for the first's whole figure"
    assert first.cost > governor.memory_budget.limit // 2
    cc.release_admission(first)
    second = await settle(tb)
    assert second is not None and second.cost == first.cost
    cc.release_admission(second)
    assert governor.memory_budget.stats()["reserved_bytes"] == 0


async def test_an_upgrade_that_waits_counts_the_downloaded_body_as_held(host, governor) -> None:
    """A text reader's body is in memory from before START_PARSING: an upgrade that gives its figure back and queues
    must count it against the budget while it waits, as a first reservation at the parse does."""
    size = 60 * MIB
    a = await _reserve(host, size, _download())
    b = await _reserve(host, size, _download())
    budget = governor.memory_budget
    waiting = asyncio.ensure_future(
        cc.reserve_record_memory(host, ParseTier.LIGHT, size, shape=_parse(density=0.0235), downloaded=True, current=a)
    )
    assert await until(lambda: budget.stats()["waiting"] == 1)
    assert budget.stats()["waiting_held_bytes"] == size
    cc.release_admission(b)
    upgraded = await settle(waiting)
    assert budget.stats()["waiting_held_bytes"] == 0
    cc.release_admission(upgraded)
    assert budget.stats()["reserved_bytes"] == 0
