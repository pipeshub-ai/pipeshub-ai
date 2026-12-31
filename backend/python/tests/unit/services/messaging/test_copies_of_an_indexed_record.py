"""A record with many copies of its content: finishing the copies never costs the record its delivery.

The stores are in memory and slow; the consumers of the three brokers, the record handler's release, the reconciler and the
recovery sweep are the real ones. Times are 1/200 of the real ones: a delivery's tail of 300 s is 1.5 s here."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.indexing import duplicate_reconcile
from app.modules.indexing.duplicate_reconcile import (
    DuplicateReconciler,
    retry_pending_duplicate_reconciles,
)
from app.modules.pipeline import duplicates
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_DUE_AT_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    DUPLICATE_RECONCILE_PENDING_FIELD,
    DUPLICATE_RECONCILE_TOKEN_FIELD,
    next_reconcile_token,
)
from app.services.messaging import consumer_concurrency as concurrency
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.messaging.kafka.handlers import record as record_module
from tests.unit.services.messaging.test_indexing_end import (
    _capture,  # noqa: F401 - an autouse fixture
    _end,
    _pg,
    _run,
    _Tracker,
)
from tests.unit.services.messaging.test_indexing_message_binding import _value
from tests.unit.services.messaging.test_record_handler import _make_handler

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

SCALE = 200
SLOW_COPY_S = 2.7 / SCALE
VRID, ORG, MD5 = "vr1", "org_a", "md5-1"
BROKERS = pytest.mark.parametrize("broker", ["redis", "kafka", "postgres"])


class Graph:
    """The graph calls of a release, in memory: the fenced write and the promotion check what the stores check."""

    def __init__(self, indexed: int, waiting: int, *, copy_s: float = 0.0) -> None:
        self.copy_s = copy_s
        self.docs: dict[str, dict[str, Any]] = {
            "rec-1": {"_key": "rec-1", "orgId": ORG, "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED",
                      "virtualRecordId": VRID, "md5Checksum": MD5},
        }
        for n in range(indexed + waiting):
            is_waiting = n >= indexed
            self.docs[f"copy-{n:03}"] = {
                "_key": f"copy-{n:03}", "orgId": ORG, "md5Checksum": MD5, "indexingStatus": "QUEUED" if is_waiting else "COMPLETED",
                "virtualRecordId": None if is_waiting else VRID,
            }
        self.taxonomy: list[str] = []
        self.hang_on: str | None = None

    async def get_document(self, key: str, _collection: str, **_kw: object) -> dict | None:
        doc = self.docs.get(key)
        return dict(doc) if doc else None

    async def find_next_queued_duplicate(self, _record_id: str, **_kw: object) -> dict | None:
        return next((d for d in self.docs.values() if d["indexingStatus"] == "QUEUED"), None)

    async def update_queued_duplicates_status(
        self, record_id: str, status: str, vrid: str | None, *, promoted_ids: list[str], **_kw: object,
    ) -> int:
        ref = self.docs[record_id]
        waiting = [d for d in self.docs.values() if d["indexingStatus"] == "QUEUED" and d["orgId"] == ref["orgId"]]
        if waiting:
            ref.update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: next_reconcile_token(ref),
                        DUPLICATE_RECONCILE_DUE_AT_FIELD: int(time.time() * 1000) + DUPLICATE_RECONCILE_GRACE_MS})
        for doc in waiting:
            doc.update(indexingStatus=status, virtualRecordId=vrid)
            promoted_ids.append(doc["_key"])
        return len(waiting)

    async def get_records_by_virtual_record_id(self, vrid: str, **_kw: object) -> list[str]:
        return [k for k, d in self.docs.items() if d["virtualRecordId"] == vrid]

    async def copy_document_relationships(self, _source: str, target: str) -> bool:
        await asyncio.sleep(3600 if target == self.hang_on else self.copy_s)
        self.taxonomy.append(target)
        return True

    async def copy_named_entity_mentions(self, _source: str, _target: str) -> int:
        return 0

    async def update_node_fields_if_match(self, key: str, _collection: str, updates: dict, expected: dict) -> bool:
        doc = self.docs[key]
        if any(doc.get(f) != v for f, v in expected.items()):
            return False
        doc.update(updates)
        return True

    async def get_records_pending_duplicate_reconcile(self, due_before_ms: int, limit: int) -> list[dict]:
        return [dict(d) for d in self.docs.values() if d.get(DUPLICATE_RECONCILE_PENDING_FIELD)
                and (d.get(DUPLICATE_RECONCILE_DUE_AT_FIELD) or 0) < due_before_ms][:limit]


@pytest.fixture(autouse=True)
def _scaled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(concurrency, "POST_INDEXING_TAIL_TIMEOUT_S", concurrency.POST_INDEXING_TAIL_TIMEOUT_S / SCALE)
    monkeypatch.setattr(concurrency, "requeue_after_productive_cut", AsyncMock(return_value=None))
    for module in (record_module, duplicates, duplicate_reconcile):
        for name in ("RECONCILE_SLICE_S", "RECONCILE_INLINE_LIMIT_S", "RECONCILE_PASS_S", "COPY_LIMIT_S"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, getattr(module, name) / SCALE)
    monkeypatch.setattr(duplicate_reconcile, "_unfinished", {})
    monkeypatch.setattr(duplicates, "copy_is_of", AsyncMock(return_value=True))
    monkeypatch.setattr(duplicates, "notify_record_indexed", AsyncMock())
    monkeypatch.setattr(duplicates, "run_record_indexed_hook", AsyncMock())


def _release_of(graph: Graph) -> tuple[Any, AsyncMock]:
    handler = _make_handler()
    handler.logger = logging.getLogger("copies-test")
    handler._entities_owed = AsyncMock(return_value=False)
    handler.event_processor.graph_provider = graph
    handler.event_processor.sync_vector_membership = membership = AsyncMock()
    handler.event_processor.sink_orchestrator = MagicMock(sync_entities_for_duplicate=AsyncMock(return_value=True))
    return handler, membership


async def _deliver(broker: str, graph: Graph, *, attempt: int, tracker: _Tracker) -> tuple[AsyncMock, float]:
    """One delivery of the record's event through ``broker``'s consumer, whose work after INDEXING_COMPLETE is the release."""
    record_handler, membership = _release_of(graph)

    async def handler(_message: object) -> AsyncGenerator[PipelineEvent, None]:
        for event in (IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE):
            yield PipelineEvent(event=event, data=PipelineEventData(record_id="rec-1"))
        await record_handler._release_queued_copies("rec-1")

    started = time.monotonic()
    if broker == "postgres":
        from app.services.messaging.postgres.queue import Delivery

        await _pg(handler)._settle(Delivery(topic="record-events", message_id=7, attempts=attempt, value=_value(), key=None))
    else:
        await _run(broker, handler, retry_manager=tracker)
    return membership, time.monotonic() - started


async def _sweep(graph: Graph, *, later_ms: int = 2 * DUPLICATE_RECONCILE_GRACE_MS) -> int:
    handler, _ = _release_of(graph)
    return await retry_pending_duplicate_reconciles(
        graph_provider=graph, logger=handler.logger, page_size=10, now_ms=lambda: int(time.time() * 1000) + later_ms,
        reconciler=DuplicateReconciler(
            graph_provider=graph, sink=handler.event_processor.sink_orchestrator,
            sync_vector_membership=handler.event_processor.sync_vector_membership, logger=handler.logger,
        ),
    )


async def _sweep_to_the_end(graph: Graph) -> int:
    for passes in range(1, 60):
        # Each pass runs later than the one before: a slice is due again from then on.
        await _sweep(graph, later_ms=2 * DUPLICATE_RECONCILE_GRACE_MS + passes * 60_000)
        if not graph.docs["rec-1"][DUPLICATE_RECONCILE_PENDING_FIELD]:
            return passes
    raise AssertionError("the sweep never finished")


@BROKERS
async def test_a_record_with_500_waiting_copies_is_acknowledged_and_the_sweep_finishes_them(broker: str, caplog) -> None:
    graph = Graph(indexed=0, waiting=500, copy_s=SLOW_COPY_S)

    membership, took = await _deliver(broker, graph, attempt=1, tracker=_Tracker())

    assert _end(caplog).disposition == "ack"
    assert took < 60 / SCALE + 0.5  # the slot was free long before the 300 s limit
    membership.assert_awaited_once_with(VRID)  # every copy reads as indexed: search has to find each from now on
    assert {d["indexingStatus"] for d in graph.docs.values()} == {"COMPLETED"}
    done_inline = len(graph.taxonomy)
    assert 0 < done_inline < 500 and graph.docs["rec-1"][DUPLICATE_RECONCILE_PENDING_FIELD] is True

    await _sweep_to_the_end(graph)

    swept = graph.taxonomy[done_inline:]
    assert swept == sorted(k for k in graph.docs if k != "rec-1")  # every copy, each once: a pass goes on where the last one stopped


@BROKERS
async def test_a_promotion_looks_at_its_own_copies_not_at_all_the_others(broker: str, caplog) -> None:
    graph = Graph(indexed=500, waiting=2, copy_s=SLOW_COPY_S)

    await _deliver(broker, graph, attempt=1, tracker=_Tracker())

    assert _end(caplog).disposition == "ack"
    assert graph.taxonomy == ["copy-500", "copy-501"]
    assert graph.docs["rec-1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False


@BROKERS
async def test_a_store_call_that_hangs_does_not_fail_an_indexed_record(broker: str, caplog) -> None:
    graph = Graph(indexed=0, waiting=3)
    graph.hang_on = "copy-001"

    await _deliver(broker, graph, attempt=1, tracker=_Tracker())

    assert _end(caplog).disposition == "ack"
    assert graph.docs["rec-1"][DUPLICATE_RECONCILE_PENDING_FIELD] is True
    await _sweep(graph)
    await _sweep(graph, later_ms=3 * DUPLICATE_RECONCILE_GRACE_MS)
    assert "copy-002" in graph.taxonomy  # the copies after it are not held back
    assert graph.docs["rec-1"]["duplicateReconcileAttempts"] == 1  # and the walk is tried again later


async def test_a_delivery_that_died_after_the_promotion_is_finished_by_the_next(caplog) -> None:
    graph = Graph(indexed=40, waiting=0)
    graph.docs["rec-1"].update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})

    membership, _ = await _deliver("redis", graph, attempt=2, tracker=_Tracker())

    membership.assert_awaited_once_with(VRID)
    assert len(graph.taxonomy) == 40 and graph.docs["rec-1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False


async def test_a_promotion_beside_unfinished_work_does_not_clear_its_flag_for_its_own_copies_alone() -> None:
    graph = Graph(indexed=5, waiting=1)
    graph.docs["rec-1"].update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})
    handler, _ = _release_of(graph)
    await handler._release_queued_copies("rec-1")
    assert len(graph.taxonomy) == 6

    # The same when another worker armed the flag between this one's read and its promotion.
    graph = Graph(indexed=5, waiting=1)
    promote = graph.update_queued_duplicates_status

    async def armed_meanwhile(*args: Any, **kwargs: Any) -> int:
        graph.docs["rec-1"].update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})
        return await promote(*args, **kwargs)

    graph.update_queued_duplicates_status = armed_meanwhile  # type: ignore[method-assign]
    handler, _ = _release_of(graph)
    await handler._release_queued_copies("rec-1")
    assert len(graph.taxonomy) == 6


async def test_two_workers_at_once_leave_no_copy_out() -> None:
    graph = Graph(indexed=0, waiting=30, copy_s=SLOW_COPY_S)
    first, _ = _release_of(graph)
    second, _ = _release_of(graph)
    await asyncio.gather(first._release_queued_copies("rec-1"), second._release_queued_copies("rec-1"), _sweep(graph))
    if graph.docs["rec-1"][DUPLICATE_RECONCILE_PENDING_FIELD]:
        await _sweep_to_the_end(graph)
    assert set(graph.taxonomy) == set(graph.docs) - {"rec-1"}


async def test_a_promotion_during_the_sweep_starts_its_walk_again() -> None:
    graph = Graph(indexed=60, waiting=0, copy_s=SLOW_COPY_S)
    rec = graph.docs["rec-1"]
    rec.update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})
    await _sweep(graph)
    assert 0 < len(graph.taxonomy) < 60
    # A copy whose key lies before the point the walk has reached.
    graph.docs["a-copy"] = {**graph.docs["copy-000"], "_key": "a-copy"}
    rec[DUPLICATE_RECONCILE_TOKEN_FIELD] = 2

    await _sweep_to_the_end(graph)

    assert set(graph.taxonomy) == set(graph.docs) - {"rec-1"}


async def test_a_restart_between_two_slices_walks_from_the_first_copy_and_loses_none() -> None:
    graph = Graph(indexed=60, waiting=0, copy_s=SLOW_COPY_S)
    graph.docs["rec-1"].update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})
    await _sweep(graph)
    before = len(graph.taxonomy)
    duplicate_reconcile._unfinished.clear()

    await _sweep_to_the_end(graph)

    assert 0 < before < 60 and graph.taxonomy[before:] == sorted(k for k in graph.docs if k != "rec-1")


async def test_copies_deleted_or_of_another_organisation_get_nothing_and_hold_nothing_up() -> None:
    graph = Graph(indexed=60, waiting=0, copy_s=SLOW_COPY_S)
    graph.docs["copy-059"]["orgId"] = "org_b"
    graph.docs["rec-1"].update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})
    await _sweep(graph)
    stopped_at = graph.taxonomy[-1]
    del graph.docs[stopped_at]  # the very copy the walk goes on from
    del graph.docs["copy-058"]

    await _sweep_to_the_end(graph)

    assert "copy-059" not in graph.taxonomy and "copy-058" not in graph.taxonomy
    assert set(graph.taxonomy) == (set(graph.docs) | {stopped_at}) - {"rec-1", "copy-059"}
    assert graph.docs["rec-1"].get("duplicateReconcileAttempts") == 0


async def test_a_record_with_many_copies_does_not_keep_the_others_waiting() -> None:
    graph = Graph(indexed=500, waiting=0, copy_s=SLOW_COPY_S)
    graph.docs["rec-1"].update({DUPLICATE_RECONCILE_PENDING_FIELD: True, DUPLICATE_RECONCILE_TOKEN_FIELD: 1})
    graph.docs["rec-2"] = {**graph.docs["rec-1"], "_key": "rec-2", "virtualRecordId": "vr2"}
    graph.docs["copy-of-2"] = {**graph.docs["copy-000"], "_key": "copy-of-2", "virtualRecordId": "vr2"}
    started = time.monotonic()
    await _sweep(graph)
    assert time.monotonic() - started < 2 * 60 / SCALE + 0.5
    assert "copy-of-2" in graph.taxonomy and graph.docs["rec-2"][DUPLICATE_RECONCILE_PENDING_FIELD] is False


async def test_the_indexed_hooks_of_many_copies_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    told: list[str] = []

    async def hook(_graph: object, _org: str, copy_id: str, _vrid: str) -> None:
        told.append(copy_id)
        await asyncio.sleep(0.02)

    monkeypatch.setattr(duplicates, "run_record_indexed_hook", hook)
    ids = [f"c{n}" for n in range(24)]
    await duplicates._run_indexed_hooks(MagicMock(), ORG, ids, VRID)
    assert told == ids
    told.clear()
    with patch.object(duplicates, "HOOKS_LIMIT_S", 0.03):
        await duplicates._run_indexed_hooks(MagicMock(), ORG, ids, VRID)  # does not raise
    assert 0 < len(told) < 24
