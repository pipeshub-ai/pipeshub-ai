"""Tests for app.connectors.sources.microsoft.outlook.connector."""

import logging
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOptionsResponse,
    SyncFilterKey,
)
from app.connectors.sources.microsoft.common.outlook_constants import (
    OutlookAPIFields,
    OutlookFolders,
    OutlookSyncConfig,
    OutlookSyncPointKeys,
    OutlookThreadDetection,
    mail_content_revision,
)
from app.connectors.sources.microsoft.outlook.connector import (
    OutlookConnector,
    OutlookCredentials,
    OutlookUserListing,
)
from tests.support.data_store import runs_in_its_transaction
from tests.support.log_capture import assert_text_free, logged_line
from tests.unit.connectors.sources.microsoft.source_accounts_stub import (
    stub_source_accounts,
)

# Backwards compatibility aliases for tests
STANDARD_OUTLOOK_FOLDERS = OutlookFolders.STANDARD_FOLDERS
THREAD_ROOT_EMAIL_CONVERSATION_INDEX_LENGTH = OutlookThreadDetection.ROOT_CONVERSATION_INDEX_LENGTH
import base64
import uuid
from unittest.mock import PropertyMock

from fastapi import HTTPException

from app.config.constants.arangodb import MimeTypes, OriginTypes
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    MailRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType

# ===========================================================================
# Helpers
# ===========================================================================


def _make_mock_deps():
    logger = logging.getLogger("test.outlook")
    data_entities_processor = MagicMock()
    data_entities_processor.org_id = "org-outlook-1"
    data_entities_processor.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    data_entities_processor.on_new_app_users = AsyncMock()
    data_entities_processor.on_new_user_groups = AsyncMock()
    data_entities_processor.on_new_records = AsyncMock()
    data_entities_processor.on_new_record_groups = AsyncMock()
    data_entities_processor.on_record_deleted = AsyncMock()
    data_entities_processor.on_user_group_deleted = AsyncMock()
    data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
    data_entities_processor.on_updated_record_permissions = AsyncMock()
    data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    data_entities_processor.get_record_by_conversation_index = AsyncMock(return_value=None)
    data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value=None)

    data_store_provider = runs_in_its_transaction(MagicMock())

    config_service = MagicMock()
    config_service.get_config = AsyncMock()

    return logger, data_entities_processor, data_store_provider, config_service


def _make_connector():
    logger, dep, dsp, cs = _make_mock_deps()
    return stub_source_accounts(OutlookConnector(logger, dep, dsp, cs, "conn-outlook-1", "team", "user-1"))


def _delta_pages(*results) -> Callable[..., AsyncIterator[object]]:
    """Stand-in for ``_get_all_messages_delta_external``: yields the given pages."""
    async def pages(*_args, **_kwargs) -> AsyncIterator[object]:
        for result in results:
            yield result
    return pages


def _make_graph_response(success=True, data=None, error=None):
    resp = MagicMock()
    resp.success = success
    resp.data = data
    resp.error = error
    return resp


def _stub_sync_points(connector) -> OutlookConnector:
    """Replace both sync points with mocks holding no prior inventory or cursor."""
    for name in ("email_delta_sync_point", "group_conversations_sync_point"):
        sync_point = MagicMock()
        sync_point.read_sync_point = AsyncMock(return_value=None)
        sync_point.update_sync_point = AsyncMock()
        sync_point.delete_sync_point = AsyncMock()
        setattr(connector, name, sync_point)
    return connector


# ===========================================================================
# Constants
# ===========================================================================


class TestOutlookConstants:

    def test_standard_folders_not_empty(self):
        assert len(STANDARD_OUTLOOK_FOLDERS) > 0
        assert "Inbox" in STANDARD_OUTLOOK_FOLDERS
        assert "Sent Items" in STANDARD_OUTLOOK_FOLDERS
        assert "Drafts" in STANDARD_OUTLOOK_FOLDERS

    def test_thread_root_conversation_index_length(self):
        assert THREAD_ROOT_EMAIL_CONVERSATION_INDEX_LENGTH == 22


# ===========================================================================
# OutlookCredentials
# ===========================================================================


class TestOutlookCredentials:

    def test_default_admin_consent(self):
        creds = OutlookCredentials(
            tenant_id="t1", client_id="c1", client_secret="s1"
        )
        assert creds.has_admin_consent is False

    def test_with_admin_consent(self):
        creds = OutlookCredentials(
            tenant_id="t1", client_id="c1", client_secret="s1",
            has_admin_consent=True,
        )
        assert creds.has_admin_consent is True


# ===========================================================================
# OutlookConnector.__init__
# ===========================================================================


class TestOutlookConnectorInit:

    def test_connector_initializes_with_correct_name(self):
        connector = _make_connector()
        assert connector.connector_name == Connectors.OUTLOOK
        assert connector.connector_id == "conn-outlook-1"

    def test_connector_has_sync_points(self):
        connector = _make_connector()
        assert connector.email_delta_sync_point is not None
        assert connector.group_conversations_sync_point is not None

    def test_connector_has_empty_caches(self):
        connector = _make_connector()
        assert connector._user_cache == {}
        assert connector._user_cache_timestamp is None
        assert connector._group_cache == {}


# ===========================================================================
# OutlookConnector.init (initialization)
# ===========================================================================


class TestOutlookConnectorInitMethod:

    @pytest.mark.asyncio
    async def test_init_success(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {
                "tenantId": "tenant-1",
                "clientId": "client-1",
                "clientSecret": "secret-1",
                "hasAdminConsent": True,
            }
        })

        with patch("app.connectors.sources.microsoft.outlook.connector.ExternalMSGraphClient") as mock_ext_client, \
             patch("app.connectors.sources.microsoft.outlook.connector.OutlookCalendarContactsDataSource"), \
             patch("app.connectors.sources.microsoft.outlook.connector.UsersGroupsDataSource"), \
             patch("app.connectors.sources.microsoft.outlook.connector.load_graph_models", new_callable=AsyncMock) as mock_load, \
             patch("app.connectors.sources.microsoft.outlook.connector.load_connector_filters", new_callable=AsyncMock) as mock_filters:
            mock_filters.return_value = (MagicMock(), MagicMock())
            mock_ext_client.build_with_config = MagicMock()

            # Mock test_connection_and_access
            connector.test_connection_and_access = AsyncMock(return_value=True)

            result = await connector.init()
            assert result is True
            mock_load.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_init_failure_no_config(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value=None)

        result = await connector.init()
        assert result is False


# ===========================================================================
# OutlookConnector._get_credentials
# ===========================================================================


class TestGetCredentials:

    @pytest.mark.asyncio
    async def test_get_credentials_success(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {
                "tenantId": "t1",
                "clientId": "c1",
                "clientSecret": "s1",
                "hasAdminConsent": True,
            }
        })

        creds = await connector._get_credentials("conn-outlook-1")
        assert creds.tenant_id == "t1"
        assert creds.client_id == "c1"
        assert creds.client_secret == "s1"
        assert creds.has_admin_consent is True

    @pytest.mark.asyncio
    async def test_get_credentials_no_config_raises(self):
        connector = _make_connector()
        connector.config_service.get_config = AsyncMock(return_value=None)

        with pytest.raises(ValueError, match="not found"):
            await connector._get_credentials("conn-outlook-1")


# ===========================================================================
# OutlookConnector.test_connection_and_access
# ===========================================================================


class TestTestConnectionAndAccess:

    @pytest.mark.asyncio
    async def test_returns_false_when_clients_not_initialized(self):
        connector = _make_connector()
        connector.external_outlook_client = None
        connector.external_users_client = None
        connector.credentials = None

        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_incomplete_credentials_say_which_fields_to_enter(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector.credentials = OutlookCredentials(
            tenant_id="", client_id="c1", client_secret="s1"
        )

        with pytest.raises(ConnectorInitError, match="Tenant"):
            await connector.test_connection_and_access()

    @staticmethod
    def _probed_connector(users=None, folders=None, groups=None) -> OutlookConnector:
        """A connector whose /users, /users/{id}/mailFolders and /groups probes answer as given."""
        connector = _make_connector()
        connector.credentials = OutlookCredentials(
            tenant_id="t1", client_id="c1", client_secret="s1"
        )
        ok = MagicMock(success=True, error=None)
        ok.data.value = [MagicMock(id="u-1")]
        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(return_value=users or ok)
        connector.external_users_client.groups_list_groups = AsyncMock(return_value=groups or ok)
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_list_mail_folders = AsyncMock(return_value=folders or ok)
        return connector

    @pytest.mark.asyncio
    async def test_passes_when_users_mail_and_groups_can_be_read(self) -> None:
        connector = self._probed_connector()

        assert await connector.test_connection_and_access() is True
        connector.external_outlook_client.users_list_mail_folders.assert_awaited_once_with(user_id="u-1", top=1)
        connector.external_users_client.groups_list_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_user_without_a_mailbox_does_not_fail_the_mail_check(self) -> None:
        no_mailbox = MagicMock(success=False, error="APIError Code: 404 MailboxNotEnabledForRESTAPI")

        assert await self._probed_connector(folders=no_mailbox).test_connection_and_access() is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("probe", "permission"), [
        ("users", "User.Read.All"), ("folders", "Mail.Read"), ("groups", "Group.Read.All"),
    ])
    async def test_a_refused_probe_names_the_missing_permission(self, probe, permission) -> None:
        refused = MagicMock(success=False, error="APIError Code: 403 Authorization_RequestDenied")

        connector = self._probed_connector(**{probe: refused})

        with pytest.raises(ConnectorInitError, match=f"{permission}.*admin consent"):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("code", "hint"), [
        ("AADSTS7000215", "client secret is wrong"),
        ("AADSTS7000222", "client secret has expired"),
        ("AADSTS700016", r"Application \(Client\) ID"),
        ("AADSTS90002", r"Tenant\) ID was not found"),
    ])
    async def test_a_rejected_sign_in_says_what_to_fix(self, code, hint) -> None:
        failed = MagicMock(success=False, error=f"Users Groups API call failed: {code}: something went wrong")

        connector = self._probed_connector(users=failed)

        with pytest.raises(ConnectorInitError, match=hint):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_returns_false_on_api_exception(self):
        connector = _make_connector()
        connector.credentials = OutlookCredentials(
            tenant_id="t1", client_id="c1", client_secret="s1"
        )
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(side_effect=Exception("Network error"))

        result = await connector.test_connection_and_access()
        assert result is False


# ===========================================================================
# OutlookConnector._populate_user_cache
# ===========================================================================


class TestPopulateUserCache:

    @pytest.mark.asyncio
    async def test_populates_cache(self):
        connector = _make_connector()
        user1 = AppUser(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_id="su1",
            email="user1@example.com",
            full_name="User One",
        )
        connector._get_all_users_external = AsyncMock(return_value=OutlookUserListing([user1]))

        await connector._populate_user_cache()
        assert "user1@example.com" in connector._user_cache
        assert connector._user_cache["user1@example.com"] == "su1"

    @pytest.mark.asyncio
    async def test_cache_is_reused_within_ttl(self):
        connector = _make_connector()
        connector._user_cache = {"cached@example.com": "cached-id"}
        connector._user_cache_timestamp = int(datetime.now(timezone.utc).timestamp())
        connector._get_all_users_external = AsyncMock()

        await connector._populate_user_cache()
        # Should NOT call external API since cache is still valid
        connector._get_all_users_external.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_user_read_raises_and_keeps_the_cache(self) -> None:
        # Groups are built from this cache; an emptied one would drop every member.
        connector = _make_connector()
        connector._user_cache = {"kept@example.com": "kept-id"}
        connector._get_all_users_external = AsyncMock(side_effect=Exception("API error"))
        with pytest.raises(Exception, match="API error"):
            await connector._populate_user_cache()
        assert connector._user_cache == {"kept@example.com": "kept-id"}

    @pytest.mark.asyncio
    async def test_a_given_user_list_is_used_without_reading_users_again(self) -> None:
        connector = _make_connector()
        connector._user_cache = {"cached@example.com": "cached-id"}
        connector._user_cache_timestamp = int(datetime.now(timezone.utc).timestamp())
        connector._get_all_users_external = AsyncMock()
        user = AppUser(app_name=Connectors.OUTLOOK, connector_id="conn-1", source_user_id="su1",
                       email="User1@Example.com", full_name="User One")

        await connector._populate_user_cache([user])

        connector._get_all_users_external.assert_not_awaited()
        assert connector._user_cache == {"user1@example.com": "su1"}


# ===========================================================================
# OutlookConnector._get_user_id_from_email
# ===========================================================================


class TestGetUserIdFromEmail:

    @pytest.mark.asyncio
    async def test_returns_user_id_from_cache(self):
        connector = _make_connector()
        connector._user_cache = {"test@example.com": "uid-1"}
        connector._user_cache_timestamp = int(datetime.now(timezone.utc).timestamp())

        connector._get_all_users_external = AsyncMock(return_value=[])

        result = await connector._get_user_id_from_email("test@example.com")
        assert result == "uid-1"

    @pytest.mark.asyncio
    async def test_returns_none_for_unknown_email(self):
        connector = _make_connector()
        connector._user_cache = {}
        connector._user_cache_timestamp = int(datetime.now(timezone.utc).timestamp())
        connector._get_all_users_external = AsyncMock(return_value=[])

        result = await connector._get_user_id_from_email("unknown@example.com")
        assert result is None


# ===========================================================================
# OutlookConnector.run_sync
# ===========================================================================


class TestRunSync:

    @pytest.mark.asyncio
    @patch("app.connectors.sources.microsoft.outlook.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_raises_when_clients_not_initialized(self, mock_filters):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        
        connector = _make_connector()
        connector.external_outlook_client = None
        connector.external_users_client = None

        with pytest.raises(Exception, match="not initialized"):
            await connector.run_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.microsoft.outlook.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_calls_sync_steps(self, mock_filters):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector._reinitialize_client_if_needed = AsyncMock()

        connector._list_shared_mailboxes = AsyncMock(return_value=None)
        connector._known_shared_mailbox_ids = AsyncMock(return_value=set())
        mock_users = [MagicMock(email="user@example.com", source_user_id="su1")]
        connector._sync_users = AsyncMock(return_value=mock_users)
        connector._sync_user_groups = AsyncMock(return_value=[])
        connector._sync_group_conversations = AsyncMock()

        async def mock_process_users(*args, **kwargs):
            return
            yield  # noqa: E275 - Make it an async generator

        connector._process_users = mock_process_users

        await connector.run_sync()

        connector._sync_users.assert_awaited_once()
        connector._sync_user_groups.assert_awaited_once()
        connector._sync_group_conversations.assert_awaited_once()


# ===========================================================================
# OutlookConnector._safe_get_attr helper
# ===========================================================================


# ===========================================================================
# OutlookConnector._get_all_users_external
# ===========================================================================


class TestGetAllUsersExternal:

    @pytest.mark.asyncio
    async def test_single_page_of_users(self):
        connector = _make_connector()
        mock_user = MagicMock()
        mock_user.display_name = "Alice Smith"
        mock_user.given_name = "Alice"
        mock_user.surname = "Smith"
        mock_user.mail = "alice@example.com"
        mock_user.user_principal_name = "alice@example.com"
        mock_user.id = "user-1"

        mock_data = MagicMock()
        mock_data.value = [mock_user]
        mock_data.odata_next_link = None

        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        users = await connector._get_all_users_external()
        assert len(users) == 1
        assert users[0].full_name == "Alice Smith"
        assert users[0].email == "alice@example.com"

    @pytest.mark.asyncio
    async def test_no_client_raises(self):
        connector = _make_connector()
        connector.external_users_client = None
        with pytest.raises(Exception, match="not initialized"):
            await connector._get_all_users_external()

    @pytest.mark.asyncio
    async def test_api_failure_raises(self):
        # A page-1 failure must surface, not masquerade as an empty tenant.
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_make_graph_response(success=False, error="Error")
        )
        with pytest.raises(Exception, match="page 1"):
            await connector._get_all_users_external()

    @pytest.mark.asyncio
    async def test_excludes_azure_ad_guests(self):
        connector = _make_connector()

        member = MagicMock()
        member.display_name = "Member User"
        member.given_name = "Member"
        member.surname = "User"
        member.mail = "member@test.com"
        member.user_principal_name = "member@test.com"
        member.id = "member-1"
        member.user_type = "Member"

        guest = MagicMock()
        guest.display_name = "Guest User"
        guest.given_name = "Guest"
        guest.surname = "User"
        guest.mail = "guest@test.com"
        guest.user_principal_name = "guest@test.com"
        guest.id = "guest-1"
        guest.user_type = "Guest"

        mock_data = MagicMock()
        mock_data.value = [member, guest]
        mock_data.odata_next_link = None

        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        users = await connector._get_all_users_external()
        assert [u.email for u in users] == ["member@test.com"]


# ===========================================================================
# OutlookConnector._reinitialize_client_if_needed
# ===========================================================================


class TestReinitializeClientIfNeeded:

    @pytest.mark.asyncio
    async def test_no_rebuild_when_transport_alive(self):
        connector = _make_connector()
        connector.external_client = MagicMock()
        connector.external_client.get_client.return_value.credential.get_token = AsyncMock()
        outlook_before = connector.external_outlook_client = MagicMock()
        users_before = connector.external_users_client = MagicMock()

        with patch("app.connectors.sources.microsoft.outlook.connector.ExternalMSGraphClient") as mock_ext:
            await connector._reinitialize_client_if_needed()
            mock_ext.build_with_config.assert_not_called()

        assert connector.external_outlook_client is outlook_before
        assert connector.external_users_client is users_before

    @pytest.mark.asyncio
    async def test_rebuilds_when_transport_closed(self):
        connector = _make_connector()
        connector.credentials = OutlookCredentials(
            tenant_id="t1", client_id="c1", client_secret="s1"
        )

        old_client = MagicMock()
        old_client.get_client.return_value.credential.get_token = AsyncMock(
            side_effect=Exception("HTTP transport has already been closed")
        )
        old_client.get_client.return_value.close = AsyncMock()
        connector.external_client = old_client

        new_client = MagicMock()
        new_client.get_client.return_value.credential.get_token = AsyncMock()

        with patch("app.connectors.sources.microsoft.outlook.connector.ExternalMSGraphClient") as mock_ext, \
             patch("app.connectors.sources.microsoft.outlook.connector.OutlookCalendarContactsDataSource") as mock_outlook_ds, \
             patch("app.connectors.sources.microsoft.outlook.connector.UsersGroupsDataSource") as mock_users_ds:
            mock_ext.build_with_config.return_value = new_client

            await connector._reinitialize_client_if_needed()

            mock_ext.build_with_config.assert_called_once()
            old_client.get_client.return_value.close.assert_awaited_once()
            assert connector.external_client is new_client
            assert connector.external_outlook_client is mock_outlook_ds.return_value
            assert connector.external_users_client is mock_users_ds.return_value


# ===========================================================================
# OutlookConnector._get_all_microsoft_365_groups
# ===========================================================================


class TestGetAllMicrosoft365Groups:

    @pytest.mark.asyncio
    async def test_filters_unified_mail_enabled_groups(self):
        connector = _make_connector()

        group1 = MagicMock()
        group1.group_types = ["Unified"]
        group1.mail_enabled = True
        group1.mailEnabled = True
        group1.id = "g1"

        group2 = MagicMock()
        group2.group_types = ["DynamicMembership"]
        group2.mail_enabled = False
        group2.mailEnabled = False
        group2.id = "g2"

        mock_data = MagicMock()
        mock_data.value = [group1, group2]
        mock_data.odata_next_link = None

        connector.external_users_client = MagicMock()
        connector.external_users_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        groups = await connector._get_all_microsoft_365_groups()
        # Only group1 (Unified + mail_enabled) should pass
        assert len(groups) == 1

    @pytest.mark.asyncio
    async def test_no_client_raises(self) -> None:
        connector = _make_connector()
        connector.external_users_client = None
        with pytest.raises(Exception, match="not initialized"):
            await connector._get_all_microsoft_365_groups()


# ===========================================================================
# OutlookConnector._get_group_members
# ===========================================================================


class TestGetGroupMembers:

    @pytest.mark.asyncio
    async def test_fetches_members(self):
        connector = _make_connector()

        member = MagicMock()
        member.mail = "alice@example.com"
        member.display_name = "Alice"
        member.id = "m1"

        first, second = MagicMock(), MagicMock()
        first.value, first.odata_next_link = [member], "https://graph/next"
        second.value, second.odata_next_link = [member], None

        connector.external_users_client = MagicMock()
        builder = connector.external_users_client.client.groups.by_group_id.return_value.transitive_members
        builder.get = AsyncMock(return_value=first)
        builder.with_url.return_value.get = AsyncMock(return_value=second)

        members = await connector._get_group_members("g1")
        assert len(members) == 2
        builder.with_url.assert_called_once_with("https://graph/next")

    @pytest.mark.asyncio
    async def test_api_failure_raises_microsofts_error(self) -> None:
        from msgraph.generated.models.o_data_errors.o_data_error import ODataError

        connector = _make_connector()
        connector.external_users_client = MagicMock()
        refusal = ODataError()
        refusal.response_status_code = 403
        builder = connector.external_users_client.client.groups.by_group_id.return_value.transitive_members
        builder.get = AsyncMock(side_effect=refusal)
        with pytest.raises(ODataError):
            await connector._get_group_members("g1")


# ===========================================================================
# OutlookConnector._get_user_groups
# ===========================================================================


class TestGetUserGroups:

    @pytest.mark.asyncio
    async def test_returns_groups(self):
        connector = _make_connector()
        mock_data = MagicMock()
        mock_data.value = [{"id": "g1", "displayName": "Group 1"}]

        connector.external_users_client = MagicMock()
        connector.external_users_client.groups_list_member_of = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        groups = await connector._get_user_groups("user-1")
        assert len(groups) == 1

    @pytest.mark.asyncio
    async def test_no_client_returns_empty(self):
        connector = _make_connector()
        connector.external_users_client = None
        result = await connector._get_user_groups("user-1")
        assert result == []


# ===========================================================================
# OutlookConnector._transform_group_to_record_group
# ===========================================================================


class TestTransformGroupToRecordGroup:

    def test_successful_transform(self):
        connector = _make_connector()
        group = MagicMock()
        group.id = "g1"
        group.display_name = "Engineering"
        group.mail = "eng@example.com"
        group.created_date_time = None

        result = connector._transform_group_to_record_group(group)
        assert result is not None
        assert result.name == "Engineering"
        assert result.external_group_id == "g1"
        assert result.group_type == RecordGroupType.GROUP_MAILBOX
        assert "eng@example.com" in result.description

    def test_no_group_id_returns_none(self):
        connector = _make_connector()
        group = MagicMock(spec=[])  # No attributes
        result = connector._transform_group_to_record_group(group)
        assert result is None


# ===========================================================================
# OutlookConnector._determine_folder_filter_strategy
# ===========================================================================


class TestDetermineFolderFilterStrategy:

    def test_scenario1_no_selection_custom_enabled(self):
        """Nothing selected + custom enabled -> sync all but Deleted Items."""
        connector = _make_connector()
        from app.connectors.core.registry.filters import FilterCollection
        connector.sync_filters = FilterCollection()

        folder_names, mode = connector._determine_folder_filter_strategy()
        assert folder_names == ["Deleted Items"]
        assert mode == "exclude"

    def test_scenario2_no_selection_custom_disabled(self):
        """Nothing selected + custom disabled -> sync only standard."""
        connector = _make_connector()
        mock_filters = MagicMock()

        # No folder selection
        folders_filter = MagicMock()
        folders_filter.is_empty.return_value = True

        # Custom folders disabled
        custom_filter = MagicMock()
        custom_filter.is_empty.return_value = False
        custom_filter.get_value.return_value = False

        def get_filter(key):
            from app.connectors.core.registry.filters import SyncFilterKey
            if key == SyncFilterKey.FOLDERS:
                return folders_filter
            elif key == SyncFilterKey.CUSTOM_FOLDERS:
                return custom_filter
            return None

        mock_filters.get = MagicMock(side_effect=get_filter)
        connector.sync_filters = mock_filters

        folder_names, mode = connector._determine_folder_filter_strategy()
        assert folder_names == [f for f in STANDARD_OUTLOOK_FOLDERS if f != "Deleted Items"]
        assert mode == "include"

    def test_scenario3_selected_folders_no_custom(self):
        """Selected standard folders + custom disabled -> include only selected."""
        connector = _make_connector()
        mock_filters = MagicMock()

        folders_filter = MagicMock()
        folders_filter.is_empty.return_value = False
        folders_filter.get_value.return_value = ["Inbox", "Sent Items"]

        custom_filter = MagicMock()
        custom_filter.is_empty.return_value = False
        custom_filter.get_value.return_value = False

        def get_filter(key):
            from app.connectors.core.registry.filters import SyncFilterKey
            if key == SyncFilterKey.FOLDERS:
                return folders_filter
            elif key == SyncFilterKey.CUSTOM_FOLDERS:
                return custom_filter
            return None

        mock_filters.get = MagicMock(side_effect=get_filter)
        connector.sync_filters = mock_filters

        folder_names, mode = connector._determine_folder_filter_strategy()
        assert folder_names == ["Inbox", "Sent Items"]
        assert mode == "include"

    @pytest.mark.parametrize(
        ("custom", "expected"),
        [(False, ([], "include")), (True, (STANDARD_OUTLOOK_FOLDERS, "exclude"))],
    )
    def test_not_in_every_standard_folder(self, custom, expected) -> None:
        """NOT_IN selects the other standard folders; excluding all of them keeps none."""
        from app.connectors.core.registry.filters import (
            Filter,
            FilterCollection,
            FilterType,
            MultiselectOperator,
            SyncFilterKey,
        )
        connector = _make_connector()
        connector.sync_filters = FilterCollection(filters=[
            Filter(key=SyncFilterKey.FOLDERS.value, type=FilterType.MULTISELECT,
                   operator=MultiselectOperator.NOT_IN, value=list(STANDARD_OUTLOOK_FOLDERS)),
            Filter(key=SyncFilterKey.CUSTOM_FOLDERS.value, type=FilterType.BOOLEAN,
                   operator="is", value=custom),
        ])

        assert connector._determine_folder_filter_strategy() == expected


# ===========================================================================
# OutlookConnector._sync_group_conversations
# ===========================================================================


class TestSyncGroupConversations:

    @pytest.mark.asyncio
    async def test_no_client_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = None
        with pytest.raises(Exception, match="not initialized"):
            await connector._sync_group_conversations([MagicMock()])

    @pytest.mark.asyncio
    async def test_empty_groups_returns(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        await connector._sync_group_conversations([])
        # Should not raise

    @pytest.mark.asyncio
    async def test_syncs_group_conversations(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector._sync_single_group_conversations = AsyncMock(return_value=5)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_group_id="g1",
            name="Engineering",
        )

        await connector._sync_group_conversations([group])
        connector._sync_single_group_conversations.assert_awaited_once()


# ===========================================================================
# OutlookConnector._get_group_threads
# ===========================================================================


class TestGetGroupThreads:

    @pytest.mark.asyncio
    async def test_get_threads_success(self):
        connector = _make_connector()
        mock_data = MagicMock()
        mock_data.value = [MagicMock(id="thread-1", topic="Test")]
        mock_data.odata_next_link = None
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_list_threads = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        threads = await connector._get_group_threads("g1")
        assert len(threads) == 1

    @pytest.mark.asyncio
    async def test_get_threads_with_timestamp_filters_client_side(self) -> None:
        """Graph rejects $filter on threads (501), so the timestamp filters locally."""
        connector = _make_connector()
        mock_data = MagicMock()
        mock_data.value = [
            MagicMock(id="old", last_delivered_date_time=datetime(2023, 12, 31, tzinfo=timezone.utc)),
            MagicMock(id="new", last_delivered_date_time=datetime(2024, 1, 2, tzinfo=timezone.utc)),
            MagicMock(id="edge", last_delivered_date_time=datetime(2024, 1, 1, tzinfo=timezone.utc)),
            MagicMock(id="undated", last_delivered_date_time=None),
        ]
        mock_data.odata_next_link = None
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_list_threads = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        threads = await connector._get_group_threads("g1", "2024-01-01T00:00:00Z")
        assert [t.id for t in threads] == ["new", "edge", "undated"]
        call_kwargs = connector.external_outlook_client.groups_list_threads.call_args[1]
        assert "filter" not in call_kwargs

    @pytest.mark.asyncio
    async def test_get_threads_follows_next_link(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(value=[MagicMock(id="t1")], odata_next_link="https://graph/next")
        page2 = MagicMock(value=[MagicMock(id="t2")], odata_next_link=None)
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_list_threads = AsyncMock(side_effect=[
            _make_graph_response(success=True, data=page1),
            _make_graph_response(success=True, data=page2),
        ])

        threads = await connector._get_group_threads("g1")
        assert [t.id for t in threads] == ["t1", "t2"]
        calls = connector.external_outlook_client.groups_list_threads.call_args_list
        assert calls[0][1]["next_url"] is None
        assert calls[1][1]["next_url"] == "https://graph/next"

    @pytest.mark.asyncio
    async def test_get_threads_api_failure_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_list_threads = AsyncMock(
            return_value=_make_graph_response(success=False, error="Forbidden")
        )
        with pytest.raises(Exception, match="Forbidden"):
            await connector._get_group_threads("g1")


# ===========================================================================
# OutlookConnector._get_thread_posts
# ===========================================================================


class TestGetThreadPosts:

    @pytest.mark.asyncio
    async def test_get_posts_success(self):
        connector = _make_connector()
        mock_data = MagicMock()
        mock_data.value = [{"id": "post-1"}, {"id": "post-2"}]
        mock_data.odata_next_link = None
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_list_posts = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        posts = await connector._get_thread_posts("g1", "thread-1")
        assert len(posts) == 2

    @pytest.mark.asyncio
    async def test_get_posts_follows_next_link(self) -> None:
        connector = _make_connector()
        page1 = MagicMock(value=[{"id": "p1"}], odata_next_link="https://graph/next")
        page2 = MagicMock(value=[{"id": "p2"}], odata_next_link=None)
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_list_posts = AsyncMock(side_effect=[
            _make_graph_response(success=True, data=page1),
            _make_graph_response(success=True, data=page2),
        ])

        posts = await connector._get_thread_posts("g1", "thread-1")
        assert posts == [{"id": "p1"}, {"id": "p2"}]
        assert connector.external_outlook_client.groups_threads_list_posts.call_args[1]["next_url"] == "https://graph/next"

    @pytest.mark.asyncio
    async def test_get_posts_failure_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_list_posts = AsyncMock(
            return_value=_make_graph_response(success=False, error="Not found")
        )
        with pytest.raises(Exception, match="Not found"):
            await connector._get_thread_posts("g1", "thread-1")


# ===========================================================================
# OutlookConnector._download_group_post_attachment
# ===========================================================================


class TestDownloadGroupPostAttachment:

    @pytest.mark.asyncio
    async def test_download_success(self):
        connector = _make_connector()
        content = b"Hello PDF"

        other = MagicMock(id="a0", content_bytes=b"other", size=5)
        wanted = MagicMock(id="a1", content_bytes=content, size=len(content))
        mock_data = MagicMock(attachments=[other, wanted])

        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._download_group_post_attachment("g1", "t1", "p1", "a1")
        assert result == content
        call_kwargs = connector.external_outlook_client.groups_threads_get_post.call_args[1]
        assert call_kwargs["expand"] == ["attachments"]

    @pytest.mark.asyncio
    async def test_attachment_missing_from_post_is_not_found(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(
                success=True, data=MagicMock(attachments=[MagicMock(id="other", size=1)])
            )
        )
        with pytest.raises(HTTPException) as exc_info:
            await connector._download_group_post_attachment("g1", "t1", "p1", "a1")
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_download_failure_returns_empty_bytes(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=False)
        )
        with pytest.raises(RuntimeError):
            await connector._download_group_post_attachment("g1", "t1", "p1", "a1")


# ===========================================================================
# OutlookConnector._find_parent_by_conversation_index_from_db
# ===========================================================================


class TestFindParentByConversationIndex:

    @pytest.mark.asyncio
    async def test_no_conversation_index(self):
        connector = _make_connector()
        user = MagicMock()
        result = await connector._find_parent_by_conversation_index_from_db("", "thread-1", "org-1", user)
        assert result is None

    @pytest.mark.asyncio
    async def test_root_message_returns_none(self):
        """Root messages (22 bytes or less) have no parent."""
        import base64
        connector = _make_connector()
        user = MagicMock()
        # 22 bytes = root message
        root_index = base64.b64encode(b"A" * 22).decode()
        result = await connector._find_parent_by_conversation_index_from_db(root_index, "thread-1", "org-1", user)
        assert result is None

    @pytest.mark.asyncio
    async def test_finds_parent_in_db(self):
        """Non-root messages search for parent in DB."""
        import base64
        connector = _make_connector()
        user = MagicMock()
        user.user_id = "u1"

        # 27 bytes = non-root (22 header + 5 child)
        child_index = base64.b64encode(b"A" * 27).decode()

        # Mock DB to return parent record
        mock_parent = MagicMock()
        mock_parent.id = "parent-record-id"

        connector.data_entities_processor.get_record_by_conversation_index = AsyncMock(return_value=mock_parent)

        result = await connector._find_parent_by_conversation_index_from_db(child_index, "thread-1", "org-1", user)
        assert result == "parent-record-id"


# ===========================================================================
# OutlookConnector._create_all_thread_edges_for_user
# ===========================================================================


class TestCreateAllThreadEdges:

    @pytest.mark.asyncio
    async def test_no_records_returns_zero(self):
        connector = _make_connector()
        user = MagicMock(email="u@example.com")
        result = await connector._create_all_thread_edges_for_user("org-1", user, [])
        assert result == 0

    @pytest.mark.asyncio
    async def test_creates_edges_for_records_with_parents(self):
        connector = _make_connector()
        user = MagicMock(email="u@example.com")

        record = MagicMock()
        record.conversation_index = "some_index"
        record.thread_id = "thread-1"
        record.id = "record-1"

        connector._find_parent_by_conversation_index_from_db = AsyncMock(return_value="parent-id")

        result = await connector._create_all_thread_edges_for_user("org-1", user, [record])
        assert result == 1


# ===========================================================================
# OutlookConnector._get_child_folders_recursive
# ===========================================================================


class TestGetChildFoldersRecursive:

    @pytest.mark.asyncio
    async def test_no_children_returns_empty(self):
        connector = _make_connector()
        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.child_folder_count = 0

        result = await connector._get_child_folders_recursive("user-1", folder)
        assert result == []

    @pytest.mark.asyncio
    async def test_recursive_fetch(self):
        connector = _make_connector()

        parent = MagicMock()
        parent.id = "f1"
        parent.display_name = "Parent"
        parent.child_folder_count = 1

        child = MagicMock()
        child.id = "f2"
        child.display_name = "Child"
        child.child_folder_count = 0

        connector.external_outlook_client = MagicMock()
        response_data = MagicMock()
        response_data.value = [child]
        response_data.odata_next_link = None
        connector.external_outlook_client.users_mail_folders_list_child_folders = AsyncMock(
            return_value=_make_graph_response(success=True, data=response_data)
        )

        result = await connector._get_child_folders_recursive("user-1", parent)
        assert len(result) == 1


# ===========================================================================
# OutlookConnector._sync_user_groups (full flow)
# ===========================================================================


class TestSyncUserGroupsFull:

    @pytest.mark.asyncio
    async def test_handles_deleted_group(self):
        """Groups marked as deleted trigger on_user_group_deleted."""
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector._user_cache = {}

        deleted_group = MagicMock()
        deleted_group.id = "g1"
        deleted_group.display_name = "Deleted Group"
        deleted_group.additional_data = {"@removed": {"reason": "deleted"}}
        deleted_group.group_types = ["Unified"]
        deleted_group.mail_enabled = True
        deleted_group.mailEnabled = True

        connector._get_all_microsoft_365_groups = AsyncMock(return_value=[deleted_group])
        _stub_sync_points(connector)

        await connector._sync_user_groups()
        connector.data_entities_processor.on_user_group_deleted.assert_awaited_once()


# ===========================================================================
# Deep Sync: _sync_single_group_conversations
# ===========================================================================


class TestSyncSingleGroupConversations:

    @pytest.mark.asyncio
    async def test_no_threads_returns_zero(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.group_conversations_sync_point = MagicMock()
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.group_conversations_sync_point.update_sync_point = AsyncMock()

        connector._get_group_threads = AsyncMock(return_value=[])

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_group_id="g1",
            name="Engineering",
        )

        result = await connector._sync_single_group_conversations(group)
        assert result == 0

    @pytest.mark.asyncio
    async def test_threads_with_posts_processed(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.group_conversations_sync_point = MagicMock()
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.group_conversations_sync_point.update_sync_point = AsyncMock()

        thread = MagicMock()
        thread.id = "thread-1"
        connector._get_group_threads = AsyncMock(return_value=[thread])
        connector._process_group_thread = AsyncMock(return_value=3)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_group_id="g1",
            name="Engineering",
        )

        result = await connector._sync_single_group_conversations(group)
        assert result == 3
        connector.group_conversations_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_threads_with_last_sync_timestamp(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.group_conversations_sync_point = MagicMock()
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(
            return_value={'last_sync_timestamp': '2024-06-01T12:00:00Z'}
        )
        connector.group_conversations_sync_point.update_sync_point = AsyncMock()

        connector._get_group_threads = AsyncMock(return_value=[])

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_group_id="g1",
            name="Engineering",
        )

        result = await connector._sync_single_group_conversations(group)
        assert result == 0

    @pytest.mark.asyncio
    async def test_thread_error_continues(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.group_conversations_sync_point = MagicMock()
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.group_conversations_sync_point.update_sync_point = AsyncMock()

        thread1 = MagicMock()
        thread1.id = "t1"
        thread2 = MagicMock()
        thread2.id = "t2"
        connector._get_group_threads = AsyncMock(return_value=[thread1, thread2])
        connector._process_group_thread = AsyncMock(side_effect=[Exception("API fail"), 2])

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_group_id="g1",
            name="Engineering",
        )

        result = await connector._sync_single_group_conversations(group)
        assert result == 2

    @pytest.mark.asyncio
    async def test_invalid_timestamp_falls_back_to_full_sync(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.group_conversations_sync_point = MagicMock()
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(
            return_value={'last_sync_timestamp': 'not-a-date'}
        )
        connector.group_conversations_sync_point.update_sync_point = AsyncMock()

        connector._get_group_threads = AsyncMock(return_value=[])

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK,
            connector_id="conn-1",
            source_user_group_id="g1",
            name="Engineering",
        )

        result = await connector._sync_single_group_conversations(group)
        # Should call without filter since timestamp was invalid
        connector._get_group_threads.assert_awaited_once_with("g1", None, None)


# ===========================================================================
# Deep Sync: _process_group_thread
# ===========================================================================


class TestProcessGroupThread:

    @pytest.mark.asyncio
    async def test_no_thread_id_returns_zero(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        thread = MagicMock(id=None)
        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        result = await connector._process_group_thread("org-1", group, thread)
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_posts_returns_zero(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        thread = MagicMock()
        thread.id = "thread-1"
        connector._get_thread_posts = AsyncMock(return_value=[])

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        result = await connector._process_group_thread("org-1", group, thread)
        assert result == 0

    @pytest.mark.asyncio
    async def test_posts_filtered_by_timestamp(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        thread = MagicMock()
        thread.id = "thread-1"
        thread.topic = "Test Topic"

        # 2 posts: one old, one new
        old_post = MagicMock()
        old_post.id = "post-old"
        old_post.received_date_time = "2024-01-01T00:00:00Z"
        old_post.has_attachments = False

        new_post = MagicMock()
        new_post.id = "post-new"
        new_post.received_date_time = "2024-07-01T00:00:00Z"
        new_post.has_attachments = False

        connector._get_thread_posts = AsyncMock(return_value=[old_post, new_post])

        # Mock _process_group_post to return a valid update
        mock_record = MagicMock()
        update = MagicMock()
        update.record = mock_record
        update.new_permissions = []
        connector._process_group_post = AsyncMock(return_value=update)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        # With last_sync_timestamp = 2024-06-01, only new_post should be processed
        result = await connector._process_group_thread(
            "org-1", group, thread, "2024-06-01T00:00:00Z"
        )
        assert result == 1

    @pytest.mark.asyncio
    async def test_posts_with_attachments_processed(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        thread = MagicMock()
        thread.id = "thread-1"
        thread.topic = "Topic"

        post = MagicMock()
        post.id = "post-1"
        post.received_date_time = None
        post.has_attachments = True
        post.conversation_thread_id = "thread-1"

        connector._get_thread_posts = AsyncMock(return_value=[post])

        mock_record = MagicMock()
        update = MagicMock()
        update.record = mock_record
        update.new_permissions = []
        connector._process_group_post = AsyncMock(return_value=update)

        attachment_record = MagicMock()
        connector._process_group_post_attachments = AsyncMock(
            return_value=[(attachment_record, [])]
        )

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        result = await connector._process_group_thread("org-1", group, thread)
        assert result == 2  # 1 post + 1 attachment

    @pytest.mark.asyncio
    async def test_post_processing_error_fails_thread(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        thread = MagicMock()
        thread.id = "thread-1"
        thread.topic = "Topic"

        post1 = MagicMock()
        post1.id = "post-bad"
        post1.received_date_time = None
        post1.has_attachments = False

        post2 = MagicMock()
        post2.id = "post-good"
        post2.received_date_time = None
        post2.has_attachments = False

        connector._get_thread_posts = AsyncMock(return_value=[post1, post2])

        good_update = MagicMock()
        good_update.record = MagicMock()
        good_update.new_permissions = []
        connector._process_group_post = AsyncMock(
            side_effect=[Exception("Error"), good_update]
        )

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        # A failed post fails the thread so the group cursor is kept and the post retried.
        with pytest.raises(Exception, match="Error"):
            await connector._process_group_thread("org-1", group, thread)
        connector.data_entities_processor.on_new_records.assert_not_awaited()


# ===========================================================================
# Deep Sync: _process_users and _process_user_emails
# ===========================================================================


class TestProcessUsersDeep:

    @pytest.mark.asyncio
    async def test_process_users_yields_per_user(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        user1 = MagicMock()
        user1.email = "u1@test.com"
        user1.source_user_id = "su1"

        connector._process_user_emails = AsyncMock(return_value="Processed 5 items across 2 folders")

        results = []
        async for status in connector._process_users("org-1", [user1]):
            results.append(status)

        assert len(results) == 1
        assert "5 items" in results[0]

    @pytest.mark.asyncio
    async def test_process_users_error_yields_failure(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        user1 = MagicMock()
        user1.email = "u1@test.com"
        user1.source_user_id = "su1"

        connector._process_user_emails = AsyncMock(side_effect=Exception("Timeout"))

        results = []
        async for status in connector._process_users("org-1", [user1]):
            results.append(status)

        assert len(results) == 1
        assert "Failed" in results[0]

    @pytest.mark.asyncio
    async def test_process_user_emails_no_folders(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        user = MagicMock()
        user.email = "u@test.com"
        user.source_user_id = "su1"

        connector._sync_user_folders = AsyncMock(return_value=[])

        result = await connector._process_user_emails("org-1", user)
        assert "No folders" in result

    @pytest.mark.asyncio
    async def test_process_user_emails_with_folders_and_messages(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        user = MagicMock()
        user.email = "u@test.com"
        user.source_user_id = "su1"

        folder = MagicMock()
        folder.id = "folder-1"
        folder.display_name = "Inbox"

        connector._sync_user_folders = AsyncMock(return_value=[folder])
        connector._process_single_folder_messages = AsyncMock(return_value=(5, [MagicMock()]))
        connector._create_all_thread_edges_for_user = AsyncMock(return_value=2)

        result = await connector._process_user_emails("org-1", user)
        assert "5" in result


# ===========================================================================
# Deep Sync: _process_single_folder_messages
# ===========================================================================


class TestProcessSingleFolderMessages:

    @pytest.mark.asyncio
    async def test_no_messages_returns_zero(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.email_delta_sync_point = MagicMock()
        connector.email_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.email_delta_sync_point.update_sync_point = AsyncMock()

        from app.connectors.sources.microsoft.outlook.connector import (
            MessagesDeltaResult,
        )
        connector._get_all_messages_delta_external = _delta_pages(MessagesDeltaResult(messages=[], delta_link=None))

        user = MagicMock()
        user.email = "u@test.com"
        user.source_user_id = "su1"
        user.user_id = "uid1"

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"

        count, records = await connector._process_single_folder_messages("org-1", user, folder)
        assert count == 0
        assert records == []

    @pytest.mark.asyncio
    async def test_messages_batched_and_processed(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        connector.email_delta_sync_point = MagicMock()
        connector.email_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.email_delta_sync_point.update_sync_point = AsyncMock()

        msg1 = MagicMock()
        msg1.id = "m1"
        msg1.has_attachments = False

        from app.connectors.sources.microsoft.outlook.connector import (
            MessagesDeltaResult,
        )
        connector._get_all_messages_delta_external = _delta_pages(MessagesDeltaResult(
                messages=[msg1],
                delta_link='https://graph.microsoft.com/v1.0/delta'
            ))

        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
        mock_record = MagicMock()
        mock_record.record_type = RecordType.MAIL
        update = RecordUpdate(
            record=mock_record, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=[], external_record_id="m1",
        )
        connector._process_single_message = AsyncMock(return_value=([update], True))

        user = MagicMock()
        user.email = "u@test.com"
        user.source_user_id = "su1"
        user.user_id = "uid1"

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"

        count, records = await connector._process_single_folder_messages("org-1", user, folder)
        assert count == 1
        assert len(records) == 1

    @pytest.mark.asyncio
    async def test_deleted_message_processed(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()

        connector.email_delta_sync_point = MagicMock()
        connector.email_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.email_delta_sync_point.update_sync_point = AsyncMock()

        msg = MagicMock()
        msg.id = "m-del"
        msg.additional_data = {"@removed": {"reason": "deleted"}}

        from app.connectors.sources.microsoft.outlook.connector import (
            MessagesDeltaResult,
        )
        connector._get_all_messages_delta_external = _delta_pages(MessagesDeltaResult(messages=[msg], delta_link=None))

        connector._process_single_message = AsyncMock(return_value=([], True))

        user = MagicMock()
        user.email = "u@test.com"
        user.source_user_id = "su1"
        user.user_id = "uid1"

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"

        count, records = await connector._process_single_folder_messages("org-1", user, folder)
        assert count == 0


# ===========================================================================
# Deep Sync: _process_single_message
# ===========================================================================


class TestProcessSingleMessage:

    @pytest.mark.asyncio
    async def test_deleted_message(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        msg = MagicMock()
        msg.id = "m-del"
        msg.additional_data = {"@removed": {"reason": "deleted"}}

        mock_tx = MagicMock()
        mock_tx.delete_record_by_external_id = AsyncMock()
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        user = MagicMock()
        user.email = "u@test.com"
        user.user_id = "uid1"

        updates, ok = await connector._process_single_message("org-1", user, msg, "f1", "Inbox")
        assert [(u.external_record_id, u.is_deleted) for u in updates] == [("m-del", True)]
        assert ok is True

    @pytest.mark.asyncio
    async def test_new_message_without_attachments(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        msg = MagicMock()
        msg.id = "m1"
        msg.additional_data = {}
        msg.has_attachments = False

        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
        mock_update = RecordUpdate(
            record=MagicMock(), is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=[], external_record_id="m1",
        )
        connector._process_single_email_with_folder = AsyncMock(return_value=mock_update)

        user = MagicMock()
        user.email = "u@test.com"
        user.user_id = "uid1"

        updates, ok = await connector._process_single_message("org-1", user, msg, "f1", "Inbox")
        assert (len(updates), ok) == (1, True)

    @pytest.mark.asyncio
    async def test_new_message_with_attachments(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        msg = MagicMock()
        msg.id = "m1"
        msg.additional_data = {}
        msg.has_attachments = True
        msg.web_link = "https://outlook.com/m1"

        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
        mock_update = RecordUpdate(
            record=MagicMock(), is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=[], external_record_id="m1",
        )
        connector._process_single_email_with_folder = AsyncMock(return_value=mock_update)

        att_update = RecordUpdate(
            record=MagicMock(), is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=[], external_record_id="att-1",
        )
        connector._extract_email_permissions = AsyncMock(return_value=[])
        connector._process_email_attachments_with_folder = AsyncMock(return_value=[att_update])

        user = MagicMock()
        user.email = "u@test.com"
        user.user_id = "uid1"
        user.source_user_id = "su1"

        updates, ok = await connector._process_single_message("org-1", user, msg, "f1", "Inbox")
        assert (len(updates), ok) == (2, True)

    @pytest.mark.asyncio
    async def test_message_error_returns_empty(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        msg = MagicMock()
        msg.id = "m-err"
        msg.additional_data = {}
        msg.has_attachments = False

        connector._process_single_email_with_folder = AsyncMock(side_effect=Exception("Fail"))

        user = MagicMock()
        user.email = "u@test.com"
        user.user_id = "uid1"

        updates, ok = await connector._process_single_message("org-1", user, msg, "f1", "Inbox")
        assert (len(updates), ok) == (0, False)


# ===========================================================================
# Deep Sync: _process_single_email_with_folder
# ===========================================================================


class TestProcessSingleEmailWithFolder:

    @pytest.mark.asyncio
    async def test_new_email_record_created(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        msg = MagicMock()
        msg.id = "m1"
        msg.subject = "Test Subject"
        msg.change_key = "etag-1"
        msg.body_preview = ""
        msg.created_date_time = datetime(2024, 1, 1, tzinfo=timezone.utc)
        msg.last_modified_date_time = datetime(2024, 6, 1, tzinfo=timezone.utc)
        msg.web_link = "https://outlook.com/m1"
        msg.from_ = None
        msg.to_recipients = []
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.conversation_id = "conv-1"
        msg.internet_message_id = "imid-1"
        msg.conversation_index = "ci-1"

        connector._get_existing_record = AsyncMock(return_value=None)
        connector._extract_email_permissions = AsyncMock(return_value=[])
        connector._extract_email_from_recipient = MagicMock(return_value="sender@test.com")

        result = await connector._process_single_email_with_folder(
            "org-1", "user@test.com", msg, "folder-1", "Inbox"
        )

        assert result is not None
        assert result.is_new is True
        assert result.record.record_name == "Test Subject"

    @pytest.mark.asyncio
    async def test_existing_email_content_changed(self, caplog) -> None:
        connector = _make_connector()
        connector.logger = logging.getLogger("test.outlook.mail_lines")
        caplog.set_level(logging.DEBUG, logger="test.outlook.mail_lines")
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        msg = MagicMock()
        msg.id = "m2"
        msg.subject = "Updated Subject"
        msg.change_key = "new-etag"
        msg.body_preview = ""
        msg.created_date_time = datetime(2024, 1, 1, tzinfo=timezone.utc)
        msg.last_modified_date_time = datetime(2024, 6, 1, tzinfo=timezone.utc)
        msg.web_link = "https://outlook.com/m2"
        msg.from_ = None
        msg.to_recipients = []
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.conversation_id = "conv-1"
        msg.internet_message_id = "imid-1"
        msg.conversation_index = "ci-1"

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "old-etag"
        existing.external_record_group_id = "folder-1"
        existing.version = 1

        connector._get_existing_record = AsyncMock(return_value=existing)
        connector._extract_email_permissions = AsyncMock(return_value=[])
        connector._extract_email_from_recipient = MagicMock(return_value="sender@test.com")

        result = await connector._process_single_email_with_folder(
            "org-1", "user@test.com", msg, "folder-1", "Inbox"
        )

        assert result is not None
        assert result.is_updated is True
        assert result.content_changed is True
        logged_line(caplog.records, logging.DEBUG, "Email m2 content changed")
        assert not [r for r in caplog.records if r.levelno == logging.INFO and "m2" in r.getMessage()]

    @pytest.mark.asyncio
    async def test_existing_email_moved_to_different_folder(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        msg = MagicMock()
        msg.id = "m3"
        msg.subject = "Moved Email"
        msg.change_key = "same-etag"
        msg.body_preview = ""
        msg.created_date_time = datetime(2024, 1, 1, tzinfo=timezone.utc)
        msg.last_modified_date_time = datetime(2024, 6, 1, tzinfo=timezone.utc)
        msg.web_link = "https://outlook.com/m3"
        msg.from_ = None
        msg.to_recipients = []
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.conversation_id = "conv-1"
        msg.internet_message_id = "imid-1"
        msg.conversation_index = "ci-1"

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "same-etag"
        existing.external_record_group_id = "old-folder-id"
        existing.version = 1

        connector._get_existing_record = AsyncMock(return_value=existing)
        connector._extract_email_permissions = AsyncMock(return_value=[])
        connector._extract_email_from_recipient = MagicMock(return_value="sender@test.com")

        result = await connector._process_single_email_with_folder(
            "org-1", "user@test.com", msg, "new-folder-id", "Sent Items"
        )

        assert result is not None
        assert result.is_updated is True
        assert result.metadata_changed is True


# ===========================================================================
# Deep Sync: _sync_users
# ===========================================================================


class TestSyncUsersDeep:

    @pytest.mark.asyncio
    async def test_sync_users_filters_active(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()

        enterprise_user = AppUser(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_id="su1", email="active@test.com", full_name="Active User",
        )
        listing = OutlookUserListing([enterprise_user])
        listing.listed_ids = {"su1"}  # a complete read
        connector._get_all_users_external = AsyncMock(return_value=listing)
        connector.data_entities_processor.get_app_user_links = AsyncMock(return_value=[])

        active_user = MagicMock()
        active_user.email = "active@test.com"
        active_user.source_user_id = None
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[active_user])

        users = await connector._sync_users()
        assert len(users) == 1
        assert users[0].source_user_id == "su1"
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()
        # The user cache comes from the same list: /users is read once per run.
        connector._get_all_users_external.assert_awaited_once()
        assert connector._user_cache == {"active@test.com": "su1"}


# ===========================================================================
# Deep Sync: _sync_user_groups (full flow, add groups)
# ===========================================================================


class TestSyncUserGroupsDeepFlow:

    @pytest.mark.asyncio
    async def test_processes_normal_groups_with_members(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector._user_cache = {"alice@test.com": "su-alice"}

        group = MagicMock()
        group.id = "g1"
        group.display_name = "Team"
        group.description = "Team group"
        group.additional_data = {}
        group.mail = "team@test.com"
        group.mail_nickname = "team"

        member = MagicMock()
        member.mail = "alice@test.com"
        member.display_name = "Alice"
        member.id = "m1"
        member.user_principal_name = "alice@test.com"

        connector._get_all_microsoft_365_groups = AsyncMock(return_value=[group])
        connector._get_group_members = AsyncMock(return_value=[member])
        _stub_sync_points(connector)

        await connector._sync_user_groups()

        connector.data_entities_processor.on_new_user_groups.assert_awaited()
        connector.data_entities_processor.on_new_record_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_member_is_written_with_the_account_id_it_was_checked_as(self) -> None:
        """A reindex may refresh the user cache while the members are read; if the address now names another
        account there, the member is not written under that other account's id."""
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector._user_cache = {"alice@test.com": "acc-old"}
        group = MagicMock(id="g1", display_name="Team", description="", additional_data={}, mail=None,
                          mail_nickname=None)
        member = MagicMock(mail="alice@test.com", display_name="Alice", id="acc-old",
                           user_principal_name="alice@test.com")

        async def members(_group_id: str) -> list:
            connector._user_cache = {"alice@test.com": "acc-new"}       # refreshed meanwhile
            return [member]

        connector._get_all_microsoft_365_groups = AsyncMock(return_value=[group])
        connector._get_group_members = members
        _stub_sync_points(connector)

        await connector._sync_user_groups()

        written = [u.source_user_id for call in connector.data_entities_processor.on_new_user_groups.await_args_list
                   for _, users in call.args[0] for u in users]
        assert "acc-new" not in written

    @pytest.mark.asyncio
    async def test_no_groups_returns_empty(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()

        connector._get_all_microsoft_365_groups = AsyncMock(return_value=[])
        _stub_sync_points(connector)

        result = await connector._sync_user_groups()
        assert result == []
        # No early return: the empty inventory is still recorded.
        connector.group_conversations_sync_point.update_sync_point.assert_awaited_once()


# ===========================================================================
# _sync_user_groups — groups_filter (IN / NOT_IN)
# ===========================================================================


def _make_groups_filter(operator_str, mails):
    """Return a mock Filter object for the GROUPS sync filter."""
    from app.connectors.core.registry.filters import MultiselectOperator
    f = MagicMock()
    f.is_empty.return_value = False
    f.get_value.return_value = list(mails)
    operator = MultiselectOperator.IN if operator_str == "in" else MultiselectOperator.NOT_IN
    f.get_operator.return_value = operator
    return f


def _make_sync_filters_with_groups(operator_str, mails):
    """Return a mock FilterCollection that returns a groups filter."""
    from app.connectors.core.registry.filters import SyncFilterKey
    groups_filter = _make_groups_filter(operator_str, mails)
    mock_fc = MagicMock()

    def _get(key):
        if key == SyncFilterKey.GROUPS:
            return groups_filter
        return None

    mock_fc.get = MagicMock(side_effect=_get)
    return mock_fc


class TestSyncUserGroupsFilter:

    def _setup_connector(self, groups, operator_str=None, filter_mails=None):
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector._user_cache = {}
        connector._get_all_microsoft_365_groups = AsyncMock(return_value=groups)
        connector._get_group_members = AsyncMock(return_value=[])
        _stub_sync_points(connector)

        if operator_str is not None:
            connector.sync_filters = _make_sync_filters_with_groups(operator_str, filter_mails)
        else:
            from app.connectors.core.registry.filters import FilterCollection
            connector.sync_filters = FilterCollection()

        return connector

    @pytest.mark.asyncio
    async def test_a_member_naming_the_deleted_account_at_a_reused_address_is_not_written(self) -> None:
        """Outside-diff: the member's object id is checked before the cached id of its address is used; the processor
        writes the membership by address, so the old account's membership would go to the new account."""
        groups = [_make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com")]
        connector = self._setup_connector(groups)
        connector.source_accounts.reused = {"ana@contoso.com": "new-oid"}
        connector._user_cache = {"ana@contoso.com": "new-oid", "bo@contoso.com": "bo-oid"}

        def member(oid: str, email: str) -> MagicMock:
            return MagicMock(id=oid, mail=email, user_principal_name=email, display_name=email)

        connector._get_group_members = AsyncMock(return_value=[member("old-oid", "ana@contoso.com"), member("bo-oid", "bo@contoso.com")])
        connector.data_entities_processor.on_new_user_groups = AsyncMock()

        await connector._sync_user_groups()

        (batch,) = connector.data_entities_processor.on_new_user_groups.await_args.args
        ((_, members),) = batch
        assert [m.email for m in members] == ["bo@contoso.com"]

    @pytest.mark.asyncio
    async def test_members_are_kept_as_stored_while_the_account_state_cannot_be_read(self) -> None:
        groups = [_make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com")]
        connector = self._setup_connector(groups)
        connector.source_accounts.admission_failed = True
        connector.data_entities_processor.on_new_user_groups = AsyncMock()
        connector.data_entities_processor.note_kept_user_group = AsyncMock()

        await connector._sync_user_groups()

        connector.data_entities_processor.note_kept_user_group.assert_awaited_once()
        assert not connector.data_entities_processor.on_new_user_groups.await_args or \
            connector.data_entities_processor.on_new_user_groups.await_args.args[0] == []

    @pytest.mark.asyncio
    async def test_no_filter_syncs_all_groups(self):
        """When no groups filter is set all fetched groups are synced."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com"),
            _make_mock_group(group_id="g2", display_name="Sales", mail="sales@contoso.com"),
        ]
        connector = self._setup_connector(groups)

        result = await connector._sync_user_groups()

        assert len(result) == 2
        ids = {g.source_user_group_id for g in result}
        assert ids == {"g1", "g2"}

    @pytest.mark.asyncio
    async def test_in_filter_keeps_only_selected_groups(self):
        """IN operator: only groups whose mail is in the filter set are synced."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com"),
            _make_mock_group(group_id="g2", display_name="Sales", mail="sales@contoso.com"),
            _make_mock_group(group_id="g3", display_name="HR", mail="hr@contoso.com"),
        ]
        connector = self._setup_connector(groups, "in", ["eng@contoso.com", "hr@contoso.com"])

        result = await connector._sync_user_groups()

        assert len(result) == 2
        ids = {g.source_user_group_id for g in result}
        assert ids == {"g1", "g3"}

    @pytest.mark.asyncio
    async def test_not_in_filter_excludes_selected_groups(self):
        """NOT_IN operator: groups whose mail is in the filter set are excluded."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com"),
            _make_mock_group(group_id="g2", display_name="Sales", mail="sales@contoso.com"),
            _make_mock_group(group_id="g3", display_name="HR", mail="hr@contoso.com"),
        ]
        connector = self._setup_connector(groups, "not_in", ["sales@contoso.com"])

        result = await connector._sync_user_groups()

        assert len(result) == 2
        ids = {g.source_user_group_id for g in result}
        assert ids == {"g1", "g3"}

    @pytest.mark.asyncio
    async def test_in_filter_case_insensitive(self):
        """IN operator matches are case-insensitive."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="Engineering@Contoso.COM"),
            _make_mock_group(group_id="g2", display_name="Sales", mail="sales@contoso.com"),
        ]
        connector = self._setup_connector(groups, "in", ["engineering@contoso.com"])

        result = await connector._sync_user_groups()

        assert len(result) == 1
        assert result[0].source_user_group_id == "g1"

    @pytest.mark.asyncio
    async def test_not_in_filter_case_insensitive(self):
        """NOT_IN operator exclusion is case-insensitive."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="Engineering@Contoso.COM"),
            _make_mock_group(group_id="g2", display_name="Sales", mail="sales@contoso.com"),
        ]
        connector = self._setup_connector(groups, "not_in", ["engineering@contoso.com"])

        result = await connector._sync_user_groups()

        assert len(result) == 1
        assert result[0].source_user_group_id == "g2"

    @pytest.mark.asyncio
    async def test_in_filter_excludes_group_with_no_mail(self):
        """IN operator: group with mail=None cannot match, so it is excluded."""
        groups = [
            _make_mock_group(group_id="g1", display_name="No-Mail Group", mail=None),
            _make_mock_group(group_id="g2", display_name="Engineering", mail="eng@contoso.com"),
        ]
        connector = self._setup_connector(groups, "in", ["eng@contoso.com"])

        result = await connector._sync_user_groups()

        assert len(result) == 1
        assert result[0].source_user_group_id == "g2"

    @pytest.mark.asyncio
    async def test_not_in_filter_passes_group_with_no_mail(self):
        """NOT_IN operator: group with mail=None cannot be in the exclusion set, so it passes."""
        groups = [
            _make_mock_group(group_id="g1", display_name="No-Mail Group", mail=None),
            _make_mock_group(group_id="g2", display_name="Sales", mail="sales@contoso.com"),
        ]
        connector = self._setup_connector(groups, "not_in", ["sales@contoso.com"])

        result = await connector._sync_user_groups()

        assert len(result) == 1
        assert result[0].source_user_group_id == "g1"

    @pytest.mark.asyncio
    async def test_in_filter_no_match_returns_empty(self):
        """IN operator with no matching groups returns an empty list."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com"),
        ]
        connector = self._setup_connector(groups, "in", ["nonexistent@contoso.com"])

        result = await connector._sync_user_groups()

        assert result == []

    @pytest.mark.asyncio
    async def test_not_in_filter_excludes_all_returns_empty(self):
        """NOT_IN operator that excludes every group returns an empty list."""
        groups = [
            _make_mock_group(group_id="g1", display_name="Engineering", mail="eng@contoso.com"),
        ]
        connector = self._setup_connector(groups, "not_in", ["eng@contoso.com"])

        result = await connector._sync_user_groups()

        assert result == []


# ===========================================================================
# Deep Sync: _extract_email_permissions
# ===========================================================================


class TestExtractEmailPermissions:

    @pytest.mark.asyncio
    async def test_owner_found_in_recipients(self):
        connector = _make_connector()

        msg = MagicMock()
        msg.to_recipients = [MagicMock()]
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.from_ = None

        connector._extract_email_from_recipient = MagicMock(return_value="owner@test.com")

        perms = await connector._extract_email_permissions(msg, "rec-1", "owner@test.com")
        assert perms == []

    @pytest.mark.asyncio
    async def test_owner_not_in_recipients_added(self):
        connector = _make_connector()

        msg = MagicMock()
        msg.to_recipients = [MagicMock()]
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.from_ = None

        connector._extract_email_from_recipient = MagicMock(return_value="other@test.com")

        perms = await connector._extract_email_permissions(msg, "rec-1", "owner@test.com")
        assert perms == []

    @pytest.mark.asyncio
    async def test_empty_recipients(self):
        connector = _make_connector()

        msg = MagicMock()
        msg.to_recipients = []
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.from_ = None

        perms = await connector._extract_email_permissions(msg, "rec-1", "owner@test.com")
        assert perms == []


# ===========================================================================
# Deep Sync: _determine_folder_filter_strategy additional scenarios
# ===========================================================================


class TestDetermineFolderFilterStrategyDeep:

    def test_scenario4_selected_folders_with_custom_enabled(self):
        """Selected standard folders + custom enabled -> exclude non-selected standard."""
        connector = _make_connector()
        mock_filters = MagicMock()

        folders_filter = MagicMock()
        folders_filter.is_empty.return_value = False
        folders_filter.get_value.return_value = ["Inbox"]

        custom_filter = MagicMock()
        custom_filter.is_empty.return_value = False
        custom_filter.get_value.return_value = True

        def get_filter(key):
            from app.connectors.core.registry.filters import SyncFilterKey
            if key == SyncFilterKey.FOLDERS:
                return folders_filter
            elif key == SyncFilterKey.CUSTOM_FOLDERS:
                return custom_filter
            return None

        mock_filters.get = MagicMock(side_effect=get_filter)
        connector.sync_filters = mock_filters

        folder_names, mode = connector._determine_folder_filter_strategy()
        assert mode == "exclude"
        assert "Inbox" not in folder_names  # Inbox is selected, so not excluded

    def test_scenario5_all_standard_with_custom(self):
        """All standard folders + custom enabled -> sync everything."""
        connector = _make_connector()
        mock_filters = MagicMock()

        folders_filter = MagicMock()
        folders_filter.is_empty.return_value = False
        folders_filter.get_value.return_value = list(STANDARD_OUTLOOK_FOLDERS)

        custom_filter = MagicMock()
        custom_filter.is_empty.return_value = False
        custom_filter.get_value.return_value = True

        def get_filter(key):
            from app.connectors.core.registry.filters import SyncFilterKey
            if key == SyncFilterKey.FOLDERS:
                return folders_filter
            elif key == SyncFilterKey.CUSTOM_FOLDERS:
                return custom_filter
            return None

        mock_filters.get = MagicMock(side_effect=get_filter)
        connector.sync_filters = mock_filters

        folder_names, mode = connector._determine_folder_filter_strategy()
        assert folder_names is None
        assert mode is None


# ===========================================================================
# Deep Sync: _get_all_folders_for_user
# ===========================================================================


class TestGetAllFoldersForUser:

    @pytest.mark.asyncio
    async def test_no_client_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(Exception, match="not initialized"):
            await connector._get_all_folders_for_user("user-1")

    @pytest.mark.asyncio
    async def test_includes_nested_folders(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.child_folder_count = 0

        response_data = MagicMock()
        response_data.value = [folder]
        response_data.odata_next_link = None
        connector.external_outlook_client.users_list_mail_folders = AsyncMock(
            return_value=_make_graph_response(success=True, data=response_data)
        )
        connector._get_child_folders_recursive = AsyncMock(return_value=[])

        folders, top_level_ids = await connector._get_all_folders_for_user("user-1")
        assert len(folders) == 1
        assert folders[0].id in top_level_ids


# ===========================================================================
# Deep Sync: _transform_folder_to_record_group
# ===========================================================================


class TestTransformFolderToRecordGroup:

    def test_successful_transform(self):
        connector = _make_connector()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.parent_folder_id = "parent-id"

        user = MagicMock()
        user.email = "u@test.com"

        result = connector._transform_folder_to_record_group(folder, user, is_top_level=True)
        assert result is not None
        assert result.name == "Inbox"
        assert result.group_type == RecordGroupType.MAILBOX

    def test_a_folder_shown_alone_names_its_mailbox(self) -> None:
        connector = _make_connector()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.parent_folder_id = "parent-id"

        user = MagicMock()
        user.email = "sales@test.com"

        result = connector._transform_folder_to_record_group(
            folder, user, is_top_level=True, own_readers=True, shown_alone=True
        )
        assert result.name == "Inbox (sales@test.com)"
        assert result.short_name == "Inbox"

    def test_no_folder_id_returns_none(self):
        connector = _make_connector()

        folder = MagicMock(spec=[])
        user = MagicMock()
        user.email = "u@test.com"

        result = connector._transform_folder_to_record_group(folder, user, is_top_level=False)
        assert result is None


# ===========================================================================
# Deep Sync: _get_existing_record
# ===========================================================================


class TestGetExistingRecord:

    @pytest.mark.asyncio
    async def test_returns_record(self):
        connector = _make_connector()
        mock_record = MagicMock()

        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=mock_record)

        result = await connector._get_existing_record("org-1", "ext-1")
        assert result == mock_record

    @pytest.mark.asyncio
    async def test_db_error_raises_instead_of_reading_as_new(self) -> None:
        """None would save an existing mail again under a fresh record id."""
        connector = _make_connector()

        connector.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=Exception("DB error"))

        with pytest.raises(Exception, match="DB error"):
            await connector._get_existing_record("org-1", "ext-1")


# ===========================================================================
# Deep Sync: _augment_email_html_with_metadata
# ===========================================================================


class TestAugmentEmailHtml:

    def test_adds_metadata_div(self):
        connector = _make_connector()

        record = MagicMock()
        record.from_email = "sender@test.com"
        record.to_emails = ["to@test.com"]
        record.cc_emails = []
        record.bcc_emails = []
        record.subject = "Test Subject"

        result = connector._augment_email_html_with_metadata("<p>Hello</p>", record)
        assert "email-metadata" in result
        assert "sender@test.com" in result
        assert "<p>Hello</p>" in result

    def test_no_metadata_returns_original(self):
        connector = _make_connector()

        record = MagicMock()
        record.from_email = None
        record.to_emails = []
        record.cc_emails = []
        record.bcc_emails = []
        record.subject = None

        result = connector._augment_email_html_with_metadata("<p>Hello</p>", record)
        assert result == "<p>Hello</p>"

# =============================================================================
# Merged from test_outlook_connector_full_coverage.py
# =============================================================================

def _make_mock_deps_fullcov():
    logger = logging.getLogger("test.outlook.full")
    data_entities_processor = MagicMock()
    data_entities_processor.org_id = "org-outlook-1"
    data_entities_processor.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    data_entities_processor.on_new_app_users = AsyncMock()
    data_entities_processor.on_new_user_groups = AsyncMock()
    data_entities_processor.on_new_records = AsyncMock()
    data_entities_processor.on_new_record_groups = AsyncMock()
    data_entities_processor.on_record_deleted = AsyncMock()
    data_entities_processor.on_user_group_deleted = AsyncMock()
    data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
    data_entities_processor.on_updated_record_permissions = AsyncMock()
    data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    data_entities_processor.get_record_by_conversation_index = AsyncMock(return_value=None)
    data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value=None)
    data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=None)
    data_entities_processor.delete_record_by_external_id = AsyncMock()
    data_entities_processor.reindex_existing_records = AsyncMock()

    data_store_provider = runs_in_its_transaction(MagicMock())

    config_service = MagicMock()
    config_service.get_config = AsyncMock()

    return logger, data_entities_processor, data_store_provider, config_service


def _make_connector():
    logger, dep, dsp, cs = _make_mock_deps_fullcov()
    return stub_source_accounts(OutlookConnector(logger, dep, dsp, cs, "conn-outlook-1", "team", "test-user-id"))


def _make_graph_response(success=True, data=None, error=None):
    resp = MagicMock()
    resp.success = success
    resp.data = data
    resp.error = error
    return resp


def _make_user(email="user@test.com", source_user_id="su1", user_id="uid1"):
    user = MagicMock()
    user.email = email
    user.source_user_id = source_user_id
    user.user_id = user_id
    user.full_name = "Test User"
    return user


def _make_mail_record(**kwargs):
    defaults = dict(
        id=str(uuid.uuid4()),
        org_id="org-outlook-1",
        record_name="Test Email",
        record_type=RecordType.MAIL,
        external_record_id="ext-mail-1",
        external_revision_id="etag-1",
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.OUTLOOK,
        connector_id="conn-outlook-1",
        source_created_at=None,
        source_updated_at=None,
        weburl="https://outlook.com/mail/1",
        mime_type=MimeTypes.HTML.value,
        external_record_group_id="folder-1",
        record_group_type=RecordGroupType.MAILBOX,
        subject="Test Email",
        from_email="sender@test.com",
        to_emails=["to@test.com"],
        cc_emails=[],
        bcc_emails=[],
        thread_id="conv-1",
        is_parent=False,
        internet_message_id="imid-1",
        conversation_index="ci-1",
    )
    defaults.update(kwargs)
    return MailRecord(**defaults)


def _make_file_record(**kwargs):
    defaults = dict(
        id=str(uuid.uuid4()),
        org_id="org-outlook-1",
        record_name="attachment.pdf",
        record_type=RecordType.FILE,
        external_record_id="ext-att-1",
        external_revision_id="att-etag-1",
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.OUTLOOK,
        connector_id="conn-outlook-1",
        source_created_at=None,
        source_updated_at=None,
        mime_type=MimeTypes.PDF,
        parent_external_record_id="ext-mail-1",
        parent_record_type=RecordType.MAIL,
        external_record_group_id="folder-1",
        record_group_type=RecordGroupType.MAILBOX,
        weburl="https://outlook.com/mail/1",
        is_file=True,
        size_in_bytes=1024,
        extension="pdf",
    )
    defaults.update(kwargs)
    return FileRecord(**defaults)


# ===========================================================================
# stream_record
# ===========================================================================


class TestStreamRecord:

    @pytest.fixture(autouse=True)
    def mock_reinitialize(self):
        with patch(
            "app.connectors.sources.microsoft.outlook.connector.OutlookConnector._reinitialize_client_if_needed",
            new_callable=AsyncMock,
        ) as mock:
            yield mock

    @pytest.mark.asyncio
    async def test_stream_record_reinitializes_client(self, mock_reinitialize):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="group-1",
            thread_id="thread-1",
            external_record_id="post-1",
        )

        body_obj = MagicMock()
        body_obj.content = "<p>Group post body</p>"
        post_data = MagicMock()
        post_data.body = body_obj
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=post_data)
        )

        await connector.stream_record(record)
        mock_reinitialize.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stream_group_mail_success(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="group-1",
            thread_id="thread-1",
            external_record_id="post-1",
        )

        body_obj = MagicMock()
        body_obj.content = "<p>Group post body</p>"
        post_data = MagicMock()
        post_data.body = body_obj

        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=post_data)
        )

        resp = await connector.stream_record(record)
        assert resp is not None

    @pytest.mark.asyncio
    async def test_stream_group_mail_no_group_id_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id=None,
            thread_id="thread-1",
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 400
        assert "Missing group_id" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_stream_group_mail_no_thread_id_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="group-1",
            thread_id=None,
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 400
        assert "Missing thread_id" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_stream_group_mail_api_failure_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="group-1",
            thread_id="thread-1",
            external_record_id="post-1",
        )

        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=False, error="Not found")
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_stream_group_mail_no_post_raises_not_found(self):
        """Graph answered 200 with no post: must 404, not stream an empty body."""
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="group-1",
            thread_id="thread-1",
            external_record_id="post-1",
        )

        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=None)
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_stream_group_post_attachment(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        parent_record = MagicMock()
        parent_record.record_type = RecordType.GROUP_MAIL
        parent_record.external_record_group_id = "group-1"
        parent_record.thread_id = "thread-1"

        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=parent_record)

        record = _make_file_record(
            external_record_group_id="group-1",
            parent_external_record_id="post-1",
            record_group_type=RecordGroupType.GROUP_MAILBOX,
        )

        connector._download_group_post_attachment = AsyncMock(return_value=b"file data")

        with patch("app.connectors.sources.microsoft.outlook.connector.create_stream_record_response") as mock_stream:
            mock_stream.return_value = MagicMock()
            resp = await connector.stream_record(record)
            assert resp is not None

    @pytest.mark.asyncio
    async def test_stream_user_mail_success(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value="user@test.com")

        connector._get_user_id_from_email = AsyncMock(return_value="su1")

        body_obj = MagicMock()
        body_obj.content = "<p>Email body</p>"
        msg_data = MagicMock()
        msg_data.body = body_obj

        connector._get_message_by_id_external = AsyncMock(return_value=msg_data)

        record = _make_mail_record()

        resp = await connector.stream_record(record)
        assert resp is not None

    @pytest.mark.asyncio
    async def test_stream_user_mail_no_user_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value=None)

        record = _make_mail_record()

        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_stream_user_attachment(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value="user@test.com")

        connector._get_user_id_from_email = AsyncMock(return_value="su1")
        connector._open_attachment_stream = AsyncMock(return_value=httpx.Response(200, content=b"pdf bytes"))

        record = _make_file_record()

        with patch("app.connectors.sources.microsoft.outlook.connector.create_stream_record_response") as mock_stream:
            mock_stream.return_value = MagicMock()
            resp = await connector.stream_record(record)
            assert resp is not None

    @pytest.mark.asyncio
    async def test_stream_file_no_parent_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value="user@test.com")

        connector._get_user_id_from_email = AsyncMock(return_value="su1")

        record = _make_file_record(parent_external_record_id=None)

        with pytest.raises(HTTPException):
            await connector.stream_record(record)

    @pytest.mark.asyncio
    async def test_stream_no_client_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = None

        record = _make_mail_record()

        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_stream_unsupported_record_type_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value="user@test.com")

        connector._get_user_id_from_email = AsyncMock(return_value="su1")

        record = MagicMock()
        record.record_type = "UNKNOWN_TYPE"
        record.external_record_group_id = None
        record.parent_external_record_id = None
        record.id = "rec-1"

        with pytest.raises(HTTPException):
            await connector.stream_record(record)


# ===========================================================================
# reindex_records
# ===========================================================================


class TestReindexRecords:

    @pytest.mark.asyncio
    async def test_empty_records(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        await connector.reindex_records([])

    @pytest.mark.asyncio
    async def test_no_clients_raises(self):
        connector = _make_connector()
        connector.external_outlook_client = None
        connector.external_users_client = None

        record = _make_mail_record()
        with pytest.raises(Exception, match="not initialized"):
            await connector.reindex_records([record])

    @pytest.mark.asyncio
    async def test_reindex_user_mail_records(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector._populate_user_cache = AsyncMock()
        connector._reinitialize_client_if_needed = AsyncMock()

        record = _make_mail_record()

        connector._reindex_user_mailbox_records = AsyncMock(
            return_value=([(record, [])], [])
        )
        connector._reindex_group_mailbox_records = AsyncMock(
            return_value=([], [])
        )

        await connector.reindex_records([record])

        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_group_mail_records(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector._populate_user_cache = AsyncMock()
        connector._reinitialize_client_if_needed = AsyncMock()

        record = _make_mail_record(record_type=RecordType.GROUP_MAIL)

        connector._reindex_user_mailbox_records = AsyncMock(
            return_value=([], [])
        )
        connector._reindex_group_mailbox_records = AsyncMock(
            return_value=([], [record])
        )

        await connector.reindex_records([record])

        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_file_with_group_mail_parent(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector._populate_user_cache = AsyncMock()
        connector._reinitialize_client_if_needed = AsyncMock()

        parent_record = MagicMock()
        parent_record.record_type = RecordType.GROUP_MAIL

        mock_tx = MagicMock()
        mock_tx.get_record_by_external_id = AsyncMock(return_value=parent_record)
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        file_record = _make_file_record()

        connector._reindex_user_mailbox_records = AsyncMock(return_value=([], []))
        connector._reindex_group_mailbox_records = AsyncMock(return_value=([], []))

        await connector.reindex_records([file_record])

        connector._reindex_group_mailbox_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_combined_updated_and_non_updated(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector._populate_user_cache = AsyncMock()
        connector._reinitialize_client_if_needed = AsyncMock()

        updated_record = _make_mail_record()
        non_updated_record = _make_mail_record(external_record_id="ext-2")

        connector._reindex_user_mailbox_records = AsyncMock(
            return_value=([(updated_record, [])], [non_updated_record])
        )
        connector._reindex_group_mailbox_records = AsyncMock(
            return_value=([], [])
        )

        await connector.reindex_records([updated_record, non_updated_record])

        connector.data_entities_processor.on_new_records.assert_awaited_once()
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()


# ===========================================================================
# _reindex_user_mailbox_records
# ===========================================================================


class TestReindexUserMailboxRecords:

    @pytest.mark.asyncio
    async def test_empty_records(self):
        connector = _make_connector()
        updated, non_updated = await connector._reindex_user_mailbox_records([])
        assert updated == []
        assert non_updated == []

    @pytest.mark.asyncio
    async def test_groups_by_owner_email(self):
        connector = _make_connector()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value="user@test.com")

        record = _make_mail_record()
        connector._reindex_single_user_records = AsyncMock(return_value=([], [record]))

        updated, non_updated = await connector._reindex_user_mailbox_records([record])
        assert len(non_updated) == 1

    @pytest.mark.asyncio
    async def test_skips_records_without_owner(self):
        connector = _make_connector()

        connector.data_entities_processor.get_record_owner_source_user_email = AsyncMock(return_value=None)

        record = _make_mail_record()
        updated, non_updated = await connector._reindex_user_mailbox_records([record])
        assert updated == []
        assert non_updated == []


# ===========================================================================
# _reindex_single_user_records
# ===========================================================================


class TestReindexSingleUserRecords:

    @pytest.mark.asyncio
    async def test_no_user_id_returns_all_as_non_updated(self):
        connector = _make_connector()
        connector._get_user_id_from_email = AsyncMock(return_value=None)

        record = _make_mail_record()
        updated, non_updated = await connector._reindex_single_user_records("user@test.com", [record])
        assert updated == []
        assert non_updated == [record]

    @pytest.mark.asyncio
    async def test_record_updated_at_source(self):
        connector = _make_connector()
        connector._get_user_id_from_email = AsyncMock(return_value="su1")

        record = _make_mail_record()
        updated_record = _make_mail_record()
        perm = Permission(email="user@test.com", type=PermissionType.OWNER, entity_type=EntityType.USER)

        connector._check_and_fetch_updated_record = AsyncMock(
            return_value=(updated_record, [perm])
        )

        updated, non_updated = await connector._reindex_single_user_records("user@test.com", [record])
        assert len(updated) == 1
        assert len(non_updated) == 0

    @pytest.mark.asyncio
    async def test_record_not_updated_at_source(self):
        connector = _make_connector()
        connector._get_user_id_from_email = AsyncMock(return_value="su1")

        record = _make_mail_record()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)

        updated, non_updated = await connector._reindex_single_user_records("user@test.com", [record])
        assert len(updated) == 0
        assert len(non_updated) == 1

    @pytest.mark.asyncio
    async def test_record_check_error_continues(self):
        connector = _make_connector()
        connector._get_user_id_from_email = AsyncMock(return_value="su1")

        record1 = _make_mail_record()
        record2 = _make_mail_record(external_record_id="ext-2")

        connector._check_and_fetch_updated_record = AsyncMock(
            side_effect=[Exception("API error"), None]
        )

        updated, non_updated = await connector._reindex_single_user_records("user@test.com", [record1, record2])
        assert len(non_updated) == 1


# ===========================================================================
# _reindex_group_mailbox_records
# ===========================================================================


class TestReindexGroupMailboxRecords:

    @pytest.mark.asyncio
    async def test_empty_records(self):
        connector = _make_connector()
        updated, non_updated = await connector._reindex_group_mailbox_records([])
        assert updated == []
        assert non_updated == []

    @pytest.mark.asyncio
    async def test_updated_group_record(self):
        connector = _make_connector()

        record = _make_mail_record(record_type=RecordType.GROUP_MAIL)
        updated_record = _make_mail_record(record_type=RecordType.GROUP_MAIL)
        perm = Permission(external_id="g1", type=PermissionType.READ, entity_type=EntityType.GROUP)

        connector._check_and_fetch_updated_group_mail_record = AsyncMock(
            return_value=(updated_record, [perm])
        )

        updated, non_updated = await connector._reindex_group_mailbox_records([record])
        assert len(updated) == 1

    @pytest.mark.asyncio
    async def test_non_updated_group_record(self):
        connector = _make_connector()

        record = _make_mail_record(record_type=RecordType.GROUP_MAIL)
        connector._check_and_fetch_updated_group_mail_record = AsyncMock(return_value=None)

        updated, non_updated = await connector._reindex_group_mailbox_records([record])
        assert len(non_updated) == 1

    @pytest.mark.asyncio
    async def test_error_continues(self):
        connector = _make_connector()

        record = _make_mail_record(record_type=RecordType.GROUP_MAIL)
        connector._check_and_fetch_updated_group_mail_record = AsyncMock(
            side_effect=Exception("API error")
        )

        updated, non_updated = await connector._reindex_group_mailbox_records([record])
        assert len(updated) == 0
        assert len(non_updated) == 0


# ===========================================================================
# _check_and_fetch_updated_group_mail_record
# ===========================================================================


class TestCheckAndFetchUpdatedGroupMailRecord:

    @pytest.mark.asyncio
    async def test_group_mail_delegates_to_group_post(self):
        connector = _make_connector()
        record = _make_mail_record(record_type=RecordType.GROUP_MAIL)

        connector._check_and_fetch_updated_group_post = AsyncMock(return_value=None)

        result = await connector._check_and_fetch_updated_group_mail_record("org-1", record)
        connector._check_and_fetch_updated_group_post.assert_awaited_once()
        assert result is None

    @pytest.mark.asyncio
    async def test_file_delegates_to_group_post_attachment(self):
        connector = _make_connector()
        record = _make_file_record(record_type=RecordType.FILE)

        connector._check_and_fetch_updated_group_post_attachment = AsyncMock(return_value=None)

        result = await connector._check_and_fetch_updated_group_mail_record("org-1", record)
        connector._check_and_fetch_updated_group_post_attachment.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unexpected_record_type(self):
        connector = _make_connector()
        record = MagicMock()
        record.record_type = "UNEXPECTED"
        record.id = "rec-1"

        result = await connector._check_and_fetch_updated_group_mail_record("org-1", record)
        assert result is None


# ===========================================================================
# _check_and_fetch_updated_group_post
# ===========================================================================


class TestCheckAndFetchUpdatedGroupPost:

    @pytest.mark.asyncio
    async def test_missing_group_id_returns_none(self):
        connector = _make_connector()
        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id=None,
        )

        result = await connector._check_and_fetch_updated_group_post("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_missing_thread_id_returns_none(self):
        connector = _make_connector()
        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="g1",
            thread_id=None,
        )

        result = await connector._check_and_fetch_updated_group_post("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_api_failure_returns_none(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=False, error="Not found")
        )

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="g1",
            thread_id="t1",
        )

        result = await connector._check_and_fetch_updated_group_post("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_thread_not_found_returns_none(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=MagicMock())
        )
        connector._get_group_threads = AsyncMock(return_value=[])

        record = _make_mail_record(
            record_type=RecordType.GROUP_MAIL,
            external_record_group_id="g1",
            thread_id="t1",
        )

        result = await connector._check_and_fetch_updated_group_post("org-1", record)
        assert result is None


# ===========================================================================
# _check_and_fetch_updated_group_post_attachment
# ===========================================================================


class TestCheckAndFetchUpdatedGroupPostAttachment:

    @pytest.mark.asyncio
    async def test_no_parent_post_id(self):
        connector = _make_connector()
        record = _make_file_record(parent_external_record_id=None)

        result = await connector._check_and_fetch_updated_group_post_attachment("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_parent_not_group_mail(self):
        connector = _make_connector()

        parent = MagicMock()
        parent.record_type = RecordType.MAIL

        mock_tx = MagicMock()
        mock_tx.get_record_by_external_id = AsyncMock(return_value=parent)
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        record = _make_file_record()
        result = await connector._check_and_fetch_updated_group_post_attachment("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_attachment_not_found_returns_none(self):
        connector = _make_connector()

        parent = MagicMock()
        parent.record_type = RecordType.GROUP_MAIL
        parent.external_record_group_id = "g1"
        parent.thread_id = "t1"

        mock_tx = MagicMock()
        mock_tx.get_record_by_external_id = AsyncMock(return_value=parent)
        mock_tx.get_user_group_by_external_id = AsyncMock(return_value=None)
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        connector._get_group_post_attachments = AsyncMock(return_value=[])

        record = _make_file_record(
            external_record_group_id="g1",
            parent_external_record_id="post-1",
        )

        result = await connector._check_and_fetch_updated_group_post_attachment("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_attachment_not_updated_returns_none(self):
        connector = _make_connector()

        parent = MagicMock()
        parent.record_type = RecordType.GROUP_MAIL
        parent.external_record_group_id = "g1"
        parent.thread_id = "t1"

        mock_tx = MagicMock()
        mock_tx.get_record_by_external_id = AsyncMock(return_value=parent)
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        att = MagicMock()
        att.id = "ext-att-1"
        att.last_modified_date_time = None
        att.name = "file.pdf"
        att.content_type = "application/pdf"
        att.size = 1024

        connector._get_group_post_attachments = AsyncMock(return_value=[att])

        record = _make_file_record(
            external_record_group_id="g1",
            parent_external_record_id="post-1",
            source_updated_at=None,
        )

        result = await connector._check_and_fetch_updated_group_post_attachment("org-1", record)
        assert result is None


# ===========================================================================
# _check_and_fetch_updated_record
# ===========================================================================


class TestCheckAndFetchUpdatedRecord:

    @pytest.mark.asyncio
    async def test_mail_delegates_to_email(self):
        connector = _make_connector()
        record = _make_mail_record()
        connector._check_and_fetch_updated_email = AsyncMock(return_value=None)

        result = await connector._check_and_fetch_updated_record("org-1", "su1", "u@test.com", record)
        connector._check_and_fetch_updated_email.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_file_delegates_to_attachment(self):
        connector = _make_connector()
        record = _make_file_record()
        connector._check_and_fetch_updated_attachment = AsyncMock(return_value=None)

        result = await connector._check_and_fetch_updated_record("org-1", "su1", "u@test.com", record)
        connector._check_and_fetch_updated_attachment.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unsupported_record_type(self):
        connector = _make_connector()
        record = MagicMock()
        record.record_type = "UNSUPPORTED"
        record.id = "rec-1"

        result = await connector._check_and_fetch_updated_record("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        connector = _make_connector()
        record = _make_mail_record()
        connector._check_and_fetch_updated_email = AsyncMock(side_effect=Exception("API error"))

        result = await connector._check_and_fetch_updated_record("org-1", "su1", "u@test.com", record)
        assert result is None


# ===========================================================================
# _check_and_fetch_updated_email
# ===========================================================================


class TestCheckAndFetchUpdatedEmail:

    @pytest.mark.asyncio
    async def test_email_not_found_at_source(self):
        connector = _make_connector()
        connector._get_message_by_id_external = AsyncMock(return_value={})

        record = _make_mail_record()
        result = await connector._check_and_fetch_updated_email("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_email_not_updated(self):
        connector = _make_connector()

        msg = MagicMock()
        msg.id = "ext-mail-1"
        msg.subject = "Test"
        msg.change_key = "etag-1"
        msg.body_preview = ""
        msg.created_date_time = None
        msg.last_modified_date_time = None
        msg.web_link = ""
        msg.from_ = None
        msg.to_recipients = []
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.conversation_id = "conv-1"
        msg.internet_message_id = ""
        msg.conversation_index = ""

        connector._get_message_by_id_external = AsyncMock(return_value=msg)

        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
        mock_update = RecordUpdate(
            record=MagicMock(), is_new=False, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=[], external_record_id="ext-mail-1",
        )
        connector._process_single_email_with_folder = AsyncMock(return_value=mock_update)

        record = _make_mail_record()
        result = await connector._check_and_fetch_updated_email("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_email_updated_returns_tuple(self):
        connector = _make_connector()

        msg = MagicMock()
        connector._get_message_by_id_external = AsyncMock(return_value=msg)

        updated_record = _make_mail_record()
        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
        mock_update = RecordUpdate(
            record=updated_record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=True, permissions_changed=True,
            new_permissions=[Permission(email="u@test.com", type=PermissionType.OWNER, entity_type=EntityType.USER)],
            external_record_id="ext-mail-1",
        )
        connector._process_single_email_with_folder = AsyncMock(return_value=mock_update)

        record = _make_mail_record()
        result = await connector._check_and_fetch_updated_email("org-1", "su1", "u@test.com", record)
        assert result is not None
        assert len(result) == 2


# ===========================================================================
# _check_and_fetch_updated_attachment
# ===========================================================================


class TestCheckAndFetchUpdatedAttachment:

    @pytest.mark.asyncio
    async def test_no_parent_message_id(self):
        connector = _make_connector()
        record = _make_file_record(parent_external_record_id=None)

        result = await connector._check_and_fetch_updated_attachment("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_parent_message_not_found(self):
        connector = _make_connector()
        connector._get_message_by_id_external = AsyncMock(return_value={})

        record = _make_file_record()
        result = await connector._check_and_fetch_updated_attachment("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_attachment_not_found_in_message(self):
        connector = _make_connector()
        connector._get_message_by_id_external = AsyncMock(return_value=MagicMock())
        connector._get_message_attachments_external = AsyncMock(return_value=[])

        record = _make_file_record()
        result = await connector._check_and_fetch_updated_attachment("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_attachment_not_updated(self):
        connector = _make_connector()
        connector._get_message_by_id_external = AsyncMock(return_value=MagicMock())

        att = MagicMock()
        att.id = "ext-att-1"
        att.e_tag = "att-etag-1"
        connector._get_message_attachments_external = AsyncMock(return_value=[att])

        record = _make_file_record(external_revision_id="att-etag-1")
        result = await connector._check_and_fetch_updated_attachment("org-1", "su1", "u@test.com", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_attachment_updated(self):
        connector = _make_connector()
        msg = MagicMock()
        msg.web_link = "https://outlook.com/mail/1"
        connector._get_message_by_id_external = AsyncMock(return_value=msg)

        att = MagicMock()
        att.id = "ext-att-1"
        att.e_tag = "new-etag"
        att.name = "file.pdf"
        att.content_type = "application/pdf"
        att.last_modified_date_time = None
        att.size = 2048
        connector._get_message_attachments_external = AsyncMock(return_value=[att])
        connector._extract_email_permissions = AsyncMock(return_value=[])
        parent_mail = MagicMock()
        parent_mail.id = "parent-mail-id"
        connector._get_existing_record = AsyncMock(return_value=parent_mail)

        mock_attachment_record = _make_file_record()
        connector._create_attachment_record = AsyncMock(return_value=mock_attachment_record)

        record = _make_file_record(external_revision_id="old-etag")
        result = await connector._check_and_fetch_updated_attachment("org-1", "su1", "u@test.com", record)
        assert result is not None
        assert len(result) == 2


# ===========================================================================
# _get_message_by_id_external
# ===========================================================================


class TestGetMessageByIdExternal:

    @pytest.mark.asyncio
    async def test_success(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        mock_data = {"id": "m1", "subject": "Test"}
        connector.external_outlook_client.users_get_messages = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._get_message_by_id_external("su1", "m1")
        assert result == mock_data

    @pytest.mark.asyncio
    async def test_failure_returns_empty(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_get_messages = AsyncMock(
            return_value=_make_graph_response(success=False, error="Not found")
        )

        with pytest.raises(RuntimeError):
            await connector._get_message_by_id_external("su1", "m1")

    @pytest.mark.asyncio
    async def test_no_client_returns_empty(self):
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(HTTPException) as exc_info:
            await connector._get_message_by_id_external("su1", "m1")
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_get_messages = AsyncMock(
            side_effect=Exception("Network error")
        )

        with pytest.raises(Exception, match="Network error"):
            await connector._get_message_by_id_external("su1", "m1")


# ===========================================================================
# _download_attachment_external
# ===========================================================================


class TestOpenAttachmentStream:

    @pytest.mark.asyncio
    async def test_no_client(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(HTTPException) as exc_info:
            await connector._open_attachment_stream("su1", "m1", "a1")
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_a_refused_download_keeps_its_status(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_client = MagicMock()
        refused = httpx.Response(403)

        with patch("app.connectors.sources.microsoft.outlook.connector.open_graph_stream",
                   AsyncMock(return_value=refused)) as open_stream:
            with pytest.raises(HTTPException) as exc_info:
                await connector._open_attachment_stream("su1", "m 1", "a1")
        assert exc_info.value.status_code == 403
        assert open_stream.await_args.args[1] == "users/su1/messages/m%201/attachments/a1/$value"


# ===========================================================================
# _get_message_attachments_external
# ===========================================================================


class TestGetMessageAttachmentsExternal:

    @pytest.mark.asyncio
    async def test_success(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        mock_data = MagicMock()
        mock_data.value = [{"id": "a1"}, {"id": "a2"}]
        mock_data.odata_next_link = None

        connector.external_outlook_client.users_messages_list_attachments = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._get_message_attachments_external("su1", "m1")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_failure_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_messages_list_attachments = AsyncMock(
            return_value=_make_graph_response(success=False, error="Err")
        )

        with pytest.raises(Exception, match="Err"):
            await connector._get_message_attachments_external("su1", "m1")


# ===========================================================================
# handle_webhook_notification
# ===========================================================================


class TestHandleWebhookNotification:

    @pytest.mark.asyncio
    async def test_returns_true(self):
        connector = _make_connector()
        result = await connector.handle_webhook_notification("org-1", {"type": "update"})
        assert result is True


# ===========================================================================
# cleanup
# ===========================================================================


class TestCleanup:

    @pytest.mark.asyncio
    async def test_cleanup_clears_resources(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector.credentials = MagicMock()
        connector._user_cache = {"a@b.com": "id1"}
        connector._user_cache_timestamp = 12345

        mock_underlying = MagicMock()
        mock_underlying.close = AsyncMock()
        mock_external = MagicMock()
        mock_external.get_client.return_value = mock_underlying
        connector.external_client = mock_external

        await connector.cleanup()

        assert connector.external_outlook_client is None
        assert connector.external_users_client is None
        assert connector.credentials is None
        assert connector._user_cache == {}
        assert connector._user_cache_timestamp is None

    @pytest.mark.asyncio
    async def test_cleanup_handles_close_error(self):
        connector = _make_connector()
        mock_underlying = MagicMock()
        mock_underlying.close = AsyncMock(side_effect=Exception("Close failed"))
        mock_external = MagicMock()
        mock_external.get_client.return_value = mock_underlying
        connector.external_client = mock_external

        await connector.cleanup()
        assert connector.external_client is None

    @pytest.mark.asyncio
    async def test_cleanup_no_external_client(self):
        connector = _make_connector()
        await connector.cleanup()


# ===========================================================================
# get_signed_url
# ===========================================================================


class TestGetSignedUrl:

    def test_returns_none(self):
        connector = _make_connector()
        result = connector.get_signed_url(MagicMock())
        assert result is None


# ===========================================================================
# run_incremental_sync
# ===========================================================================


class TestRunIncrementalSync:

    @pytest.mark.asyncio
    async def test_delegates_to_run_sync(self):
        connector = _make_connector()
        connector.run_sync = AsyncMock()
        await connector.run_incremental_sync()
        connector.run_sync.assert_awaited_once()


# ===========================================================================
# get_filter_options
# ===========================================================================


class TestGetFilterOptions:

    @pytest.mark.asyncio
    async def test_unsupported_filter_key_raises_value_error(self):
        connector = _make_connector()
        with pytest.raises(ValueError, match="Unsupported filter key"):
            await connector.get_filter_options("some_key")

    @pytest.mark.asyncio
    async def test_dispatches_to_get_group_options(self):
        connector = _make_connector()
        connector._get_group_options = AsyncMock(
            return_value=FilterOptionsResponse(
                success=True, options=[], page=1, limit=20, has_more=False
            )
        )
        await connector.get_filter_options("groups", page=1, limit=20, search=None)
        connector._get_group_options.assert_called_once_with(1, 20, None, None)


# ===========================================================================
# _graph_group_to_filter_option
# ===========================================================================


def _make_mock_group(
    group_id: str | None = "g-1",
    display_name: str | None = "Engineering",
    mail: str | None = "engineering@contoso.com",
    mail_nickname: str | None = "engineering",
    group_types: list[str] | None = None,
    mail_enabled: bool | None = True,
) -> MagicMock:
    """Create a mock Microsoft Graph Group object."""
    group = MagicMock()
    group.id = group_id
    group.display_name = display_name
    group.mail = mail
    group.mail_nickname = mail_nickname
    group.group_types = group_types if group_types is not None else ["Unified"]
    group.mail_enabled = mail_enabled
    group.description = None
    group.additional_data = {}
    return group


class TestGraphGroupToFilterOption:

    def test_with_display_name_and_mail(self):
        connector = _make_connector()
        group = _make_mock_group()
        opt = connector._graph_group_to_filter_option(group)
        assert opt is not None
        assert opt.id == "engineering@contoso.com"
        assert opt.label == "Engineering (engineering@contoso.com)"

    def test_no_mail_returns_none(self):
        connector = _make_connector()
        group = _make_mock_group(mail=None)
        assert connector._graph_group_to_filter_option(group) is None

    def test_empty_mail_returns_none(self):
        connector = _make_connector()
        group = _make_mock_group(mail="")
        assert connector._graph_group_to_filter_option(group) is None

    def test_no_display_name_falls_back_to_mail_nickname(self):
        connector = _make_connector()
        group = _make_mock_group(display_name=None, mail_nickname="eng-team")
        opt = connector._graph_group_to_filter_option(group)
        assert opt is not None
        assert opt.id == "engineering@contoso.com"
        assert opt.label == "eng-team (engineering@contoso.com)"

    def test_no_display_name_no_nickname_falls_back_to_mail(self):
        connector = _make_connector()
        group = _make_mock_group(display_name=None, mail_nickname=None)
        opt = connector._graph_group_to_filter_option(group)
        assert opt is not None
        assert opt.id == "engineering@contoso.com"
        assert opt.label == "engineering@contoso.com (engineering@contoso.com)"

    def test_mail_disabled_group_returns_none(self):
        connector = _make_connector()
        group = _make_mock_group(mail_enabled=False)
        assert connector._graph_group_to_filter_option(group) is None

    def test_distribution_group_excluded(self) -> None:
        """Distribution lists (non-Unified) are not synced, so they are not offered."""
        connector = _make_connector()
        group = _make_mock_group(
            group_types=[], mail="distro@contoso.com"
        )
        assert connector._graph_group_to_filter_option(group) is None

    def test_mail_enabled_security_group_excluded(self) -> None:
        """Mail-enabled security groups are not synced, so they are not offered."""
        connector = _make_connector()
        group = _make_mock_group(
            group_types=["DynamicMembership"],
            mail="security@contoso.com",
        )
        assert connector._graph_group_to_filter_option(group) is None

    def test_m365_unified_group_included(self):
        """Microsoft 365 (Unified) groups should also be included."""
        connector = _make_connector()
        group = _make_mock_group(group_types=["Unified"])
        opt = connector._graph_group_to_filter_option(group)
        assert opt is not None
        assert opt.id == "engineering@contoso.com"


# ===========================================================================
# _get_user_options
# ===========================================================================


def _users_page(emails, next_link=None) -> MagicMock:
    data = MagicMock()
    data.value = [
        MagicMock(mail=e, user_principal_name=e, display_name=e.split("@")[0].title()) for e in emails
    ]
    data.odata_next_link = next_link
    return _make_graph_response(success=True, data=data)


class TestGetUserOptions:

    @pytest.mark.asyncio
    async def test_first_page_uses_top_without_skip_and_returns_the_next_link_as_cursor(self) -> None:
        connector = _make_connector()
        connector.external_users_client = AsyncMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_users_page(["ana@contoso.com"], next_link="https://graph/next")
        )

        result = await connector._get_user_options(1, 20, None)

        assert result.success is True
        assert [(o.id, o.label) for o in result.options] == [("ana@contoso.com", "Ana (ana@contoso.com)")]
        assert result.has_more is True
        assert result.cursor == "https://graph/next"
        kwargs = connector.external_users_client.users_user_list_user.call_args.kwargs
        assert kwargs == {
            "top": 20, "select": OutlookAPIFields.USER_FILTER_SELECT_FIELDS, "orderby": "displayName",
        }

    @pytest.mark.asyncio
    async def test_next_page_follows_the_cursor(self) -> None:
        connector = _make_connector()
        connector.external_users_client = AsyncMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_users_page(["bo@contoso.com"])
        )

        result = await connector._get_user_options(2, 20, None, cursor="https://graph/next")

        connector.external_users_client.users_user_list_user.assert_awaited_once_with(next_url="https://graph/next")
        assert [o.id for o in result.options] == ["bo@contoso.com"]
        assert result.has_more is False
        assert result.cursor is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("search", [None, "ana"])
    async def test_a_later_page_without_cursor_makes_no_request(self, search) -> None:
        connector = _make_connector()
        connector.external_users_client = AsyncMock()

        result = await connector._get_user_options(2, 20, search)

        assert result.success is True
        assert result.options == []
        assert result.has_more is False
        connector.external_users_client.users_user_list_user.assert_not_called()

    @pytest.mark.asyncio
    async def test_search_queries_name_mail_and_upn(self) -> None:
        connector = _make_connector()
        connector.external_users_client = AsyncMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_users_page(["ana@contoso.com"])
        )

        result = await connector._get_user_options(1, 500, ' an"a ')

        assert [o.id for o in result.options] == ["ana@contoso.com"]
        kwargs = connector.external_users_client.users_user_list_user.call_args.kwargs
        assert kwargs["top"] == OutlookSyncConfig.MAX_FOLDER_PAGE_SIZE
        assert kwargs["search"] == '"displayName:an\\"a" OR "mail:an\\"a" OR "userPrincipalName:an\\"a"'
        assert kwargs["headers"] == {"ConsistencyLevel": "eventual"}
        assert "skip" not in kwargs

    @pytest.mark.asyncio
    async def test_guests_and_disabled_accounts_that_sync_skips_are_not_offered(self) -> None:
        connector = _make_connector()
        connector.external_users_client = AsyncMock()
        response = _users_page(["ana@contoso.com", "guest_x.com#EXT#@contoso.com", "old@contoso.com"])
        ana, guest, disabled = response.data.value
        ana.user_type, ana.account_enabled = "Member", True
        guest.user_type, guest.account_enabled = "Guest", True
        disabled.user_type, disabled.account_enabled = "Member", False
        connector.external_users_client.users_user_list_user = AsyncMock(return_value=response)

        result = await connector._get_user_options(1, 20, None)

        assert [o.id for o in result.options] == ["ana@contoso.com"]
        assert {"accountEnabled", "userType"} <= set(OutlookAPIFields.USER_FILTER_SELECT_FIELDS)

    @pytest.mark.asyncio
    async def test_a_failed_request_is_reported(self) -> None:
        connector = _make_connector()
        connector.external_users_client = AsyncMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_make_graph_response(success=False, error="Forbidden")
        )

        result = await connector._get_user_options(1, 20, None)

        assert result.success is False
        assert result.message == "Forbidden"


# ===========================================================================
# _get_group_options
# ===========================================================================


class TestGetGroupOptions:

    @pytest.mark.asyncio
    async def test_no_client_returns_failure(self):
        connector = _make_connector()
        connector.external_users_client = None
        result = await connector._get_group_options(1, 20, None)
        assert result.success is False
        assert result.message == "Outlook connector is not initialized"

    @pytest.mark.asyncio
    async def test_first_page_no_search(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        m365_group = _make_mock_group()
        data = MagicMock()
        data.value = [m365_group]
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.success is True
        assert len(result.options) == 1
        assert result.options[0].id == "engineering@contoso.com"
        assert result.has_more is False
        assert result.cursor is None

        mock_client.groups_list_groups.assert_called_once()
        call_kwargs = mock_client.groups_list_groups.call_args.kwargs
        assert call_kwargs["top"] == 20
        assert "skip" not in call_kwargs
        assert call_kwargs["orderby"] == "displayName"
        assert call_kwargs["select"] == OutlookAPIFields.GROUP_FILTER_SELECT_FIELDS
        assert call_kwargs["filter"] == OutlookAPIFields.GROUP_FILTER_ODATA
        assert "headers" not in call_kwargs

    @pytest.mark.asyncio
    async def test_second_page_no_search_requires_cursor(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        result = await connector._get_group_options(2, 20, None)
        assert result.success is True
        assert result.options == []
        assert result.has_more is False
        assert "cursor" in result.message.lower()
        mock_client.groups_list_groups.assert_not_called()

    @pytest.mark.asyncio
    async def test_second_page_no_search_with_cursor(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = [_make_mock_group(group_id="g-2")]
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        cursor_url = "https://graph.microsoft.com/v1.0/groups?$skiptoken=xyz"
        result = await connector._get_group_options(2, 20, None, cursor=cursor_url)
        assert result.success is True
        mock_client.groups_list_groups.assert_called_once()
        assert mock_client.groups_list_groups.call_args.kwargs["next_url"] == cursor_url

    @pytest.mark.asyncio
    async def test_with_search_first_page(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = [_make_mock_group()]
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, "eng")
        assert result.success is True
        assert len(result.options) == 1

        call_kwargs = mock_client.groups_list_groups.call_args.kwargs
        assert "search" in call_kwargs
        assert "eng" in call_kwargs["search"]
        assert "displayName" in call_kwargs["search"]
        assert "mail" in call_kwargs["search"]
        assert call_kwargs["headers"] == {"ConsistencyLevel": "eventual"}

    @pytest.mark.asyncio
    async def test_with_search_and_cursor(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = [_make_mock_group(group_id="g-3")]
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        cursor_url = "https://graph.microsoft.com/v1.0/groups?$skiptoken=abc"
        result = await connector._get_group_options(2, 20, "eng", cursor=cursor_url)
        assert result.success is True

        call_kwargs = mock_client.groups_list_groups.call_args.kwargs
        assert call_kwargs["next_url"] == cursor_url

    @pytest.mark.asyncio
    async def test_search_page_gt1_no_cursor_returns_empty(self):
        connector = _make_connector()
        connector.external_users_client = AsyncMock()

        result = await connector._get_group_options(2, 20, "eng", cursor=None)
        assert result.success is True
        assert result.options == []
        assert result.has_more is False
        assert "cursor" in result.message.lower()

    @pytest.mark.asyncio
    async def test_api_failure(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=False, error="Unauthorized")
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.success is False
        assert "Unauthorized" in result.message

    @pytest.mark.asyncio
    async def test_api_exception(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        mock_client.groups_list_groups = AsyncMock(
            side_effect=RuntimeError("connection timeout")
        )

        with pytest.raises(RuntimeError, match="connection timeout"):
            await connector._get_group_options(1, 20, None)

    @pytest.mark.asyncio
    async def test_has_more_with_next_link(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        next_link = "https://graph.microsoft.com/v1.0/groups?$skiptoken=abc"
        data = MagicMock()
        data.value = [_make_mock_group()]
        data.odata_next_link = next_link
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.success is True
        assert result.has_more is True
        assert result.cursor == next_link

    @pytest.mark.asyncio
    async def test_no_more_pages(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = [_make_mock_group()]
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.has_more is False
        assert result.cursor is None

    @pytest.mark.asyncio
    async def test_filters_non_mail_groups(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        m365_group = _make_mock_group(
            group_id="g-m365", mail="m365@contoso.com"
        )
        distro_group = _make_mock_group(
            group_id="g-distro",
            mail="distro@contoso.com",
            group_types=[],
        )
        mail_disabled_group = _make_mock_group(
            group_id="g-disabled",
            mail="disabled@contoso.com",
            mail_enabled=False,
        )
        no_mail_group = _make_mock_group(
            group_id="g-nomail",
            mail=None,
        )

        data = MagicMock()
        data.value = [
            m365_group, distro_group, mail_disabled_group, no_mail_group
        ]
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.success is True
        assert len(result.options) == 1
        option_ids = {opt.id for opt in result.options}
        assert option_ids == {"m365@contoso.com"}

    @pytest.mark.asyncio
    async def test_limit_capped_at_max(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = []
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 500, None)
        assert result.limit == 100
        call_kwargs = mock_client.groups_list_groups.call_args.kwargs
        assert call_kwargs["top"] == 100

    @pytest.mark.asyncio
    async def test_empty_response(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = []
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.success is True
        assert result.options == []

    @pytest.mark.asyncio
    async def test_none_value_in_response(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = None
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        result = await connector._get_group_options(1, 20, None)
        assert result.success is True
        assert result.options == []

    @pytest.mark.asyncio
    async def test_special_chars_in_search_escaped(self):
        connector = _make_connector()
        mock_client = AsyncMock()
        connector.external_users_client = mock_client

        data = MagicMock()
        data.value = []
        data.odata_next_link = None
        mock_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=True, data=data)
        )

        await connector._get_group_options(1, 20, 'test\\"group')
        call_kwargs = mock_client.groups_list_groups.call_args.kwargs
        # Backslash and quote should be escaped
        assert '\\\\"' in call_kwargs["search"] or '\\"' in call_kwargs["search"]


# ===========================================================================
# _extract_email_from_recipient
# ===========================================================================


class TestExtractEmailFromRecipient:

    def test_none_returns_empty(self):
        connector = _make_connector()
        assert connector._extract_email_from_recipient(None) == ''

    def test_email_address_attribute(self):
        connector = _make_connector()
        recipient = MagicMock()
        email_addr = MagicMock()
        email_addr.address = "user@test.com"
        recipient.email_address = email_addr
        recipient.emailAddress = None

        result = connector._extract_email_from_recipient(recipient)
        assert result == "user@test.com"

    def test_emailAddress_fallback(self):
        connector = _make_connector()
        recipient = MagicMock()
        recipient.email_address = MagicMock()
        recipient.email_address.address = "user@test.com"

        result = connector._extract_email_from_recipient(recipient)
        assert result == "user@test.com"

    def test_fallback_to_string(self):
        connector = _make_connector()
        recipient = MagicMock()
        recipient.email_address = None

        result = connector._extract_email_from_recipient(recipient)
        assert isinstance(result, str)


# ===========================================================================
# _format_datetime_string
# ===========================================================================


class TestFormatDatetimeString:

    def test_none_returns_empty(self):
        connector = _make_connector()
        assert connector._format_datetime_string(None) == ""

    def test_string_returned_as_is(self):
        connector = _make_connector()
        assert connector._format_datetime_string("2024-06-15T12:00:00Z") == "2024-06-15T12:00:00Z"

    def test_datetime_to_isoformat(self):
        connector = _make_connector()
        dt = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        result = connector._format_datetime_string(dt)
        assert "2024-06-15" in result


# ===========================================================================
# _construct_group_mail_weburl
# ===========================================================================


class TestConstructGroupMailWeburl:

    @pytest.mark.asyncio
    async def test_from_cache(self):
        connector = _make_connector()
        connector._group_cache = {
            "g1": {"mail": "eng@contoso.com", "mailNickname": "eng"}
        }

        result = await connector._construct_group_mail_weburl("g1")
        assert result == "https://outlook.office365.com/groups/contoso.com/eng/mail"

    @pytest.mark.asyncio
    async def test_from_api_and_caches(self):
        connector = _make_connector()
        connector._group_cache = {}
        connector.external_users_client = MagicMock()

        mock_data = MagicMock()
        mock_data.mail = "team@contoso.com"
        mock_data.mail_nickname = "team"
        mock_data.mailNickname = None

        connector.external_users_client.groups_group_get_group = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._construct_group_mail_weburl("g2")
        assert result == "https://outlook.office365.com/groups/contoso.com/team/mail"
        assert "g2" in connector._group_cache

    @pytest.mark.asyncio
    async def test_no_mail_returns_none(self):
        connector = _make_connector()
        connector._group_cache = {
            "g1": {"mail": None, "mailNickname": "eng"}
        }

        result = await connector._construct_group_mail_weburl("g1")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_client_returns_none(self):
        connector = _make_connector()
        connector._group_cache = {}
        connector.external_users_client = None

        result = await connector._construct_group_mail_weburl("g1")
        assert result is None

    @pytest.mark.asyncio
    async def test_api_failure_returns_none(self):
        connector = _make_connector()
        connector._group_cache = {}
        connector.external_users_client = MagicMock()
        connector.external_users_client.groups_group_get_group = AsyncMock(
            return_value=_make_graph_response(success=False)
        )

        result = await connector._construct_group_mail_weburl("g1")
        assert result is None

    @pytest.mark.asyncio
    async def test_mail_without_at_returns_none(self):
        connector = _make_connector()
        connector._group_cache = {
            "g1": {"mail": "noemail", "mailNickname": "eng"}
        }

        result = await connector._construct_group_mail_weburl("g1")
        assert result is None


# ===========================================================================
# _create_attachment_record
# ===========================================================================


class TestCreateAttachmentRecord:

    @pytest.mark.asyncio
    async def test_creates_new_attachment(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        attachment = MagicMock()
        attachment.id = "att-1"
        attachment.name = "report.pdf"
        attachment.content_type = "application/pdf"
        attachment.e_tag = "att-etag"
        attachment.last_modified_date_time = None
        attachment.size = 5000

        result = await connector._create_attachment_record(
            "org-1", attachment, "msg-1", "f1", "mail-record-id", None, "https://outlook.com/msg-1"
        )

        assert result is not None
        assert result.record_name == "report.pdf"
        assert result.mime_type == "application/pdf"
        assert result.extension == "pdf"
        assert result.is_file is True

    @pytest.mark.asyncio
    async def test_no_content_type_returns_none(self):
        connector = _make_connector()
        attachment = MagicMock()
        attachment.id = "att-1"
        attachment.name = "file.bin"
        attachment.content_type = None

        result = await connector._create_attachment_record(
            "org-1", attachment, "msg-1", "f1", "mail-record-id"
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_existing_record_increments_version(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        existing = MagicMock()
        existing.id = "existing-att-id"
        existing.version = 2

        attachment = MagicMock()
        attachment.id = "att-1"
        attachment.name = "report.docx"
        attachment.content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        attachment.e_tag = "att-etag-2"
        attachment.last_modified_date_time = None
        attachment.size = 3000

        result = await connector._create_attachment_record(
            "org-1", attachment, "msg-1", "f1", "mail-record-id", existing, "https://outlook.com/msg-1"
        )

        assert result.id == "existing-att-id"
        assert result.version == 3

    @pytest.mark.asyncio
    async def test_stores_raw_image_mime_type(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        attachment = MagicMock()
        attachment.id = "att-image"
        attachment.name = "logo.png"
        attachment.content_type = "image/png"
        attachment.last_modified_date_time = None
        attachment.size = 1000

        result = await connector._create_attachment_record(
            "org-1", attachment, "msg-1", "f1", "mail-record-id", None, "https://outlook.com/msg-1"
        )

        assert result is not None
        assert result.mime_type == "image/png"
        assert result.extension == "png"

    @pytest.mark.asyncio
    async def test_indexing_filter_disabled(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=False)

        attachment = MagicMock()
        attachment.id = "att-1"
        attachment.name = "file.txt"
        attachment.content_type = "text/plain"
        attachment.e_tag = "etag"
        attachment.last_modified_date_time = None
        attachment.size = 100

        result = await connector._create_attachment_record(
            "org-1", attachment, "msg-1", "f1", "mail-record-id", None, "https://outlook.com/msg-1"
        )

        assert result.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


# ===========================================================================
# _process_email_attachments_with_folder
# ===========================================================================


class TestProcessEmailAttachmentsWithFolder:

    @pytest.mark.asyncio
    async def test_processes_attachments(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        att = MagicMock()
        att.id = "att-1"
        att.e_tag = "att-etag"
        att.name = "file.pdf"
        att.content_type = "application/pdf"
        att.last_modified_date_time = None
        att.size = 1024

        connector._get_message_attachments_external = AsyncMock(return_value=[att])
        connector._get_existing_record = AsyncMock(return_value=None)

        mock_att_record = _make_file_record()
        connector._create_attachment_record = AsyncMock(return_value=mock_att_record)

        msg = MagicMock()
        msg.id = "m1"
        msg.web_link = "https://outlook.com/m1"
        user = _make_user()

        updates = await connector._process_email_attachments_with_folder(
            "org-1", user, msg, [], "f1", "Inbox", "mail-record-id"
        )

        assert len(updates) == 1

    @pytest.mark.asyncio
    async def test_attachment_skipped_when_no_content_type(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        att = MagicMock()
        att.id = "att-1"
        att.e_tag = "att-etag"

        connector._get_message_attachments_external = AsyncMock(return_value=[att])
        connector._get_existing_record = AsyncMock(return_value=None)
        connector._create_attachment_record = AsyncMock(return_value=None)

        msg = MagicMock()
        msg.id = "m1"
        msg.web_link = ""
        user = _make_user()

        updates = await connector._process_email_attachments_with_folder(
            "org-1", user, msg, [], "f1", "Inbox", "mail-record-id"
        )

        assert len(updates) == 0

    @pytest.mark.asyncio
    async def test_existing_attachment_content_changed(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        att = MagicMock()
        att.id = "att-1"
        att.e_tag = "new-etag"
        att.name = "file.pdf"

        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "old-etag"
        existing.external_record_group_id = "f1"
        existing.version = 1

        connector._get_message_attachments_external = AsyncMock(return_value=[att])
        connector._get_existing_record = AsyncMock(return_value=existing)

        mock_att_record = _make_file_record()
        connector._create_attachment_record = AsyncMock(return_value=mock_att_record)

        msg = MagicMock()
        msg.id = "m1"
        msg.web_link = ""
        user = _make_user()

        updates = await connector._process_email_attachments_with_folder(
            "org-1", user, msg, [], "f1", "Inbox", "mail-record-id"
        )

        assert len(updates) == 1
        assert updates[0].content_changed is True


# ===========================================================================
# _process_group_post
# ===========================================================================


class TestProcessGroupPost:

    @pytest.mark.asyncio
    async def test_new_post(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        connector._get_existing_record = AsyncMock(return_value=None)
        connector._construct_group_mail_weburl = AsyncMock(return_value="https://outlook.office365.com/groups/contoso.com/eng/mail")

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Engineering",
        )

        thread = MagicMock()
        thread.id = "t1"
        thread.topic = "Discussion"

        post = MagicMock()
        post.id = "p1"
        post.from_ = None
        post.received_date_time = "2024-06-15T12:00:00Z"

        result = await connector._process_group_post("org-1", group, thread, post)
        assert result is not None
        assert result.is_new is True
        assert result.record.record_type == RecordType.GROUP_MAIL

    @pytest.mark.asyncio
    async def test_indexing_filter_disabled(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=False)
        connector._get_existing_record = AsyncMock(return_value=None)
        connector._construct_group_mail_weburl = AsyncMock(return_value=None)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        post = MagicMock()
        post.id = "p1"
        post.from_ = None
        post.received_date_time = None

        thread = MagicMock()
        thread.id = "t1"
        thread.topic = "Topic"

        result = await connector._process_group_post("org-1", group, thread, post)
        assert result is not None
        assert result.record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        connector = _make_connector()
        connector._get_existing_record = AsyncMock(side_effect=Exception("DB error"))

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        post = MagicMock()
        post.id = "p1"

        thread = MagicMock()
        thread.id = "t1"

        with pytest.raises(Exception, match="DB error"):
            await connector._process_group_post("org-1", group, thread, post)


# ===========================================================================
# _process_group_post_attachments
# ===========================================================================


class TestProcessGroupPostAttachments:

    @pytest.mark.asyncio
    async def test_no_thread_id_returns_empty(self):
        connector = _make_connector()

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        post = MagicMock()
        post.id = "p1"
        post.conversation_thread_id = None

        result = await connector._process_group_post_attachments(
            "org-1", group, MagicMock(id=None), post, [], parent_post_record_id="post-record-id"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_no_attachments_returns_empty(self):
        connector = _make_connector()
        connector._get_group_post_attachments = AsyncMock(return_value=[])

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        post = MagicMock()
        post.id = "p1"
        post.conversation_thread_id = "t1"

        result = await connector._process_group_post_attachments(
            "org-1", group, MagicMock(), post, [], parent_post_record_id="post-record-id"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_processes_attachments(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        att = MagicMock()
        att.id = "att-1"
        att.name = "report.pdf"
        att.content_type = "application/pdf"
        att.last_modified_date_time = None
        att.size = 2048

        connector._get_group_post_attachments = AsyncMock(return_value=[att])
        connector._get_existing_record = AsyncMock(return_value=None)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        post = MagicMock()
        post.id = "p1"
        post.conversation_thread_id = "t1"

        result = await connector._process_group_post_attachments(
            "org-1", group, MagicMock(), post, [], parent_post_record_id="post-record-id"
        )
        assert len(result) == 1
        record, _ = result[0]
        assert record.is_dependent_node is True
        assert record.parent_node_id == "post-record-id"

    @pytest.mark.asyncio
    async def test_skips_attachment_without_content_type(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        att = MagicMock()
        att.id = "att-1"
        att.name = "unknown"
        att.content_type = None

        connector._get_group_post_attachments = AsyncMock(return_value=[att])
        connector._get_existing_record = AsyncMock(return_value=None)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        post = MagicMock()
        post.id = "p1"
        post.conversation_thread_id = "t1"

        result = await connector._process_group_post_attachments(
            "org-1", group, MagicMock(), post, [], parent_post_record_id="post-record-id"
        )
        assert len(result) == 0


# ===========================================================================
# _get_group_post_attachments
# ===========================================================================


class TestGetGroupPostAttachments:

    @pytest.mark.asyncio
    async def test_success(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        mock_data = MagicMock(attachments=[{"id": "a1"}])

        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._get_group_post_attachments("g1", "t1", "p1")
        assert result == [{"id": "a1"}]
        call_kwargs = connector.external_outlook_client.groups_threads_get_post.call_args[1]
        assert call_kwargs["expand"] == [OutlookAPIFields.POST_ATTACHMENTS_METADATA_EXPAND]

    @pytest.mark.asyncio
    async def test_failure_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=False, error="Err")
        )

        with pytest.raises(Exception, match="Err"):
            await connector._get_group_post_attachments("g1", "t1", "p1")

    @pytest.mark.asyncio
    async def test_no_client_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(Exception, match="not initialized"):
            await connector._get_group_post_attachments("g1", "t1", "p1")


# ===========================================================================
# _sync_user_folders
# ===========================================================================


class TestSyncUserFolders:

    @pytest.mark.asyncio
    async def test_no_folders(self):
        connector = _make_connector()
        connector._determine_folder_filter_strategy = MagicMock(return_value=(None, None))
        connector._get_all_folders_for_user = AsyncMock(return_value=([], set()))
        _stub_sync_points(connector)

        user = _make_user()
        result = await connector._sync_user_folders(user)
        assert result == []

    @pytest.mark.asyncio
    async def test_syncs_folders_as_record_groups(self):
        connector = _make_connector()
        connector._determine_folder_filter_strategy = MagicMock(return_value=(None, None))

        folder = MagicMock(id="f1", display_name="Inbox")
        top_level_ids = {"f1"}
        connector._get_all_folders_for_user = AsyncMock(return_value=([folder], top_level_ids))

        rg = RecordGroup(
            org_id="org-1", name="Inbox", short_name="Inbox",
            description="desc", external_group_id="f1",
            parent_external_group_id=None, connector_name=Connectors.OUTLOOK,
            connector_id="conn-1", group_type=RecordGroupType.MAILBOX,
        )
        connector._transform_folder_to_record_group = MagicMock(return_value=rg)
        _stub_sync_points(connector)

        user = _make_user()
        result = await connector._sync_user_folders(user)
        assert len(result) == 1
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
        connector.email_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_error_raises(self) -> None:
        connector = _make_connector()
        connector._determine_folder_filter_strategy = MagicMock(side_effect=Exception("Err"))

        user = _make_user()
        with pytest.raises(Exception, match="Err"):
            await connector._sync_user_folders(user)


# ===========================================================================
# _get_all_messages_delta_external
# ===========================================================================


def _delta_page(messages=None, *, next_link=None, delta_link=None, success=True, error=None) -> MagicMock:
    data = MagicMock(value=messages or [], odata_next_link=next_link, odata_delta_link=delta_link)
    return _make_graph_response(success=success, data=data, error=error)


async def _read_pages(connector, delta_link=None) -> list[object]:
    return [page async for page in connector._get_all_messages_delta_external("su1", "f1", delta_link)]


def _received_date_filter(after, before) -> MagicMock:
    from app.connectors.core.registry.filters import SyncFilterKey
    date_filter = MagicMock()
    date_filter.is_empty.return_value = False
    date_filter.get_datetime_iso.return_value = (after, before)
    filters = MagicMock()
    filters.get = MagicMock(side_effect=lambda key: date_filter if key == SyncFilterKey.RECEIVED_DATE else None)
    return filters


def _no_filters(connector) -> None:
    connector.sync_filters = MagicMock()
    connector.sync_filters.get = MagicMock(return_value=None)


class TestGetAllMessagesDeltaExternal:

    @pytest.mark.asyncio
    async def test_each_page_is_yielded_and_the_last_carries_the_new_link(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        _no_filters(connector)
        fetch = AsyncMock(side_effect=[_delta_page([MagicMock()], next_link="next-2"),
                                       _delta_page([MagicMock(), MagicMock()], delta_link="delta-new")])
        connector.external_outlook_client.users_user_mail_folders_mail_folder_messages_delta = fetch

        pages = await _read_pages(connector)

        assert [(len(p.messages), p.delta_link) for p in pages] == [(1, None), (2, "delta-new")]
        assert [c.kwargs["continuation_url"] for c in fetch.await_args_list] == [None, "next-2"]

    @pytest.mark.asyncio
    async def test_with_received_date_filter(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.sync_filters = _received_date_filter("2024-01-01T00:00:00", None)
        fetch = AsyncMock(return_value=_delta_page([MagicMock()], delta_link="delta"))
        connector.external_outlook_client.users_user_mail_folders_mail_folder_messages_delta = fetch

        pages = await _read_pages(connector)

        assert len(pages[0].messages) == 1
        assert fetch.await_args.kwargs["filter"] == "receivedDateTime ge 2024-01-01T00:00:00Z"

    @pytest.mark.asyncio
    async def test_client_side_before_filter(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.sync_filters = _received_date_filter(None, "2024-06-01T00:00:00")
        msg_old = MagicMock()
        msg_old.received_date_time = datetime(2024, 5, 1, tzinfo=timezone.utc)
        msg_new = MagicMock()
        msg_new.received_date_time = datetime(2024, 7, 1, tzinfo=timezone.utc)
        connector.external_outlook_client.users_user_mail_folders_mail_folder_messages_delta = AsyncMock(
            return_value=_delta_page([msg_old, msg_new], delta_link="delta")
        )

        pages = await _read_pages(connector)

        assert pages[0].messages == [msg_old]

    @pytest.mark.asyncio
    async def test_no_client_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(Exception, match="not initialized"):
            await _read_pages(connector)

    @pytest.mark.asyncio
    async def test_an_expired_link_reads_the_folder_again_in_full(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        _no_filters(connector)
        fetch = AsyncMock(side_effect=[_delta_page(success=False, error="Code: 410 syncStateNotFound"),
                                       _delta_page([MagicMock()], delta_link="new-delta")])
        connector.external_outlook_client.users_user_mail_folders_mail_folder_messages_delta = fetch

        pages = await _read_pages(connector, "old-delta")

        assert pages[-1].delta_link == "new-delta"
        assert [c.kwargs["continuation_url"] for c in fetch.await_args_list] == ["old-delta", None]

    @pytest.mark.asyncio
    async def test_any_other_delta_error_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        _no_filters(connector)
        connector.external_outlook_client.users_user_mail_folders_mail_folder_messages_delta = AsyncMock(
            return_value=_delta_page(success=False, error="Code: 403 ErrorAccessDenied")
        )

        with pytest.raises(Exception, match="Delta query failed"):
            await _read_pages(connector, "old-delta")


# ===========================================================================
# _process_single_email_with_folder (indexing filter off)
# ===========================================================================


class TestProcessSingleEmailWithFolderIndexing:

    @pytest.mark.asyncio
    async def test_indexing_filter_off(self):
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=False)
        connector._get_existing_record = AsyncMock(return_value=None)
        connector._extract_email_permissions = AsyncMock(return_value=[])

        msg = MagicMock()
        msg.id = "m1"
        msg.subject = "Test"
        msg.change_key = "etag"
        msg.body_preview = ""
        msg.created_date_time = None
        msg.last_modified_date_time = None
        msg.web_link = ""
        msg.from_ = None
        msg.to_recipients = []
        msg.cc_recipients = []
        msg.bcc_recipients = []
        msg.conversation_id = ""
        msg.internet_message_id = ""
        msg.conversation_index = ""

        result = await connector._process_single_email_with_folder(
            "org-1", "user@test.com", msg, "f1", "Inbox"
        )

        assert result is not None
        assert result.record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_error_raises(self) -> None:
        connector = _make_connector()
        connector._get_existing_record = AsyncMock(side_effect=Exception("DB error"))

        msg = MagicMock()
        msg.id = "m1"

        with pytest.raises(Exception, match="DB error"):
            await connector._process_single_email_with_folder(
                "org-1", "user@test.com", msg, "f1", "Inbox"
            )


# ===========================================================================
# _get_all_folders_for_user (additional)
# ===========================================================================


class TestGetAllFoldersForUserAdditional:

    @pytest.mark.asyncio
    async def test_with_filter_params(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.child_folder_count = 0
        
        response_data = MagicMock()
        response_data.value = [folder]
        response_data.odata_next_link = None
        connector.external_outlook_client.users_list_mail_folders = AsyncMock(
            return_value=_make_graph_response(success=True, data=response_data)
        )
        connector.external_outlook_client.users_get_mail_folders = AsyncMock(
            return_value=_make_graph_response(success=True, data=MagicMock(id="f1"))
        )
        connector._get_child_folders_recursive = AsyncMock(return_value=[])

        folders, top_level_ids = await connector._get_all_folders_for_user(
            "su1", folder_names=["Inbox"], folder_filter_mode="include"
        )
        assert len(folders) == 1
        connector.external_outlook_client.users_get_mail_folders.assert_awaited_once_with(
            user_id="su1", mailFolder_id="inbox"
        )

    @pytest.mark.asyncio
    async def test_api_failure(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_list_mail_folders = AsyncMock(
            return_value=_make_graph_response(success=False, error="Err")
        )

        with pytest.raises(Exception, match="Err"):
            await connector._get_all_folders_for_user("su1")

    @pytest.mark.asyncio
    async def test_with_nested_folders(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.child_folder_count = 1
        
        child = MagicMock()
        child.id = "f2"
        child.display_name = "Subfolder"
        child.child_folder_count = 0

        response_data = MagicMock()
        response_data.value = [folder]
        response_data.odata_next_link = None
        connector.external_outlook_client.users_list_mail_folders = AsyncMock(
            return_value=_make_graph_response(success=True, data=response_data)
        )
        connector._get_child_folders_recursive = AsyncMock(return_value=[child])

        folders, top_level_ids = await connector._get_all_folders_for_user("su1")
        assert len(folders) == 2


# ===========================================================================
# _get_child_folders_recursive (additional)
# ===========================================================================


class TestGetChildFoldersRecursiveAdditional:

    @pytest.mark.asyncio
    async def test_no_folder_id(self):
        connector = _make_connector()
        folder = MagicMock()
        folder.id = None
        folder.display_name = "Test"
        result = await connector._get_child_folders_recursive("su1", folder)
        assert result == []

    @pytest.mark.asyncio
    async def test_api_failure(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Parent"
        folder.child_folder_count = 2

        connector.external_outlook_client.users_mail_folders_list_child_folders = AsyncMock(
            return_value=_make_graph_response(success=False, error="Forbidden")
        )

        with pytest.raises(Exception, match="Forbidden"):
            await connector._get_child_folders_recursive("su1", folder)


# ===========================================================================
# _get_user_groups (additional paths)
# ===========================================================================


class TestGetUserGroupsAdditional:

    @pytest.mark.asyncio
    async def test_dict_data_response(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()

        group = MagicMock(id="g1")
        mock_data = MagicMock()
        mock_data.value = [group]
        mock_data.odata_next_link = None
        connector.external_users_client.groups_list_member_of = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._get_user_groups("u1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_api_failure_returns_empty(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector.external_users_client.groups_list_member_of = AsyncMock(
            return_value=_make_graph_response(success=False)
        )

        result = await connector._get_user_groups("u1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector.external_users_client.groups_list_member_of = AsyncMock(
            side_effect=Exception("API error")
        )

        result = await connector._get_user_groups("u1")
        assert result == []


# ===========================================================================
# _download_group_post_attachment (additional)
# ===========================================================================


class TestDownloadGroupPostAttachmentAdditional:

    @pytest.mark.asyncio
    async def test_no_client(self):
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(HTTPException) as exc_info:
            await connector._download_group_post_attachment("g1", "t1", "p1", "a1")
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_no_content_bytes_raises_instead_of_streaming_empty(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        mock_data = MagicMock(attachments=[MagicMock(id="a1", content_bytes=None, size=1)])

        connector.external_outlook_client.groups_threads_get_post = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        with pytest.raises(HTTPException) as exc_info:
            await connector._download_group_post_attachment("g1", "t1", "p1", "a1")
        assert exc_info.value.status_code == 422


# ===========================================================================
# _process_users (additional edge cases)
# ===========================================================================


class TestProcessUsersAdditional:

    @pytest.mark.asyncio
    async def test_multiple_users(self):
        connector = _make_connector()
        user1 = _make_user(email="u1@test.com")
        user2 = _make_user(email="u2@test.com")

        connector._process_user_emails = AsyncMock(return_value="Processed 3 items")

        results = []
        async for status in connector._process_users("org-1", [user1, user2]):
            results.append(status)

        assert len(results) == 2


# ===========================================================================
# _process_user_emails (additional)
# ===========================================================================


class TestProcessUserEmailsAdditional:

    @pytest.mark.asyncio
    async def test_folder_processing_error_continues(self):
        connector = _make_connector()

        folder1 = MagicMock()
        folder1.id = "f1"
        folder1.display_name = "Inbox"

        folder2 = MagicMock()
        folder2.id = "f2"
        folder2.display_name = "Sent"

        connector._sync_user_folders = AsyncMock(return_value=[folder1, folder2])
        connector._process_single_folder_messages = AsyncMock(
            side_effect=[Exception("Err"), (3, [])]
        )
        connector._create_all_thread_edges_for_user = AsyncMock(return_value=0)

        user = _make_user()
        result = await connector._process_user_emails("org-1", user)
        assert "3" in result
        assert "Failed" in result

    @pytest.mark.asyncio
    async def test_folder_listing_failure_raises(self) -> None:
        connector = _make_connector()
        connector._sync_user_folders = AsyncMock(side_effect=Exception("Fatal"))

        user = _make_user()
        with pytest.raises(Exception, match="Fatal"):
            await connector._process_user_emails("org-1", user)


# ===========================================================================
# _get_all_users_external (additional)
# ===========================================================================


class TestGetAllUsersExternalAdditional:

    @pytest.mark.asyncio
    async def test_user_with_no_display_name_uses_mail(self):
        connector = _make_connector()

        mock_user = MagicMock()
        mock_user.display_name = ""
        mock_user.given_name = ""
        mock_user.surname = ""
        mock_user.mail = "fallback@test.com"
        mock_user.user_principal_name = "fallback@test.com"
        mock_user.id = "u1"

        mock_data = MagicMock()
        mock_data.value = [mock_user]
        mock_data.odata_next_link = None

        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        users = await connector._get_all_users_external()
        assert len(users) == 1
        assert users[0].full_name == "fallback@test.com"

    @pytest.mark.asyncio
    async def test_pagination(self):
        connector = _make_connector()

        user1 = MagicMock()
        user1.display_name = "User 1"
        user1.given_name = "U"
        user1.surname = "1"
        user1.mail = "u1@test.com"
        user1.user_principal_name = "u1@test.com"
        user1.id = "id1"

        user2 = MagicMock()
        user2.display_name = "User 2"
        user2.given_name = "U"
        user2.surname = "2"
        user2.mail = "u2@test.com"
        user2.user_principal_name = "u2@test.com"
        user2.id = "id2"

        page1_data = MagicMock()
        page1_data.value = [user1]
        page1_data.odata_next_link = "https://graph.microsoft.com/next"

        page2_data = MagicMock()
        page2_data.value = [user2]
        page2_data.odata_next_link = None

        connector.external_users_client = MagicMock()
        connector.external_users_client.users_user_list_user = AsyncMock(
            side_effect=[
                _make_graph_response(success=True, data=page1_data),
                _make_graph_response(success=True, data=page2_data),
            ]
        )

        users = await connector._get_all_users_external()
        assert len(users) == 2


# ===========================================================================
# _get_all_microsoft_365_groups (additional)
# ===========================================================================


class TestGetAllMicrosoft365GroupsAdditional:

    @pytest.mark.asyncio
    async def test_api_failure(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector.external_users_client.groups_list_groups = AsyncMock(
            return_value=_make_graph_response(success=False, error="Err")
        )

        with pytest.raises(Exception, match="Err"):
            await connector._get_all_microsoft_365_groups()


# ===========================================================================
# _get_group_threads (additional - dict data)
# ===========================================================================


class TestGetGroupThreadsAdditional:

    @pytest.mark.asyncio
    async def test_dict_data_response(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        thread = MagicMock(id="t1")
        mock_data = MagicMock()
        mock_data.value = [thread]
        mock_data.odata_next_link = None
        connector.external_outlook_client.groups_list_threads = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._get_group_threads("g1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_client_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(Exception, match="not initialized"):
            await connector._get_group_threads("g1")


# ===========================================================================
# _get_thread_posts (additional - dict data)
# ===========================================================================


class TestGetThreadPostsAdditional:

    @pytest.mark.asyncio
    async def test_dict_data_response(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()

        post = MagicMock(id="p1")
        mock_data = MagicMock()
        mock_data.value = [post]
        mock_data.odata_next_link = None
        connector.external_outlook_client.groups_threads_list_posts = AsyncMock(
            return_value=_make_graph_response(success=True, data=mock_data)
        )

        result = await connector._get_thread_posts("g1", "t1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_client_raises(self) -> None:
        connector = _make_connector()
        connector.external_outlook_client = None

        with pytest.raises(Exception, match="not initialized"):
            await connector._get_thread_posts("g1", "t1")


# ===========================================================================
# create_connector (factory method)
# ===========================================================================


class TestCreateConnector:

    @pytest.mark.asyncio
    async def test_create_connector(self):
        processor = MagicMock()
        processor.org_id = "org-1"

        logger = logging.getLogger("test")
        dsp = MagicMock()
        cs = MagicMock()

        connector = await OutlookConnector.create_connector(
            logger, dsp, cs, "conn-1", "team", "test-user-id",
            data_entities_processor=processor,
        )
        assert isinstance(connector, OutlookConnector)


# ===========================================================================
# _process_single_folder_messages (exception handling)
# ===========================================================================


class TestProcessSingleFolderMessagesAdditional:

    @pytest.mark.asyncio
    async def test_exception_raises(self) -> None:
        connector = _make_connector()
        connector.email_delta_sync_point = MagicMock()
        connector.email_delta_sync_point.read_sync_point = AsyncMock(side_effect=Exception("DB err"))

        user = _make_user()
        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"

        with pytest.raises(Exception, match="DB err"):
            await connector._process_single_folder_messages("org-1", user, folder)


# ===========================================================================
# _augment_email_html_with_metadata (additional)
# ===========================================================================


class TestAugmentEmailHtmlAdditional:

    def test_cc_and_bcc_included(self):
        connector = _make_connector()

        record = MagicMock()
        record.from_email = "sender@test.com"
        record.to_emails = ["to@test.com"]
        record.cc_emails = ["cc@test.com"]
        record.bcc_emails = ["bcc@test.com"]
        record.subject = "Subject"

        result = connector._augment_email_html_with_metadata("<p>Body</p>", record)
        assert "cc@test.com" in result
        assert "bcc@test.com" in result

    def test_html_escaping(self):
        connector = _make_connector()

        record = MagicMock()
        record.from_email = "sender@test.com"
        record.to_emails = []
        record.cc_emails = []
        record.bcc_emails = []
        record.subject = "<script>alert('xss')</script>"

        result = connector._augment_email_html_with_metadata("<p>Body</p>", record)
        assert "&lt;script&gt;" in result


# ===========================================================================
# _transform_group_to_record_group (additional)
# ===========================================================================


class TestTransformGroupToRecordGroupAdditional:

    def test_with_created_date(self):
        connector = _make_connector()
        group = MagicMock()
        group.id = "g1"
        group.display_name = "Team"
        group.mail = "team@test.com"
        group.created_date_time = "2024-01-15T12:00:00Z"

        result = connector._transform_group_to_record_group(group)
        assert result is not None
        assert result.source_created_at is not None

    def test_no_mail(self):
        connector = _make_connector()
        group = MagicMock()
        group.id = "g1"
        group.display_name = "Team"
        group.mail = None
        group.created_date_time = None

        result = connector._transform_group_to_record_group(group)
        assert result is not None
        assert "Team group mailbox" in result.description


# ===========================================================================
# _sync_single_group_conversations exception path
# ===========================================================================


class TestSyncSingleGroupConversationsAdditional:

    @pytest.mark.asyncio
    async def test_outer_exception_returns_zero(self):
        connector = _make_connector()
        connector.group_conversations_sync_point = MagicMock()
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(
            side_effect=Exception("DB error")
        )

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        result = await connector._sync_single_group_conversations(group)
        assert result == 0


# ===========================================================================
# _process_group_thread (additional - posts with no received_date_time)
# ===========================================================================


class TestProcessGroupThreadAdditional:

    @pytest.mark.asyncio
    async def test_posts_with_datetime_object_not_string(self):
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)

        thread = MagicMock()
        thread.id = "t1"
        thread.topic = "Topic"

        post = MagicMock()
        post.id = "p1"
        post.received_date_time = datetime(2024, 7, 1, tzinfo=timezone.utc)
        post.has_attachments = False

        connector._get_thread_posts = AsyncMock(return_value=[post])

        update = MagicMock()
        update.record = MagicMock()
        update.new_permissions = []
        connector._process_group_post = AsyncMock(return_value=update)

        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        result = await connector._process_group_thread(
            "org-1", group, thread, "2024-06-01T00:00:00Z"
        )
        assert result == 1


# ===========================================================================
# _create_all_thread_edges_for_user (batch error)
# ===========================================================================


class TestCreateAllThreadEdgesAdditional:

    @pytest.mark.asyncio
    async def test_batch_create_error_returns_zero(self):
        connector = _make_connector()
        user = MagicMock(email="u@test.com")

        record = MagicMock()
        record.conversation_index = "some_index"
        record.thread_id = "t1"
        record.id = "r1"

        connector._find_parent_by_conversation_index_from_db = AsyncMock(return_value="parent-id")

        mock_tx = MagicMock()
        mock_tx.batch_create_edges = AsyncMock(side_effect=Exception("DB batch error"))
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        result = await connector._create_all_thread_edges_for_user("org-1", user, [record])
        assert result == 0

    @pytest.mark.asyncio
    async def test_outer_exception_returns_zero(self):
        connector = _make_connector()
        user = MagicMock(email="u@test.com")

        connector._find_parent_by_conversation_index_from_db = AsyncMock(
            side_effect=Exception("Unexpected")
        )

        record = MagicMock()
        record.conversation_index = "idx"
        record.thread_id = "t1"
        record.id = "r1"

        result = await connector._create_all_thread_edges_for_user("org-1", user, [record])
        assert result == 0


# ===========================================================================
# _find_parent_by_conversation_index_from_db (error path)
# ===========================================================================


class TestFindParentByConversationIndexAdditional:

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        connector = _make_connector()
        user = MagicMock(user_id="u1")

        mock_tx = MagicMock()
        mock_tx.get_record_by_conversation_index = AsyncMock(side_effect=Exception("DB err"))
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        child_index = base64.b64encode(b"A" * 27).decode()
        result = await connector._find_parent_by_conversation_index_from_db(child_index, "t1", "org-1", user)
        assert result is None

    @pytest.mark.asyncio
    async def test_parent_not_found_returns_none(self):
        connector = _make_connector()
        user = MagicMock(user_id="u1")

        mock_tx = MagicMock()
        mock_tx.get_record_by_conversation_index = AsyncMock(return_value=None)
        mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
        mock_tx.__aexit__ = AsyncMock(return_value=None)
        connector.data_store_provider.transaction.return_value = mock_tx

        child_index = base64.b64encode(b"A" * 27).decode()
        result = await connector._find_parent_by_conversation_index_from_db(child_index, "t1", "org-1", user)
        assert result is None


# ===========================================================================
# _sync_users (additional)
# ===========================================================================


class TestSyncUsersAdditional:

    @pytest.mark.asyncio
    async def test_users_without_matching_enterprise_not_synced(self):
        connector = _make_connector()

        enterprise_user = AppUser(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_id="su1", email="enterprise@test.com", full_name="Ent User",
        )
        connector._get_all_users_external = AsyncMock(return_value=OutlookUserListing([enterprise_user]))

        active_user = MagicMock()
        active_user.email = "other@test.com"
        active_user.source_user_id = None
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[active_user])
        connector._populate_user_cache = AsyncMock()

        users = await connector._sync_users()
        assert len(users) == 0

    @pytest.mark.asyncio
    async def test_exception_propagates(self):
        connector = _make_connector()
        connector._get_all_users_external = AsyncMock(side_effect=Exception("API down"))

        with pytest.raises(Exception, match="API down"):
            await connector._sync_users()


# ===========================================================================
# _safe_get_attr (dict path)
# ===========================================================================


# ===========================================================================
# _sync_user_groups error in group processing continues
# ===========================================================================


class TestSyncUserGroupsErrorHandling:

    @pytest.mark.asyncio
    async def test_group_processing_error_continues(self):
        connector = _make_connector()
        connector.external_users_client = MagicMock()
        connector._user_cache = {}

        group1 = MagicMock()
        group1.id = "g1"
        group1.display_name = "Bad Group"
        group1.additional_data = {}
        group1.mail = None
        group1.mail_nickname = None
        group1.description = None

        group2 = MagicMock()
        group2.id = "g2"
        group2.display_name = "Good Group"
        group2.additional_data = {}
        group2.description = "desc"
        group2.mail = "good@test.com"
        group2.mail_nickname = "good"

        connector._get_all_microsoft_365_groups = AsyncMock(return_value=[group1, group2])
        connector._get_group_members = AsyncMock(side_effect=[Exception("Err"), []])
        connector._transform_group_to_record_group = MagicMock(return_value=None)
        _stub_sync_points(connector)
        connector.data_entities_processor.note_kept_user_group = AsyncMock()

        result = await connector._sync_user_groups()
        assert len(result) >= 1
        # The group whose members failed is still listed, so it must not read as deleted.
        connector.data_entities_processor.on_user_group_deleted.assert_not_awaited()


# ===========================================================================
# _transform_folder_to_record_group nested folder
# ===========================================================================


class TestTransformFolderNestedFolder:

    def test_nested_folder_has_parent_id(self):
        connector = _make_connector()

        folder = MagicMock()
        folder.id = "f2"
        folder.display_name = "Subfolder"
        folder.parent_folder_id = "f1"

        user = MagicMock()
        user.email = "u@test.com"

        result = connector._transform_folder_to_record_group(folder, user, is_top_level=False)
        assert result is not None
        assert result.parent_external_group_id == "f1"

    def test_top_level_folder_no_parent_id(self):
        connector = _make_connector()

        folder = MagicMock()
        folder.id = "f1"
        folder.display_name = "Inbox"
        folder.parent_folder_id = "some-parent"

        user = MagicMock()
        user.email = "u@test.com"

        result = connector._transform_folder_to_record_group(folder, user, is_top_level=True)
        assert result is not None
        assert result.parent_external_group_id is None


# ===========================================================================
# Listing completeness and inventory deletions
# ===========================================================================


class TestDeltaPaging:

    @pytest.mark.asyncio
    async def test_a_repeated_delta_next_link_raises_instead_of_looping(self) -> None:
        from app.connectors.sources.microsoft.common.outlook_folders import (
            read_delta_pages,
        )

        page = MagicMock(value=[], odata_next_link="https://graph.microsoft.com/v1.0/delta?$skiptoken=1", odata_delta_link=None)
        fetch = AsyncMock(return_value=MagicMock(success=True, data=page))

        with pytest.raises(Exception, match="repeated a delta nextLink"):
            async for _ in read_delta_pages(fetch, None, "inbox", MagicMock()):
                pass
        assert fetch.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("second_read", [
        RuntimeError("text from Graph"), MagicMock(success=False, error="Code: 403 text from Graph"),
    ])
    async def test_mail_is_handed_on_when_the_read_for_its_links_breaks(self, second_read, caplog) -> None:
        from app.connectors.sources.microsoft.common.outlook_folders import (
            read_delta_pages,
        )

        mail = MagicMock(web_link="as-read")
        page = MagicMock(value=[mail], odata_next_link=None, odata_delta_link="delta")
        fetch = AsyncMock(side_effect=[MagicMock(success=True, data=page), second_read])

        read = [found async for found in read_delta_pages(
            fetch, None, "inbox", logging.getLogger("outlook"), shared_mailbox=True)]

        assert read == [([mail], "delta", True, False)]
        assert mail.web_link == "", "the permanent id's link would replace a stored one that works"
        assert fetch.await_args_list == [call(None), call(None, {"Prefer": 'IdType="RestId"'})]
        assert [r.folder_id for r in caplog.records] == ["inbox"]
        assert_text_free(caplog.records, "text from Graph")


class TestChildFolderPaging:

    @pytest.mark.asyncio
    async def test_without_a_next_link_a_full_page_pages_on_with_skip(self) -> None:
        connector = _make_connector()
        parent = MagicMock(id="f1", display_name="Parent", child_folder_count=3)
        children = [MagicMock(id=f"c{i}", display_name=f"C{i}", child_folder_count=0) for i in range(3)]
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_mail_folders_list_child_folders = AsyncMock(side_effect=[
            _make_graph_response(success=True, data=MagicMock(value=children[:2], odata_next_link=None)),
            _make_graph_response(success=True, data=MagicMock(value=children[2:], odata_next_link=None)),
        ])

        with patch.object(OutlookSyncConfig, "MAX_FOLDER_PAGE_SIZE", 2):
            result = await connector._get_child_folders_recursive("su1", parent)

        assert [f.id for f in result] == ["c0", "c1", "c2"]
        calls = connector.external_outlook_client.users_mail_folders_list_child_folders.call_args_list
        assert [(c[1]["top"], c[1]["skip"]) for c in calls] == [(2, 0), (2, 2)]


class TestDropMissingUserFolders:

    def _connector(self, previous_ids, fingerprint=None) -> OutlookConnector:
        connector = _stub_sync_points(_make_connector())
        connector.sync_filters = FilterCollection()
        if fingerprint is None:
            fingerprint = connector._filter_fingerprint(SyncFilterKey.FOLDERS, SyncFilterKey.CUSTOM_FOLDERS)
        connector.email_delta_sync_point.read_sync_point = AsyncMock(return_value={
            OutlookSyncPointKeys.FOLDER_IDS: previous_ids,
            OutlookSyncPointKeys.FILTER_FINGERPRINT: fingerprint,
        })
        connector.data_entities_processor.on_record_group_deleted = AsyncMock()
        return connector

    @pytest.mark.asyncio
    async def test_deletes_folders_gone_since_last_inventory(self) -> None:
        connector = self._connector(["f1", "f2"])
        user = _make_user(source_user_id="su1")

        await connector._drop_missing_user_folders(user, {"f1", "f3"})

        connector.data_entities_processor.on_record_group_deleted.assert_awaited_once_with(
            external_group_id="f2", connector_id=connector.connector_id,
        )
        key, value = connector.email_delta_sync_point.update_sync_point.call_args[0]
        assert "su1" in key
        assert value[OutlookSyncPointKeys.FOLDER_IDS] == ["f1", "f3"]
        assert value[OutlookSyncPointKeys.FILTER_FINGERPRINT] == connector._filter_fingerprint(
            SyncFilterKey.FOLDERS, SyncFilterKey.CUSTOM_FOLDERS
        )

    @pytest.mark.asyncio
    async def test_filter_change_deletes_nothing(self) -> None:
        """An inventory taken under another folder filter never reads as a deletion."""
        connector = self._connector(["f1", "f2"], fingerprint="folders=in:['Inbox']|custom_folders=")

        await connector._drop_missing_user_folders(_make_user(), {"f1"})

        connector.data_entities_processor.on_record_group_deleted.assert_not_awaited()
        connector.email_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_first_run_deletes_nothing(self) -> None:
        connector = _stub_sync_points(_make_connector())
        connector.sync_filters = FilterCollection()
        connector.data_entities_processor.on_record_group_deleted = AsyncMock()

        await connector._drop_missing_user_folders(_make_user(), {"f1"})

        connector.data_entities_processor.on_record_group_deleted.assert_not_awaited()
        connector.email_delta_sync_point.update_sync_point.assert_awaited_once()


class TestDropMissingGroups:

    def _connector(self, previous_ids, fingerprint=None) -> OutlookConnector:
        connector = _stub_sync_points(_make_connector())
        connector.sync_filters = FilterCollection()
        if fingerprint is None:
            fingerprint = connector._filter_fingerprint(SyncFilterKey.GROUPS)
        connector.group_conversations_sync_point.read_sync_point = AsyncMock(return_value={
            OutlookSyncPointKeys.GROUP_IDS: previous_ids,
            OutlookSyncPointKeys.FILTER_FINGERPRINT: fingerprint,
        })
        connector.data_entities_processor.on_record_group_deleted = AsyncMock()
        return connector

    @pytest.mark.asyncio
    async def test_deletes_groups_gone_since_last_inventory(self) -> None:
        connector = self._connector(["g1", "g2"])

        await connector._drop_missing_groups({"g1"})

        connector.data_entities_processor.on_record_group_deleted.assert_awaited_once_with(
            external_group_id="g2", connector_id=connector.connector_id,
        )
        connector.data_entities_processor.on_user_group_deleted.assert_awaited_once_with(
            external_group_id="g2", connector_id=connector.connector_id,
        )
        _, value = connector.group_conversations_sync_point.update_sync_point.call_args[0]
        assert value[OutlookSyncPointKeys.GROUP_IDS] == ["g1"]

    @pytest.mark.asyncio
    async def test_dropped_group_deletes_its_conversation_cursor(self) -> None:
        """A restored group with the same id must not resume from its old cursor."""
        connector = self._connector(["g1", "g2"])

        await connector._drop_missing_groups({"g1"})

        connector.group_conversations_sync_point.delete_sync_point.assert_awaited_once()
        (key,) = connector.group_conversations_sync_point.delete_sync_point.call_args[0]
        assert key.endswith("g2")
        assert OutlookSyncPointKeys.SEGMENT_GROUP in key
        assert OutlookSyncPointKeys.SEGMENT_GROUP_INVENTORY not in key

    @pytest.mark.asyncio
    async def test_filter_change_deletes_nothing(self) -> None:
        connector = self._connector(["g1", "g2"], fingerprint="groups=in:['eng@contoso.com']")

        await connector._drop_missing_groups({"g1"})

        connector.data_entities_processor.on_record_group_deleted.assert_not_awaited()
        connector.data_entities_processor.on_user_group_deleted.assert_not_awaited()
        connector.group_conversations_sync_point.delete_sync_point.assert_not_awaited()
        connector.group_conversations_sync_point.update_sync_point.assert_awaited_once()


class TestDropRemovedAttachments:

    @pytest.mark.asyncio
    async def test_deletes_only_children_no_longer_on_the_mail(self) -> None:
        connector = _make_connector()
        connector.data_entities_processor.get_records_by_parent = AsyncMock(return_value=[
            MagicMock(external_record_id="a1"), MagicMock(external_record_id="a2"),
        ])

        await connector._drop_removed_attachments("m1", {"a1"})

        connector.data_entities_processor.get_records_by_parent.assert_awaited_once_with(
            connector.connector_id, "m1", RecordType.FILE.value
        )
        connector.data_entities_processor.delete_record_by_external_id.assert_awaited_once_with(
            connector.connector_id, "a2"
        )


class TestGroupConversationCursor:

    @pytest.mark.asyncio
    async def test_failed_thread_keeps_cursor(self) -> None:
        connector = _stub_sync_points(_make_connector())
        connector.external_outlook_client = MagicMock()
        connector._get_group_threads = AsyncMock(return_value=[MagicMock(id="t1"), MagicMock(id="t2")])
        connector._process_group_thread = AsyncMock(side_effect=[Exception("API fail"), 2])
        group = AppUserGroup(
            app_name=Connectors.OUTLOOK, connector_id="conn-1",
            source_user_group_id="g1", name="Eng",
        )

        result = await connector._sync_single_group_conversations(group)

        assert result == 2
        connector.group_conversations_sync_point.update_sync_point.assert_not_awaited()


def _make_message(is_draft, change_key="ck-2", message_id="m1") -> MagicMock:
    msg = MagicMock()
    msg.id = message_id
    msg.subject = "Subject"
    msg.is_draft = is_draft
    msg.change_key = change_key
    msg.body_preview = "Preview"
    msg.has_attachments = False
    msg.created_date_time = datetime(2024, 1, 1, tzinfo=timezone.utc)
    msg.last_modified_date_time = datetime(2024, 6, 1, tzinfo=timezone.utc)
    msg.web_link = ""
    msg.from_ = None
    msg.to_recipients = []
    msg.cc_recipients = []
    msg.bcc_recipients = []
    msg.conversation_id = "conv-1"
    msg.internet_message_id = "imid-1"
    msg.conversation_index = None
    msg.additional_data = {}
    return msg


class TestMailRevision:
    """The mail revision follows indexed content, not changeKey (which a read or flag moves)."""

    def _connector(self, existing=None) -> OutlookConnector:
        connector = _make_connector()
        connector.indexing_filters = MagicMock()
        connector.indexing_filters.is_enabled = MagicMock(return_value=True)
        connector._get_existing_record = AsyncMock(return_value=existing)
        connector._extract_email_permissions = AsyncMock(return_value=[])
        return connector

    def _existing(self, message) -> MagicMock:
        return MagicMock(id="rec-1", external_revision_id=mail_content_revision(message),
                         external_record_group_id="f1", version=3)

    @pytest.mark.asyncio
    async def test_read_or_flag_change_does_not_bump_version(self) -> None:
        existing = self._existing(_make_message(is_draft=False, change_key="ck-1"))
        connector = self._connector(existing)

        result = await connector._process_single_email_with_folder(
            "org-1", "u@test.com", _make_message(is_draft=False, change_key="ck-2"), "f1", "Inbox"
        )

        assert result.content_changed is False
        assert result.is_updated is False
        assert result.record.version == 3
        assert result.record.external_revision_id == existing.external_revision_id

    @pytest.mark.asyncio
    async def test_edited_mail_bumps_version(self) -> None:
        existing = self._existing(_make_message(is_draft=False))
        connector = self._connector(existing)
        edited = _make_message(is_draft=False)
        edited.body_preview = "Updated body"

        result = await connector._process_single_email_with_folder("org-1", "u@test.com", edited, "f1", "Inbox")

        assert result.content_changed is True
        assert result.record.version == 4

    @pytest.mark.asyncio
    async def test_edited_draft_bumps_version(self) -> None:
        """A draft edit past the preview (or a new attachment) only shows in its changeKey."""
        existing = self._existing(_make_message(is_draft=True, change_key="ck-1"))
        connector = self._connector(existing)

        result = await connector._process_single_email_with_folder(
            "org-1", "u@test.com", _make_message(is_draft=True, change_key="ck-2"), "f1", "Drafts"
        )

        assert result.content_changed is True
        assert result.record.version == 4


class TestAttachmentListingFailure:

    @pytest.mark.asyncio
    async def test_listing_error_marks_the_message_failed(self) -> None:
        """The folder's delta link must not advance past a mail saved without its attachments."""
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_outlook_client.users_messages_list_attachments = AsyncMock(
            return_value=_make_graph_response(success=False, error="Throttled")
        )
        email_update = MagicMock(is_new=True, content_changed=False)
        connector._process_single_email_with_folder = AsyncMock(return_value=email_update)
        connector._extract_email_permissions = AsyncMock(return_value=[])
        msg = _make_message(is_draft=False)
        msg.has_attachments = True

        updates, ok = await connector._process_single_message("org-1", _make_user(), msg, "f1", "Inbox")

        assert (updates, ok) == ([email_update], False)


class TestRunSyncGroupsIsolation:

    @pytest.mark.asyncio
    @patch("app.connectors.sources.microsoft.outlook.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_groups_failure_still_syncs_mail_and_counts_as_skipped(self, mock_filters) -> None:
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector = _make_connector()
        connector.external_outlook_client = MagicMock()
        connector.external_users_client = MagicMock()
        connector._reinitialize_client_if_needed = AsyncMock()
        connector._list_shared_mailboxes = AsyncMock(return_value=None)
        connector._known_shared_mailbox_ids = AsyncMock(return_value=set())
        connector._sync_users = AsyncMock(return_value=[MagicMock(email="u@test.com")])
        connector._sync_user_groups = AsyncMock(side_effect=Exception("Group.Read.All missing"))
        connector._sync_group_conversations = AsyncMock()
        processed = []

        async def mock_process_users(org_id, users) -> AsyncIterator[str]:
            processed.extend(users)
            yield "done"

        connector._process_users = mock_process_users

        await connector.run_sync()

        assert len(processed) == 1
        connector._sync_group_conversations.assert_not_awaited()
        assert connector._skipped["groups"] == 1
        assert connector.full_sync_coverage().complete is False


class TestConnectorRegistration:

    def test_outlook_connector_is_decorated(self) -> None:
        """ConnectorRegistry skips a class without _connector_metadata, silently dropping the connector."""
        assert "_connector_metadata" in vars(OutlookConnector)
        assert OutlookConnector._connector_metadata["name"]


class TestGraphStreamError:
    @pytest.mark.parametrize(("error", "status"), [
        ("Outlook API call failed: \n APIError\n Code: 401\n message: None", 409),
        ("Outlook API call failed: \n APIError\n Code: 403\n message: None", 403),
        ("Outlook API call failed: \n APIError\n Code: 404\n message: None", 404),
        ("Outlook API call failed: \n APIError\n Code: 429\n message: None", 429),
        ("AADSTS7000222: The provided client secret keys are expired.", 409),
        ("something unexpected", 500),
    ])
    def test_a_graph_failure_keeps_its_meaning_for_the_preview(self, error, status) -> None:
        from app.connectors.sources.microsoft.common.outlook_folders import (
            graph_stream_error,
        )

        assert graph_stream_error(RuntimeError(error), "Outlook").status_code == status
