"""S3 .mdx mime type and synthesized folder dates, without re-indexing what is already stored."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import MimeTypes, ProgressStatus
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.s3.base_connector import get_mimetype_for_s3
from app.connectors.sources.s3.connector import S3Connector
from app.models.entities import FileRecord, Record
from tests.unit.connectors.core.test_data_source_entities_processor import (
    _make_ctx,
    _make_processor,
    _make_tx_store,
)

KEY = "KB/quickstart (2).mdx"
OBJ = {"Key": KEY, "ETag": '"abc"', "Size": 10}
MDX, BIN = MimeTypes.MDX.value, MimeTypes.BIN.value


@pytest.fixture()
def connector() -> S3Connector:
    processor = MagicMock()
    processor.on_new_records = AsyncMock()
    processor.get_record_by_external_id = AsyncMock(return_value=None)
    processor.get_record_by_external_revision_id = AsyncMock(return_value=None)
    with patch("app.connectors.sources.s3.connector.S3App"):
        s3 = S3Connector(
            logger=logging.getLogger("test.s3.mdx"), data_entities_processor=processor,
            data_store_provider=MagicMock(), config_service=AsyncMock(), connector_id="c1",
            scope="team", created_by="u1",
        )
    s3._create_s3_permissions = AsyncMock(return_value=[])
    return s3


def _as_stored(record: FileRecord, **changes: object) -> Record:
    """*record* as the graph gives it back to a lookup by external id."""
    return Record.from_arango_base_record(record.model_copy(update=changes).to_arango_base_record())


async def _synced_object(connector: S3Connector) -> FileRecord:
    record, _ = await connector._process_s3_object(OBJ, "b")
    return record


async def _synced_folder(connector: S3Connector) -> FileRecord:
    await connector._ensure_parent_folders_exist("b", ["KB"])
    return connector.data_entities_processor.on_new_records.await_args.args[0][0][0]


async def _save(record: FileRecord, stored: Record) -> tuple[list[str], FileRecord]:
    """Save *record* over *stored* with the real processor: the indexing events it sends, and the row it writes."""
    processor = _make_processor()
    tx_store = _make_tx_store()
    tx_store.get_record_by_external_id.return_value = stored
    processor.data_store_provider.transaction.return_value = _make_ctx(tx_store)
    await processor.on_new_records([(record.model_copy(), [])])
    events = [
        message["eventType"]
        for call in processor.messaging_producer.send_messages.await_args_list
        for _key, message in call.args[1]
    ]
    events += [call.args[1]["eventType"] for call in processor.messaging_producer.send_message.await_args_list]
    return events, tx_store.batch_upsert_records.await_args.args[0][0]


async def _first_sync_stored(connector: S3Connector, status: str) -> Record:
    """The .mdx record as synced before .mdx had a mime type."""
    record = await _synced_object(connector)
    stored = _as_stored(record, mime_type=BIN, indexing_status=status)
    connector.data_entities_processor.get_record_by_external_id.return_value = stored
    return stored


@pytest.mark.parametrize("key", [KEY, "README.MDX"])
def test_mdx_mime_type(key: str) -> None:
    assert get_mimetype_for_s3(key) == MDX


@pytest.mark.asyncio
async def test_new_mdx_object_is_text_mdx(connector: S3Connector) -> None:
    assert (await _synced_object(connector)).mime_type == MDX


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    ProgressStatus.COMPLETED.value, ProgressStatus.FAILED.value, ProgressStatus.AUTO_INDEX_OFF.value,
])
async def test_resync_of_an_unchanged_mdx_sends_no_indexing_event(connector: S3Connector, status: str) -> None:
    if status == ProgressStatus.AUTO_INDEX_OFF.value:
        connector.indexing_filters = MagicMock(is_enabled=MagicMock(return_value=False))  # manual indexing
    stored = await _first_sync_stored(connector, status)

    record = await _synced_object(connector)
    events, saved = await _save(record, stored)

    assert events == []
    assert (saved.mime_type, saved.indexing_status) == (BIN, status)


@pytest.mark.asyncio
async def test_the_new_mime_type_alone_would_reindex(connector: S3Connector) -> None:
    """Why an unchanged record keeps octet-stream."""
    stored = await _first_sync_stored(connector, ProgressStatus.COMPLETED.value)
    record = await _synced_object(connector)

    events, _ = await _save(record.model_copy(update={"mime_type": MDX}), stored)

    assert events == ["newRecord"]


@pytest.mark.asyncio
async def test_moved_mdx_is_not_reindexed(connector: S3Connector) -> None:
    record = await _synced_object(connector)
    old = _as_stored(record, external_record_id="b/old/quickstart (2).mdx", mime_type=BIN)
    connector.data_entities_processor.get_record_by_external_revision_id.return_value = old
    connector._still_in_bucket = AsyncMock(return_value=False)

    moved = await _synced_object(connector)

    assert moved.id == old.id
    assert not DataSourceEntitiesProcessor._content_changed(moved, old)


@pytest.mark.asyncio
async def test_changed_mdx_gets_the_new_mime_type(connector: S3Connector) -> None:
    record = await _synced_object(connector)
    connector.data_entities_processor.get_record_by_external_id.return_value = _as_stored(
        record, mime_type=BIN, external_revision_id="b/older",
    )
    assert (await _synced_object(connector)).mime_type == MDX


@pytest.mark.asyncio
async def test_resync_of_a_folder_keeps_its_dates_and_sends_no_event(connector: S3Connector) -> None:
    first = await _synced_folder(connector)
    stored = _as_stored(first, source_created_at=111, source_updated_at=222)
    connector.data_entities_processor.get_record_by_external_id.return_value = stored
    connector._ensured_folders.clear()  # the next run

    events, saved = await _save(await _synced_folder(connector), stored)

    assert events == []
    assert (saved.source_created_at, saved.source_updated_at) == (111, 222)


@pytest.mark.asyncio
async def test_new_folder_is_dated_now(connector: S3Connector) -> None:
    folder = await _synced_folder(connector)
    assert folder.source_created_at == folder.source_updated_at > 0


@pytest.mark.asyncio
async def test_a_folder_is_looked_up_once_per_run(connector: S3Connector) -> None:
    for _ in range(3):
        await connector._ensure_parent_folders_exist("b", ["KB", "KB/Asana"])

    lookups = connector.data_entities_processor.get_record_by_external_id.await_args_list
    assert [call.args[1] for call in lookups] == ["b/KB", "b/KB/Asana"]
