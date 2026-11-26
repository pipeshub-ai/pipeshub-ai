"""A record an indexing filter change now leaves out loses its index on the next sync (E27, ISET-01)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.unit.connectors.core.test_data_processor import (
    _make_processor,
    _make_record,
    _make_tx_store,
)

CHANGED_AT = 2_000
MANUAL = {"enable_manual_sync": {"operator": "is", "value": True, "type": "boolean"}}


def _setup(*, stored_status=ProgressStatus.COMPLETED.value, stored_vrid="v1", indexed_at=1_000,
           stamp=CHANGED_AT, dry_run=False, indexing_values=None, acked=True) -> tuple:
    proc = _make_processor()
    order: list[str] = []
    tx_store = _make_tx_store()
    existing = _make_record(version=1)
    existing.id = "existing-id"
    existing.external_revision_id = "rev-1"
    existing.indexing_status = stored_status
    existing.virtual_record_id = stored_vrid
    tx_store.get_record_by_external_id.return_value = existing
    tx_store.publish_with_commit = AsyncMock(return_value=False)
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=tx_store)

    async def _exit(*_a: object) -> bool:
        order.append("commit")
        return False

    ctx.__aexit__ = AsyncMock(side_effect=_exit)
    proc.data_store_provider.transaction.return_value = ctx

    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"_key": "conn-1", "indexingFiltersChangedAt": stamp} if stamp else {"_key": "conn-1"})
    graph.get_nodes_by_field_in = AsyncMock(return_value=[
        {"connectorId": "conn-1", "externalRecordId": "ext-1", "lastIndexTimestamp": indexed_at},
    ])
    proc.data_store_provider.graph_provider = graph

    async def get_config(key: str, *a: object, **kw: object) -> dict:
        if key == PLATFORM_SETTINGS_KEY:
            return {"dataRetention": {"indexingOffDeindex": {"dryRun": dry_run}}}
        return {"filters": {"indexing": {"values": indexing_values or {}}}}

    proc.config_service.get_config = AsyncMock(side_effect=get_config)

    async def send(topic: str, messages: list) -> list[bool]:
        order.append("publish")
        return [acked] * len(messages)

    proc.messaging_producer.send_messages = AsyncMock(side_effect=send)
    record = _make_record()
    record.external_revision_id = "rev-1"
    record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
    return proc, record, graph, order


def _deindex_events(proc: MagicMock) -> list[dict]:
    return [
        event for call in proc.messaging_producer.send_messages.await_args_list
        for _, event in call.args[1] if event["eventType"] == "deindexRecord"
    ]


@pytest.mark.asyncio
async def test_auto_index_off_after_filter_change_deindexes_completed() -> None:
    proc, record, _, order = _setup()

    await proc.on_new_records([(record, [])])

    assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
    [event] = _deindex_events(proc)
    assert event["payload"] == {"orgId": "org-1", "connectorId": "conn-1", "recordId": "existing-id", "virtualRecordId": "v1"}
    # The handler detaches the virtual record id; the save never writes one.
    assert "virtualRecordId" not in record.to_arango_base_record()
    assert order.index("commit") < order.index("publish")


@pytest.mark.asyncio
async def test_manual_mode_keeps_index() -> None:
    proc, record, _, _ = _setup(indexing_values=MANUAL)

    await proc.on_new_records([(record, [])])

    assert record.indexing_status == ProgressStatus.COMPLETED.value
    assert _deindex_events(proc) == []


@pytest.mark.asyncio
async def test_record_indexed_after_change_keeps_index() -> None:
    proc, record, _, _ = _setup(indexed_at=CHANGED_AT + 1)

    await proc.on_new_records([(record, [])])

    assert record.indexing_status == ProgressStatus.COMPLETED.value
    assert _deindex_events(proc) == []


@pytest.mark.asyncio
async def test_no_change_stamp_keeps_today_behaviour() -> None:
    proc, record, graph, _ = _setup(stamp=None)

    await proc.on_new_records([(record, [])])

    assert record.indexing_status == ProgressStatus.COMPLETED.value
    assert _deindex_events(proc) == []
    graph.get_nodes_by_field_in.assert_not_awaited()


@pytest.mark.asyncio
async def test_dry_run_publishes_nothing() -> None:
    proc, record, _, _ = _setup(dry_run=True)

    await proc.on_new_records([(record, [])])

    assert record.indexing_status == ProgressStatus.COMPLETED.value
    assert _deindex_events(proc) == []
    proc.logger.info.assert_any_call("deindex records=%d dry_run=%s", 1, True)


@pytest.mark.asyncio
async def test_publish_failure_is_retried_by_the_next_sync() -> None:
    """A lost event leaves the record AUTO_INDEX_OFF with its virtual record id, which the next sync sends again."""
    proc, record, _, _ = _setup(acked=False)
    await proc.on_new_records([(record, [])])
    assert len(_deindex_events(proc)) == 1
    proc.logger.warning.assert_called()

    proc, record, _, _ = _setup(stored_status=ProgressStatus.AUTO_INDEX_OFF.value)
    await proc.on_new_records([(record, [])])
    assert len(_deindex_events(proc)) == 1

    # Once the handler detached the id there is nothing left to send.
    proc, record, _, _ = _setup(stored_status=ProgressStatus.AUTO_INDEX_OFF.value, stored_vrid=None)
    await proc.on_new_records([(record, [])])
    assert _deindex_events(proc) == []
