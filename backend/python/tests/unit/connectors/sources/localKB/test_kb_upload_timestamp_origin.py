"""An upload records what set its source timestamps: the upload time or the file's own."""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from neo4j.exceptions import TransientError

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    SavedIndexing,
)
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.sources.localKB.upload_grant import GrantedDocument
from app.models.entities import FileRecord, Record

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

UPLOADED = 1792090099000  # 2026-10-15 18:48:19 UTC
FILE_MTIME = 1741000000000  # 2025-03-03 11:06:40 UTC
# Node received the new version ten minutes before its storage upload ended.
RECEIVED = UPLOADED - 600_000


def _upload_dicts(source_ms: int) -> tuple[dict, dict]:
    record = {
        "_key": "rec-1",
        "orgId": "org-1",
        "recordName": "notes.txt",
        "externalRecordId": "doc-1",
        "recordType": "FILE",
        "origin": "UPLOAD",
        "connectorId": "kb-1",
        "createdAtTimestamp": UPLOADED,
        "updatedAtTimestamp": UPLOADED,
        "sourceCreatedAtTimestamp": source_ms,
        "sourceLastModifiedTimestamp": source_ms,
        "version": 1,
    }
    return record, {"_key": "rec-1", "orgId": "org-1", "name": "notes.txt", "isFile": True}


@pytest.fixture(autouse=True)
def _server_clock() -> Iterator[None]:
    """The record is dated by the server, at the moment of the upload."""
    with patch("app.connectors.sources.localKB.handlers.kb_service.get_epoch_timestamp_in_ms", return_value=UPLOADED):
        yield


class TestUploadStamp:
    def test_a_file_sent_without_its_own_time_is_dated_by_the_upload(self, service) -> None:
        record, file_record = _upload_dicts(UPLOADED - 25)
        built = service._build_kb_file_record(
            "kb-1", record, file_record, None, "", org_id="org-1", granted_documents={"rec-1": GrantedDocument("doc-1", "text/plain", "txt")}
        )
        assert built.source_timestamp_origin == "upload"
        assert built.to_arango_base_record()["sourceTimestampOrigin"] == "upload"

    def test_a_file_sent_with_its_last_modified_time_is_dated_by_the_file(self, service) -> None:
        record, file_record = _upload_dicts(FILE_MTIME)
        built = service._build_kb_file_record(
            "kb-1", record, file_record, None, "", org_id="org-1", granted_documents={"rec-1": GrantedDocument("doc-1", "text/plain", "txt")}
        )
        assert built.source_timestamp_origin == "file"

    def test_a_slow_storage_upload_is_judged_by_nodes_clock(self, service) -> None:
        record, file_record = _upload_dicts(RECEIVED - 5)
        record["createdAtTimestamp"] = RECEIVED
        built = service._build_kb_file_record(
            "kb-1", record, file_record, None, "", org_id="org-1", granted_documents={"rec-1": GrantedDocument("doc-1", "text/plain", "txt")}
        )
        assert built.source_timestamp_origin == "upload"
        assert built.created_at == UPLOADED


class TestNewVersionStamp:
    @staticmethod
    def _editable(service) -> MagicMock:
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb-1"})
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "notes"})
        stored = MagicMock()
        stored.source_timestamp_origin = "file"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=stored)
        return stored

    @pytest.mark.asyncio
    async def test_a_new_version_without_a_file_time_is_dated_by_the_upload(self, service) -> None:
        stored = self._editable(service)
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.get_epoch_timestamp_in_ms",
            return_value=UPLOADED,
        ):
            result = await service.update_record("user1", "rec-1", {}, file_metadata={"lastModified": UPLOADED - 900})
        assert result["success"] is True
        assert stored.source_updated_at == UPLOADED - 900
        assert stored.source_timestamp_origin == "upload"

    @pytest.mark.asyncio
    async def test_a_new_version_with_its_file_time_is_dated_by_the_file(self, service) -> None:
        stored = self._editable(service)
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.get_epoch_timestamp_in_ms",
            return_value=UPLOADED,
        ):
            await service.update_record("user1", "rec-1", {}, file_metadata={"lastModified": FILE_MTIME})
        assert stored.source_timestamp_origin == "file"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("last_modified", "origin"),
        [(RECEIVED - 5, "upload"), (FILE_MTIME, "file")],
        ids=["node-fallback", "file-time"],
    )
    async def test_a_slow_storage_upload_is_judged_by_nodes_clock(
        self, service, last_modified: int, origin: str,
    ) -> None:
        stored = self._editable(service)
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.get_epoch_timestamp_in_ms",
            return_value=UPLOADED,
        ):
            await service.update_record(
                "user1", "rec-1", {}, file_metadata={"lastModified": last_modified, "receivedAt": RECEIVED},
            )
        assert stored.source_timestamp_origin == origin

    @pytest.mark.asyncio
    async def test_a_rename_leaves_it_alone(self, service) -> None:
        stored = self._editable(service)
        await service.update_record("user1", "rec-1", {"recordName": "renamed"})
        assert stored.source_timestamp_origin == "file"


class TestNewVersionOfAContentDatedUpload:
    @pytest.mark.asyncio
    async def test_its_dates_go_back_to_what_uploads_gave_it(self, service) -> None:
        stored = TestNewVersionStamp._editable(service)
        stored.source_timestamp_origin = "content"
        stored.source_created_at = 1739232000000
        stored.created_at = UPLOADED - 86_400_000
        service.graph_provider.get_document = AsyncMock(return_value={
            "sourceTimestampOrigin": "content", "uploadSourceCreatedAtTimestamp": UPLOADED - 86_400_100,
        })
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.get_epoch_timestamp_in_ms",
            return_value=UPLOADED,
        ):
            await service.update_record("user1", "rec-1", {}, file_metadata={"lastModified": UPLOADED - 900})
        # The new version's content is dated again once it is indexed.
        assert stored.source_created_at == UPLOADED - 86_400_100
        assert stored.source_updated_at == UPLOADED - 900
        assert stored.source_timestamp_origin == "upload"


class TestNewVersionSize:
    """A replaced file's record states the new file's size, as an upload's does."""

    @pytest.mark.asyncio
    async def test_a_new_version_takes_the_size_of_the_new_file(self, service, mock_processor) -> None:
        stored = TestNewVersionStamp._editable(service)
        stored.size_in_bytes = 4200
        await service.update_record("user1", "rec-1", {}, file_metadata={"lastModified": UPLOADED, "size": 4272})
        assert stored.size_in_bytes == 4272
        mock_processor.on_record_content_update.assert_awaited_once_with(stored)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("size", [None, "4272", -1, True], ids=["missing", "text", "negative", "bool"])
    async def test_a_size_that_is_not_a_byte_count_leaves_the_stored_one(self, service, size: object) -> None:
        stored = TestNewVersionStamp._editable(service)
        stored.size_in_bytes = 4200
        metadata = {"lastModified": UPLOADED} if size is None else {"lastModified": UPLOADED, "size": size}
        await service.update_record("user1", "rec-1", {}, file_metadata=metadata)
        assert stored.size_in_bytes == 4200

    @pytest.mark.asyncio
    async def test_a_rename_leaves_the_size_alone(self, service) -> None:
        stored = TestNewVersionStamp._editable(service)
        stored.size_in_bytes = 4200
        await service.update_record("user1", "rec-1", {"recordName": "renamed"})
        assert stored.size_in_bytes == 4200


class TestNewVersionWaitsForIndexing:
    """A replaced file is put back in line by its own save, so a lost event is found and sent again."""

    @staticmethod
    async def _handed_over(service, status: str, digest: object = None) -> MagicMock:
        stored = TestNewVersionStamp._editable(service)
        stored.indexing_status = status
        await service.update_record("user1", "rec-1", {}, file_metadata={"lastModified": UPLOADED, "sha256Hash": digest})
        return stored

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["COMPLETED", "FAILED", "EMPTY", "FILE_TYPE_NOT_SUPPORTED", "QUEUED", "IN_PROGRESS", "AUTO_INDEX_OFF"])
    async def test_the_status_it_was_read_with_is_never_saved_back(self, service, status: str) -> None:
        stored = await self._handed_over(service, status)
        assert (stored.indexing_status, stored.strand_republish) == ("NOT_STARTED", True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("digest", "revision"),
        [("A" * 64, "a" * 16), (None, ""), ("", ""), ("a" * 16, ""), ("a" * 63, ""), ("g" * 64, ""), (7, "")],
    )
    async def test_the_save_gets_the_revision_of_the_new_bytes(self, service, digest: object, revision: str) -> None:
        assert (await self._handed_over(service, "COMPLETED", digest))._replacing_content_rev == revision


class TestTheStatusAReplacedFileKeeps:
    @staticmethod
    def _saved(status: str, held: str | None, new: str | None) -> tuple[SavedIndexing, FileRecord]:
        doc, file_doc = _upload_dicts(UPLOADED)
        doc |= {"connectorName": "KB", "indexingStatus": status, "externalRevisionId": "1", "mimeType": "text/plain"}
        if held is not None:
            doc["contentRev"] = held
        record = FileRecord.from_arango_record(file_doc, doc)
        record.external_revision_id, record.indexing_status, record._replacing_content_rev = "2", "NOT_STARTED", new
        return DataSourceEntitiesProcessor._saved_indexing(record, Record.from_arango_base_record(doc), reindex_restored=False), record

    @pytest.mark.parametrize(
        ("status", "held", "new", "kept"),
        [
            ("COMPLETED", "a", "a", True),
            ("COMPLETED", "a", "b", False),
            ("COMPLETED", None, "", False),
            ("COMPLETED", "", "", False),
            ("COMPLETED", "a", None, False),
            ("AUTO_INDEX_OFF", "a", "b", True),
            ("AUTO_INDEX_OFF", None, "", True),
            ("AUTO_INDEX_OFF", "a", None, False),
            ("COMPLETED", None, "a", False),
            ("FAILED", "a", "a", False),
            ("EMPTY", "a", "a", False),
            ("IN_PROGRESS", "a", "a", False),
            ("NOT_STARTED", "a", "a", False),
        ],
    )
    def test_one_held_back_or_indexed_from_these_bytes(self, status: str, held: str | None, new: str | None, *, kept: bool) -> None:
        saved, _ = self._saved(status, held, new)
        assert (saved.keeps, saved.status) == ((True, status) if kept else (False, "NOT_STARTED"))

    @pytest.mark.parametrize(
        ("status", "left"),
        [
            ("COMPLETED", {"indexingStatus", "md5Checksum", "parsingStatus", "extractionStatus", "processingStartedAt", "reason", "isVLMOcrProcessed"}),
            ("AUTO_INDEX_OFF", {"indexingStatus"}),
            ("FAILED", set()),
        ],
    )
    def test_what_is_kept_is_left_out_of_the_write(self, status: str, left: set[str]) -> None:
        _, record = self._saved(status, "a", "a")
        everything = record.to_arango_base_record()
        doc, _file_doc = _upload_dicts(UPLOADED)
        stored = Record.from_arango_base_record({**doc, "connectorName": "KB", "indexingStatus": status, "contentRev": "a"})
        record._left_as_stored = DataSourceEntitiesProcessor._left_by_a_replaced_file(record, stored)
        assert set(everything) - set(record.to_arango_base_record()) == left


class _Stop(Exception):
    pass


class TestASaveOfAReplacedFileThatIsRunAgain:
    """Every attempt gets the same object. The store double raises a deadlock after the first attempt's write."""

    @staticmethod
    async def _written(rows: list[tuple[str, str] | None], new: str) -> list[dict]:
        doc, file_doc = _upload_dicts(UPLOADED)
        doc |= {"connectorName": "KB", "externalRevisionId": "1", "mimeType": "text/plain"}
        read = [
            Record.from_arango_base_record({**doc, "indexingStatus": row[0], "contentRev": row[1]}) if row else None for row in rows
        ]
        record = FileRecord.from_arango_record(file_doc, {**doc, "indexingStatus": "COMPLETED"})
        record.external_revision_id, record.indexing_status, record._replacing_content_rev = "2", "NOT_STARTED", new
        written: list[dict] = []

        async def upsert(records: list[Record], **_kwargs: object) -> None:
            written.append(records[0].to_arango_base_record())
            if len(written) == len(rows):
                raise _Stop
            raise TransientError("Neo.TransientError.Transaction.DeadlockDetected: deadlock detected")

        store = AsyncMock()
        store.get_record_by_external_id.side_effect = lambda *_args, **_kwargs: read[len(written)]
        store.get_record_by_key.return_value = None
        store.batch_upsert_records.side_effect = upsert
        processor = DataSourceEntitiesProcessor(logging.getLogger("test"), MagicMock(), AsyncMock())
        processor.org_id = doc["orgId"]

        @contextlib.asynccontextmanager
        async def transaction(**_kwargs: object) -> AsyncIterator[AsyncMock]:
            yield store

        with (
            patch.object(processor, "_sync_transaction", transaction),
            patch.object(processor, "limit_if_licence_lapsed", AsyncMock()),
            patch.object(graph_data_store, "_retry_delay", lambda _attempt: 0),
            pytest.raises(_Stop),
        ):
            await processor.on_record_content_update(record)
        return written

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first", "new"), [(("COMPLETED", "a"), "a"), (("AUTO_INDEX_OFF", "a"), "b")], ids=["same-bytes", "held-back"],
    )
    @pytest.mark.parametrize(
        "then", [("QUEUED", "a"), ("IN_PROGRESS", "c"), ("FAILED", "c"), ("COMPLETED", "c"), None], ids=str,
    )
    async def test_it_decides_from_the_row_of_the_second_attempt(self, first: tuple, new: str, then: tuple | None) -> None:
        one, two = await self._written([first, then], new)
        assert "indexingStatus" not in one
        assert (two.get("indexingStatus"), two.get("md5Checksum", "left out")) == ("NOT_STARTED", None)

    @pytest.mark.asyncio
    async def test_what_the_second_attempt_keeps_is_left_out(self) -> None:
        one, two = await self._written([("IN_PROGRESS", "a"), ("COMPLETED", "a")], "a")
        assert one["indexingStatus"] == "NOT_STARTED"
        assert not {"indexingStatus", "md5Checksum", "reason", "extractionStatus", "queuedAtTimestamp", "indexingAttempts"} & set(two)
