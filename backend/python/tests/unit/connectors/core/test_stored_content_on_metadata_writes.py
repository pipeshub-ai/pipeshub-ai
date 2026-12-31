"""A record that was read back and saved later does not undo what was stored in between."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.models.entities import FileRecord

_DOCUMENT, _NEW_DOCUMENT = "507f1f77bcf86cd799439011", "507f1f77bcf86cd799439012"
_STORED = {
    "_key": "r1", "orgId": "o1", "recordName": "a.txt", "recordType": "FILE", "externalRecordId": "e1",
    "version": 1, "origin": "UPLOAD", "connectorName": "KB", "connectorId": "c1", "createdAtTimestamp": 1,
    "updatedAtTimestamp": 1, "storageDocumentId": _DOCUMENT, "sizeInBytes": 3, "md5Checksum": "old",
    "externalRevisionId": "1",
}
_REPLACED = _STORED | {
    "storageDocumentId": _NEW_DOCUMENT, "sizeInBytes": 9, "md5Checksum": None, "externalRevisionId": "2",
}
_CONTENT = ("storage_document_id", "size_in_bytes", "md5_hash", "external_revision_id")


def _read(**changed: object) -> FileRecord:
    return FileRecord.from_arango_record({"isFile": True}, _STORED | changed)


def _content(record: FileRecord) -> tuple:
    return tuple(getattr(record, name) for name in _CONTENT)


@pytest.mark.parametrize("checksum", [None, "new"], ids=["replaced", "replaced-and-indexed"])
def test_what_nobody_changed_is_taken_from_the_row(checksum: str | None) -> None:
    record = _read()

    record.keep_content_stored_since(_REPLACED | {"md5Checksum": checksum})

    assert _content(record) == (_NEW_DOCUMENT, 9, checksum, "2")


def test_what_the_caller_changed_is_written() -> None:
    record = _read()
    record.md5_hash, record.size_in_bytes, record.external_revision_id = "mine", 5, "3"
    record.storage_document_id = _NEW_DOCUMENT

    record.keep_content_stored_since(_STORED)

    assert _content(record) == (_NEW_DOCUMENT, 5, "mine", "3")


def test_replaced_content_gets_no_checksum_even_one_stored_since_the_read() -> None:
    record = _read(md5Checksum=None)
    record.content_replaced()

    record.keep_content_stored_since(_STORED | {"md5Checksum": "of-the-old-bytes"})

    assert record.md5_hash is None


def test_a_replace_keeps_its_own_size_even_one_equal_to_the_size_it_read() -> None:
    record = _read()
    record.content_replaced()
    record.external_revision_id, record.size_in_bytes = "3", 3

    record.keep_content_stored_since(_REPLACED)

    assert _content(record) == (_DOCUMENT, 3, None, "3")


def test_a_caller_that_changes_only_the_revision_keeps_the_stored_checksum() -> None:
    record = _read()
    record.external_revision_id = "3"

    record.keep_content_stored_since(_STORED)

    assert (record.md5_hash, record.external_revision_id) == ("old", "3")


def test_a_save_that_is_tried_again_reads_the_row_again_and_keeps_what_the_caller_changed() -> None:
    record = _read()
    record.external_revision_id = "3"
    record.keep_content_stored_since(_STORED)

    record.keep_content_stored_since(_REPLACED)

    assert _content(record) == (_NEW_DOCUMENT, 9, None, "3")


def test_a_file_whose_size_is_only_on_its_file_document_keeps_it() -> None:
    stored = _STORED | {"sizeInBytes": None}
    record = FileRecord.from_arango_record({"isFile": True, "sizeInBytes": 3}, stored)

    record.keep_content_stored_since(stored)

    assert record.size_in_bytes == 3


def test_a_record_that_was_never_read_is_written_as_it_is() -> None:
    record = _read().model_copy(update={"read_content": None})

    record.keep_content_stored_since(_REPLACED)

    assert _content(record) == (_DOCUMENT, 3, "old", "1")


def _store(rows: list[dict], *, tracked: bool = False) -> tuple[GraphTransactionStore, AsyncMock]:
    """``tracked``: with the structure bookkeeping on, whose guard refuses a provider write from a store method
    that is not classified. Off, the provider sees only the calls of the save itself."""
    provider = AsyncMock()
    # The query filters the org in the database: the double answers only the rows of the org it is asked for.
    provider.get_records_by_record_ids.side_effect = lambda ids, org_id, *_a, **_kw: [
        row for row in rows if row["_key"] in ids and row["orgId"] == org_id
    ]
    with patch.object(graph_data_store, "scope_fields_enabled", return_value=tracked), \
            patch.object(graph_data_store, "graph_serves_scope_fields", return_value=tracked):
        return GraphTransactionStore(provider, "tx"), provider


@pytest.mark.asyncio
@pytest.mark.parametrize("save", ["batch_upsert_records", "upsert_record_under_parent"])
@pytest.mark.parametrize("tracked", [False, True])
async def test_both_saves_of_the_store_read_the_row_in_their_transaction(save: str, tracked: bool) -> None:
    store, provider = _store([_REPLACED], tracked=tracked)
    record = _read()

    await (store.batch_upsert_records([record]) if save == "batch_upsert_records"
           else store.upsert_record_under_parent(record, None))

    assert _content(record) == (_NEW_DOCUMENT, 9, None, "2")
    assert provider.lock_records.await_args.kwargs["transaction"] == "tx"
    assert {c.kwargs["transaction"] for c in provider.get_records_by_record_ids.await_args_list} == {"tx"}


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 500])
async def test_a_batch_costs_the_same_store_calls_whatever_its_size(count: int) -> None:
    store, provider = _store([_REPLACED | {"_key": f"r{i}"} for i in range(count)])
    records = [_read(_key=f"r{i}") for i in range(count)]

    await store.batch_upsert_records(records)

    assert [name for name, _, _ in provider.method_calls] == \
        ["get_records_by_record_ids", "lock_records", "get_records_by_record_ids", "batch_upsert_records"]
    assert {r.size_in_bytes for r in records} == {9}


@pytest.mark.asyncio
async def test_records_built_fresh_cost_nothing_more() -> None:
    store, provider = _store([])

    await store.batch_upsert_records([_read().model_copy(update={"read_content": None})])

    assert [name for name, _, _ in provider.method_calls] == ["batch_upsert_records"]


@pytest.mark.asyncio
async def test_the_row_of_another_org_is_not_taken() -> None:
    store, provider = _store([_REPLACED | {"orgId": "o2"}])
    record = _read()

    await store.batch_upsert_records([record])

    assert _content(record) == (_DOCUMENT, 3, "old", "1")
    assert [c.args[1] for c in provider.get_records_by_record_ids.await_args_list] == ["o1"]
    provider.lock_records.assert_not_awaited()
