"""The legacy settle (a copy of a revision the stage runtime never recorded) holds the copy's record lease, and a fence refusal is not a failure."""

import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.pipeline.followers import (
    FollowerEnrichment,
    RevisionState,
    SettleResult,
)
from app.modules.pipeline.leases import RecordBusy, RevisionSuperseded
from app.services.graph_db.copy_fence import CopyFenceError

NOW = 1_000_000
ROW: dict[str, Any] = {
    "id": "copy", "orgId": "org", "virtualRecordId": "vr", "contentRev": "r1", "indexingStatus": "COMPLETED",
    "extractionStatus": "NOT_STARTED", "classifyOwed": True, "classifyOwedDueAt": 5,
}
TWIN: dict[str, Any] = {
    "id": "twin", "orgId": "org", "virtualRecordId": "vr", "contentRev": "r1", "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED",
    "lastExtractionTimestamp": 5,
}


class _Leases:
    def __init__(self, *, busy: bool = False) -> None:
        self.busy = busy
        self.held: list[str] = []
        self.open = 0
        self.peak_inside: list[int] = []

    @contextlib.asynccontextmanager
    async def hold(self, record_id: str, *, owner: str, wait_s: float, still_current: Callable[[], Any]) -> AsyncIterator[None]:
        if self.busy:
            raise RecordBusy(record_id)
        if not await still_current():
            raise RevisionSuperseded(record_id)
        self.held.append(record_id)
        self.open += 1
        try:
            yield
        finally:
            self.open -= 1


def _graph(copy_row: dict[str, Any] | None = None) -> MagicMock:
    docs = {"copy": copy_row or ROW, "twin": TWIN}
    graph = MagicMock()
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=["copy", "twin"])
    graph.get_document = AsyncMock(side_effect=lambda key, *a, **k: docs.get(key))
    graph.copy_document_relationships = AsyncMock(return_value=True)
    graph.settle_owed_copy = AsyncMock(return_value=True)
    graph.set_owed_due_time = AsyncMock(return_value=True)
    return graph


def _enrichment(graph: MagicMock, leases: _Leases | None) -> FollowerEnrichment:
    logger = logging.getLogger("legacy-settle-unit")
    return FollowerEnrichment(
        graph, MagicMock(), lambda _job: None, logger=logger, clock_ms=lambda: NOW, record_leases=leases,  # type: ignore[arg-type]
    )


async def _settle(enrichment: FollowerEnrichment) -> SettleResult:
    return await enrichment.settle_or_defer(ROW, "classify", RevisionState(state=None, recorded=False), legacy=True)


@pytest.mark.asyncio
async def test_the_copy_and_the_marker_write_happen_under_the_copys_lease() -> None:
    leases = _Leases()
    graph = _graph()
    inside: list[int] = []

    async def copy(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        inside.append(leases.open)
        return True

    graph.copy_document_relationships = AsyncMock(side_effect=copy)
    graph.settle_owed_copy = AsyncMock(side_effect=lambda *a, **k: inside.append(leases.open) or True)
    assert await _settle(_enrichment(graph, leases)) is SettleResult.SETTLED
    assert leases.held == ["copy"] and inside == [1, 1], "the copy and the marker write both ran with the lease held"


@pytest.mark.asyncio
async def test_a_busy_lease_defers_the_copy_and_copies_nothing() -> None:
    graph = _graph()
    enrichment = _enrichment(graph, _Leases(busy=True))
    assert await _settle(enrichment) is SettleResult.SKIPPED_NOOP
    graph.copy_document_relationships.assert_not_awaited()
    graph.set_owed_due_time.assert_awaited_once()
    assert enrichment.counters["settle_failed"] == 1


@pytest.mark.asyncio
async def test_a_copy_that_moved_on_before_the_lease_was_taken_is_left_alone() -> None:
    moved = {**ROW, "contentRev": "r2"}
    graph = _graph(moved)
    assert await _settle(_enrichment(graph, _Leases())) is SettleResult.SKIPPED_NOOP
    graph.copy_document_relationships.assert_not_awaited()
    graph.settle_owed_copy.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_fence_refusal_is_counted_as_fenced_not_as_a_failure(caplog: pytest.LogCaptureFixture) -> None:
    graph = _graph()
    graph.copy_document_relationships = AsyncMock(side_effect=CopyFenceError("moved"))
    enrichment = _enrichment(graph, _Leases())
    with caplog.at_level(logging.INFO, logger="legacy-settle-unit"):
        assert await _settle(enrichment) is SettleResult.SKIPPED_NOOP
    assert enrichment.counters["copy_fenced"] == 1 and enrichment.counters["settle_failed"] == 0
    assert any("followers.copy_fenced" in r.getMessage() for r in caplog.records)
    assert not any("settle_failed" in r.getMessage() for r in caplog.records)
    graph.set_owed_due_time.assert_awaited_once()
    graph.settle_owed_copy.assert_not_awaited()
