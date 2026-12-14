"""The duplicate check runs under an index permit: a storage service that never answers must not keep the permit.

Observed: two records, each on a duplicate of a finished twin, held both heavy permits of a replica for 301 s while Node's
internal routes refused the call (the step "graph.dedup" logged index.slow_step duration_ms=301463), so a queued document waited.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.events import events
from tests.support.loop_clock import virtual_loop_time
from tests.unit.events.test_events import DedupDecision, _drain
from tests.unit.events.test_events_resume import _marker, _setup


async def test_a_dedup_check_that_never_answers_is_cancelled_and_raises_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "0.05")
    cancelled = asyncio.Event()

    async def storage_never_answers() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            cancelled.set()  # what the attach's restore-on-cancel hangs off

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(events.within_dedup_budget(storage_never_answers()), timeout=5)
    assert cancelled.is_set()


async def test_a_dedup_check_that_answers_returns_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "5")

    async def check() -> str:
        return "decision"

    assert await events.within_dedup_budget(check()) == "decision"


@pytest.mark.parametrize("raw", ["", "0", "-3", "abc"])
def test_a_bad_budget_falls_back_to_the_default(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", raw)
    assert events.dedup_step_timeout_seconds() == events.DEDUP_STEP_TIMEOUT_SECONDS


def test_the_handler_runs_the_duplicate_check_inside_the_budget() -> None:
    import inspect

    source = inspect.getsource(events)
    assert "within_dedup_budget(self._check_duplicate_by_md5(" in source


@pytest.mark.asyncio
async def test_the_handler_ends_within_the_budget_when_the_duplicate_check_never_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whole handler (``on_event``): the event ends in a TimeoutError, which the consumer hands back, within the budget."""
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "0.1")
    ep, _p, _gp, event = _setup({"virtualRecordId": None, **dict.fromkeys(_marker(), None)}, event_type="newRecord")
    event["payload"].pop("virtualRecordId", None)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def never_answers(*_a: object, **_k: object) -> DedupDecision:
        started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            cancelled.set()
        return DedupDecision()

    ep._check_duplicate_by_md5 = never_answers
    virtual_loop_time(monkeypatch)  # loop time moves only by the waits the code makes: a busy host adds nothing
    began = asyncio.get_running_loop().time()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_drain(ep.on_event(event)), timeout=10)
    assert asyncio.get_running_loop().time() - began < 2, "the event's own budget ended it, not the test's outer guard"
    assert started.is_set() and cancelled.is_set()


@pytest.mark.asyncio
async def test_the_handler_surfaces_a_storage_refusal_at_once_and_a_second_record_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A storage that answers 500 fails the event at once (no retry of a refusal), and another record's run is unaffected."""
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "5")
    ep, _p, _gp, event = _setup({"virtualRecordId": None, **dict.fromkeys(_marker(), None)}, event_type="newRecord")
    event["payload"].pop("virtualRecordId", None)
    ep._check_duplicate_by_md5 = AsyncMock(side_effect=RuntimeError("storage answered 500"))
    virtual_loop_time(monkeypatch)  # loop time moves only by the waits the code makes: a busy host adds nothing
    started = asyncio.get_running_loop().time()
    with pytest.raises(RuntimeError, match="500"):
        await _drain(ep.on_event(event))
    assert asyncio.get_running_loop().time() - started < 2

    other, _p2, _gp2, other_event = _setup({"virtualRecordId": None, **dict.fromkeys(_marker(), None)}, event_type="newRecord")
    other_event["payload"].pop("virtualRecordId", None)
    other._check_duplicate_by_md5 = AsyncMock(return_value=DedupDecision(skip_indexing=True))
    events_out = await _drain(other.on_event(other_event))
    assert events_out is not None


class _RefusingLeases:
    """A lease manager whose record lease is held by someone else: the event's own consumer, in production."""

    def __init__(self) -> None:
        self.tries = 0

    async def try_acquire(self, *_a: object, **_k: object) -> bool:
        self.tries += 1
        return False


@pytest.mark.asyncio
async def test_the_inline_settle_does_not_wait_for_the_lease_the_event_itself_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 301 s of the live incident: the attach's inline settle writes under the copy's record lease and waited for it for the
    follower's whole deadline (pipeline/runtime.py: Deadline(300.0)), while the event doing the attach held that lease. It is now
    bounded; the copy keeps its owed marker and due time, which the follower job and the sweep settle."""
    from app.modules.pipeline.leases import RecordBusy, RecordLeases

    monkeypatch.setenv("INDEXING_INLINE_SETTLE_BUDGET_SECONDS", "0.3")
    leases = RecordLeases()
    manager = _RefusingLeases()
    leases.bind(manager)  # type: ignore[arg-type]

    async def still_current() -> bool:
        return True

    async def settle_owed_copy(copy_id: str, _stage: str) -> None:
        async with leases.hold(copy_id, owner="stage:x", wait_s=300.0, still_current=still_current):
            raise AssertionError("the lease was never free")  # pragma: no cover
        raise RecordBusy(copy_id)  # pragma: no cover

    ep, _p, _gp, _event = _setup({"virtualRecordId": None, **dict.fromkeys(_marker(), None)}, event_type="newRecord")
    ep.settle_owed_copy = settle_owed_copy
    virtual_loop_time(monkeypatch)  # loop time moves only by the waits the code makes: a busy host adds nothing
    started = asyncio.get_running_loop().time()
    await ep._settle_owed_inline({"id": "copy-1", "classifyOwed": True})
    assert asyncio.get_running_loop().time() - started < 5
    assert manager.tries >= 1


def test_the_inline_settle_budget_has_a_sane_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INDEXING_INLINE_SETTLE_BUDGET_SECONDS", raising=False)
    assert events.inline_settle_budget_seconds() == events.INLINE_SETTLE_BUDGET_SECONDS == 10.0
    monkeypatch.setenv("INDEXING_INLINE_SETTLE_BUDGET_SECONDS", "x")
    assert events.inline_settle_budget_seconds() == 10.0


def _leases_held_elsewhere() -> tuple[object, _RefusingLeases]:
    from app.modules.pipeline.leases import RecordLeases

    leases = RecordLeases()
    manager = _RefusingLeases()
    leases.bind(manager)  # type: ignore[arg-type]
    return leases, manager


@pytest.mark.asyncio
async def test_a_write_under_the_lease_this_task_holds_proceeds_at_once() -> None:
    """The follower's write for a record the running event already holds the lease of runs under it (it used to wait 300 s)."""
    from app.modules.pipeline.leases import holding_record_lease

    leases, manager = _leases_held_elsewhere()
    wrote: list[str] = []

    async def still_current() -> bool:
        return True

    started = asyncio.get_running_loop().time()
    with holding_record_lease("copy-1"):
        async with leases.hold("copy-1", owner="stage:x", wait_s=0.5, still_current=still_current):  # type: ignore[attr-defined]
            wrote.append("classification")
    assert wrote == ["classification"]
    assert asyncio.get_running_loop().time() - started < 1
    assert manager.tries == 0  # the lease store was not even asked


@pytest.mark.asyncio
async def test_another_holders_lease_still_blocks_a_write() -> None:
    """No over-admission: a record this task does not hold the lease of, or one held by another task, still waits and then fails."""
    from app.modules.pipeline.leases import RecordBusy, holding_record_lease

    leases, manager = _leases_held_elsewhere()

    async def still_current() -> bool:
        return True

    with pytest.raises(RecordBusy):  # a different record than the one this task holds
        with holding_record_lease("copy-1"):
            async with leases.hold("copy-2", owner="stage:x", wait_s=0.2, still_current=still_current):  # type: ignore[attr-defined]
                raise AssertionError("must not be admitted")  # pragma: no cover
    with pytest.raises(RecordBusy):  # no hold at all
        async with leases.hold("copy-1", owner="stage:x", wait_s=0.2, still_current=still_current):  # type: ignore[attr-defined]
            raise AssertionError("must not be admitted")  # pragma: no cover
    assert manager.tries >= 2

    async def another_task() -> None:
        async with leases.hold("copy-1", owner="stage:y", wait_s=0.2, still_current=still_current):  # type: ignore[attr-defined]
            raise AssertionError("must not be admitted")  # pragma: no cover

    with holding_record_lease("copy-1"):
        # the scope ended with the `with` of a task started BEFORE it: a task started outside the scope is not covered
        pass
    with pytest.raises(RecordBusy):
        await asyncio.create_task(another_task())


@pytest.mark.asyncio
async def test_the_real_duplicate_path_attaches_settles_and_frees_the_heavy_permit_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """_check_duplicate_by_md5 -> attach -> inline settle, with fakes, inside the heavy permit and the event's record lease."""
    from app.models.entities import ProgressStatus
    from app.modules.pipeline.leases import holding_record_lease
    from app.services.resource_governor.models import Pool
    from tests.unit.events.test_events import _make_multi_collection_event_processor
    from tests.unit.services.messaging.governor_test_helpers import make_test_governor

    monkeypatch.setenv("INDEXING_INLINE_SETTLE_BUDGET_SECONDS", "3")  # the backstop, far above what the fix needs
    leases, _manager = _leases_held_elsewhere()
    ep, gp = _make_multi_collection_event_processor()
    gp.find_duplicate_records.return_value = [{
        "_key": "twin", "connectorName": "GOOGLE_DRIVE", "virtualRecordId": "vr-1",
        "indexingStatus": ProgressStatus.COMPLETED.value, "extractionStatus": ProgressStatus.COMPLETED.value,
        "summaryDocumentId": "sum-1",
    }]
    settled: list[tuple[str, str]] = []

    async def still_current() -> bool:
        return True

    async def settle_owed_copy(copy_id: str, stage: str) -> None:
        async with leases.hold(copy_id, owner=f"stage:{stage}", wait_s=300.0, still_current=still_current):  # type: ignore[attr-defined]
            settled.append((copy_id, stage))

    ep.settle_owed_copy = settle_owed_copy
    doc = {"_key": "r1", "orgId": "org-1", "connectorName": "GOOGLE_DRIVE", "md5Checksum": "abc", "recordType": "FILE", "sizeInBytes": 10, "classifyOwed": True}
    governor = make_test_governor()
    gate = governor.gate(Pool.INDEX_HEAVY)
    started = asyncio.get_running_loop().time()
    async with gate.slot() as admitted:
        assert admitted and gate.in_use == 1
        with holding_record_lease("r1"):
            decision = await ep._check_duplicate_by_md5(b"x", doc)
    assert decision.skip_indexing is True
    assert settled == [("r1", "classify")]
    assert asyncio.get_running_loop().time() - started < 1
    assert gate.in_use == 0


@pytest.mark.asyncio
async def test_a_child_task_started_in_the_scope_still_waits_for_the_lease() -> None:
    """The scope belongs to the task that holds the lease. A task it starts, which may outlive the event, is not covered."""
    from app.modules.pipeline.leases import RecordBusy, holding_record_lease

    leases, _manager = _leases_held_elsewhere()

    async def still_current() -> bool:
        return True

    async def child() -> None:
        async with leases.hold("copy-1", owner="stage:child", wait_s=0.2, still_current=still_current):  # type: ignore[attr-defined]
            raise AssertionError("must not be admitted")  # pragma: no cover

    with holding_record_lease("copy-1"):
        with pytest.raises(RecordBusy):
            await asyncio.create_task(child())
        async with leases.hold("copy-1", owner="stage:own", wait_s=0.2, still_current=still_current):  # type: ignore[attr-defined]
            pass  # the owning task itself still proceeds


@pytest.mark.asyncio
async def test_a_superseded_revision_still_stops_a_write_under_the_held_lease() -> None:
    """Holding the lease skips the wait, not the check that the record is still on the job's revision."""
    from app.modules.pipeline.leases import RevisionSuperseded, holding_record_lease

    leases, _manager = _leases_held_elsewhere()

    async def superseded() -> bool:
        return False

    with holding_record_lease("copy-1"):
        with pytest.raises(RevisionSuperseded):
            async with leases.hold("copy-1", owner="stage:x", wait_s=0.2, still_current=superseded):  # type: ignore[attr-defined]
                raise AssertionError("must not be admitted")  # pragma: no cover


@pytest.mark.asyncio
async def test_the_scope_ends_with_its_body_and_nests_without_leaving_anything() -> None:
    from app.modules.pipeline.leases import (
        holding_record_lease,
        holds_record_lease,
        run_holding_record_lease,
    )

    assert not holds_record_lease("copy-1")
    with holding_record_lease("copy-1"):
        assert holds_record_lease("copy-1") and not holds_record_lease("copy-2")
        with holding_record_lease("copy-2"):
            assert holds_record_lease("copy-1") and holds_record_lease("copy-2")
        assert holds_record_lease("copy-1") and not holds_record_lease("copy-2")
    assert not holds_record_lease("copy-1")

    async def inside() -> bool:
        return holds_record_lease("copy-1")

    assert await run_holding_record_lease("copy-1", inside) is True
    assert await run_holding_record_lease(None, inside) is False
    assert not holds_record_lease("copy-1")


async def test_the_settle_after_a_committed_attach_is_not_cut_by_the_dedup_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The attach commits just inside the deadline and its inline settle then runs past it: the duplicate stays indexed."""
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "0.3")
    monkeypatch.setenv("INDEXING_INLINE_SETTLE_BUDGET_SECONDS", "1")
    ep, _p, _gp, _event = _setup({"virtualRecordId": None, **dict.fromkeys(_marker(), None)}, event_type="newRecord")
    settled: list[str] = []

    async def settle_owed_copy(_copy_id: str, stage: str) -> None:
        await asyncio.sleep(0.25)
        settled.append(stage)

    ep.settle_owed_copy = settle_owed_copy
    virtual_loop_time(monkeypatch)  # the 0.2 s commit stays inside the 0.3 s deadline however busy the host is

    async def attach_then_settle() -> str:
        await asyncio.sleep(0.2)  # committed at 0.2 of 0.3 s
        await ep._settle_owed_inline({"id": "copy-1", "classifyOwed": True})
        return "attached"

    assert await events.within_dedup_budget(attach_then_settle()) == "attached"
    assert settled == ["classify"]


async def test_an_attach_that_has_not_committed_is_still_cut_by_the_dedup_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEXING_DEDUP_STEP_TIMEOUT_SECONDS", "0.1")

    async def never_commits() -> None:
        await asyncio.sleep(3600)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(events.within_dedup_budget(never_commits()), timeout=5)
    events.extend_dedup_deadline(5)  # outside any budget: nothing to extend, no error
