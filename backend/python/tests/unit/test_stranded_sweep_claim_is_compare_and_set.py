"""A republish claim is a compare-and-set on the row the scan read, so a second sweeper, or a writer that moves the row, wins over a stale scan.

The claim used to write ``lastRepublishedAt`` and ``republishCount`` whatever the row held, so two sweeps that had read the same page both
claimed and both sent, and a sweep whose page was read before a writer re-queued the row sent a second event for it. No lease is used
here (``concurrency_manager`` is None): the compare-and-set alone must keep the send single.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.indexing_main import _republish_stranded_records
from tests.support.fake_record_graph import FakeRecordGraph

CONNECTOR = "conn-1"
OLD_MS = 1_000_000


class _Barrier:
    """Holds each caller until ``parties`` have arrived, so the sweeps interleave at the point the test names."""

    def __init__(self, parties: int) -> None:
        self.parties, self.arrived, self.event = parties, 0, asyncio.Event()

    async def wait(self) -> None:
        self.arrived += 1
        if self.arrived >= self.parties:
            self.event.set()
        await self.event.wait()


class _RacingGraph(FakeRecordGraph):
    """Serves each sweep the page as it was read, and lets the test act between a sweep's re-read and its claim."""

    def __init__(self, barrier: _Barrier | None = None) -> None:
        super().__init__()
        self.barrier = barrier
        self.before_claim = None

    async def get_document(self, key: str, collection: str, **kwargs: object) -> dict | None:
        doc = await super().get_document(key, collection, **kwargs)
        if collection == CollectionNames.RECORDS.value and self.barrier is not None:
            await self.barrier.wait()
        return doc

    async def update_node_fields_if_match(self, key, collection, updates, expected, *args, **kwargs) -> bool:
        if self.before_claim is not None:
            self.before_claim(self)
        return await super().update_node_fields_if_match(key, collection, updates, expected, *args, **kwargs)


def _world(monkeypatch: pytest.MonkeyPatch, graph: _RacingGraph) -> AsyncMock:
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "60")
    graph.add_queued("rec-1", CONNECTOR, OLD_MS, updatedAtTimestamp=OLD_MS)
    return AsyncMock()


async def _sweep(graph: FakeRecordGraph, producer: AsyncMock) -> int:
    async def run_coordination(coro) -> object:
        return await coro

    return await _republish_stranded_records(
        graph_provider=graph, logger=MagicMock(), producer=producer, run_coordination=run_coordination,
        concurrency_manager=None, page_size=50, org_id="org-1",
    )


@pytest.mark.asyncio
async def test_two_sweeps_that_read_the_same_page_send_one_event(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _RacingGraph(_Barrier(2))
    producer = _world(monkeypatch, graph)
    sent = await asyncio.gather(_sweep(graph, producer), _sweep(graph, producer))
    assert sum(sent) == 1
    assert producer.send_event.await_count == 1
    assert graph.records["rec-1"]["republishCount"] == 1


@pytest.mark.asyncio
async def test_a_sweep_whose_page_is_older_than_another_sweeps_claim_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _RacingGraph()
    producer = _world(monkeypatch, graph)

    def other_sweep_claims_first(g: FakeRecordGraph) -> None:
        g.records["rec-1"]["lastRepublishedAt"] = 123
        g.records["rec-1"]["republishCount"] = 1
        g.before_claim = None

    graph.before_claim = other_sweep_claims_first
    assert await _sweep(graph, producer) == 0
    producer.send_event.assert_not_awaited()
    assert graph.records["rec-1"]["republishCount"] == 1          # the other sweep's claim stands, untouched


@pytest.mark.asyncio
async def test_a_row_that_a_writer_moved_after_the_page_was_read_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _RacingGraph()
    producer = _world(monkeypatch, graph)

    def writer_completes(g: FakeRecordGraph) -> None:
        g.records["rec-1"]["indexingStatus"] = ProgressStatus.COMPLETED.value
        g.before_claim = None

    graph.before_claim = writer_completes
    assert await _sweep(graph, producer) == 0
    producer.send_event.assert_not_awaited()
    assert "republishCount" not in graph.records["rec-1"]


@pytest.mark.asyncio
async def test_a_row_that_a_writer_only_re_queued_after_the_page_was_read_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A re-queue sets the status back to QUEUED and stamps ``queuedAtTimestamp``; it leaves the back-off fields as the page read them."""
    graph = _RacingGraph()
    producer = _world(monkeypatch, graph)

    def writer_requeues(g: FakeRecordGraph) -> None:
        g.records["rec-1"]["queuedAtTimestamp"] = OLD_MS + 5
        g.before_claim = None

    graph.before_claim = writer_requeues
    assert await _sweep(graph, producer) == 0
    producer.send_event.assert_not_awaited()
    assert "republishCount" not in graph.records["rec-1"]


@pytest.mark.asyncio
async def test_an_unraced_sweep_still_sends_and_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _RacingGraph()
    producer = _world(monkeypatch, graph)
    assert await _sweep(graph, producer) == 1
    assert producer.send_event.await_count == 1
    assert graph.records["rec-1"]["republishCount"] == 1


@pytest.mark.asyncio
async def test_a_claim_that_fails_is_logged_without_the_drivers_text_and_the_record_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _RacingGraph()
    producer = _world(monkeypatch, graph)
    logger = MagicMock()

    async def failing(*_a: object, **_k: object) -> bool:
        raise RuntimeError("password=hunter2 at bolt://db")

    graph.update_node_fields_if_match = failing  # type: ignore[method-assign]

    async def run_coordination(coro) -> object:
        return await coro

    sent = await _republish_stranded_records(
        graph_provider=graph, logger=logger, producer=producer, run_coordination=run_coordination, concurrency_manager=None,
        page_size=50, org_id="org-1",
    )
    assert sent == 0
    producer.send_event.assert_not_awaited()
    assert "hunter2" not in str(logger.method_calls) and "hunter2" not in str(logger.mock_calls)
