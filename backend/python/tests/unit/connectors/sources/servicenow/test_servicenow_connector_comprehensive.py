"""Comprehensive tests for ServiceNow connector - additional coverage for transform and sync methods."""

import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from servicenow_fakes import block_groups, file_response

from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.sources.servicenow.servicenow.constants import ServiceNowDefaults
from app.connectors.sources.servicenow.servicenow.connector import ServiceNowConnector
from app.connectors.sources.servicenow.servicenow.constants import ORGANIZATIONAL_ENTITIES
from app.sources.external.servicenow.models import (
    AttachmentMetadata,
    KBKnowledge,
    KBKnowledgeBase,
    KBCategory,
    OrganizationalEntity,
    ServiceNowAPIError,
    SysUser,
    SysUserGroup,
    TableAPIRecord,
    TableAPIResponse,
)
from app.utils.time_conversion import datetime_to_epoch_ms
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_mock_tx_store(existing_record=None, app_users=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.get_user_by_source_id = AsyncMock(return_value=None)
    tx.get_app_users = AsyncMock(return_value=app_users or [])
    tx.get_user_groups = AsyncMock(return_value=[])
    tx.create_user_group_membership = AsyncMock()
    return tx


def _make_mock_data_store_provider(existing_record=None, app_users=None):
    tx = _make_mock_tx_store(existing_record, app_users)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


def _table_api_response(records: list, total: int | None = None) -> TableAPIResponse:
    # total: X-Total-Count, the rows the query matches from here on (default: these rows)
    return TableAPIResponse(result=[TableAPIRecord(**r) for r in records],
                            total_count=len(records) if total is None else total)

def _listing(*pages: list) -> list[TableAPIResponse]:
    """Responses of one Table API listing: these pages, each with the X-Total-Count of the rows
    left from it on, so the last one ends the listing (one empty page if there are none)."""
    return [_table_api_response(p, sum(map(len, pages[i:]))) for i, p in enumerate(pages)] or [_table_api_response([])]



def _sys_user_row(**fields: object) -> dict:
    base = {
        "company": None,
        "department": None,
        "location": None,
        "cost_center": None,
        "locked_out": "false",
    }
    base.update(fields)
    return base


@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.servicenow_comp")


@pytest.fixture()
def mock_data_entities_processor():
    # Plain object so org_id is a real str (MagicMock breaks Pydantic AppUser/AppUserGroup org_id).
    class _Proc:
        org_id = "org-sn-1"

    proc = _Proc()
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.on_record_content_update = AsyncMock()
    proc.on_new_user_groups = AsyncMock()
    proc.on_record_deleted = AsyncMock()
    proc.get_all_app_users = AsyncMock(return_value=[])
    proc.batch_upsert_user_groups = AsyncMock()
    proc.create_user_group_membership = AsyncMock()
    proc.get_user_by_source_id = AsyncMock(return_value=None)
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.full_sync_running = MagicMock(return_value=False)
    proc.reindex_existing_records = AsyncMock()
    proc.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    return proc


@pytest.fixture()
def mock_data_store_provider():
    return _make_mock_data_store_provider()


@pytest.fixture()
def mock_config_service():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value={
        "auth": {"oauthConfigId": "oauth-1"},
        "credentials": {
            "access_token": "test-token",
            "refresh_token": "test-refresh",
        },
    })
    return svc


@pytest.fixture()
def connector(mock_logger, mock_data_entities_processor,
              mock_data_store_provider, mock_config_service):
    with patch("app.connectors.sources.servicenow.servicenow.connector.ServicenowApp"):
        c = ServiceNowConnector(
            logger=mock_logger,
            data_entities_processor=mock_data_entities_processor,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="sn-comp-1",
            scope="personal",
            created_by="test-user-id",
        )
    c.connector_name = Connectors.SERVICENOW
    return c


# ===========================================================================
# datetime_to_epoch_ms (used by connector for ServiceNow timestamps)
# ===========================================================================
class TestParseServicenowDatetime:
    def test_valid_datetime(self):
        result = datetime_to_epoch_ms("2023-01-15 10:30:45", ServiceNowDefaults.DATETIME_FORMAT)
        assert result is not None
        assert isinstance(result, int)

    def test_invalid_format(self):
        result = datetime_to_epoch_ms("not-a-date", ServiceNowDefaults.DATETIME_FORMAT)
        assert result is None

    def test_empty_string(self):
        result = datetime_to_epoch_ms("", ServiceNowDefaults.DATETIME_FORMAT)
        assert result is None


# ===========================================================================
# _transform_to_app_user
# ===========================================================================
class TestTransformToAppUser:
    @pytest.mark.asyncio
    async def test_valid_user(self, connector):
        connector.connector_name = Connectors.SERVICENOW
        user_data = SysUser(
            sys_id="u1",
            email="user@test.com",
            user_name="testuser",
            first_name="Test",
            last_name="User",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = await connector._transform_to_app_user(user_data)
        assert result is not None
        assert result.email == "user@test.com"
        assert result.full_name == "Test User"

    @pytest.mark.asyncio
    async def test_missing_sys_id(self, connector):
        user_data = TableAPIRecord(email="user@test.com")
        result = await connector._transform_to_app_user(user_data)
        assert result is None

    @pytest.mark.asyncio
    async def test_missing_email(self, connector):
        user_data = TableAPIRecord(sys_id="u1")
        result = await connector._transform_to_app_user(user_data)
        assert result is None

    @pytest.mark.asyncio
    async def test_name_fallback_to_username(self, connector):
        connector.connector_name = Connectors.SERVICENOW
        user_data = SysUser(
            sys_id="u1",
            email="user@test.com",
            user_name="testuser",
            first_name="",
            last_name="",
        )
        result = await connector._transform_to_app_user(user_data)
        assert result is not None
        assert result.full_name == "testuser"

    @pytest.mark.asyncio
    async def test_name_fallback_to_email(self, connector):
        connector.connector_name = Connectors.SERVICENOW
        user_data = SysUser(
            sys_id="u1",
            email="user@test.com",
            user_name="",
            first_name="",
            last_name="",
        )
        result = await connector._transform_to_app_user(user_data)
        assert result is not None
        assert result.full_name == "user@test.com"

    @pytest.mark.asyncio
    async def test_whitespace_email(self, connector):
        connector.connector_name = Connectors.SERVICENOW
        user_data = SysUser(sys_id="u1", email="  user@test.com  ")
        result = await connector._transform_to_app_user(user_data)
        assert result is not None
        assert result.email == "user@test.com"

    @pytest.mark.asyncio
    async def test_empty_email_returns_none(self, connector):
        user_data = SysUser(sys_id="u1", email=None)
        assert await connector._transform_to_app_user(user_data) is None


# ===========================================================================
# _transform_to_user_group
# ===========================================================================
class TestTransformToUserGroup:
    def test_valid_group(self, connector):
        data = SysUserGroup(
            sys_id="g1",
            name="TestGroup",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_user_group(data)
        assert result is not None
        assert result.name == "TestGroup"

    def test_missing_sys_id(self, connector):
        data = SysUserGroup(sys_id="", name="TestGroup")
        result = connector._transform_to_user_group(data)
        assert result is None

    def test_missing_name(self, connector):
        data = SysUserGroup(sys_id="g1", name="")
        result = connector._transform_to_user_group(data)
        assert result is None

    def test_exception_returns_none(self, connector):
        class BadGroup:
            sys_id = "g1"

            @property
            def name(self):
                raise RuntimeError("bad group")

        assert connector._transform_to_user_group(BadGroup()) is None


# ===========================================================================
# _transform_to_organizational_group
# ===========================================================================
class TestTransformToOrgGroup:
    def test_valid_company(self, connector):
        data = OrganizationalEntity(
            sys_id="c1",
            name="Acme Corp",
            sys_created_on="2023-01-01 00:00:00",
        )
        result = connector._transform_to_organizational_group(data, "COMPANY_")
        assert result is not None
        assert result.name == "COMPANY_Acme Corp"
        assert "COMPANY" in result.description

    def test_valid_department(self, connector):
        data = OrganizationalEntity(sys_id="d1", name="Engineering")
        result = connector._transform_to_organizational_group(data, "DEPARTMENT_")
        assert result is not None
        assert result.name == "DEPARTMENT_Engineering"

    def test_missing_sys_id(self, connector):
        data = TableAPIRecord(name="NoId")
        result = connector._transform_to_organizational_group(data, "LOC_")
        assert result is None

    def test_missing_name(self, connector):
        data = TableAPIRecord(sys_id="c1", name="")
        result = connector._transform_to_organizational_group(data, "CC_")
        assert result is None

    def test_parses_updated_on_timestamp(self, connector):
        data = TableAPIRecord(
            sys_id="c1",
            name="Acme",
            sys_created_on="2024-01-01 00:00:00",
            sys_updated_on="2024-06-01 00:00:00",
        )
        result = connector._transform_to_organizational_group(data, "COMPANY_")
        assert result is not None
        assert result.source_updated_at is not None


# ===========================================================================
# _transform_to_article_webpage_record
# ===========================================================================
class TestTransformToArticleWebpageRecord:
    def test_valid_article_with_category(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledge(
            sys_id="art-1", number="KB-art-1",
            short_description="KB Article Title",
            kb_category="cat-1",
            kb_knowledge_base="kb-1",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_article_webpage_record(data)
        assert result is not None
        assert result.record_name == "KB Article Title"
        assert result.external_record_group_id == "cat-1"
        assert result.record_group_type == RecordGroupType.SERVICENOW_CATEGORY

    def test_article_without_category_falls_back_to_kb(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledge(
            sys_id="art-2", number="KB-art-2",
            short_description="No Category Article",
            kb_category="",
            kb_knowledge_base="kb-1",
        )
        result = connector._transform_to_article_webpage_record(data)
        assert result is not None
        assert result.external_record_group_id == "kb-1"
        assert result.record_group_type == RecordGroupType.SERVICENOWKB

    def test_article_without_category_or_kb_returns_none(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledge(
            sys_id="art-3", number="KB-art-3",
            short_description="Orphan Article",
            kb_category="",
            kb_knowledge_base="",
        )
        result = connector._transform_to_article_webpage_record(data)
        assert result is None

    def test_article_missing_sys_id(self, connector):
        data = KBKnowledge(sys_id="", number="KB1", short_description="No ID", kb_knowledge_base="kb-1")
        result = connector._transform_to_article_webpage_record(data)
        assert result is None

    def test_article_missing_description_is_named_by_number(self, connector) -> None:
        data = KBKnowledge(sys_id="art-4", number="KB-art-4", short_description="", kb_knowledge_base="kb-1")
        result = connector._transform_to_article_webpage_record(data)
        assert result.record_name == "KB-art-4"

    def test_article_missing_number(self, connector) -> None:
        data = KBKnowledge(sys_id="art-4", short_description="Title", kb_knowledge_base="kb-1")
        assert connector._transform_to_article_webpage_record(data) is None

    def test_article_with_string_category_ref(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledge(
            sys_id="art-5", number="KB-art-5",
            short_description="String Category",
            kb_category="cat-str",
        )
        result = connector._transform_to_article_webpage_record(data)
        assert result is not None
        assert result.external_record_group_id == "cat-str"

    def test_article_with_string_kb_ref(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledge(
            sys_id="art-6", number="KB-art-6",
            short_description="String KB",
            kb_category="",
            kb_knowledge_base="kb-str",
        )
        result = connector._transform_to_article_webpage_record(data)
        assert result is not None
        assert result.external_record_group_id == "kb-str"

    def test_web_url_generated(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledge(
            sys_id="art-7", number="KB-art-7",
            short_description="URL Test",
            kb_category="cat-1",
        )
        result = connector._transform_to_article_webpage_record(data)
        assert result is not None
        assert result.weburl.endswith("?id=kb_article_view&sysparm_article=KB-art-7")

    def test_no_web_url_when_instance_url_none(self, connector):
        connector.instance_url = None
        data = KBKnowledge(sys_id="art1", number="KB-art1", short_description="Title", kb_category="cat1")
        result = connector._transform_to_article_webpage_record(data)
        assert result.weburl is None


# ===========================================================================
# _transform_to_attachment_file_record
# ===========================================================================
class TestTransformToAttachmentFileRecord:
    def test_valid_attachment(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = AttachmentMetadata(
            sys_id="att-1",
            file_name="document.pdf",
            content_type="application/pdf",
            size_bytes="1024",
            table_sys_id="art-1",
            table_name="kb_knowledge",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        article = connector._transform_to_article_webpage_record(
            KBKnowledge(sys_id="art-1", number="KB-art-1", short_description="A", kb_category="cat-1"))
        result = connector._transform_to_attachment_file_record(
            data,
            parent_record_group_type=RecordGroupType.SERVICENOW_CATEGORY,
            parent_external_record_group_id="cat-1",
            article=article,
        )
        assert result is not None
        assert result.record_name == "document.pdf"
        assert result.extension == "pdf"
        assert result.size_in_bytes == 1024
        assert result.parent_external_record_id == "KB-art-1"  # the article, not this version of it

    def test_attachment_missing_sys_id(self, connector):
        data = AttachmentMetadata(
            sys_id="",
            file_name="test.txt",
            content_type="text/plain",
            size_bytes="1",
            table_sys_id="a",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        assert result is None

    def test_attachment_missing_filename(self, connector):
        data = AttachmentMetadata(
            sys_id="att-2",
            file_name="",
            content_type="text/plain",
            size_bytes="1",
            table_sys_id="a",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        assert result is None

    def test_attachment_invalid_size(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = AttachmentMetadata(
            sys_id="att-3",
            file_name="test.txt",
            content_type="text/plain",
            size_bytes="invalid",
            table_sys_id="a",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        assert result is not None
        assert result.size_in_bytes is None

    def test_attachment_no_extension(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = AttachmentMetadata(
            sys_id="att-4",
            file_name="Makefile",
            content_type="text/plain",
            size_bytes="1",
            table_sys_id="a",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        assert result is not None
        assert result.extension is None

    def test_mime_type_enum_mapping(self, connector):
        data = AttachmentMetadata(
            sys_id="att1",
            file_name="doc.pdf",
            content_type=MimeTypes.PDF.value,
            size_bytes="100",
            table_sys_id="art1",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        assert result.mime_type == MimeTypes.PDF.value

    def test_unknown_mime_type_keeps_the_attachment(self, connector):
        data = AttachmentMetadata(
            sys_id="att2",
            file_name="data.xyz",
            content_type="application/x-unknown",
            size_bytes="100",
            table_sys_id="art1",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        # A type outside MimeTypes used to drop the file; it is kept with the type it has.
        assert result is not None
        assert result.mime_type == "application/x-unknown"
        assert result.extension == "xyz"

    def test_no_web_url_when_instance_url_none(self, connector):
        connector.instance_url = None
        data = AttachmentMetadata(
            sys_id="att3",
            file_name="doc.pdf",
            content_type="application/pdf",
            size_bytes="100",
            table_sys_id="art1",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_attachment_file_record(data)
        assert result.weburl is None


# ===========================================================================
# _get_fresh_datasource
# ===========================================================================
class TestGetFreshDatasource:
    @pytest.mark.asyncio
    async def test_no_client_raises(self, connector):
        connector.servicenow_client = None
        with pytest.raises(HTTPException) as exc_info:
            await connector._get_fresh_datasource()
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_updates_token_when_changed(self, connector):
        connector.servicenow_client = MagicMock()
        connector.servicenow_client.access_token = "old-token"
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {"access_token": "new-token"},
        })
        with patch("app.connectors.sources.servicenow.servicenow.connector.ServiceNowDataSource"):
            ds = await connector._get_fresh_datasource()
        # The transport authenticates from headers, so a refreshed token that
        # only reaches the attribute leaves every request on the stale one.
        connector.servicenow_client.set_access_token.assert_called_once_with("new-token")

    @pytest.mark.asyncio
    async def test_no_config_raises(self, connector):
        connector.servicenow_client = MagicMock()
        connector.config_service.get_config = AsyncMock(return_value=None)
        with pytest.raises(HTTPException) as exc_info:
            await connector._get_fresh_datasource()
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_no_token_raises(self, connector):
        connector.servicenow_client = MagicMock()
        connector.config_service.get_config = AsyncMock(return_value={
            "credentials": {},
        })
        with pytest.raises(HTTPException) as exc_info:
            await connector._get_fresh_datasource()
        assert exc_info.value.status_code == 409


# ===========================================================================
# _sync_users
# ===========================================================================
class TestSyncUsers:
    @pytest.mark.asyncio
    async def test_delta_sync_with_last_sync_time(self, connector, mock_data_entities_processor):
        connector.user_sync_point = AsyncMock()
        connector.user_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": "2023-06-01 00:00:00"}
        )
        connector.user_sync_point.update_sync_point = AsyncMock()
        connector._users_gone = AsyncMock(return_value=set())  # the reconcile listing has tests of its own

        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(side_effect=_listing([
            _sys_user_row(
                sys_id="u1",
                email="u1@test.com",
                first_name="U",
                last_name="1",
                sys_updated_on="2023-07-01 00:00:00",
            ),
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        mock_user = MagicMock(spec=AppUser)
        with patch.object(connector, "_transform_to_app_user", new_callable=AsyncMock, return_value=mock_user):
            await connector._sync_users()
        mock_data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_full_sync_no_users(self, connector):
        connector.user_sync_point = AsyncMock()
        connector.user_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.user_sync_point.update_sync_point = AsyncMock()

        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(return_value=_table_api_response([]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        await connector._sync_users()


# ===========================================================================
# _fetch_all_groups and _fetch_all_memberships
# ===========================================================================
class TestFetchAllGroups:
    @pytest.mark.asyncio
    async def test_pagination(self, connector):
        mock_ds = AsyncMock()
        page1 = [{"sys_id": f"g{i:03d}", "name": "G"} for i in range(1000)]
        mock_ds.get_now_table_tableName = AsyncMock(side_effect=_listing(page1, [{"sys_id": "g9999", "name": "G"}]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        groups = await connector._fetch_all_groups()
        assert len(groups) == 1001

    @pytest.mark.asyncio
    async def test_empty_result(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(return_value=_table_api_response([]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        groups = await connector._fetch_all_groups()
        assert groups == []

    @pytest.mark.asyncio
    async def test_api_failure(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(
            side_effect=ServiceNowAPIError(500, "API error", None)
        )
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        # An empty list reads as "this instance has no groups", so the
        # failure has to leave the loop rather than be answered with one.
        with pytest.raises(ServiceNowAPIError):
            await connector._fetch_all_groups()


class TestFetchAllMemberships:
    @pytest.mark.asyncio
    async def test_with_delta_sync(self, connector):
        connector.group_sync_point = AsyncMock()
        connector.group_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": "2023-06-01 00:00:00"}
        )
        connector.group_sync_point.update_sync_point = AsyncMock()

        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(side_effect=_listing([
            {"sys_id": "m1", "user": "u1", "group": "g1", "sys_updated_on": "2023-07-01"},
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        memberships = await connector._fetch_all_memberships()
        assert len(memberships) == 1


# ===========================================================================
# _get_admin_users
# ===========================================================================
class TestGetAdminUsers:
    @pytest.mark.asyncio
    async def test_admin_users_with_dict_ref(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(side_effect=_listing([
            {"user": "u1"},
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        mock_app_user = MagicMock()
        mock_app_user.email = "admin@test.com"
        connector.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=mock_app_user)

        admins = await connector._get_admin_users()
        assert len(admins) == 1

    @pytest.mark.asyncio
    async def test_admin_users_with_string_ref(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(side_effect=_listing([
            {"user": "u1-str"},
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)

        tx = AsyncMock()
        tx.get_user_by_source_id = AsyncMock(return_value=None)

        @asynccontextmanager
        async def _transaction():
            yield tx

        connector.data_store_provider = MagicMock()
        connector.data_store_provider.transaction = _transaction

        admins = await connector._get_admin_users()
        assert admins == {"u1-str"}  # granted only if synced (_users_to_permissions)

    @pytest.mark.asyncio
    async def test_admin_users_api_failure(self, connector) -> None:
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(
            side_effect=ServiceNowAPIError(500, "API fail", None)
        )
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        with pytest.raises(ServiceNowAPIError):
            await connector._get_admin_users()


# ===========================================================================
# run_sync
# ===========================================================================
class TestRunSyncComprehensive:
    @pytest.mark.asyncio
    async def test_no_client_raises(self, connector):
        connector.servicenow_client = None
        with pytest.raises(Exception, match="not initialized"):
            await connector.run_sync()

    @pytest.mark.asyncio
    async def test_run_sync_with_no_admin_users(self, connector):
        connector.servicenow_client = MagicMock()
        connector._read_access_state = AsyncMock(return_value=(None, True))
        connector._sync_users_and_groups = AsyncMock()
        connector._get_admin_users = AsyncMock(return_value=set())
        connector._sync_knowledge_bases = AsyncMock()
        connector._sync_categories = AsyncMock()
        connector._sync_articles = AsyncMock()

        await connector.run_sync()

        connector._sync_users_and_groups.assert_awaited_once()
        connector._sync_knowledge_bases.assert_awaited_once_with(set(), grants=True)
        connector._sync_categories.assert_awaited_once()
        connector._sync_articles.assert_awaited_once()


# ===========================================================================
# Miscellaneous
# ===========================================================================
class TestMiscComprehensive:
    def test_get_signed_url_returns_none(self, connector):
        assert connector.get_signed_url(MagicMock()) is None

    @pytest.mark.asyncio
    async def test_cleanup(self, connector):
        client = connector.servicenow_client = MagicMock(close=AsyncMock())
        connector.servicenow_datasource = MagicMock()
        await connector.cleanup()
        client.close.assert_awaited_once()  # the connection pool is closed, not just dropped
        assert connector.servicenow_client is None
        assert connector.servicenow_datasource is None

    @pytest.mark.asyncio
    async def test_reindex_records(self, connector):
        await connector.reindex_records([])  # Should not raise

    @pytest.mark.asyncio
    async def test_get_filter_options_unknown_key_raises(self, connector):
        with pytest.raises(ValueError, match="Unsupported filter key"):
            await connector.get_filter_options("any_key")

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates_to_full(self, connector):
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()


# ===========================================================================
# stream_record
# ===========================================================================
class TestStreamRecord:
    @pytest.mark.asyncio
    async def test_stream_webpage_record(self, connector):
        record = MagicMock()
        record.record_type = RecordType.WEBPAGE
        record.external_record_id = "art-1"
        record.record_name = "Test Article"
        record.mime_type = "text/html"

        connector._fetch_article_content = AsyncMock(return_value=b'{"block_groups": []}')
        response = await connector.stream_record(record)
        assert response.media_type == MimeTypes.BLOCKS.value

    @pytest.mark.asyncio
    async def test_stream_file_record(self, connector):
        record = MagicMock()
        record.record_type = RecordType.FILE
        record.external_record_id = "att-1"
        record.record_name = "test.pdf"
        record.mime_type = "application/pdf"
        record.id = "rec-1"

        chunks = iter([b"file bytes"])
        connector._open_attachment = AsyncMock(return_value=chunks)
        connector._current_attachment = AsyncMock(return_value="att-1")
        with patch("app.connectors.sources.servicenow.servicenow.connector.create_stream_record_response") as mock_stream:
            mock_stream.return_value = MagicMock()
            response = await connector.stream_record(record)

        assert response is mock_stream.return_value
        mock_stream.assert_called_once_with(chunks, filename="test.pdf", mime_type="application/pdf",
                                            fallback_filename="record_rec-1")

    @pytest.mark.asyncio
    async def test_stream_unsupported_type(self, connector):
        record = MagicMock()
        record.record_type = "unsupported"
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 400


# ===========================================================================
# _fetch_article_content and _fetch_attachment_content
# ===========================================================================
class TestFetchContent:
    @pytest.mark.asyncio
    async def test_fetch_article_success(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(return_value=_table_api_response([
            {"sys_id": "art-1", "text": "<p>Article content</p>"},
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        content = await connector._fetch_article_content("art-1")
        assert block_groups(content)[0]["data"].endswith("Article content")

    @pytest.mark.asyncio
    async def test_fetch_article_empty_content(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(return_value=_table_api_response([
            {"sys_id": "art-1", "text": ""},
        ]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        content = await connector._fetch_article_content("art-1")
        assert b"No content" not in content

    @pytest.mark.asyncio
    async def test_fetch_article_not_found(self, connector):
        mock_ds = AsyncMock()
        mock_ds.get_now_table_tableName = AsyncMock(return_value=_table_api_response([]))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        with pytest.raises(HTTPException) as exc_info:
            await connector._fetch_article_content("art-missing")
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_fetch_attachment_success(self, connector):
        mock_ds = AsyncMock()
        mock_ds.stream_attachment = AsyncMock(return_value=file_response(b"file data"))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        chunks = await connector._open_attachment("att-1")
        assert b"".join([c async for c in chunks]) == b"file data"

    @pytest.mark.asyncio
    async def test_fetch_attachment_empty(self, connector):
        mock_ds = AsyncMock()
        mock_ds.stream_attachment = AsyncMock(return_value=file_response(b""))
        connector._get_fresh_datasource = AsyncMock(return_value=mock_ds)
        chunks = await connector._open_attachment("att-empty")
        assert [c async for c in chunks] == []  # an empty file streams empty, not 404


# ===========================================================================
# _transform_to_category_record_group
# ===========================================================================

class TestTransformToCategoryRecordGroup:
    def test_transform_category_missing_sys_id(self, connector):
        data = TableAPIRecord(label="Cat")
        assert connector._transform_to_category_record_group(data) is None

    def test_transform_category_missing_label(self, connector):
        data = TableAPIRecord(sys_id="cat1", label="")
        assert connector._transform_to_category_record_group(data) is None

    def test_transform_category_with_parent(self, connector):
        data = KBCategory(sys_id="cat2", label="Sub", parent_id="cat1")
        result = connector._transform_to_category_record_group(data)
        assert result.parent_external_group_id == "cat1"

    def test_transform_category_without_parent(self, connector):
        data = KBCategory(sys_id="cat1", label="Root")
        result = connector._transform_to_category_record_group(data)
        assert result.parent_external_group_id is None

    def test_transform_category_with_timestamps(self, connector):
        data = KBCategory(
            sys_id="cat1",
            label="Cat",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_category_record_group(data)
        assert result.source_created_at is not None
        assert result.source_updated_at is not None

    def test_transform_category_without_timestamps(self, connector):
        data = KBCategory(sys_id="cat1", label="Cat")
        result = connector._transform_to_category_record_group(data)
        assert result.source_created_at is None
        assert result.source_updated_at is None

    def test_transform_category_web_url_generated(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBCategory(sys_id="cat1", label="Cat")
        result = connector._transform_to_category_record_group(data)
        assert "cat1" in result.web_url

    def test_transform_category_exception_handling(self, connector):
        class BadCategory:
            sys_id = "cat1"

            @property
            def label(self):
                raise RuntimeError("bad")

        assert connector._transform_to_category_record_group(BadCategory()) is None

    def test_transform_category_inherit_permissions_flag(self, connector):
        data = KBCategory(sys_id="cat1", label="Cat")
        result = connector._transform_to_category_record_group(data)
        assert result.inherit_permissions is True


class TestTransformToKbRecordGroup:
    def test_transform_kb_missing_sys_id(self, connector):
        data = TableAPIRecord(title="KB Title")
        assert connector._transform_to_kb_record_group(data) is None

    def test_transform_kb_missing_title(self, connector):
        data = TableAPIRecord(sys_id="kb1", title="")
        assert connector._transform_to_kb_record_group(data) is None

    def test_transform_kb_with_description(self, connector):
        data = KBKnowledgeBase(sys_id="kb1", title="My KB", description="KB desc")
        result = connector._transform_to_kb_record_group(data)
        assert result.description == "KB desc"

    def test_transform_kb_without_timestamps(self, connector):
        data = KBKnowledgeBase(sys_id="kb1", title="My KB")
        result = connector._transform_to_kb_record_group(data)
        assert result.source_created_at is None
        assert result.source_updated_at is None

    def test_transform_kb_with_timestamps(self, connector):
        data = KBKnowledgeBase(
            sys_id="kb1",
            title="My KB",
            sys_created_on="2023-01-01 00:00:00",
            sys_updated_on="2023-06-01 00:00:00",
        )
        result = connector._transform_to_kb_record_group(data)
        assert result.source_created_at is not None
        assert result.source_updated_at is not None

    def test_transform_kb_web_url_generated(self, connector):
        connector.instance_url = "https://test.service-now.com"
        data = KBKnowledgeBase(sys_id="kb1", title="My KB")
        result = connector._transform_to_kb_record_group(data)
        assert "kb1" in result.web_url

    def test_transform_kb_exception_handling(self, connector):
        class BadKB:
            sys_id = "kb1"

            @property
            def title(self):
                raise RuntimeError("bad")

        assert connector._transform_to_kb_record_group(BadKB()) is None

    def test_transform_kb_no_instance_url(self, connector):
        connector.instance_url = None
        data = KBKnowledgeBase(sys_id="kb1", title="My KB")
        result = connector._transform_to_kb_record_group(data)
        assert result.web_url is None
