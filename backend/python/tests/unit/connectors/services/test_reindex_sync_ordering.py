"""A reindex's connector writes commit only while no sync of the connector started since the reindex began.

The interleaving itself, on each graph store: tests/integration/graph_db/test_reindex_sync_ordering_real_backend.py.
"""
from __future__ import annotations

import contextlib
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import AppStatus
from app.connectors.core.base.connector.connector_service import connector_sync_lock
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    USER_LINK_MARK_TTL_MS,
    DataSourceEntitiesProcessor,
    ReindexSuperseded,
    unless_synced_since,
)
from app.connectors.core.sync.run_context import (
    held_permission_skips,
    withhold_from_reindex,
)
from app.connectors.core.sync.sync_runner import _run_sync_alone
from app.connectors.services.event_service import EventService
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

IDLE = {"status": AppStatus.IDLE.value, "lastSyncStartedAtTimestamp": 5, "lastSyncFinishedAtTimestamp": 6}
STAMP = {"lastSyncStartedAtTimestamp": 5, "lastSyncFinishedAtTimestamp": 6}


def _processor(unchanged: bool) -> tuple[DataSourceEntitiesProcessor, MagicMock, list]:
    tx = MagicMock(lock_app_if_unchanged=AsyncMock(return_value=unchanged), batch_update_nodes=AsyncMock(return_value=True))
    opened: list = []

    @contextlib.asynccontextmanager
    async def transaction(**options: object) -> AsyncIterator[MagicMock]:
        opened.append(options)
        yield tx

    processor = DataSourceEntitiesProcessor(MagicMock(), MagicMock(transaction=transaction), AsyncMock())
    return processor, tx, opened


async def _write(processor: DataSourceEntitiesProcessor) -> None:
    async with processor._sync_transaction():
        pass


async def test_a_write_commits_while_the_app_document_is_unchanged() -> None:
    processor, tx, opened = _processor(unchanged=True)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=IDLE)), "c1") as stamp:
        await _write(processor)
    tx.lock_app_if_unchanged.assert_awaited_once_with("c1", STAMP)
    assert opened == [{"explicit": True}] and not stamp.tripped


@pytest.mark.parametrize("app", [None, {**IDLE, "status": AppStatus.SYNCING.value}, {**IDLE, "status": AppStatus.FULL_SYNCING.value}])
async def test_a_sync_running_when_the_reindex_began_refuses_every_write(app: dict | None) -> None:
    processor, tx, _ = _processor(unchanged=True)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=app)), "c1") as stamp:
        with pytest.raises(ReindexSuperseded):
            await _write(processor)
    tx.lock_app_if_unchanged.assert_not_awaited()
    assert stamp.tripped


@pytest.mark.parametrize("sync_started_since", [False, True])
async def test_a_user_link_pass_in_progress_when_the_reindex_began_refuses_every_write(sync_started_since: bool) -> None:
    """The pass may run in another process, and a sync there may start (and end) after the pass did: its mark still counts."""
    now = get_epoch_timestamp_in_ms()
    in_progress = {**IDLE, "lastSyncStartedAtTimestamp": now + int(sync_started_since), "userLinkStartedAtTimestamp": now}
    processor, tx, _ = _processor(unchanged=True)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=in_progress)), "c9") as stamp:
        with pytest.raises(ReindexSuperseded):
            await _write(processor)
    tx.lock_app_if_unchanged.assert_not_awaited()
    assert stamp.tripped and stamp.expected is None


async def test_a_user_link_mark_older_than_its_ttl_is_not_a_pass_in_progress() -> None:
    """A running pass rewrites its mark; one that ended or crashed leaves it, and reindexes write again once it is that old."""
    stale = {**IDLE, "userLinkStartedAtTimestamp": get_epoch_timestamp_in_ms() - USER_LINK_MARK_TTL_MS}
    processor, tx, _ = _processor(unchanged=True)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=stale)), "c10") as stamp:
        await _write(processor)
    tx.lock_app_if_unchanged.assert_awaited_once_with("c10", STAMP)
    assert not stamp.tripped


async def test_a_sync_started_since_or_running_in_this_process_refuses_the_write() -> None:
    processor, _, _ = _processor(unchanged=False)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=IDLE)), "c2") as stamp:
        with pytest.raises(ReindexSuperseded):
            await _write(processor)
    assert stamp.tripped

    processor, _, _ = _processor(unchanged=True)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=IDLE)), "c3") as stamp:
        async with connector_sync_lock("c3"):
            with pytest.raises(ReindexSuperseded):
                await _write(processor)
    assert stamp.tripped


async def test_a_sync_this_process_started_and_ended_since_refuses_the_write_whatever_the_store_holds() -> None:
    """Its status writes may all have failed: the store still holds what the reindex read."""
    processor, _, _ = _processor(unchanged=True)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=IDLE)), "c6") as stamp:
        await _run_sync_alone(SimpleNamespace(run_sync=AsyncMock()), "c6")
        with pytest.raises(ReindexSuperseded):
            await _write(processor)
    assert stamp.tripped


async def test_a_failed_read_of_the_app_document_is_an_error_not_a_superseded_batch() -> None:
    async def get_document(*_: object, raise_on_error: bool = False) -> dict | None:
        if raise_on_error:
            raise RuntimeError("store unavailable")
        return None

    with pytest.raises(RuntimeError, match="store unavailable"):
        async with unless_synced_since(AsyncMock(get_document=get_document), "c7"):
            pass


async def test_a_path_rewrite_during_a_reindex_is_checked() -> None:
    processor, tx, _ = _processor(unchanged=False)
    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=IDLE)), "c8") as stamp:
        with pytest.raises(ReindexSuperseded):
            await processor.batch_update_nodes([{"_key": "f1", "path": "/b/x"}], "files")
    tx.lock_app_if_unchanged.assert_awaited_once_with("c8", STAMP)
    assert stamp.tripped


async def test_outside_a_reindex_writes_are_unchecked() -> None:
    processor, tx, opened = _processor(unchanged=False)
    await _write(processor)
    tx.lock_app_if_unchanged.assert_not_awaited()
    assert opened == [{}]


def _record(record_id: str) -> SimpleNamespace:
    return SimpleNamespace(id=record_id, is_placeholder=False, indexing_status="FAILED", record_type="FILE", mime_type="text/plain")


async def test_a_batch_a_sync_superseded_does_not_stop_the_reindex_and_the_next_one_writes() -> None:
    # The first batch begins while a sync runs; the second, after it ended, takes a stamp of its own.
    graph = AsyncMock(get_document=AsyncMock(side_effect=[{**IDLE, "status": AppStatus.SYNCING.value}, IDLE]))
    graph.get_records_by_status = AsyncMock(side_effect=[[_record(f"r{i}") for i in range(100)], [_record("r100")]])
    graph.get_typed_records_batch = AsyncMock(return_value={})
    processor, tx, _ = _processor(unchanged=True)
    written: list[int] = []

    async def reindex_records(records: list) -> None:
        await _write(processor)
        written.append(len(records))

    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    await EventService._reindex_batches(
        service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=processor),
        "drive", "c4", "o1", None, None, 0, None, ["FAILED"],
    )
    assert written == [1]
    tx.lock_app_if_unchanged.assert_awaited_once_with("c4", STAMP)


async def test_what_a_superseded_batch_left_unpublished_is_reindexed_as_stored() -> None:
    graph = AsyncMock(get_document=AsyncMock(return_value={**IDLE, "status": AppStatus.SYNCING.value}))
    graph.get_records_by_status = AsyncMock(return_value=[_record("r1"), _record("r2")])
    left = SimpleNamespace(id="r1", indexing_status="NOT_STARTED")
    graph.get_typed_records_batch = AsyncMock(return_value={"r1": left, "r2": SimpleNamespace(id="r2", indexing_status="QUEUED")})
    processor = MagicMock(reindex_existing_records=AsyncMock())
    written, _, _ = _processor(unchanged=True)

    async def reindex_records(records: list) -> None:
        await _write(written)  # refused: the connector stops before it publishes anything

    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    await EventService._reindex_batches(
        service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=processor),
        "drive", "c9", "o1", None, None, 0, None, ["FAILED"],
    )
    processor.reindex_existing_records.assert_awaited_once_with([left])


async def test_each_batch_runs_in_a_permission_skip_scope_of_its_own() -> None:
    graph = AsyncMock(get_document=AsyncMock(return_value=IDLE))
    graph.get_records_by_status = AsyncMock(side_effect=[[_record(f"r{i}") for i in range(100)], [_record("r100")]])
    scopes: list[set[str] | None] = []

    async def reindex_records(records: list) -> None:
        scopes.append(held_permission_skips())

    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    await EventService._reindex_batches(
        service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=_processor(unchanged=True)[0]),
        "drive", "c6", "o1", None, None, 0, None, ["FAILED"],
    )
    assert len(scopes) == 2 and None not in scopes and scopes[0] is not scopes[1]
    assert held_permission_skips() is None


async def test_a_failed_middle_batch_does_not_end_the_walk_and_the_run_still_fails() -> None:
    """Every connector: a batch whose ``reindex_records`` raises is reindexed as stored where the connector left it
    NOT_STARTED, the batches after it are still visited, and the run raises at the end."""
    from app.connectors.services.event_service import ReindexBatchesFailed

    batches = [[_record(f"a{i}") for i in range(100)], [_record(f"b{i}") for i in range(100)], [_record("c0")]]
    graph = AsyncMock(get_document=AsyncMock(return_value=IDLE))
    graph.get_records_by_status = AsyncMock(side_effect=batches)
    left = SimpleNamespace(id="b1", indexing_status="NOT_STARTED")
    graph.get_typed_records_batch = AsyncMock(return_value={"b0": SimpleNamespace(id="b0", indexing_status="QUEUED"), "b1": left})
    seen: list[str] = []
    cause = RuntimeError("source down")

    async def reindex_records(records: list) -> None:
        seen.append(records[0].id)
        if records[0].id == "b0":
            raise cause

    processor = MagicMock(reindex_existing_records=AsyncMock(return_value=["b1"]))
    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    with pytest.raises(ReindexBatchesFailed) as raised:
        await EventService._reindex_batches(
            service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=processor),
            "drive", "c5", "o1", None, None, 0, None, ["FAILED"],
        )
    assert seen == ["a0", "b0", "c0"]
    assert raised.value.failed_batches == 1 and raised.value.__cause__ is cause
    graph.get_typed_records_batch.assert_awaited_once_with([f"b{i}" for i in range(100)], raise_on_error=True)
    processor.reindex_existing_records.assert_awaited_once_with([left])


async def test_a_failed_batch_whose_requeue_also_fails_still_lets_the_walk_go_on() -> None:
    from app.connectors.services.event_service import ReindexBatchesFailed

    graph = AsyncMock(get_document=AsyncMock(return_value=IDLE))
    graph.get_records_by_status = AsyncMock(side_effect=[[_record(f"a{i}") for i in range(100)], [_record("b0")]])
    graph.get_typed_records_batch = AsyncMock(side_effect=ConnectionError("store down"))
    connector = SimpleNamespace(reindex_records=AsyncMock(side_effect=[RuntimeError("source down"), None]), data_entities_processor=MagicMock())
    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    with pytest.raises(ReindexBatchesFailed):
        await EventService._reindex_batches(service, connector, "drive", "c5", "o1", None, None, 0, None, ["FAILED"])
    assert connector.reindex_records.await_count == 2


async def test_a_superseded_batch_whose_requeue_fails_lets_the_walk_go_on_and_fails_the_run() -> None:
    from app.connectors.services.event_service import ReindexBatchesFailed

    graph = AsyncMock(get_document=AsyncMock(side_effect=[{**IDLE, "status": AppStatus.SYNCING.value}, IDLE]))
    graph.get_records_by_status = AsyncMock(side_effect=[[_record(f"a{i}") for i in range(100)], [_record("b0")]])
    cause = ConnectionError("store down")
    graph.get_typed_records_batch = AsyncMock(side_effect=cause)
    refused, _, _ = _processor(unchanged=True)
    seen: list[str] = []

    async def reindex_records(records: list) -> None:
        seen.append(records[0].id)
        if records[0].id == "a0":
            await _write(refused)

    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    with pytest.raises(ReindexBatchesFailed) as raised:
        await EventService._reindex_batches(
            service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=MagicMock()),
            "drive", "c5", "o1", None, None, 0, None, ["FAILED"],
        )
    assert seen == ["a0", "b0"]
    assert raised.value.failed_batches == 1 and raised.value.__cause__ is cause


def _stored(rows: dict) -> object:
    """``get_typed_records_batch`` over ``rows``: only the ids asked for."""
    async def read(ids: list[str], **_: object) -> dict:
        return {i: rows[i] for i in ids if i in rows}
    return read


@pytest.mark.parametrize("superseded", [False, True])
async def test_a_record_the_connector_withheld_is_not_requeued_by_the_batch_recovery(superseded: bool) -> None:
    """A record the connector left NOT_STARTED on purpose (GitHub: an issue that moved) stays unqueued this round,
    whether the batch failed or a sync superseded it."""
    app = {**IDLE, "status": AppStatus.SYNCING.value} if superseded else IDLE
    graph = AsyncMock(get_document=AsyncMock(return_value=app))
    graph.get_records_by_status = AsyncMock(return_value=[_record("moved"), _record("changed")])
    left = SimpleNamespace(id="changed", indexing_status="NOT_STARTED")
    moved = SimpleNamespace(id="moved", indexing_status="NOT_STARTED")
    graph.get_typed_records_batch = AsyncMock(side_effect=_stored({"changed": left, "moved": moved}))
    processor = MagicMock(reindex_existing_records=AsyncMock(return_value=["changed"]))
    refused, _, _ = _processor(unchanged=True)

    async def reindex_records(records: list) -> None:
        withhold_from_reindex("moved")
        if superseded:
            await _write(refused)
        raise RuntimeError("write failed")

    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    with contextlib.suppress(Exception):
        await EventService._reindex_batches(
            service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=processor),
            "github", "c7", "o1", None, None, 0, None, ["FAILED"],
        )
    processor.reindex_existing_records.assert_awaited_once_with([left])


async def test_a_withheld_record_a_sync_wrote_since_is_requeued_by_the_batch_recovery() -> None:
    """The connector withheld a record from the batch, then a sync wrote a newer version of it and its indexing event
    was lost: the batch's recovery hands that newer version on, as it does any other record a sync left NOT_STARTED."""
    graph = AsyncMock(get_document=AsyncMock(return_value={**IDLE, "status": AppStatus.SYNCING.value}))
    graph.get_records_by_status = AsyncMock(return_value=[SimpleNamespace(**vars(_record("moved")), version=3)])
    newer = SimpleNamespace(id="moved", indexing_status="NOT_STARTED", version=4)
    graph.get_typed_records_batch = AsyncMock(side_effect=_stored({"moved": newer}))
    processor = MagicMock(reindex_existing_records=AsyncMock(return_value=["moved"]))
    refused, _, _ = _processor(unchanged=True)

    async def reindex_records(records: list) -> None:
        withhold_from_reindex("moved")
        await _write(refused)

    service = SimpleNamespace(graph_provider=graph, logger=MagicMock())
    await EventService._reindex_batches(
        service, SimpleNamespace(reindex_records=reindex_records, data_entities_processor=processor),
        "github", "c7", "o1", None, None, 0, None, ["FAILED"],
    )
    processor.reindex_existing_records.assert_awaited_once_with([newer])


async def test_a_failed_batch_logs_how_many_recovery_events_reached_the_broker(caplog: pytest.LogCaptureFixture) -> None:
    from app.connectors.services import event_service

    graph = AsyncMock(get_document=AsyncMock(return_value=IDLE))
    graph.get_records_by_status = AsyncMock(return_value=[_record("r1")])
    graph.get_typed_records_batch = AsyncMock(return_value={"r1": SimpleNamespace(id="r1", indexing_status="NOT_STARTED")})
    processor = MagicMock(reindex_existing_records=AsyncMock(return_value=[]))  # the broker refused the event
    connector = SimpleNamespace(reindex_records=AsyncMock(side_effect=RuntimeError("source down")), data_entities_processor=processor)
    with caplog.at_level(logging.DEBUG), pytest.raises(event_service.ReindexBatchesFailed):
        await EventService._reindex_batches(
            SimpleNamespace(graph_provider=graph, logger=logging.getLogger("test.reindex_batch_failed")), connector,
            "drive", "c8", "o1", None, None, 0, None, ["FAILED"],
        )
    fields = failure_line(caplog.records, "reindex.batch_failed", "internal", logging.ERROR, "source down")
    assert fields["requeued"] == 0


@pytest.mark.parametrize("soft_delete", [False, True])
async def test_a_delete_during_a_reindex_rolls_back_once_a_sync_started_since(soft_delete: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sync may have moved the record back into scope: its delete is refused as the batch's writes are."""
    stored = {"_key": "r1", "connectorId": "c11", "orgId": "o1", "isDeleted": False}
    tx = MagicMock(
        lock_app_if_unchanged=AsyncMock(return_value=False),
        get_record_by_key=AsyncMock(return_value=stored),
        delete_single_record=AsyncMock(return_value={"success": True}),
        soft_delete_records=AsyncMock(return_value={"soft_deleted_records": ["r1"]}),
    )
    rolled_back: list[bool] = []

    @contextlib.asynccontextmanager
    async def transaction(**_: object) -> AsyncIterator[MagicMock]:
        try:
            yield tx
        except BaseException:
            rolled_back.append(True)
            raise
        rolled_back.append(False)

    processor = DataSourceEntitiesProcessor(MagicMock(), MagicMock(transaction=transaction), AsyncMock())
    processor.org_id = "o1"
    monkeypatch.setattr(
        "app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
        AsyncMock(return_value=soft_delete),
    )
    for name in ("_remember_deleted_code_files", "_reparent_orphans", "_publish_delete_events", "_publish_record_titles"):
        monkeypatch.setattr(processor, name, AsyncMock())
    monkeypatch.setattr(processor, "_collect_orphans", AsyncMock(return_value=[]))
    monkeypatch.setattr(processor, "_publish_with_commit", AsyncMock(return_value=True))
    monkeypatch.setattr(processor, "_finish_soft_delete", AsyncMock(return_value=[]))

    async with unless_synced_since(AsyncMock(get_document=AsyncMock(return_value=IDLE)), "c11") as stamp:
        with pytest.raises(ReindexSuperseded):
            await processor.on_record_deleted("r1")
    tx.lock_app_if_unchanged.assert_awaited_once_with("c11", STAMP)
    assert stamp.tripped and rolled_back[-1] is True
