"""Extended tests for GoogleGmailTeamConnector (reaching 90%+ coverage).

Covers: init, run_sync, _sync_users, _sync_user_groups, _process_group,
_fetch_group_members, _sync_record_groups, _run_sync_with_yield,
_run_full_sync, _run_sync_with_history_id, _fetch_history_changes,
_merge_history_changes, _process_history_changes, _delete_message_and_attachments,
_find_previous_message_in_thread, _process_users_in_batches, _create_user_gmail_client,
_create_owner_permission, test_connection_and_access, get_signed_url,
_extract_body_from_payload, stream_record, run_incremental_sync, reindex_records,
_check_and_fetch_updated_record, _check_and_fetch_updated_mail_record,
_check_and_fetch_updated_file_record, get_filter_options, cleanup, create_connector,
_process_gmail_message, _extract_attachment_infos, _process_gmail_message_generator,
_process_gmail_attachment, _process_gmail_attachment_generator, _stream_mail_record,
_stream_attachment_record, _stream_from_drive, _convert_to_pdf.
"""

import base64
import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.connectors.core.base.connector.connector_service import ConnectorInitError

from app.connectors.core.registry.filters import Filter, FilterCollection, SyncFilterKey
from app.connectors.sources.google.common.gmail_received_date_query import (
    build_gmail_received_date_threads_query,
)
from app.models.entities import (
    AppUser,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from tests.support.log_capture import assert_text_free
from tests.unit.connectors.sources.microsoft.source_accounts_stub import stub_source_accounts


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_logger():
    log = logging.getLogger("test_gmail_team_ext")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.create_record_relation = AsyncMock()
    tx.get_records_by_parent = AsyncMock(return_value=[])
    tx.get_first_user_with_permission_to_node = AsyncMock(return_value=None)
    tx.get_user_by_user_id = AsyncMock(return_value=None)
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
    message_id="msg-1",
    thread_id="thread-1",
    subject="Test Subject",
    from_email="sender@example.com",
    to_emails="recipient@example.com",
    cc_emails="",
    bcc_emails="",
    label_ids=None,
    internal_date="1704067200000",
    has_attachments=False,
    has_drive_attachment=False,
    body_html=None,
):
    if label_ids is None:
        label_ids = ["INBOX"]

    headers = [
        {"name": "Subject", "value": subject},
        {"name": "From", "value": from_email},
        {"name": "To", "value": to_emails},
        {"name": "Message-ID", "value": f"<{message_id}@gmail.com>"},
    ]
    if cc_emails:
        headers.append({"name": "Cc", "value": cc_emails})
    if bcc_emails:
        headers.append({"name": "Bcc", "value": bcc_emails})

    parts = []
    if has_attachments:
        parts.append({
            "partId": "1",
            "filename": "file.xlsx",
            "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "body": {"attachmentId": "att-1", "size": 10000},
        })
    if has_drive_attachment:
        parts.append({
            "partId": "2",
            "filename": "large.zip",
            "mimeType": "application/zip",
            "body": {"driveFileId": "drive-file-1", "size": 50000000},
        })

    body_data = ""
    if body_html:
        body_data = base64.urlsafe_b64encode(body_html.encode()).decode()

    return {
        "id": message_id,
        "threadId": thread_id,
        "labelIds": label_ids,
        "snippet": "snippet...",
        "internalDate": internal_date,
        "payload": {
            "headers": headers,
            "mimeType": "text/plain",
            "body": {"data": body_data},
            "parts": parts,
        },
    }


def _make_app_user(email="user@example.com", user_id="guser-1", full_name="User"):
    return AppUser(
        app_name="GMAIL WORKSPACE",
        connector_id="gmail-team-1",
        source_user_id=user_id,
        email=email,
        full_name=full_name,
        is_active=True,
    )


@pytest.fixture
def connector():
    """Create a GoogleGmailTeamConnector with fully mocked deps."""
    with patch(
        "app.connectors.sources.google.gmail.team.connector.GoogleClient"
    ) as MockGoogleClient, patch(
        "app.connectors.sources.google.gmail.team.connector.SyncPoint"
    ) as MockSyncPoint:
        mock_sync_point = AsyncMock()
        mock_sync_point.read_sync_point = AsyncMock(return_value=None)
        mock_sync_point.update_sync_point = AsyncMock()
        MockSyncPoint.return_value = mock_sync_point

        from app.connectors.sources.google.gmail.team.connector import (
            GoogleGmailTeamConnector,
        )

        logger = _make_logger()
        dep = AsyncMock()
        dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed
        dep.org_id = "org-123"
        dep.on_new_records = AsyncMock()
        dep.on_new_app_users = AsyncMock()
        dep.on_new_record_groups = AsyncMock()
        dep.on_new_user_groups = AsyncMock()
        dep.on_record_deleted = AsyncMock()
        dep.on_record_metadata_update = AsyncMock()
        dep.on_record_content_update = AsyncMock()
        dep.get_all_active_users = AsyncMock(return_value=[])
        dep.reindex_existing_records = AsyncMock()
        dep.get_users_with_permission_to_node = AsyncMock(return_value=[])
        dep.get_record_by_external_id = AsyncMock(return_value=None)

        ds_provider = _make_mock_data_store_provider()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com"},
            "credentials": {},
        })

        conn = GoogleGmailTeamConnector(
            logger=logger,
            data_entities_processor=dep,
            data_store_provider=ds_provider,
            config_service=config_service,
            connector_id="gmail-team-1",
            scope="personal",
            created_by="test-user-id",
        )
        stub_source_accounts(conn)
        conn.sync_filters = FilterCollection()
        conn.indexing_filters = FilterCollection()
        conn.admin_client = MagicMock()
        conn.gmail_client = MagicMock()
        conn.admin_data_source = AsyncMock()
        conn.gmail_data_source = AsyncMock()
        async def execute(operation):
            return operation()
        conn.gmail_data_source.execute = AsyncMock(side_effect=execute)
        conn.gmail_data_source.client = MagicMock()
        conn.config = {"credentials": {"auth": {}}}
        conn._MockGoogleClient = MockGoogleClient
        yield conn


# ===========================================================================
# init
# ===========================================================================

class TestGmailTeamInit:
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_init_success(self, mock_gc, connector):
        mock_client = MagicMock()
        mock_client.get_client.return_value = MagicMock()
        mock_gc.build_from_services = AsyncMock(return_value=mock_client)

        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com", "someKey": "val"},
        })
        result = await connector.init()
        assert result is True

    async def test_init_no_config(self, connector):
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector.init()
        assert result is False

    async def test_init_no_auth(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={"auth": {}})
        with pytest.raises(ConnectorInitError, match="Service account credentials not found"):
            await connector.init()

    async def test_init_no_admin_email(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"someKey": "someValue"},
        })
        with pytest.raises(ConnectorInitError, match="Admin email not found"):
            await connector.init()

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_init_admin_client_failure(self, mock_gc, connector):
        mock_gc.build_from_services = AsyncMock(side_effect=Exception("Admin fail"))
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com", "k": "v"},
        })
        with pytest.raises(Exception):
            await connector.init()

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_init_gmail_client_failure(self, mock_gc, connector):
        call_count = 0

        async def _side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                mock_client = MagicMock()
                mock_client.get_client.return_value = MagicMock()
                return mock_client
            raise Exception("Gmail fail")

        mock_gc.build_from_services = AsyncMock(side_effect=_side_effect)
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com", "k": "v"},
        })
        with pytest.raises(Exception):
            await connector.init()


# ===========================================================================
# build_gmail_received_date_threads_query
# ===========================================================================

class TestPassDateFilter:
    def test_no_filter_empty_query(self, connector):
        assert (
            build_gmail_received_date_threads_query(
                connector.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
            )
            is None
        )

    def test_is_between_from_sync_filters(self, connector):
        date_filter = Filter.model_validate({
            "key": SyncFilterKey.RECEIVED_DATE.value,
            "value": {"start": 1000, "end": 2000},
            "type": "datetime",
            "operator": "is_between",
        })
        connector.sync_filters = FilterCollection(filters=[date_filter])
        q = build_gmail_received_date_threads_query(
            connector.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
        )
        assert q == "after:1 before:2"

    def test_is_after_from_sync_filters(self, connector):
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

    def test_is_before_from_sync_filters(self, connector):
        date_filter = Filter.model_validate({
            "key": SyncFilterKey.RECEIVED_DATE.value,
            "value": {"start": None, "end": 1000000000000},
            "type": "datetime",
            "operator": "is_before",
        })
        connector.sync_filters = FilterCollection(filters=[date_filter])
        q = build_gmail_received_date_threads_query(
            connector.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
        )
        assert q == "before:1000000000"


# ===========================================================================
# _process_gmail_message
# ===========================================================================

class TestProcessGmailMessage:
    async def test_process_new_message(self, connector):
        msg = _make_gmail_message()
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None
        assert result.is_new is True
        assert result.record.record_type == RecordType.MAIL

    async def test_process_message_no_id(self, connector):
        msg = {"payload": {}}
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is None

    async def test_process_message_sent_label(self, connector):
        msg = _make_gmail_message(label_ids=["SENT", "INBOX"])
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None
        assert "SENT" in result.record.external_record_group_id

    async def test_process_message_others_label(self, connector):
        msg = _make_gmail_message(label_ids=["CATEGORY_PROMOTIONS"])
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None
        assert "OTHERS" in result.record.external_record_group_id

    async def test_sent_message_inherits_instead_of_owner_grant(self, connector):
        msg = _make_gmail_message(from_email="user@example.com")
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None
        assert result.new_permissions == []
        assert result.record.inherit_permissions is True

    async def test_received_message_inherits_instead_of_read_grant(self, connector):
        msg = _make_gmail_message(from_email="other@example.com")
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result.new_permissions == []
        assert result.record.inherit_permissions is True

    async def test_process_message_with_invalid_internal_date(self, connector):
        msg = _make_gmail_message(internal_date="invalid")
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None
        assert result.record.source_created_at is not None

    async def test_process_message_no_internal_date(self, connector):
        msg = _make_gmail_message()
        msg["internalDate"] = None
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None

    async def test_existing_record_metadata_change(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.version = 1
        existing.external_record_group_id = "user@example.com:INBOX"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )

        msg = _make_gmail_message(label_ids=["SENT"])
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is not None
        assert result.is_new is False
        assert result.metadata_changed is True

    async def test_process_message_exception(self, connector):
        connector._parse_gmail_headers = MagicMock(side_effect=Exception("boom"))
        msg = _make_gmail_message()
        result = await connector._process_gmail_message("user@example.com", msg, "thread-1", None)
        assert result is None


# ===========================================================================
# _extract_attachment_infos
# ===========================================================================

class TestExtractAttachmentInfos:
    def test_regular_attachment(self, connector):
        msg = _make_gmail_message(has_attachments=True)
        infos = connector._extract_attachment_infos(msg)
        assert len(infos) >= 1
        assert infos[0]["filename"] == "file.xlsx"
        assert infos[0]["isDriveFile"] is False

    def test_drive_attachment(self, connector):
        msg = _make_gmail_message(has_drive_attachment=True)
        infos = connector._extract_attachment_infos(msg, "user@example.com", google_user_id="g-1")
        drive_infos = [att for att in infos if att["isDriveFile"] is True]
        assert len(drive_infos) == 1
        assert drive_infos[0]["stableAttachmentId"].startswith("gdrive:g-1:")

    def test_drive_file_in_body_content(self, connector):
        html = '<a href="https://drive.google.com/file/d/ABCDEF123/view?usp=drive_web">link</a>'
        msg = _make_gmail_message(body_html=html)
        # The body has text/plain as mimeType, need text/html for extraction
        msg["payload"]["mimeType"] = "text/html"
        msg["payload"]["body"]["data"] = base64.urlsafe_b64encode(html.encode()).decode()
        infos = connector._extract_attachment_infos(msg, "user@example.com", google_user_id="g-1")
        assert any(
            att.get("driveFileId") == "ABCDEF123"
            and att["stableAttachmentId"] == "gdrive:g-1:ABCDEF123"
            for att in infos
        )

    def test_no_parts(self, connector):
        msg = {"id": "msg-1", "payload": {"headers": [], "parts": []}}
        infos = connector._extract_attachment_infos(msg)
        assert infos == []

    def test_nested_parts(self, connector):
        msg = {
            "id": "msg-1",
            "payload": {
                "headers": [],
                "parts": [
                    {
                        "partId": "0",
                        "mimeType": "multipart/alternative",
                        "body": {},
                        "parts": [
                            {
                                "partId": "0.1",
                                "filename": "nested.pdf",
                                "mimeType": "application/pdf",
                                "body": {"attachmentId": "nested-att-1", "size": 500},
                            }
                        ],
                    }
                ],
            },
        }
        infos = connector._extract_attachment_infos(msg)
        assert any(att["filename"] == "nested.pdf" for att in infos)


# ===========================================================================
# _process_gmail_attachment
# ===========================================================================

class TestProcessGmailAttachment:
    async def test_regular_attachment(self, connector):
        info = {
            "attachmentId": "att-1",
            "driveFileId": None,
            "stableAttachmentId": "msg-1~1",
            "partId": "1",
            "filename": "report.pdf",
            "mimeType": "application/pdf",
            "size": 1024,
            "isDriveFile": False,
        }
        perms = [Permission(email="user@ex.com", type=PermissionType.OWNER, entity_type=EntityType.USER)]
        result = await connector._process_gmail_attachment("user@ex.com", "msg-1", info, perms, "user@ex.com:OTHERS")
        assert result is not None
        assert result.record.record_type == RecordType.FILE
        assert result.record.extension == "pdf"

    async def test_no_stable_id_returns_none(self, connector):
        info = {"attachmentId": "att-1", "stableAttachmentId": None, "isDriveFile": False}
        result = await connector._process_gmail_attachment("user@ex.com", "msg-1", info, [], "user@ex.com:OTHERS")
        assert result is None

    async def test_no_attachment_id_non_drive_returns_none(self, connector):
        info = {"attachmentId": None, "stableAttachmentId": "stable-1", "isDriveFile": False}
        result = await connector._process_gmail_attachment("user@ex.com", "msg-1", info, [], "user@ex.com:OTHERS")
        assert result is None

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_drive_attachment_metadata_fetch(self, mock_gc, connector):
        mock_drive_client = MagicMock()
        mock_service = MagicMock()
        mock_service.files.return_value.get.return_value.execute.return_value = {
            "name": "fetched.pdf", "mimeType": "application/pdf", "size": "2048"
        }
        mock_drive_client.get_client.return_value = mock_service
        mock_gc.build_from_services = AsyncMock(return_value=mock_drive_client)

        info = {
            "attachmentId": None,
            "driveFileId": "drive-123",
            "stableAttachmentId": "drive-123",
            "partId": "2",
            "filename": None,
            "mimeType": "application/octet-stream",
            "size": 0,
            "isDriveFile": True,
        }
        result = await connector._process_gmail_attachment("user@ex.com", "msg-1", info, [], "user@ex.com:OTHERS")
        assert result is not None

    async def test_attachment_exception(self, connector):
        connector._get_existing_record = AsyncMock(side_effect=Exception("boom"))
        info = {"attachmentId": "a", "stableAttachmentId": "s", "isDriveFile": False}
        result = await connector._process_gmail_attachment("user@ex.com", "msg-1", info, [], "user@ex.com:OTHERS")
        assert result is None


# ===========================================================================
# _process_gmail_message_generator / _process_gmail_attachment_generator
# ===========================================================================

class TestMessageGenerator:
    async def test_yields_records(self, connector):
        msgs = [_make_gmail_message(message_id="m1"), _make_gmail_message(message_id="m2")]
        results = []
        async for update in connector._process_gmail_message_generator(msgs, "user@ex.com", "t1"):
            results.append(update)
        assert len(results) == 2

    async def test_skips_errors(self, connector):
        connector._process_gmail_message = AsyncMock(side_effect=Exception("fail"))
        msgs = [_make_gmail_message()]
        results = []
        async for update in connector._process_gmail_message_generator(msgs, "u@ex.com", "t1"):
            results.append(update)
        assert len(results) == 0


class TestAttachmentGenerator:
    async def test_yields_attachments(self, connector):
        info = {
            "attachmentId": "a1", "driveFileId": None, "stableAttachmentId": "m~1",
            "partId": "1", "filename": "f.pdf", "mimeType": "application/pdf",
            "size": 100, "isDriveFile": False,
        }
        perms = [Permission(email="u@ex.com", type=PermissionType.READ, entity_type=EntityType.USER)]
        results = []
        async for update in connector._process_gmail_attachment_generator("u@ex.com", "m", [info], perms, "u@ex.com:OTHERS"):
            results.append(update)
        assert len(results) == 1

    async def test_skips_errors(self, connector):
        connector._process_gmail_attachment = AsyncMock(side_effect=Exception("fail"))
        results = []
        async for update in connector._process_gmail_attachment_generator("u@ex.com", "m", [{"x": 1}], [], "u@ex.com:OTHERS"):
            results.append(update)
        assert len(results) == 0


# ===========================================================================
# _merge_history_changes
# ===========================================================================

# ===========================================================================
# _create_owner_permission
# ===========================================================================

class TestCreateOwnerPermission:
    def test_creates_owner(self, connector):
        perm = connector._create_owner_permission("user@example.com")
        assert perm.email == "user@example.com"
        assert perm.type == PermissionType.OWNER
        assert perm.entity_type == EntityType.USER


# ===========================================================================
# test_connection_and_access
# ===========================================================================

class TestConnectionAndAccess:
    async def test_all_initialized(self, connector):
        result = await connector.test_connection_and_access()
        assert result is True

    async def test_no_gmail_data_source(self, connector):
        connector.gmail_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    async def test_no_admin_data_source(self, connector):
        connector.admin_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    async def test_no_clients(self, connector):
        connector.gmail_client = None
        connector.admin_client = None
        result = await connector.test_connection_and_access()
        assert result is False


# ===========================================================================
# get_signed_url / get_filter_options / handle_webhook_notification
# ===========================================================================

class TestNotImplementedMethods:
    def test_get_signed_url_raises(self, connector):
        with pytest.raises(NotImplementedError):
            connector.get_signed_url(MagicMock())

    async def test_get_filter_options_raises(self, connector):
        with pytest.raises(NotImplementedError):
            await connector.get_filter_options("key")

    def test_handle_webhook_raises(self, connector):
        with pytest.raises(NotImplementedError):
            connector.handle_webhook_notification({})


# ===========================================================================
# _extract_body_from_payload
# ===========================================================================

class TestExtractBodyFromPayload:
    def test_html_body(self, connector):
        payload = {"mimeType": "text/html", "body": {"data": "SEVMTE8="}}
        result = connector._extract_body_from_payload(payload)
        assert result == "SEVMTE8="

    def test_plain_body(self, connector):
        payload = {"mimeType": "text/plain", "body": {"data": "dGVzdA=="}}
        result = connector._extract_body_from_payload(payload)
        assert result == "dGVzdA=="

    def test_parts_html_preferred(self, connector):
        payload = {
            "mimeType": "multipart/alternative",
            "body": {},
            "parts": [
                {"mimeType": "text/plain", "body": {"data": "plain"}},
                {"mimeType": "text/html", "body": {"data": "html"}},
            ],
        }
        result = connector._extract_body_from_payload(payload)
        assert result == "html"

    def test_parts_fallback_to_plain(self, connector):
        payload = {
            "mimeType": "multipart/alternative",
            "body": {},
            "parts": [
                {"mimeType": "text/plain", "body": {"data": "plain"}},
                {"mimeType": "image/png", "body": {}},
            ],
        }
        result = connector._extract_body_from_payload(payload)
        assert result == "plain"

    def test_empty_payload(self, connector):
        assert connector._extract_body_from_payload({"mimeType": "text/html", "body": {}}) == ""


# ===========================================================================
# _sync_users
# ===========================================================================

class TestSyncUsers:
    async def test_sync_users_success(self, connector):
        user_data = {
            "users": [
                {
                    "id": "u1",
                    "primaryEmail": "alice@example.com",
                    "name": {"fullName": "Alice"},
                    "suspended": False,
                    "creationTime": "2024-01-01T00:00:00.000Z",
                }
            ]
        }
        connector.admin_data_source.users_list = AsyncMock(return_value=user_data)
        await connector._sync_users()
        assert len(connector.synced_users) == 1
        connector.data_entities_processor.on_new_app_users.assert_called_once()

    async def test_sync_users_no_admin_ds(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await connector._sync_users()

    async def test_sync_users_no_users_found(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": []})
        await connector._sync_users()
        assert connector.synced_users == []

    async def test_sync_users_skips_no_email(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [{"id": "u1", "name": {"fullName": "No Email"}}]
        })
        await connector._sync_users()
        assert connector.synced_users == []

    async def test_sync_users_pagination(self, connector):
        page1 = {
            "users": [{"id": "u1", "primaryEmail": "a@e.com", "name": {"fullName": "A"}}],
            "nextPageToken": "page2",
        }
        page2 = {
            "users": [{"id": "u2", "primaryEmail": "b@e.com", "name": {"fullName": "B"}}],
        }
        connector.admin_data_source.users_list = AsyncMock(side_effect=[page1, page2])
        await connector._sync_users()
        assert len(connector.synced_users) == 2

    async def test_sync_users_fallback_name(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [{"id": "u1", "primaryEmail": "a@e.com", "name": {}}]
        })
        await connector._sync_users()
        assert connector.synced_users[0].full_name == "a@e.com"

    async def test_sync_users_name_from_parts(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [{"id": "u1", "primaryEmail": "a@e.com", "name": {"givenName": "Alice", "familyName": "Smith"}}]
        })
        await connector._sync_users()
        assert connector.synced_users[0].full_name == "Alice Smith"

    async def test_sync_users_with_title(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [{"id": "u1", "primaryEmail": "a@e.com", "name": {"fullName": "A"},
                       "organizations": [{"title": "Engineer"}]}]
        })
        await connector._sync_users()
        assert connector.synced_users[0].title == "Engineer"


# ===========================================================================
# _sync_user_groups / _process_group / _fetch_group_members
# ===========================================================================

class TestSyncUserGroups:
    async def test_sync_groups_success(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [{"email": "grp@e.com", "name": "Group 1"}]
        })
        connector.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "email": "u@e.com", "id": "u1"}]
        })
        await connector._sync_user_groups()
        connector.data_entities_processor.on_new_user_groups.assert_called()

    async def test_sync_groups_no_admin_ds(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError):
            await connector._sync_user_groups()

    async def test_process_group_no_email(self, connector):
        await connector._process_group({})
        connector.data_entities_processor.on_new_user_groups.assert_not_called()

    async def test_process_group_member_lookup_in_synced_users(self, connector):
        connector.synced_users = [_make_app_user(email="m@e.com", user_id="m1", full_name="Member")]
        connector.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "email": "m@e.com", "id": "m1"}]
        })
        await connector._process_group({"email": "grp@e.com", "name": "G"})
        connector.data_entities_processor.on_new_user_groups.assert_called()

    async def test_fetch_group_members_pagination(self, connector):
        page1 = {"members": [{"id": "m1"}], "nextPageToken": "p2"}
        page2 = {"members": [{"id": "m2"}]}
        connector.admin_data_source.members_list = AsyncMock(side_effect=[page1, page2])
        members = await connector._fetch_group_members("grp@e.com")
        assert len(members) == 2


# ===========================================================================
# _sync_record_groups
# ===========================================================================

class TestSyncRecordGroups:
    async def test_creates_inbox_sent_others(self, connector):
        user = _make_app_user()
        await connector._sync_record_groups([user])
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
        (groups,) = connector.data_entities_processor.on_new_record_groups.await_args.args
        mailbox_id = f"mailbox:{user.email}"
        assert [(g.external_group_id, g.parent_external_group_id) for g, _ in groups] == [
            (mailbox_id, None),
            (f"{user.email}:INBOX", mailbox_id),
            (f"{user.email}:SENT", mailbox_id),
            (f"{user.email}:OTHERS", mailbox_id),
        ]
        assert [(p.email, p.type) for p in groups[0][1]] == [(user.email, PermissionType.OWNER)]
        assert all(perms == [] and g.inherit_permissions for g, perms in groups[1:])

    async def test_no_users(self, connector):
        await connector._sync_record_groups([])
        connector.data_entities_processor.on_new_record_groups.assert_not_called()

    async def test_user_without_email(self, connector):
        user = _make_app_user(email="")
        await connector._sync_record_groups([user])
        connector.data_entities_processor.on_new_record_groups.assert_not_called()


# ===========================================================================
# run_sync
# ===========================================================================

class TestRunSync:
    @patch("app.connectors.sources.google.gmail.team.connector.load_connector_filters")
    async def test_run_sync_full(self, mock_load, connector):
        mock_load.return_value = (FilterCollection(), FilterCollection())
        connector._sync_users = AsyncMock()
        connector._sync_user_groups = AsyncMock()
        connector._sync_record_groups = AsyncMock()
        connector._process_users_in_batches = AsyncMock()
        connector.synced_users = []

        await connector.run_sync()
        connector._sync_users.assert_called_once()
        connector._sync_user_groups.assert_called_once()

    @patch("app.connectors.sources.google.gmail.team.connector.load_connector_filters")
    async def test_run_sync_error(self, mock_load, connector):
        mock_load.return_value = (FilterCollection(), FilterCollection())
        connector._sync_users = AsyncMock(side_effect=Exception("sync fail"))
        with pytest.raises(Exception, match="sync fail"):
            await connector.run_sync()


# ===========================================================================
# _run_sync_with_yield
# ===========================================================================

# ===========================================================================
# _run_full_sync
# ===========================================================================

# ===========================================================================
# _run_sync_with_history_id (incremental)
# ===========================================================================


# ===========================================================================
# _process_history_changes
# ===========================================================================

# ===========================================================================
# _delete_message_and_attachments
# ===========================================================================

# ===========================================================================
# _find_previous_message_in_thread
# ===========================================================================

class TestFindPreviousMessage:
    async def test_no_previous_single_message(self, connector):
        mock_gmail = AsyncMock()
        mock_gmail.users_threads_get = AsyncMock(return_value={
            "messages": [_make_gmail_message()]
        })
        result = await connector._find_previous_message_in_thread(
            "u@e.com", mock_gmail, "t1", "m1", "1704067200000"
        )
        assert result is None


# ===========================================================================
# _process_users_in_batches
# ===========================================================================

class TestProcessUsersInBatches:
    async def test_processes_users_sequentially(self, connector):
        users = [_make_app_user(email="a@e.com"), _make_app_user(email="b@e.com")]
        connector.data_entities_processor.get_all_active_users = AsyncMock(
            return_value=[MagicMock(email="a@e.com"), MagicMock(email="b@e.com")]
        )
        connector._run_sync_with_yield = AsyncMock()
        await connector._process_users_in_batches(users)
        assert connector._run_sync_with_yield.call_count == 2


# ===========================================================================
# _create_user_gmail_client
# ===========================================================================

class TestCreateUserGmailClient:
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_success(self, mock_gc, connector):
        mock_client = MagicMock()
        mock_client.get_client.return_value = MagicMock()
        mock_gc.build_from_services = AsyncMock(return_value=mock_client)
        result = await connector._create_user_gmail_client("user@example.com")
        assert result is not None

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_failure(self, mock_gc, connector):
        mock_gc.build_from_services = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connector._create_user_gmail_client("user@example.com")


# ===========================================================================
# cleanup
# ===========================================================================

class TestCleanup:
    async def test_cleanup_clears_references(self, connector):
        await connector.cleanup()
        assert connector.gmail_data_source is None
        assert connector.admin_data_source is None
        assert connector.gmail_client is None
        assert connector.admin_client is None
        assert connector.config is None


# ===========================================================================
# reindex_records
# ===========================================================================

class TestReindexRecords:
    async def test_reindex_empty(self, connector):
        await connector.reindex_records([])

    async def test_reindex_no_gmail_ds(self, connector):
        connector.gmail_data_source = None
        with pytest.raises(Exception, match="Gmail data source not initialized"):
            await connector.reindex_records([MagicMock()])

    async def test_reindex_updated(self, connector):
        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "ext-1"
        record.record_type = RecordType.MAIL

        perm = Permission(email="u@e.com", type=PermissionType.OWNER, entity_type=EntityType.USER)
        updated_record = MagicMock()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=(updated_record, [perm]))

        await connector.reindex_records([record])
        connector.data_entities_processor.on_new_records.assert_called()

    async def test_reindex_not_updated(self, connector):
        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "ext-1"
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        await connector.reindex_records([record])
        connector.data_entities_processor.reindex_existing_records.assert_called()


# ===========================================================================
# _check_and_fetch_updated_record
# ===========================================================================

class TestCheckAndFetchUpdatedRecord:
    async def test_no_external_id(self, connector):
        record = MagicMock()
        record.external_record_id = None
        record.id = "r1"
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    async def test_no_user_with_permission(self, connector):
        record = MagicMock()
        record.external_record_id = "ext-1"
        record.id = "r1"
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    async def test_routes_to_mail(self, connector):
        user = MagicMock()
        user.email = "u@e.com"
        user.is_active = True
        tx = AsyncMock()
        tx.get_first_user_with_permission_to_node = AsyncMock(return_value=user)

        @asynccontextmanager
        async def _tx():
            yield tx

        connector.data_store_provider = MagicMock()
        connector.data_store_provider.transaction = _tx
        connector.data_entities_processor.get_users_with_permission_to_node = AsyncMock(return_value=[user])

        connector._get_gmail_client_for_user = AsyncMock(return_value=AsyncMock())
        connector._check_and_fetch_updated_mail_record = AsyncMock(return_value=None)

        record = MagicMock()
        record.external_record_id = "ext-1"
        record.id = "r1"
        record.record_type = RecordType.MAIL
        await connector._check_and_fetch_updated_record("org-1", record)
        connector._check_and_fetch_updated_mail_record.assert_called()

    async def test_routes_to_file(self, connector):
        user = MagicMock()
        user.email = "u@e.com"
        user.is_active = True
        tx = AsyncMock()
        tx.get_first_user_with_permission_to_node = AsyncMock(return_value=user)

        @asynccontextmanager
        async def _tx():
            yield tx

        connector.data_store_provider = MagicMock()
        connector.data_store_provider.transaction = _tx
        connector.data_entities_processor.get_users_with_permission_to_node = AsyncMock(return_value=[user])

        connector._get_gmail_client_for_user = AsyncMock(return_value=AsyncMock())
        connector._check_and_fetch_updated_file_record = AsyncMock(return_value=None)

        record = MagicMock()
        record.external_record_id = "ext-1"
        record.id = "r1"
        record.record_type = RecordType.FILE
        await connector._check_and_fetch_updated_record("org-1", record)
        connector._check_and_fetch_updated_file_record.assert_called()

    async def test_unknown_record_type(self, connector):
        user = MagicMock()
        user.email = "u@e.com"
        user.is_active = True
        tx = AsyncMock()
        tx.get_first_user_with_permission_to_node = AsyncMock(return_value=user)

        @asynccontextmanager
        async def _tx():
            yield tx

        connector.data_store_provider = MagicMock()
        connector.data_store_provider.transaction = _tx
        connector.data_entities_processor.get_users_with_permission_to_node = AsyncMock(return_value=[user])
        connector._get_gmail_client_for_user = AsyncMock(return_value=AsyncMock())

        record = MagicMock()
        record.external_record_id = "ext-1"
        record.id = "r1"
        record.record_type = "UNKNOWN"
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None


# ===========================================================================
# run_incremental_sync
# ===========================================================================

class TestRunIncrementalSync:
    async def test_delegates_to_run_sync(self, connector):
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_called_once()


# ===========================================================================
# create_connector
# ===========================================================================

class TestCreateConnector:
    @patch("app.connectors.sources.google.gmail.team.connector.SyncPoint")
    async def test_create_connector(self, mock_sp, connector):
        from app.connectors.sources.google.gmail.team.connector import GoogleGmailTeamConnector

        mock_sp.return_value = AsyncMock()
        processor = MagicMock()
        processor.skips_permission_writes = AsyncMock(return_value=False)  # licensed
        processor.org_id = "org-1"

        result = await GoogleGmailTeamConnector.create_connector(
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
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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

    async def test_a_failed_account_state_read_makes_the_message_incomplete_not_empty(self, connector: MagicMock) -> None:
        """An empty build is a message with no records, so the mailbox sync would move past it for good; incomplete,
        its thread is read again on the next sync."""
        from app.connectors.sources.google.common.gmail_mailbox_sync import (
            RecordsIncomplete,
        )

        connector.source_accounts = MagicMock(ensure_loaded=AsyncMock(side_effect=RuntimeError("store down")))
        connector._process_gmail_message_generator = MagicMock()

        with pytest.raises(RecordsIncomplete) as incomplete:
            await connector._records_for_message("user@ex.com", {"id": "msg-1"}, "thread-1")

        assert incomplete.value.records == []
        connector._process_gmail_message_generator.assert_not_called()

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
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

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_a_record_under_an_older_id_is_kept_until_google_describes_the_file(
        self, mock_gc: MagicMock, connector: MagicMock,
    ) -> None:
        # The record of a file stored under the bare Drive id moves to the scoped id on a read that describes the
        # file. A failed read stored nothing under the scoped id, so a full sync then unlinked the older record.
        older = MagicMock(id="rec-old", version=2, record_name="Q3 plan.pdf")
        stored = {"drive-123": older}
        connector._get_existing_record = AsyncMock(side_effect=lambda external_id: stored.get(external_id))
        processor = connector.data_entities_processor
        processor.note_kept_records = MagicMock()
        processor.on_record_deleted = AsyncMock()
        link = {**_DRIVE_LINK, "stableAttachmentId": "gdrive:42:drive-123"}
        self._drive_answering(mock_gc, error=_drive_http_error(503, "backendError"))
        read_again: list[str] = []
        assert await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(link), [], "user@ex.com:OTHERS", read_again) is None
        processor.on_record_deleted.assert_not_awaited()
        processor.note_kept_records.assert_called_once_with(connector.connector_id, ["rec-old"])
        # Nothing is stored under the scoped id yet, so the mail is read again: an incremental sync would not.
        assert read_again == ["drive-123"]
        self._drive_answering(mock_gc, metadata={"id": "drive-123", "name": "Q3 plan.pdf",
                                                 "mimeType": "application/pdf", "size": "41107"})
        moved = await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(link), [], "user@ex.com:OTHERS", [])
        processor.on_record_deleted.assert_awaited_once_with(record_id="rec-old")
        assert moved is not None and moved.record.external_record_id == "gdrive:42:drive-123"
        assert (moved.record.record_name, moved.record.size_in_bytes) == ("Q3 plan.pdf", 41107)

    @pytest.mark.parametrize("reason", ["insufficientFilePermissions", "insufficientPermissions"])
    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_a_skipped_file_still_drops_its_record_under_an_older_id(
        self, mock_gc: MagicMock, connector: MagicMock, reason: str,
    ) -> None:
        # A record under the bare Drive id or the mailbox prefix keeps the content and access it had when the
        # owner could open the file, so it goes even though no new record is written.
        self._drive_answering(mock_gc, error=_drive_http_error(403, reason))
        connector._get_existing_record = AsyncMock(return_value=None)
        connector._delete_stale_drive_attachment = AsyncMock()
        link = {**_DRIVE_LINK, "stableAttachmentId": "gdrive:42:drive-123"}
        result = await connector._process_gmail_attachment("user@ex.com", "msg-1", link, [], "user@ex.com:OTHERS")
        assert result is None
        connector._delete_stale_drive_attachment.assert_awaited_once_with("drive-123", "user@ex.com",
                                                                          "gdrive:42:drive-123")

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_a_delegation_without_the_drive_scope_gets_no_record(
        self, mock_gc: MagicMock, connector: MagicMock, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Google's token endpoint refuses a service account asking for a scope its delegation lacks before any
        # Drive call is made, so google-auth raises RefreshError, not HttpError.
        from google.auth.exceptions import RefreshError

        description = f"Client not authorized for the scopes requested for {_PRIVATE}"
        refused = RefreshError(f"unauthorized_client: {description}",
                               {"error": "unauthorized_client", "error_description": description})
        self._drive_answering(mock_gc, error=refused)
        connector._get_existing_record = AsyncMock(return_value=None)
        with caplog.at_level(logging.INFO):
            result = await connector._process_gmail_attachment(
                "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS")
        assert result is None
        skipped = [r.getMessage() for r in caplog.records if "not Google Drive" in r.getMessage()]
        assert len(skipped) == 1 and "RefreshError, unauthorized_client" in skipped[0]
        assert_text_free(caplog.records, _PRIVATE, description)

    @patch("app.connectors.sources.google.gmail.team.connector.GoogleClient")
    async def test_another_token_failure_keeps_the_attachment(
        self, mock_gc: MagicMock, connector: MagicMock,
    ) -> None:
        # Only a refused delegation says the Drive scope is missing. A user Google cannot impersonate right now
        # says nothing about the file. (A network failure is a failure that passes: read again, above.)
        from google.auth.exceptions import RefreshError

        raised = RefreshError("invalid_grant: Invalid email or User ID",
                              {"error": "invalid_grant", "error_description": "Invalid email or User ID"})
        self._drive_answering(mock_gc, error=raised)
        connector._get_existing_record = AsyncMock(return_value=None)
        result = await connector._process_gmail_attachment(
            "user@ex.com", "msg-1", dict(_DRIVE_LINK), [], "user@ex.com:OTHERS")
        assert result is not None


# ===========================================================================
# Mailboxes synced side by side write their records one at a time
# ===========================================================================

class TestMailboxWriteLock:
    async def test_every_mailbox_shares_the_connector_write_lock(self, connector: MagicMock) -> None:
        connector._create_user_gmail_client = AsyncMock(return_value=MagicMock())
        built: list[dict] = []

        class _Sync:
            def __init__(self, **kwargs: object) -> None:
                built.append(kwargs)
                self.stats: dict = {}

            async def run(self) -> None:
                return None

        with patch("app.connectors.sources.google.gmail.team.connector.GmailMailboxSync", _Sync):
            await connector._run_sync_with_yield("a@ex.com")
            await connector._run_sync_with_yield("b@ex.com")
        locks = [kwargs["write_lock"] for kwargs in built]
        assert locks[0] is not None
        assert locks[0] is locks[1] is connector._mailbox_write_lock
