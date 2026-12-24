"""Extended tests for GoogleGmailIndividualConnector to reach 90%+ coverage."""

import base64
import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.registry.filters import Filter, FilterCollection, SyncFilterKey
from app.connectors.sources.google.common.gmail_received_date_query import (
    build_gmail_received_date_threads_query,
)
from tests.support.log_capture import assert_text_free


def _make_logger():
    log = logging.getLogger("test_gmail_ind_ext")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.create_record_relation = AsyncMock()
    tx.get_records_by_parent = AsyncMock(return_value=[])
    tx.get_first_user_with_permission_to_node = AsyncMock(return_value=None)
    return tx


def _make_mock_data_store_provider(existing_record=None):
    tx = _make_mock_tx_store(existing_record)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


def _make_gmail_message(
    message_id="msg-1", thread_id="thread-1", subject="Test Subject",
    from_email="sender@example.com", to_emails="recipient@example.com",
    label_ids=None, internal_date="1704067200000", has_attachments=False,
):
    if label_ids is None:
        label_ids = ["INBOX"]
    headers = [
        {"name": "Subject", "value": subject},
        {"name": "From", "value": from_email},
        {"name": "To", "value": to_emails},
        {"name": "Message-ID", "value": f"<{message_id}@gmail.com>"},
    ]
    parts = []
    if has_attachments:
        parts.append({
            "partId": "1", "filename": "att.pdf",
            "mimeType": "application/pdf",
            "body": {"attachmentId": "att-1", "size": 1024},
        })
    return {
        "id": message_id, "threadId": thread_id, "labelIds": label_ids,
        "snippet": "snippet...", "internalDate": internal_date,
        "payload": {"headers": headers, "mimeType": "text/plain",
                    "body": {"data": ""}, "parts": parts},
    }


@pytest.fixture
def connector():
    with patch(
        "app.connectors.sources.google.gmail.individual.connector.GoogleClient"
    ), patch(
        "app.connectors.sources.google.gmail.individual.connector.SyncPoint"
    ) as MockSyncPoint:
        mock_sync_point = AsyncMock()
        mock_sync_point.read_sync_point = AsyncMock(return_value=None)
        mock_sync_point.update_sync_point = AsyncMock()
        MockSyncPoint.return_value = mock_sync_point

        from app.connectors.sources.google.gmail.individual.connector import (
            GoogleGmailIndividualConnector,
        )

        dep = AsyncMock()
        dep.org_id = "org-123"
        dep.on_new_records = AsyncMock()
        dep.on_new_app_users = AsyncMock()
        dep.on_new_record_groups = AsyncMock()
        dep.on_record_deleted = AsyncMock()
        dep.reindex_existing_records = AsyncMock()
        dep.get_record_by_external_id = AsyncMock(return_value=None)
        dep.get_records_by_parent = AsyncMock(return_value=[])

        conn = GoogleGmailIndividualConnector(
            logger=_make_logger(),
            data_entities_processor=dep,
            data_store_provider=_make_mock_data_store_provider(),
            config_service=AsyncMock(),
            connector_id="gmail-ind-1",
            scope="personal",
            created_by="test-user-id",
        )
        conn.sync_filters = FilterCollection()
        conn.indexing_filters = FilterCollection()
        conn.gmail_data_source = AsyncMock()
        conn.gmail_data_source.client = MagicMock()
        conn.gmail_client = MagicMock()
        conn.config = {"credentials": {"auth": {}}}
        yield conn


class TestParseHeaders:
    def test_extracts_relevant(self, connector):
        headers = [
            {"name": "Subject", "value": "Hi"},
            {"name": "From", "value": "alice@ex.com"},
            {"name": "To", "value": "bob@ex.com"},
            {"name": "X-Custom", "value": "ignored"},
        ]
        result = connector._parse_gmail_headers(headers)
        assert result["subject"] == "Hi"
        assert "x-custom" not in result

    def test_empty(self, connector):
        assert connector._parse_gmail_headers([]) == {}


class TestParseEmailList:
    def test_multiple(self, connector):
        assert len(connector._parse_email_list("a@e.com, b@e.com")) == 2

    def test_empty(self, connector):
        assert connector._parse_email_list("") == []


class TestExtractEmail:
    def test_plain(self, connector):
        assert connector._extract_email_from_header("a@b.com") == "a@b.com"

    def test_with_name(self, connector):
        assert connector._extract_email_from_header("Alice <a@b.com>") == "a@b.com"

    def test_empty(self, connector):
        assert connector._extract_email_from_header("") == ""

    def test_none(self, connector):
        assert connector._extract_email_from_header(None) == ""


class TestPassDateFilter:
    def test_no_filter(self, connector):
        assert (
            build_gmail_received_date_threads_query(
                connector.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
            )
            is None
        )

    def test_is_after_query_string(self, connector):
        date_filter = Filter.model_validate({
            "key": SyncFilterKey.RECEIVED_DATE.value,
            "value": {"start": 2000000000000, "end": None},
            "type": "datetime",
            "operator": "is_after",
        })
        connector.sync_filters = FilterCollection(filters=[date_filter])
        q = build_gmail_received_date_threads_query(
            connector.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
        )
        assert q == "after:2000000000"


class TestProcessMessage:
    async def test_new_message(self, connector):
        msg = _make_gmail_message()
        result = await connector._process_gmail_message("u@e.com", msg, "t1", None)
        assert result is not None
        assert result.is_new is True

    async def test_no_id(self, connector):
        result = await connector._process_gmail_message("u@e.com", {"payload": {}}, "t1", None)
        assert result is None

    async def test_sent_label(self, connector):
        msg = _make_gmail_message(label_ids=["SENT"])
        result = await connector._process_gmail_message("u@e.com", msg, "t1", None)
        assert "SENT" in result.record.external_record_group_id

    async def test_sender_gets_owner_permission(self, connector):
        msg = _make_gmail_message(from_email="user@e.com")
        result = await connector._process_gmail_message("user@e.com", msg, "t1", None)
        assert result.new_permissions == []


class TestExtractAttachments:
    def test_regular(self, connector):
        msg = _make_gmail_message(has_attachments=True)
        infos = connector._extract_attachment_infos(msg)
        assert len(infos) >= 1

    def test_no_parts(self, connector):
        msg = {"id": "m1", "payload": {"headers": [], "parts": []}}
        assert connector._extract_attachment_infos(msg) == []

    def test_drive_file_in_body(self, connector):
        html = 'https://drive.google.com/file/d/DRIVE123/view?usp=drive_web'
        encoded = base64.urlsafe_b64encode(html.encode()).decode()
        msg = {
            "id": "m1",
            "payload": {"headers": [], "mimeType": "text/html",
                        "body": {"data": encoded}, "parts": []},
        }
        infos = connector._extract_attachment_infos(msg)
        assert any(a.get("driveFileId") == "DRIVE123" for a in infos)


class TestProcessAttachment:
    async def test_regular(self, connector):
        info = {
            "attachmentId": "a1", "driveFileId": None, "stableAttachmentId": "m~1",
            "partId": "1", "filename": "f.pdf", "mimeType": "application/pdf",
            "size": 100, "isDriveFile": False,
        }
        result = await connector._process_gmail_attachment("u@e.com", "m", info, [], "u@e.com:OTHERS")
        assert result is not None

    async def test_no_stable_id(self, connector):
        info = {"attachmentId": "a", "stableAttachmentId": None, "isDriveFile": False}
        result = await connector._process_gmail_attachment("u@e.com", "m", info, [], "u@e.com:OTHERS")
        assert result is None


class TestExtractBody:
    def test_html(self, connector):
        payload = {"mimeType": "text/html", "body": {"data": "SEVMTE8="}}
        assert connector._extract_body_from_payload(payload) == "SEVMTE8="

    def test_parts_html_first(self, connector):
        payload = {
            "mimeType": "multipart/alternative", "body": {},
            "parts": [
                {"mimeType": "text/plain", "body": {"data": "p"}},
                {"mimeType": "text/html", "body": {"data": "h"}},
            ],
        }
        assert connector._extract_body_from_payload(payload) == "h"

    def test_empty(self, connector):
        assert connector._extract_body_from_payload({"mimeType": "text/html", "body": {}}) == ""


class TestNotImplementedMethods:
    def test_get_signed_url_raises(self, connector):
        with pytest.raises(NotImplementedError):
            connector.get_signed_url(MagicMock())

    def test_handle_webhook_raises(self, connector):
        with pytest.raises(NotImplementedError):
            connector.handle_webhook_notification({})

    async def test_get_filter_options_raises(self, connector):
        with pytest.raises(NotImplementedError):
            await connector.get_filter_options("key")


class TestCreateAppUser:
    async def test_creates_user(self, connector):
        connector.gmail_data_source.users_get_profile = AsyncMock(return_value={
            "emailAddress": "u@e.com", "messagesTotal": 100,
        })
        await connector._create_app_user({"emailAddress": "u@e.com"})
        connector.data_entities_processor.on_new_app_users.assert_called()


class TestCreatePersonalRecordGroup:
    async def test_creates_groups(self, connector):
        await connector._create_personal_record_group("u@e.com")
        assert connector.data_entities_processor.on_new_record_groups.call_count >= 1


class TestRunSync:
    async def test_sync_flow(self, connector):
        connector._get_fresh_datasource = AsyncMock()
        connector.gmail_data_source.users_get_profile = AsyncMock(
            return_value={"emailAddress": "user@test.com"}
        )
        connector._create_app_user = AsyncMock()
        connector._create_personal_record_group = AsyncMock()
        connector._sync_user_mailbox = AsyncMock()
        connector.register_authenticated_source_user = AsyncMock()
        with patch("app.connectors.sources.google.gmail.individual.connector.load_connector_filters",
                   new_callable=AsyncMock, return_value=(MagicMock(), MagicMock())):
            await connector.run_sync()
        connector._sync_user_mailbox.assert_awaited_once_with("user@test.com")
        connector.register_authenticated_source_user.assert_awaited_once_with("user@test.com", "user@test.com")

    async def test_sync_error(self, connector):
        connector._get_fresh_datasource = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connector.run_sync()


class TestRunIncrementalSync:
    async def test_delegates(self, connector):
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_called_once()


class TestCleanup:
    async def test_cleanup(self, connector):
        await connector.cleanup()
        assert connector.gmail_data_source is None


class TestReindexRecords:
    async def test_empty(self, connector):
        await connector.reindex_records([])

    async def test_no_datasource(self, connector):
        connector.gmail_data_source = None
        with pytest.raises(Exception):
            await connector.reindex_records([MagicMock()])


class TestCheckUpdated:
    async def test_no_external_id(self, connector):
        record = MagicMock()
        record.external_record_id = None
        record.id = "r1"
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    async def test_no_user_permission(self, connector):
        record = MagicMock()
        record.external_record_id = "ext-1"
        record.id = "r1"
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None


class TestCreateConnector:
    @patch("app.connectors.sources.google.gmail.individual.connector.SyncPoint")
    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_create(self, mock_gc, mock_sp):
        from app.connectors.sources.google.gmail.individual.connector import (
            GoogleGmailIndividualConnector,
        )
        mock_sp.return_value = AsyncMock()
        processor = MagicMock()
        processor.org_id = "org-1"
        processor.get_record_by_external_id = AsyncMock(return_value=None)
        processor.get_records_by_parent = AsyncMock(return_value=[])
        result = await GoogleGmailIndividualConnector.create_connector(
            logger=_make_logger(),
            data_store_provider=_make_mock_data_store_provider(),
            config_service=AsyncMock(),
            connector_id="test-conn-1",
            scope="personal",
            created_by="test-user-id",
            data_entities_processor=processor,
        )
        assert result is not None


# ===========================================================================
# A linked Drive file the mailbox owner cannot open
# ===========================================================================

# Text Google puts in its error: the file's title and owner, which a log line must not carry.
_PRIVATE = "Q3 salaries.xlsx owned by carol@ex.com"


def _drive_http_error(status: int, reason: str | None, details_reason: str | None = None) -> Exception:
    import json

    import httplib2
    from googleapiclient.errors import HttpError

    error: dict = {"code": status, "message": f"Access denied to {_PRIVATE}"}
    if reason is not None:
        error["errors"] = [{"reason": reason, "domain": "global"}]
    if details_reason is not None:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": details_reason}]
    return HttpError(httplib2.Response({"status": status}), json.dumps({"error": error}).encode(),
                     uri="https://www.googleapis.com/drive/v3/files/f")


_DRIVE_LINK = {
    "attachmentId": None,
    "driveFileId": "drive-123",
    "stableAttachmentId": "drive-123",
    "partId": "2",
    "filename": None,
    "mimeType": "application/vnd.google-apps.file",
    "size": 0,
    "isDriveFile": True,
}


class TestUnreadableDriveLink:
    @staticmethod
    def _drive_answering(mock_gc: MagicMock, *, error: Exception | None = None,
                         metadata: dict | None = None) -> MagicMock:
        mock_drive_client = MagicMock()
        mock_service = MagicMock()
        execute = mock_service.files.return_value.get.return_value.execute
        if error is not None:
            execute.side_effect = error
        else:
            execute.return_value = metadata
        mock_drive_client.get_client.return_value = mock_service
        mock_gc.build_from_services = AsyncMock(return_value=mock_drive_client)
        return mock_service

    @pytest.mark.parametrize("status,reason", [
        (404, "notFound"), (403, "insufficientFilePermissions"), (403, "appNotAuthorizedToFile"),
    ])
    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_file_the_owner_cannot_open_gets_no_record(
        self, mock_gc: MagicMock, connector: MagicMock, caplog: pytest.LogCaptureFixture, status: int, reason: str,
    ) -> None:
        self._drive_answering(mock_gc, error=_drive_http_error(status, reason))
        connector._get_existing_record = AsyncMock(return_value=None)
        with caplog.at_level(logging.DEBUG):
            result = await connector._process_gmail_attachment(
                "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS")
        assert result is None
        connector._get_existing_record.assert_not_awaited()
        assert any(f"HTTP {status}, {reason}" in r.getMessage() for r in caplog.records)
        assert_text_free(caplog.records, _PRIVATE)

    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_missing_drive_scope_gets_no_record(
        self, mock_gc: MagicMock, connector: MagicMock, caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._drive_answering(mock_gc, error=_drive_http_error(403, "insufficientPermissions"))
        connector._get_existing_record = AsyncMock(return_value=None)
        with caplog.at_level(logging.INFO):
            result = await connector._process_gmail_attachment(
                "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS")
        assert result is None
        assert any("HTTP 403, insufficientPermissions" in r.getMessage() for r in caplog.records)
        assert_text_free(caplog.records, _PRIVATE)

    @pytest.mark.parametrize("status,reason,details_reason", [
        (403, "forbidden", None),
        (403, "domainPolicy", None),
        (403, "sharingRateLimitExceeded", None),
        (403, "insufficientFilePermissions", "RESOURCE_EXHAUSTED"),
        (403, None, None),
    ])
    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_a_refusal_that_is_not_about_the_file_keeps_the_attachment(
        self, mock_gc: MagicMock, connector: MagicMock, status: int, reason: str | None, details_reason: str | None,
    ) -> None:
        # Only a 404, or a 403 whose every reason refuses this file, says the owner cannot open it. A quota, a
        # domain policy, a directory refusal or a 403 with no reason says nothing about the file, and a later
        # read would do no better: the link keeps its placeholder record.
        self._drive_answering(mock_gc, error=_drive_http_error(status, reason, details_reason))
        connector._get_existing_record = AsyncMock(return_value=None)
        result = await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS")
        assert result is not None

    @pytest.mark.parametrize("raised", [
        _drive_http_error(500, "backendError"),
        _drive_http_error(503, "backendError"),
        _drive_http_error(429, "rateLimitExceeded"),
        _drive_http_error(403, "rateLimitExceeded", "RESOURCE_EXHAUSTED"),
        _drive_http_error(403, "userRateLimitExceeded"),
        TimeoutError("timed out"),
    ])
    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_a_new_link_google_did_not_answer_for_is_read_again_not_stored(
        self, mock_gc: MagicMock, connector: MagicMock, caplog: pytest.LogCaptureFixture, raised: Exception,
    ) -> None:
        # A placeholder stored now would never be replaced: an unchanged mail is not read again. The link is left
        # out and named in read_again, so the sync reads the mail again next time and stores the real record.
        self._drive_answering(mock_gc, error=raised)
        connector._get_existing_record = AsyncMock(return_value=None)
        read_again: list[str] = []
        with caplog.at_level(logging.INFO):
            result = await connector._process_gmail_attachment(
                "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS", read_again)
        assert result is None
        assert read_again == ["drive-123"]
        assert_text_free(caplog.records, _PRIVATE)

    @pytest.mark.parametrize("raised", [
        _drive_http_error(503, "backendError"),
        _drive_http_error(429, "rateLimitExceeded"),
        _drive_http_error(403, "domainPolicy"),
        _drive_http_error(403, None),
    ])
    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_a_stored_record_is_left_as_it_is_when_google_does_not_describe_the_file(
        self, mock_gc: MagicMock, connector: MagicMock, caplog: pytest.LogCaptureFixture, raised: Exception,
    ) -> None:
        # The record was rewritten with the placeholder name, no size and a generic type, so a file that had been
        # indexed lost its name and its indexed content stayed under a record that could not be indexed again.
        self._drive_answering(mock_gc, error=raised)
        stored = MagicMock(id="rec-1", version=4, record_name="Q3 plan.pdf")
        connector._get_existing_record = AsyncMock(return_value=stored)
        connector.data_entities_processor.note_kept_records = MagicMock()
        read_again: list[str] = []
        with caplog.at_level(logging.INFO):
            result = await connector._process_gmail_attachment(
                "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS", read_again)
        assert result is None
        assert read_again == []
        assert any("kept as it is" in r.getMessage() for r in caplog.records)
        # A full resync unlinks what it did not write: the record it leaves as it is must not go.
        connector.data_entities_processor.note_kept_records.assert_called_once_with(connector.connector_id, ["rec-1"])
        assert_text_free(caplog.records, _PRIVATE)

    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_a_stored_placeholder_is_read_again_and_replaced_once_google_answers(
        self, mock_gc: MagicMock, connector: MagicMock,
    ) -> None:
        placeholder = MagicMock(id="rec-1", version=1, record_name="unnamed_attachment")
        connector._get_existing_record = AsyncMock(return_value=placeholder)
        connector.data_entities_processor.note_kept_records = MagicMock()
        self._drive_answering(mock_gc, error=_drive_http_error(503, "backendError"))
        read_again: list[str] = []
        assert await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS", read_again) is None
        assert read_again == ["drive-123"]
        self._drive_answering(mock_gc, metadata={"id": "drive-123", "name": "Q3 plan.pdf",
                                                 "mimeType": "application/pdf", "size": "41107"})
        repaired = await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS", [])
        assert repaired is not None and repaired.record.id == "rec-1"
        assert (repaired.record.record_name, repaired.record.mime_type, repaired.record.size_in_bytes) == (
            "Q3 plan.pdf", "application/pdf", 41107)

    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_a_message_with_a_link_google_did_not_answer_for_is_incomplete(
        self, mock_gc: MagicMock, connector: MagicMock,
    ) -> None:
        from types import SimpleNamespace

        from app.connectors.sources.google.common.gmail_mailbox_sync import (
            RecordsIncomplete,
        )

        mail = SimpleNamespace(external_record_id="msg-1", external_record_group_id="user@ex.com:INBOX")

        async def one_mail(*_args: object, **_kwargs: object):  # noqa: ANN202 - an async generator
            yield SimpleNamespace(record=mail, new_permissions=[])

        connector._process_gmail_message_generator = one_mail
        connector._extract_attachment_infos = MagicMock(return_value=[dict(_DRIVE_LINK)])
        connector._get_existing_record = AsyncMock(return_value=None)
        self._drive_answering(mock_gc, error=_drive_http_error(503, "backendError"))
        with pytest.raises(RecordsIncomplete) as incomplete:
            await connector._records_for_message("user@ex.com", {"id": "msg-1"}, "thread-1")
        assert incomplete.value.records == [(mail, [])]

    @patch("app.connectors.sources.google.gmail.individual.connector.GoogleClient")
    async def test_metadata_read_covers_shared_drives_and_is_retried(self, mock_gc: MagicMock,
                                                                    connector: MagicMock) -> None:
        from app.sources.client.google.google import GOOGLE_HTTP_NUM_RETRIES

        service = self._drive_answering(
            mock_gc, metadata={"name": "plan.pdf", "mimeType": "application/pdf", "size": "10"},
        )
        connector._get_existing_record = AsyncMock(return_value=None)
        result = await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS")
        assert result is not None
        assert result.record.record_name == "plan.pdf"
        # Without supportsAllDrives, Drive answers 404 for a file on a shared drive the owner can open.
        assert service.files.return_value.get.call_args.kwargs["supportsAllDrives"] is True
        service.files.return_value.get.return_value.execute.assert_called_once_with(num_retries=GOOGLE_HTTP_NUM_RETRIES)
