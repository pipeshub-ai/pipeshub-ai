import base64
import html
import re
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from logging import Logger
from urllib.parse import quote

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from msgraph.generated.models.attachment import Attachment  # type: ignore
from msgraph.generated.models.mail_folder import MailFolder  # type: ignore
from msgraph.generated.models.message import Message  # type: ignore
from msgraph.generated.models.recipient import Recipient  # type: ignore

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
    RecordRelations,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
    oauth_app_not_linked_error,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    not_found_at_source,
)
from app.connectors.core.base.source_metadata import apply_source_metadata, held_metadata, source_metadata
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.core.constants import (
    CONNECTOR_EMAIL_IDENTITY_INFO,
    AuthFieldKeys,
    BatchConfig,
    ConfigPaths,
    IconPaths,
    OAuthConfigKeys,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.connector_builder import (
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    DatetimeOperator,
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOperator,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    MultiselectOperator,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import note_unread_parts
from app.connectors.sources.microsoft.common.apps import OutlookIndividualApp
from app.connectors.sources.microsoft.common.constants import (
    MicrosoftGraphScopes,
    MicrosoftOAuth,
    MicrosoftOAuthParams,
    escape_odata_string,
)
from app.connectors.sources.microsoft.common.content_type_utils import (
    attachment_metadata_from_graph,
)
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.connectors.sources.microsoft.common.outlook_constants import (
    SHARED_MAILBOX_PREFIX,
    MessagesDeltaResult,
    OutlookAPIFields,
    OutlookConnectorNames,
    OutlookCredentials,
    OutlookDefaults,
    OutlookDocs,
    OutlookFilterKeys,
    OutlookHTTPDetails,
    OutlookMediaTypes,
    OutlookOAuthConfig,
    OutlookOAuthRedirectURIs,
    OutlookODataFields,
    OutlookSyncConfig,
    OutlookSyncPointKeys,
    OutlookThreadDetection,
    graph_error_status,
    is_folder_not_found_error,
    mail_content_revision,
    normalize_conversation_index,
)
from app.connectors.sources.microsoft.common.outlook_folders import (
    MailThreadRef,
    OutlookFolderInventoryMixin,
    cap_attachment_indexing,
    cap_mailbox_calls,
    close_graph_client,
    graph_stream_error,
    iter_graph_stream,
    mail_author,
    mail_core_fields,
    mail_sender,
    mail_sent_at,
    mail_thread_ref,
    mailbox_log_id,
    notify_sync_outcome,
    open_graph_stream,
    pace_graph_calls,
    prefer_immutable_ids,
    raise_for_graph_stream,
    read_child_folders,
    read_delta_pages,
    removed_mail_update,
    unsynced_attachment_kind,
)
from app.models.entities import (
    AppUser,
    FileRecord,
    MailRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    SourcePerson,
)
from app.models.permission import Permission
from app.services.graph_db.common.record_visibility import in_connector_trash
from app.sources.client.microsoft.microsoft import (
    GraphMode,
    MSGraphClientWithDelegatedAuth,
)
from app.sources.client.microsoft.microsoft import (
    MSGraphClient as ExternalMSGraphClient,
)
from app.sources.external.microsoft.outlook.outlook import (
    OutlookCalendarContactsDataSource,
    OutlookCalendarContactsResponse,
    OutlookMailFoldersResponse,
)
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import failure_reason, log_skipped_part
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import (
    datetime_to_epoch_ms,
    get_epoch_timestamp_in_ms,
)

# The shared mailbox (its address) the Graph calls of this task read, or None for the signed-in
# user's own mailbox. A context variable, so a record streamed during a sync reads its own mailbox.
_shared_mailbox: ContextVar[str | None] = ContextVar("outlook_shared_mailbox", default=None)
# A shared mailbox's source user id, so its mailbox root (``mailbox:shared:<address>``) names it.
# Anything else would reach Graph as a mailbox name. No "/" in the local part: the address is a path segment.
_MAILBOX_ADDRESS = re.compile(
    r"[A-Za-z0-9!#$%&'*+=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+=?^_`{|}~-]+)*@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)
_USERS_METHODS = {
    "me_list_mail_folders": "users_list_mail_folders",
    "me_get_mail_folders": "users_get_mail_folders",
    "me_mail_folders_list_child_folders": "users_mail_folders_list_child_folders",
    "me_mail_folders_mail_folder_messages_delta": "users_user_mail_folders_mail_folder_messages_delta",
    "me_get_message": "users_get_messages",
    "me_messages_list_attachments": "users_messages_list_attachments",
}
# Graph's well-known names of the top-level mail folders a shared mailbox is read by when its root is
# not open to the user. Deleted Items is left out, as everywhere else.
_WELL_KNOWN_FOLDERS = ("inbox", "sentitems", "drafts", "archive", "junkemail", "outbox", "conversationhistory")


def _no_access(error: object) -> bool:
    """True when Graph refused a shared mailbox read because the user may not open it (or it does not exist)."""
    return graph_error_status(error) in (HttpStatusCode.FORBIDDEN.value, HttpStatusCode.NOT_FOUND.value)


class _Refused(Exception):
    """The user may not open a shared mailbox, or one of its folders: its first read was refused (403/404).
    A refusal later on (a next page) is an ordinary failure, which keeps the stored mail."""


def _mail_call(client: OutlookCalendarContactsDataSource, me_method: str, **kwargs: object) -> Awaitable[object]:
    """``me_method`` on the signed-in user's mailbox, or its ``/users/{address}`` form on the shared one being read."""
    mailbox = _shared_mailbox.get()
    if mailbox is None:
        return getattr(client, me_method)(**kwargs)
    return getattr(client, _USERS_METHODS[me_method])(user_id=mailbox, **kwargs)


@ConnectorBuilder(OutlookConnectorNames.PERSONAL)\
    .in_group("Microsoft 365")\
    .with_description("Sync emails from your personal Outlook mailbox")\
    .with_categories(["Email"])\
    .with_scopes([ConnectorScope.PERSONAL.value])\
    .with_resilience_config(
        # The vendor's quota is the org's shared budget (app.services.rate_budget.families), which this policy
        # takes from; the rate is this process's own cap when that budget is unreachable. Retries stay the
        # connector's own (max_retries 0): the Graph SDK's retry handler retries below the pacing hook.
        rate_limit=OutlookSyncConfig.GRAPH_RATE_LIMIT,
        max_retries=0,
    )\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name=OutlookConnectorNames.PERSONAL,
            authorize_url=MicrosoftOAuth.authorize_url(),
            token_url=MicrosoftOAuth.token_url(),
            redirect_uri=OutlookOAuthRedirectURIs.PERSONAL,
            scopes=OAuthScopeConfig(
                personal_sync=[
                    MicrosoftGraphScopes.MAIL_READ,
                    MicrosoftGraphScopes.MAIL_READ_SHARED,
                    MicrosoftGraphScopes.USER_READ,
                    MicrosoftGraphScopes.OFFLINE_ACCESS,
                ],
                team_sync=[],
                agent=[]
            ),
            fields=[
                CommonFields.tenant_id("Azure AD App Registration"),
                CommonFields.client_id("Azure AD App Registration"),
                CommonFields.client_secret("Azure AD App Registration")
            ],
            icon_path=IconPaths.connector_icon(Connectors.OUTLOOK.value),
            app_group="Microsoft 365",
            app_description="OAuth application for accessing Outlook mailbox API",
            app_categories=["Email"],
            additional_params={
                "response_mode": MicrosoftOAuthParams.RESPONSE_MODE_QUERY,
                "prompt": MicrosoftOAuthParams.PROMPT_SELECT_ACCOUNT,
            }
        )
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.OUTLOOK.value))
        .add_documentation_link(DocumentationLink(
            "Azure AD App Registration Setup",
            OutlookDocs.AZURE_AD_SETUP_URL,
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            "Pipeshub Documentation",
            OutlookDocs.PIPESHUB_DOCS_URL_PERSONAL,
            "pipeshub"
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, OutlookSyncConfig.DEFAULT_SYNC_INTERVAL_MINUTES)
        .add_filter_field(FilterField(
            name=SyncFilterKey.FOLDERS.value,
            display_name="Mail Folders",
            filter_type=FilterType.MULTISELECT,
            category=FilterCategory.SYNC,
            description="Select folders to sync. Leave empty to sync all folders except Deleted Items; "
            "select Deleted Items to sync it too.",
            option_source_type=OptionSourceType.DYNAMIC,
            default_operator=MultiselectOperator.IN.value
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.RECEIVED_DATE.value,
            display_name="Received Date",
            description="Filter emails by received date. Defaults to last 90 days.",
            filter_type=FilterType.DATETIME,
            category=FilterCategory.SYNC,
            default_operator=DatetimeOperator.LAST_90_DAYS.value,
            default_value=None  # For LAST_X_DAYS operators, value is not needed
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.SHARED_MAILBOXES.value,
            display_name="Shared Mailboxes",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            description="Email addresses of shared mailboxes to sync too, such as helpdesk@contoso.com. "
            "The folders you can open in Outlook are synced.",
            option_source_type=OptionSourceType.MANUAL,
            allowed_operators=[FilterOperator.IN],
        ))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(FilterField(
            name=IndexingFilterKey.MAILS.value,
            display_name="Index Emails",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of email messages",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name=IndexingFilterKey.ATTACHMENTS.value,
            display_name="Index Attachments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of email attachments",
            default_value=True
        ))
    )\
    .build_decorator()
class OutlookIndividualConnector(OutlookFolderInventoryMixin, BaseConnector):
    """Microsoft Outlook Personal connector for syncing emails from your mailbox."""

    FOLDER_FILTER_KEYS = (SyncFilterKey.FOLDERS,)

    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            OutlookIndividualApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by
        )
        self.external_outlook_client: OutlookCalendarContactsDataSource | None = None
        self.credentials: OutlookCredentials | None = None
        self.connector_id = connector_id
        self._current_access_token: str | None = None  # Track current token for refresh detection
        # Set when refreshing the token failed this run: each refresh_now Microsoft rejects counts
        # toward deactivating the connector, so it is tried once per run.
        self._token_renewal_failed = False
        # The client the last token swap replaced; closed at the next swap (see _get_fresh_graph_client).
        self._retired_graph_client: ExternalMSGraphClient | None = None

        # Personal connector attributes
        self.connector_scope: str | None = None
        self.created_by: str | None = None
        self.creator_email: str | None = None

        self.email_delta_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=self.data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=self.data_store_provider
        )

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()
        # What this run skipped after errors, for its one summary notification.
        self._skipped: dict[str, int] = {"folders": 0, "mails": 0}
        # The picked shared mailboxes Microsoft refused to open this run, named in that notification.
        self._refused_mailboxes: list[str] = []

    async def init(self) -> bool:
        """Initialize the Outlook Personal connector with credentials and Graph client."""
        try:
            connector_id = self.connector_id

            # Read connector scope and creator info from config
            config_path = ConfigPaths.CONNECTOR_CONFIG_PATH.format(connector_id=connector_id)
            config = await self.config_service.get_config(config_path)

            if not config:
                raise ValueError(f"Configuration not found for connector {connector_id}")

            self.connector_scope = config.get(OAuthConfigKeys.SCOPE, OutlookOAuthConfig.CONFIG_SCOPE_PERSONAL_DEFAULT)

            # Get creator user from connector instance (uses proper abstraction)
            creator_user = await self.data_entities_processor.get_app_creator_user(self.connector_id)
            if not creator_user:
                raise ValueError(f"Creator user not found for connector {self.connector_id}")

            self.created_by = creator_user.user_id
            self.creator_email = creator_user.email

            self.logger.info(
                f"Initializing Outlook Personal connector for its creator (user_id: {self.created_by})"
            )

            # Load credentials (OAuth config with tenant_id, client_id, client_secret)
            self.credentials = await self._get_credentials(connector_id, config)

            # Get access token from connector config
            credentials_data = config.get(OAuthConfigKeys.CREDENTIALS, {})
            access_token = credentials_data.get(OAuthConfigKeys.ACCESS_TOKEN)

            if not access_token:
                raise self._not_signed_in_error()

            # Store current token for refresh detection
            self._current_access_token = access_token
            # A re-init (config change) replaces the client: close the old ones.
            for old in (getattr(self, "external_client", None), getattr(self, "_retired_graph_client", None)):
                await close_graph_client(old, self.logger)
            self._retired_graph_client = None

            # Create delegated auth client directly (for personal connector with user OAuth)
            delegated_client = MSGraphClientWithDelegatedAuth(
                access_token=access_token,
                tenant_id=self.credentials.tenant_id,
                logger=self.logger,
                resilience=self.resilience,
            )
            self.external_client = prefer_immutable_ids(ExternalMSGraphClient(delegated_client, mode=GraphMode.DELEGATED))
            pace_graph_calls(self.external_client, self.resilience)
            cap_mailbox_calls(self.external_client, self.credentials.client_id, self.connector_id)

            # Create Outlook data source client
            self.external_outlook_client = OutlookCalendarContactsDataSource(self.external_client)

            return True

        except ConnectorInitError:
            raise
        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.error(f"Failed to initialize Outlook Personal connector: {e}")
            return False

    async def test_connection_and_access(self) -> bool:
        """Test connection by fetching current user's mail folders via delegated auth."""
        try:
            if not self.external_outlook_client:
                self.logger.error("External outlook client not initialized")
                return False

            # Ensure we have fresh token before testing
            await self._get_fresh_graph_client()

            # Test by listing mail folders with minimal fields
            response = await self._call_graph(lambda client: client.me_list_mail_folders(
                top=1,
                select=OutlookAPIFields.FOLDER_SELECT_FIELDS
            ))

            if not response.success:
                self.logger.error(f"Connection test failed: {response.error}")
                status = graph_error_status(response.error)
                if status == HttpStatusCode.UNAUTHORIZED.value:
                    raise self._not_signed_in_error()
                if status == HttpStatusCode.FORBIDDEN.value:
                    raise ConnectorInitError(
                        "Microsoft refused access to the mailbox. Sign in again on the connector's "
                        "Authorize tab and accept the Mail.Read permission; if your organization "
                        "requires it, ask an admin to grant consent to the OAuth app."
                    )
                return False

            self.logger.info("Outlook Personal connector connection test passed")
            return True

        except ConnectorInitError:
            raise
        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error(f"Connection test failed: {e}")
            return False

    async def _get_credentials(self, connector_id: str, config: dict) -> OutlookCredentials:
        """Load Outlook credentials from configuration."""
        try:
            # Extract auth configuration
            auth_config = config.get(OAuthConfigKeys.AUTH, {})
            oauth_config_id = auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID)

            if not oauth_config_id:
                self.logger.error(
                    "Outlook Personal has no oauthConfigId in its auth config; it reads its "
                    "client ID and secret only from a linked OAuth app."
                )
                raise oauth_app_not_linked_error()

            oauth_config = await self._fetch_oauth_config_by_id(
                oauth_config_id=oauth_config_id,
                connector_type=OutlookOAuthConfig.CONNECTOR_TYPE_PERSONAL,
                auth_config=auth_config,
            )

            if not oauth_config:
                self.logger.error(f"OAuth config {oauth_config_id} not found for Outlook Personal connector.")
                raise ValueError(f"OAuth config {oauth_config_id} not found for Outlook Personal connector.")

            oauth_config_data = oauth_config.get(OAuthConfigKeys.CONFIG, {})

            tenant_id = oauth_config_data.get(AuthFieldKeys.TENANT_ID)
            client_id = oauth_config_data.get(AuthFieldKeys.CLIENT_ID)
            client_secret = oauth_config_data.get(AuthFieldKeys.CLIENT_SECRET)

            if not all((tenant_id, client_id, client_secret)):
                self.logger.error("Incomplete Outlook Personal OAuth config. Ensure tenantId, clientId and clientSecret are configured.")
                raise ConnectorInitError(
                    "The OAuth app linked to this connector is missing its Directory (Tenant) ID, "
                    "Application (Client) ID or client secret. An admin can complete it on the "
                    "connector's Authenticate Instance tab."
                )

            return OutlookCredentials(
                tenant_id=tenant_id,
                client_id=client_id,
                client_secret=client_secret,
                has_admin_consent=False,
            )
        except Exception as e:
            self.logger.error(f"Failed to load Outlook credentials for connector {connector_id}: {e}")
            raise

    async def _get_fresh_graph_client(self) -> OutlookCalendarContactsDataSource:
        """
        Get Outlook client with ALWAYS-FRESH access token.

        This method:
        1. Fetches current OAuth token from config
        2. Compares with stored token
        3. Rebuilds client ONLY if token changed (to handle token refresh)
        4. Returns client with current token

        This ensures long-running syncs can handle token refresh by the background TokenRefreshService.

        Returns:
            OutlookCalendarContactsDataSource with current valid token
        """
        if not self.external_outlook_client:
            raise Exception("Outlook client not initialized. Call init() first.")

        # Fetch current config from etcd (async I/O)
        config_path = ConfigPaths.CONNECTOR_CONFIG_PATH.format(connector_id=self.connector_id)
        config = await self.config_service.get_config(config_path)

        if not config:
            raise Exception("Outlook configuration not found")

        # Extract fresh access token
        credentials_config = config.get(OAuthConfigKeys.CREDENTIALS, {}) or {}
        fresh_token = credentials_config.get(OAuthConfigKeys.ACCESS_TOKEN, "")

        if not fresh_token:
            raise self._not_signed_in_error()

        # Rebuild client if token changed (TokenRefreshService may have updated it)
        if self._current_access_token != fresh_token:
            self.logger.debug("Updating Outlook client with refreshed access token")
            self._current_access_token = fresh_token

            # Rebuild delegated auth client with fresh token
            delegated_client = MSGraphClientWithDelegatedAuth(
                access_token=fresh_token,
                tenant_id=self.credentials.tenant_id,
                logger=self.logger,
                resilience=self.resilience,
            )
            # The client replaced at the previous swap is closed now, not the one just replaced:
            # a preview may still be streaming through that one.
            await close_graph_client(getattr(self, "_retired_graph_client", None), self.logger)
            self._retired_graph_client = self.external_client
            self.external_client = prefer_immutable_ids(ExternalMSGraphClient(delegated_client, mode=GraphMode.DELEGATED))
            pace_graph_calls(self.external_client, self.resilience)
            cap_mailbox_calls(self.external_client, self.credentials.client_id, self.connector_id)
            self.external_outlook_client = OutlookCalendarContactsDataSource(self.external_client)

        return self.external_outlook_client

    def _not_signed_in_error(self) -> ConnectorInitError:
        return ConnectorInitError(
            f"{self.display_name} is not signed in to Microsoft, or its sign-in has expired. "
            "Sign in again on the connector's Authorize tab."
        )

    async def _call_graph(self, call: Callable[[OutlookCalendarContactsDataSource], Awaitable[object]]) -> object:
        """Run ``call`` with the current client; on a Graph 401, renew the token and run it once more.

        A call answers a failure either as a response with ``success=False`` or by raising.
        """
        try:
            result = await call(self.external_outlook_client)
        except Exception as e:
            if graph_error_status(e) != HttpStatusCode.UNAUTHORIZED.value or not await self._renew_token_after_401():
                raise
            return await call(self.external_outlook_client)
        if (getattr(result, "success", True) is False
                and graph_error_status(getattr(result, "error", None)) == HttpStatusCode.UNAUTHORIZED.value
                and await self._renew_token_after_401()):
            return await call(self.external_outlook_client)
        return result

    async def _renew_token_after_401(self) -> bool:
        """Swap in a newer stored token, or refresh it now. True when the client has a new token."""
        rejected = self._current_access_token
        try:
            await self._get_fresh_graph_client()
            if self._current_access_token != rejected:
                return True
            config = await self.config_service.get_config(
                ConfigPaths.CONNECTOR_CONFIG_PATH.format(connector_id=self.connector_id)
            )
            if getattr(self, "_token_renewal_failed", False):
                return False
            refresh_token = ((config or {}).get(OAuthConfigKeys.CREDENTIALS) or {}).get("refresh_token")
            refresh_service = startup_service.get_token_refresh_service()
            if not refresh_token or not refresh_service:
                self.logger.error("Graph answered 401 and the token cannot be refreshed here")
                self._token_renewal_failed = True
                return False
            await refresh_service.refresh_now(self.connector_id, self.connector_name.value, refresh_token)
            await self._get_fresh_graph_client()
        except SecretUnavailable:
            raise
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_CHECK_FAILED, e)
            self._token_renewal_failed = True
            return False
        if self._current_access_token == rejected:
            self._token_renewal_failed = True
            return False
        self.logger.info("Refreshed the Outlook access token after a 401")
        return True

    async def run_sync(self) -> None:
        """Run Outlook Personal sync - emails and attachments for creator only."""
        try:
            org_id = self.data_entities_processor.org_id
            self.logger.info("Starting Outlook Personal sync...")

            # Load filters from config service (do this in run_sync to get latest filter values)
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, OutlookFilterKeys.INDIVIDUAL, self.connector_id, self.logger
            )

            # Ensure external client is initialized
            if not self.external_outlook_client:
                raise Exception("External Outlook client not initialized. Call init() first.")

            # Set when a folder or mail is skipped after an error; see full_sync_coverage.
            self._full_sync_incomplete = False
            self._skipped = {"shared mailboxes": 0, "folders": 0, "mails": 0}
            self._refused_mailboxes = []
            self._changes_to_retry = 0
            self._token_renewal_failed = False

            # Get creator as AppUser
            creator_user = await self._sync_users()

            # Process emails for creator
            await self._process_user_emails(org_id, creator_user)

            for address in self._shared_mailbox_addresses():
                await self._process_shared_mailbox(org_id, address)

            self._log_sync_end("Outlook Personal")
            await notify_sync_outcome(self, None, self._skipped, self._refused_mailboxes)

        except Exception as e:
            await notify_sync_outcome(self, e, self._skipped)
            raise

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that skipped a folder or mail after an error did not see what it
        holds, so nothing is unlinked after it."""
        # No window_start_ms: Received Date is saved as absolute bounds, so stored mail older
        # than the start is there only because the filter was narrowed, and should be unlinked.
        return FullSyncCoverage(complete=not self._full_sync_incomplete)

    def _shared_mailbox_addresses(self) -> list[str]:
        """The shared mailboxes picked in the Shared Mailboxes filter, lower-cased, without the user's own."""
        mailboxes_filter = self.sync_filters.get(SyncFilterKey.SHARED_MAILBOXES)
        if not mailboxes_filter or mailboxes_filter.is_empty():
            return []
        if mailboxes_filter.operator_value != FilterOperator.IN:
            # The field offers only "in"; an exclusion saved through the API names mailboxes not to add.
            return []
        own = (self.creator_email or "").lower()
        addresses = {str(a).strip().lower() for a in mailboxes_filter.get_value() or []}
        return sorted(a for a in addresses if _MAILBOX_ADDRESS.fullmatch(a) and a != own)

    @classmethod
    def sync_filter_problems(cls, sync_values: dict) -> list[str]:
        entry = sync_values.get(SyncFilterKey.SHARED_MAILBOXES.value)
        raw = entry.get("value") if isinstance(entry, dict) else None
        if raw is not None and not isinstance(raw, (str, list)):
            # The filter loader skips such a value, so the save would silently add no mailbox.
            return ["Shared Mailboxes: the value is not a list of email addresses."]
        items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
        # A picked option is saved as {id, label}; the sync reads its id, so the id is what is checked.
        saved = [value["id"] if isinstance(value, dict) and "id" in value else value for value in items]
        return [
            f"Shared Mailboxes: entry {n} is not an email address."
            for n, value in enumerate(saved, start=1)
            if not (isinstance(value, str) and (not value.strip() or _MAILBOX_ADDRESS.fullmatch(value.strip())))
        ]

    async def _process_shared_mailbox(self, org_id: str, address: str) -> None:
        """Sync the folders of a shared mailbox the signed-in user can read, like their own mailbox.

        Its mail stays visible only to this connector's user. A mailbox Graph refuses (no access any
        more) or does not know is not synced and leaves the run complete, so a full sync removes its
        stored mail; any other failure marks the run incomplete, so its stored mail is kept.
        """
        mailbox = AppUser(
            app_name=Connectors.OUTLOOK_INDIVIDUAL,
            connector_id=self.connector_id,
            source_user_id=f"{SHARED_MAILBOX_PREFIX}{address}",
            email=address,
            full_name=address,
        )
        token = _shared_mailbox.set(address)
        try:
            await self._process_user_emails(org_id, mailbox)
            self.logger.info("A picked shared mailbox was synced")
        except Exception as e:
            if getattr(self, "_token_renewal_failed", False):
                raise
            if isinstance(e, _Refused):
                self._refused_mailboxes.append(address)
                self.logger.warning(f"A picked shared mailbox is not synced: no access to it, it does not exist, or the "
                                    f"connector was signed in without Mail.Read.Shared (sign in again on its Authorize tab): {e}")
            else:
                self._skipped["shared mailboxes"] += 1
                log_skipped_part(self.logger, e, "A picked shared mailbox was not synced")
                self._full_sync_incomplete = True
        finally:
            _shared_mailbox.reset(token)

    async def _record_mailbox(self, record: Record) -> str | None:
        """The shared mailbox a record is in, read from its stored folder tree, or None for the user's own."""
        folder_id, seen = record.external_record_group_id, set()
        while folder_id and folder_id not in seen:
            if folder_id.startswith(f"mailbox:{SHARED_MAILBOX_PREFIX}"):
                return folder_id[len(f"mailbox:{SHARED_MAILBOX_PREFIX}"):] or None
            if folder_id.startswith("mailbox:"):
                return None
            seen.add(folder_id)
            group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, folder_id)
            folder_id = getattr(group, "parent_external_group_id", None)
        return None

    async def _sync_users(self) -> AppUser:
        """Get creator as AppUser for personal connector."""
        try:
            self.logger.info("Setting up creator user...")

            if not self.creator_email or not self.created_by:
                raise ValueError("Creator email and user ID are required")

            name = self.creator_email.split('@')[0].replace('.', ' ').title()

            # Create AppUser for creator
            creator_app_user = AppUser(
                app_name=Connectors.OUTLOOK_INDIVIDUAL,
                connector_id=self.connector_id,
                source_user_id=self.created_by,
                email=self.creator_email,
                full_name=name
            )

            # Sync creator to database
            await self.data_entities_processor.on_new_app_users([creator_app_user])

            self.logger.info("Creator user ready for sync")

            return creator_app_user

        except Exception as e:
            self.logger.debug(f"Error setting up creator user: {e}")
            raise

    async def _process_user_emails(self, org_id: str, user: AppUser) -> str:
        """Process emails from all folders sequentially."""
        try:
            incomplete_before, self._full_sync_incomplete = self._full_sync_incomplete, False
            # Sync folders as RecordGroups and get folder data for email processing
            folders = await self._sync_user_folders(user)

            if not folders:
                self._full_sync_incomplete = incomplete_before or self._full_sync_incomplete
                return "No folders found"

            total_processed = 0
            folder_results = []
            all_mail_records = []  # Id, thread and conversation index of each mail, for thread edges
            failed_folders = 0
            self._pending_removals = []
            self._pending_full_reads = []

            # Process folders sequentially instead of concurrently
            for folder in folders:
                folder_name = folder.display_name or OutlookDefaults.FOLDER_NAME
                try:
                    result, folder_mail_records = await self._process_single_folder_messages(org_id, user, folder)
                    folder_results.append(f"{folder_name}: {result} messages")
                    total_processed += result
                    all_mail_records.extend(folder_mail_records)  # Collect mail records
                except Exception as e:
                    if getattr(self, "_token_renewal_failed", False):
                        # Every later call would be rejected too: stop here, notified once.
                        raise
                    if _shared_mailbox.get() is not None and isinstance(e, _Refused):
                        # A folder of a shared mailbox the user may not read: not seen, so a full
                        # sync removes its stored mail, as Outlook would not show it either.
                        self.logger.warning(f"Folder {folder_name} is not readable by the user; skipped")
                        folder_results.append(f"{folder_name}: not readable")
                        continue
                    log_skipped_part(self.logger, e, f"Error processing folder {folder_name}")
                    folder_results.append(f"{folder_name}: Failed")
                    failed_folders += 1

            await self._apply_mail_removals()
            self._full_sync_incomplete = incomplete_before or bool(failed_folders) or self._full_sync_incomplete
            if failed_folders == len(folders):
                raise Exception(f"All {len(folders)} folders failed to sync")
            self._skipped["folders"] += failed_folders

            # After all folders are processed, create email thread edges using collected records
            try:
                thread_edges_created = await self._create_all_thread_edges_for_user(org_id, user, all_mail_records)
                if thread_edges_created > 0:
                    self.logger.debug(f"Created {thread_edges_created} thread edges for user {mailbox_log_id(user)}")
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error creating thread edges for user {mailbox_log_id(user)}")

            return f"Processed {total_processed} items across {len(folders)} folders: {'; '.join(folder_results)}"

        except Exception as e:
            # A failure earlier in the run (another mailbox, a folder) still makes it incomplete.
            self._full_sync_incomplete = incomplete_before or self._full_sync_incomplete
            self.logger.debug(f"Error processing all folders for user {mailbox_log_id(user)}: {failure_reason(e)}")
            raise

    async def _find_parent_by_conversation_index_from_db(
        self, conversation_index: str, thread_id: str, org_id: str, user: AppUser,
        known_ids: dict[tuple[str, str], str] | None = None,
    ) -> str | None:
        """Find parent message ID using conversation index: first in ``known_ids``
        ((thread id, conversation index) -> record id of this run's mail), then in the DB."""
        if not conversation_index:
            self.logger.debug(f"No conversation_index provided for thread {thread_id}")
            return None

        try:
            # Decode conversation index
            index_bytes = base64.b64decode(conversation_index)

            # Root message (22 bytes) has no parent
            if len(index_bytes) <= OutlookThreadDetection.ROOT_CONVERSATION_INDEX_LENGTH:
                return None

            # Get parent index by removing last 5 bytes
            parent_bytes = index_bytes[:-OutlookThreadDetection.CHILD_INDEX_SUFFIX_LENGTH]
            parent_index = base64.b64encode(parent_bytes).decode('utf-8')
            self.logger.debug(f"Thread {thread_id}: Looking for parent with conversation_index={parent_index}")
            if known_ids and (thread_id, parent_index) in known_ids:
                return known_ids[(thread_id, parent_index)]

            # Not get_record_by_conversation_index: it finds only mail the user has an OWNER grant on, and a mail of
            # this connector has none (it inherits from its folder). The connector is checked because another one on
            # the same mailbox stores its own copy of the mail.
            async with self.data_store_provider.transaction() as tx_store:
                mails = await tx_store.get_nodes_by_filters(
                    CollectionNames.MAILS.value, {"threadId": thread_id, "conversationIndex": parent_index},
                    return_fields=["_key"], raise_on_error=True,
                )
                records = await tx_store.get_nodes_by_field_in(
                    CollectionNames.RECORDS.value, "id", [mail["_key"] for mail in mails], ["id", "connectorId"],
                    raise_on_error=True,
                ) if mails else []
            return next((r["id"] for r in records if r["connectorId"] == self.connector_id), None)

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error finding parent by conversation index from DB for thread {thread_id}: {e}")
            return None

    async def _create_all_thread_edges_for_user(self, org_id: str, user: AppUser, user_mail_records: list[MailThreadRef]) -> int:
        """Create thread edges for all email messages of a user by searching ArangoDB for parents."""
        try:
            if not user_mail_records:
                self.logger.debug(f"No mail records provided for user {mailbox_log_id(user)}")
                return 0

            edges = []
            processed_count = 0
            # One DB lookup per reply is a scan each; parents synced in this run are found here.
            known_ids = {
                (r.thread_id, r.conversation_index): r.id
                for r in user_mail_records if r.thread_id and r.conversation_index
            }

            # Process each mail record to find its parent
            for record in user_mail_records:
                if (hasattr(record, 'conversation_index') and record.conversation_index and
                    hasattr(record, 'thread_id') and record.thread_id):

                    # Find parent using ArangoDB lookup
                    parent_id = await self._find_parent_by_conversation_index_from_db(
                        record.conversation_index,
                        record.thread_id,
                        org_id,
                        user,
                        known_ids,
                    )

                    if parent_id:
                        edge = {
                            "from_id": parent_id,
                            "from_collection": CollectionNames.RECORDS.value,
                            "to_id": record.id,
                            "to_collection": CollectionNames.RECORDS.value,
                            "relationshipType": RecordRelations.SIBLING.value
                        }
                        edges.append(edge)
                        processed_count += 1

            # Create all edges in batch
            if edges:
                try:
                    # Run again on a write conflict: a later sync does not revisit these mails.
                    await self.data_store_provider.execute_in_transaction(
                        lambda tx_store: tx_store.batch_create_edges(edges, collection=CollectionNames.NODE_RELATIONS.value)
                    )
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error creating thread edges batch for user {mailbox_log_id(user)}")
                    processed_count = 0

            return processed_count

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error creating all thread edges for user {mailbox_log_id(user)}")
            return 0

    async def _get_child_folders_recursive(
        self,
        parent_folder: MailFolder
    ) -> list[MailFolder]:
        """Recursively get all child folders of a parent folder for the authenticated user.

        Args:
            parent_folder: Parent MailFolder Pydantic object

        Returns:
            Flattened list of all child folders (including nested children)
        """
        parent_folder_id = parent_folder.id
        parent_folder_name = parent_folder.display_name or OutlookDefaults.UNKNOWN_FOLDER_LABEL

        if not parent_folder_id:
            return []

        if (parent_folder.child_folder_count or 0) == 0:
            self.logger.debug(f"Folder '{parent_folder_name}' has no child folders")
            return []

        if not self.external_outlook_client:
            raise Exception("External Outlook client not initialized")

        async def fetch_page(top: int, skip: int) -> object:
            response = await self._call_graph(lambda client: _mail_call(
                client, "me_mail_folders_list_child_folders", mailFolder_id=parent_folder_id, top=top, skip=skip,
            ))
            if skip == 0 and _shared_mailbox.get() is not None and not response.success and _no_access(response.error):
                raise _Refused(f"Failed to list child folders: {response.error}")
            return response

        try:
            child_folders, complete = await read_child_folders(
                fetch_page,
                # A childFolders nextLink is a full URL; any mailFolders builder can follow it.
                lambda url: self._call_graph(lambda client: _mail_call(client, "me_list_mail_folders", next_url=url)),
                parent_folder,
            )
        except _Refused as e:
            # A shared mailbox folder whose subfolders the user may not list: they are not read, and
            # the ones stored below it are kept as they are (a full sync does not unlink them).
            self.logger.warning(f"Subfolders of '{parent_folder_name}' are not listed for the user; skipped: {e}")
            note_unread_parts()
            if self._full_sync_running():
                # Only the stored subfolders are kept, not the whole run left incomplete. Not this folder:
                # its own mail is read, so mail gone from it is still removed.
                try:
                    children = await self.data_entities_processor.get_nodes_by_filters(
                        CollectionNames.RECORD_GROUPS.value,
                        {"connectorId": self.connector_id, "parentExternalGroupId": parent_folder_id},
                        return_fields=["externalGroupId"],
                        raise_on_error=True,
                    )
                except Exception as lookup_error:
                    # The error class only: a store error's text can carry content.
                    self.logger.warning(
                        f"Could not look up the stored subfolders of '{parent_folder_name}' ({type(lookup_error).__name__})"
                    )
                    self._folder_listing_complete = False
                    return []
                self._folders_maybe_present.update(c["externalGroupId"] for c in children if c.get("externalGroupId"))
                self._hold_folders_maybe_present = True
            else:
                # Its stored subfolders are missing from this listing: none is removed.
                self._folder_listing_complete = False
            return []
        if not complete:
            self.logger.warning(
                f"Graph listed fewer child folders under '{parent_folder_name}' than it counts "
                f"({parent_folder.child_folder_count}); no folder is removed this run"
            )
            self._folder_listing_complete = False

        if not child_folders:
            return []

        self.logger.debug(
            f"Found {len(child_folders)} child folder(s) under '{parent_folder_name}'"
        )

        all_descendants = []
        for child in child_folders:
            all_descendants.append(child)
            all_descendants.extend(await self._get_child_folders_recursive(child))

        return all_descendants

    def _is_descendant_of(
        self,
        folder_id: str,
        ancestor_ids: set[str],
        folder_parent_map: dict[str, str]
    ) -> bool:
        """Check if a folder is a descendant of any folder in ancestor_ids.

        Args:
            folder_id: The folder ID to check
            ancestor_ids: Set of potential ancestor folder IDs
            folder_parent_map: Map of folder_id -> parent_folder_id

        Returns:
            True if folder_id is a descendant of any folder in ancestor_ids
        """
        current_id = folder_id
        visited = set()

        while current_id in folder_parent_map and current_id not in visited:
            visited.add(current_id)
            parent_id = folder_parent_map[current_id]
            if parent_id in ancestor_ids:
                return True
            current_id = parent_id

        return False

    async def _get_all_folders_for_user(
        self,
        selected_folder_ids: list[str] | None = None,
        filter_operator: MultiselectOperator | None = None,
        display_name_filter: str | None = None
    ) -> tuple[list[MailFolder], set[str]]:
        """Get all folders for the authenticated user with optional filtering and nested folder support.

        Args:
            selected_folder_ids: Optional list of folder IDs to filter (client-side filtering)
            filter_operator: Filter operator (IN or NOT_IN)
            display_name_filter: Optional search term for server-side startsWith filtering on displayName

        Returns:
            Tuple of (folders, top_level_folder_ids):
                - folders: List of MailFolder Pydantic objects (includes nested folders by default)
                - top_level_folder_ids: Set of folder IDs that are top-level
        """
        try:
            if not self.external_outlook_client:
                raise Exception("External Outlook client not initialized")

            # Ensure we have fresh token before folder operations
            await self._get_fresh_graph_client()

            # Build OData filter for server-side search if provided
            odata_filter = None
            if display_name_filter:
                # Use startsWith for server-side filtering (contains is not supported on mailFolders)
                safe_filter = escape_odata_string(display_name_filter)
                odata_filter = f"startsWith({OutlookODataFields.DISPLAY_NAME}, '{safe_filter}')"

            # Paginate through all top-level folders using cursor-based pagination
            top_level_folders = []
            next_url = None
            page_num = 1
            page_size = OutlookSyncConfig.FOLDER_PAGE_SIZE

            while True:
                # Get folders page using /me API (no user_id needed for delegated auth)
                if next_url:
                    response: OutlookMailFoldersResponse = await self._call_graph(lambda client, url=next_url: _mail_call(
                        client, "me_list_mail_folders", next_url=url
                    ))
                else:
                    response: OutlookMailFoldersResponse = await self._call_graph(lambda client: _mail_call(
                        client, "me_list_mail_folders",
                        includeHiddenFolders=None,
                        filter=odata_filter,
                        top=page_size
                    ))

                if not response.success:
                    if page_num == 1 and _shared_mailbox.get() is not None and _no_access(response.error):
                        # Folder permissions only (no rights on the mailbox root): sync what opens.
                        top_level_folders = await self._readable_well_known_folders(response.error)
                        break
                    # Fail the whole listing: a partial one makes the rest look deleted.
                    raise Exception(f"Failed to get folders page {page_num}: {response.error}")

                # response.data is MailFolderCollectionResponse with .value containing list[MailFolder]
                raw_folders = response.data.value if response.data.value else []
                top_level_folders.extend(raw_folders)

                # Check for next page
                next_url = response.data.odata_next_link if response.data.odata_next_link else None
                if not next_url:
                    break

                page_num += 1

            self.logger.debug(f"Retrieved {len(top_level_folders)} top-level folders across {page_num} page(s)")

            # Deleted Items, with the folders deleted in Outlook under it, is synced only when
            # the IN filter selects it. Dropped before the walk, so its subtree is never read.
            deleted_items_id = await self._get_deleted_items_folder_id()
            operator_str = getattr(filter_operator, "value", filter_operator)
            if deleted_items_id and not (
                operator_str == MultiselectOperator.IN.value and deleted_items_id in (selected_folder_ids or [])
            ):
                top_level_folders = [f for f in top_level_folders if f.id != deleted_items_id]

            # Track top-level folder IDs to avoid storing parent references for them
            top_level_folder_ids = {folder.id for folder in top_level_folders if folder.id}

            # Get all folders including nested
            all_folders = []
            for folder in top_level_folders:
                all_folders.append(folder)
                # Recursively get child folders
                child_folders = await self._get_child_folders_recursive(folder)
                all_folders.extend(child_folders)

            total_nested = len(all_folders) - len(top_level_folders)
            if total_nested > 0:
                self.logger.debug(
                    f"Total: {len(top_level_folders)} top-level + "
                    f"{total_nested} nested = {len(all_folders)} total folders"
                )
            else:
                self.logger.debug(f"Total: {len(all_folders)} folders (no nested folders found)")

            # Build folder parent map for hierarchy traversal
            folder_parent_map = {}
            for folder in all_folders:
                folder_id = folder.id
                parent_id = folder.parent_folder_id
                if folder_id and parent_id:
                    folder_parent_map[folder_id] = parent_id

            # Apply client-side folder ID filtering if specified
            if selected_folder_ids and filter_operator:
                operator_str = filter_operator.value if hasattr(filter_operator, 'value') else str(filter_operator)

                if operator_str == MultiselectOperator.IN.value:
                    # Include selected folders AND all their descendants
                    selected_ids_set = set(selected_folder_ids)

                    filtered_folders = [
                        folder for folder in all_folders
                        if folder.id in selected_ids_set or
                           self._is_descendant_of(folder.id, selected_ids_set, folder_parent_map)
                    ]

                    nested_count = len(filtered_folders) - len([f for f in filtered_folders if f.id in selected_ids_set])
                    self.logger.debug(
                        f"Including {len(filtered_folders)} folders "
                        f"({len(selected_folder_ids)} selected + {nested_count} nested) "
                        f"out of {len(all_folders)} total"
                    )
                elif operator_str == MultiselectOperator.NOT_IN.value:
                    # Exclude selected folders AND all their descendants
                    excluded_ids_set = set(selected_folder_ids)

                    filtered_folders = [
                        folder for folder in all_folders
                        if folder.id not in excluded_ids_set and
                           not self._is_descendant_of(folder.id, excluded_ids_set, folder_parent_map)
                    ]

                    excluded_count = len(all_folders) - len(filtered_folders)
                    self.logger.debug(
                        f"Excluding {excluded_count} folders (selected + descendants), "
                        f"{len(filtered_folders)} remaining out of {len(all_folders)} total"
                    )
                else:
                    # Unknown operator, return all folders
                    self.logger.warning(f"Unknown folder filter operator: {operator_str}, returning all folders")
                    return all_folders, top_level_folder_ids

                return filtered_folders, top_level_folder_ids

            return all_folders, top_level_folder_ids

        except Exception as e:
            self.logger.debug(f"Error getting folders for authenticated user: {e}")
            raise

    async def _readable_well_known_folders(self, root_error: object) -> list[MailFolder]:
        """The standard folders of a shared mailbox whose root the user cannot open.

        Someone with folder permissions only (Reviewer on the Inbox, say) can read those folders in
        Outlook but cannot list the mailbox's folders. A custom folder at the top cannot be found
        without the root. Raises the root's error when no folder opens, so the mailbox counts as
        not shared with the user.
        """
        folders: dict[str, MailFolder] = {}
        for name in _WELL_KNOWN_FOLDERS:
            response = await self._call_graph(
                lambda client, name=name: _mail_call(client, "me_get_mail_folders", mailFolder_id=name)
            )
            if response.success and response.data and response.data.id:
                folders.setdefault(response.data.id, response.data)
            elif not _no_access(response.error):
                raise Exception(f"Failed to read the {name} folder: {response.error}")
        if not folders:
            raise _Refused(f"Failed to get folders page 1: {root_error}")
        self.logger.debug(
            "A shared mailbox: no access to its folder list; "
            f"{len(folders)} standard folder(s) open: {', '.join(f.display_name or '?' for f in folders.values())}"
        )
        return list(folders.values())

    async def _get_deleted_items_folder_id(self) -> str | None:
        """Id of the mailbox's Deleted Items folder, read by well-known name (display names are localized)."""
        response = await self._call_graph(
            lambda client: _mail_call(client, "me_get_mail_folders", mailFolder_id="deleteditems")
        )
        if response.success and response.data and response.data.id:
            return response.data.id
        # A shared mailbox may not open its Deleted Items to the user: nothing to leave out then.
        if is_folder_not_found_error(response.error) or (_shared_mailbox.get() is not None and _no_access(response.error)):
            return None
        raise Exception(f"Failed to read the Deleted Items folder: {response.error}")

    async def _folders_listed_before_upgrade(self, user: AppUser, listed: list[MailFolder]) -> set[str]:
        """Earlier versions synced Deleted Items and the folders deleted into it. They synced no shared mailbox."""
        if _shared_mailbox.get() is not None:
            return set()
        response = await self._call_graph(
            lambda client: _mail_call(client, "me_get_mail_folders", mailFolder_id="deleteditems")
        )
        if not (response.success and response.data and response.data.id):
            if is_folder_not_found_error(response.error):
                return set()
            raise Exception(f"Failed to read the Deleted Items folder: {response.error}")
        trash = response.data
        return {trash.id, *(child.id for child in await self._get_child_folders_recursive(trash))}

    def _folder_sync_point_key(self, user: AppUser, folder_id: str) -> str:
        # The connector has one mailbox, so the key is the folder id alone.
        return generate_record_sync_point_key(RecordType.MAIL.value, OutlookSyncPointKeys.SEGMENT_FOLDERS, folder_id)

    def _mailbox_external_id(self, user: AppUser) -> str:
        return f"mailbox:{user.source_user_id}"

    def _transform_to_mailbox_record_group(self, user: AppUser) -> RecordGroup:
        """One mailbox root. It inherits the app."""
        label = user.email or user.full_name or "Mailbox"
        return RecordGroup(
            org_id=self.data_entities_processor.org_id,
            name=label,
            short_name=label,
            description=f"Mailbox for {label}",
            external_group_id=self._mailbox_external_id(user),
            connector_name=Connectors.OUTLOOK_INDIVIDUAL,
            connector_id=self.connector_id,
            group_type=RecordGroupType.MAILBOX,
            permission_model=PermissionModel.RECORD_GROUP_LEVEL,
            inherit_permissions=True,
        )

    def _transform_folder_to_record_group(
        self,
        folder: MailFolder,
        user: AppUser,
        is_top_level: bool = False,
        mailbox_external_id: str | None = None,
    ) -> RecordGroup | None:
        """
        Transform Outlook mail folder to RecordGroup entity.

        Args:
            folder: MailFolder Pydantic object from Microsoft Graph API
            user: AppUser who owns this mailbox
            is_top_level: Whether this is a top-level folder (no parent should be stored)

        Returns:
            RecordGroup object or None if transformation fails
        """
        try:
            folder_id = folder.id
            folder_name = folder.display_name or OutlookDefaults.FOLDER_NAME

            if not folder_id:
                return None

            # A top-level folder hangs under the mailbox. Graph's parent id for
            # those is the message root, which is not a folder this sync stores.
            parent_folder_id = mailbox_external_id if is_top_level else folder.parent_folder_id

            # Create simple description
            description = f"{folder_name} folder for {user.email}"

            return RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=folder_name,
                short_name=folder_name,
                description=description,
                external_group_id=folder_id,
                parent_external_group_id=parent_folder_id,
                connector_name=Connectors.OUTLOOK_INDIVIDUAL,
                connector_id=self.connector_id,
                group_type=RecordGroupType.MAILBOX,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                # App-level: the creator is the only user through the gate, so a
                # folder inherits that instead of carrying its own grant.
                inherit_permissions=True,
                web_url=None,
                source_created_at=None,
                source_updated_at=None,
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error transforming folder to RecordGroup: {e}")
            return None

    async def _sync_user_folders(self, user: AppUser) -> list[MailFolder]:
        """
        Sync mail folders for the authenticated user as RecordGroup entities and return folder data.

        Args:
            user: AppUser whose folders to sync (used for DB operations, not API calls)

        Returns:
            List of MailFolder Pydantic objects (for email processing)
        """
        try:
            # Get folder filter (IDs and operator)
            folders_filter = self.sync_filters.get(SyncFilterKey.FOLDERS)
            selected_folder_ids = None
            filter_operator = None

            # The filter lists the user's own folders; a shared mailbox syncs all of its folders.
            if folders_filter and not folders_filter.is_empty() and _shared_mailbox.get() is None:
                selected_folder_ids = folders_filter.get_value()
                if selected_folder_ids:
                    filter_operator = folders_filter.get_operator()
                    operator_str = filter_operator.value if hasattr(filter_operator, 'value') else str(filter_operator)
                    self.logger.debug(f"Folder filter: {operator_str} with {len(selected_folder_ids)} folders")

            # Get folders for authenticated user with filtering applied
            self._folder_listing_complete, self._folders_maybe_present = True, set()
            self._hold_folders_maybe_present = False
            folders, top_level_folder_ids = await self._get_all_folders_for_user(
                selected_folder_ids=selected_folder_ids,
                filter_operator=filter_operator
            )

            if not folders:
                await self._drop_missing_user_folders(user, set(), folders)
                self.logger.debug(f"No folders to sync for user {mailbox_log_id(user)} after filtering")
                return []

            mailbox_external_id = self._mailbox_external_id(user)
            record_groups = []
            for folder in folders:
                is_top_level = folder.id in top_level_folder_ids
                record_group = self._transform_folder_to_record_group(
                    folder, user, is_top_level, mailbox_external_id
                )
                if record_group:
                    record_groups.append(record_group)

            self.logger.debug(f"Syncing {len(record_groups)} folders for user {mailbox_log_id(user)}")

            if record_groups:
                await self.data_entities_processor.on_new_record_groups(
                    [(self._transform_to_mailbox_record_group(user), [])]
                    + [(rg, []) for rg in record_groups]
                )

            # After the upsert: a subfolder moved out of a deleted folder has its new parent
            # stored by then, so the delete does not take it along.
            await self._drop_missing_user_folders(user, {folder.id for folder in folders if folder.id}, folders)

            # Return raw folder data for email processing
            return folders

        except Exception as e:
            # Raise, not []: an empty folder list would read as an empty mailbox.
            self.logger.debug(f"Error syncing folders for user {mailbox_log_id(user)}: {failure_reason(e)}")
            raise

    async def _process_single_folder_messages(
        self, org_id: str, user: AppUser, folder: MailFolder
    ) -> tuple[int, list[MailThreadRef]]:
        """Process messages using batch processing with automatic pagination and /me API.

        Returns the processed count and, for thread edges, a light reference to each mail saved.
        """
        folder_name = folder.display_name or OutlookDefaults.FOLDER_NAME if folder else "Unknown"
        try:
            folder_id = folder.id

            sync_point_key = self._folder_sync_point_key(user, folder_id)
            sync_point = await self.email_delta_sync_point.read_sync_point(sync_point_key)
            delta_link = self._saved_delta_link(sync_point)
            # A fresh read asks for source metadata when the reader names what to expand; a saved link continues the
            # query it was started with.
            metadata_read = bool(source_metadata().mail_expand()) and (
                delta_link is None or bool((sync_point or {}).get(OutlookSyncPointKeys.METADATA_READ))
            )

            # Each delta page is written before the next is fetched, so a large folder is
            # never held in memory. The link is saved only once every page succeeded.
            processed_count = 0
            message_count = 0
            mail_records = []  # Collect mail records for thread processing
            failed_ids: list[str] = []
            removed_ids: dict[str, None] = {}  # in order, without the mails a later page listed again
            new_delta_link = None
            link_filtered = bool((sync_point or {}).get(OutlookSyncPointKeys.LINK_FILTERED, True))
            seen_ids: set[str] | None = None  # every mail id of a full read, failed ones included
            async for result in self._get_all_messages_delta_external(folder_id, delta_link, link_filtered=link_filtered):
                message_count += len(result.messages)
                new_delta_link = result.delta_link
                link_filtered = result.link_filtered
                if result.full_read:
                    seen_ids = (seen_ids or set()) | {m.id for m in result.messages if m.id}
                page_records = []
                for message in result.messages:
                    removed_ids.pop(message.id, None)
                    record_updates, success = await self._process_single_message(
                        org_id, user, message, folder_id, folder_name, metadata_read=metadata_read
                    )
                    if not success:
                        failed_ids.append(message.id)
                    for update in record_updates:
                        if update.is_deleted:
                            removed_ids[update.external_record_id] = None
                        elif update.record:
                            page_records.append((update.record, update.new_permissions or []))
                            if update.record.record_type == RecordType.MAIL:
                                mail_records.append(mail_thread_ref(update.record))
                for start in range(0, len(page_records), BatchConfig.DEFAULT_BATCH_SIZE):
                    batch = page_records[start:start + BatchConfig.DEFAULT_BATCH_SIZE]
                    await self.data_entities_processor.on_new_records(batch, replace_permissions=True)
                    processed_count += len(batch)

            sync_point_data = {
                OutlookSyncPointKeys.DELTA_LINK: new_delta_link,
                OutlookSyncPointKeys.LINK_FILTERED: link_filtered,
                OutlookSyncPointKeys.METADATA_READ: metadata_read,
                OutlookSyncPointKeys.LAST_SYNC_TIMESTAMP: get_epoch_timestamp_in_ms(),
                OutlookSyncPointKeys.FOLDER_ID: folder_id,
                OutlookSyncPointKeys.FOLDER_NAME: folder_name,
            }
            if failed_ids:
                await self._hold_back_folder_link(
                    sync_point_key, sync_point, sync_point_data, folder_id, list(removed_ids), failed_ids,
                )
            else:
                await self._save_folder_link(sync_point_key, sync_point_data, folder_id, list(removed_ids))
            if seen_ids is not None:
                await self._note_full_read(folder_id, seen_ids)

            # Log final summary
            self.logger.debug(f"Folder '{folder_name}' completed: {processed_count} records processed from {message_count} messages")

            return processed_count, mail_records

        except Exception as e:
            self.logger.warning(f"Error processing messages in folder '{folder_name}' for user {mailbox_log_id(user)}: {failure_reason(e)}")
            raise

    async def _get_all_messages_delta_external(
        self, folder_id: str, delta_link: str | None = None,
        *, link_filtered: bool = True,
    ) -> AsyncGenerator[MessagesDeltaResult, None]:
        """Yield the authenticated user's folder messages page by page using delta sync.

        This method handles both initial sync and incremental sync using /me API:
        - Initial sync (delta_link=None): Retrieves all messages in the folder
        - Incremental sync (delta_link provided): Retrieves only changes since last sync

        Pagination is handled automatically:
        - The method follows nextLink URLs and yields each page before fetching the next
        - The last page (the one Graph sends a deltaLink with) carries the new deltaLink

        Args:
            folder_id: Mail folder identifier
            delta_link: Previously saved deltaLink for incremental sync (optional)
            link_filtered: Whether delta_link carries the Received Date filter

        Yields:
            MessagesDeltaResult with:
                - messages: list[Message] - one page of Pydantic Message objects
                - delta_link: str | None - New deltaLink to save, on the last page only
        """
        try:
            if not self.external_outlook_client:
                raise Exception("External Outlook client not initialized")

            # Ensure we have fresh token before message delta operations
            await self._get_fresh_graph_client()

            # Build filter string for receivedDateTime if configured
            # Note: MS Graph delta queries have limited filter support
            # receivedDateTime filter only supports 'ge' (greater than or equal)
            # For 'le' (IS_BEFORE), we apply client-side filtering after fetching
            filter_string = None
            received_after_dt: datetime | None = None
            received_before_dt: datetime | None = None  # For client-side filtering

            received_date_filter = self.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
            if received_date_filter and not received_date_filter.is_empty():
                received_after_iso, received_before_iso = received_date_filter.get_datetime_iso()

                # API supports 'ge' (greater than or equal) - apply server-side
                if received_after_iso:
                    filter_string = f"{OutlookODataFields.RECEIVED_DATE_TIME} ge {received_after_iso}Z"
                    received_after_dt = datetime.strptime(received_after_iso, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                    self.logger.debug(f"Applying received date filter (server-side): {filter_string}")

                # API doesn't support 'le' - we'll filter client-side
                if received_before_iso:
                    # Parse ISO string to datetime for client-side comparison
                    received_before_dt = datetime.strptime(received_before_iso, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                    self.logger.debug(f"Will apply received date filter (client-side): receivedDateTime before {received_before_iso}")

            first_page = True

            async def fetch_page(url: str | None, headers: dict[str, str] | None = None, *, filtered: bool = True) -> object:
                nonlocal first_page
                # After a 401 the page is read again with the renewed token.
                response = await self._call_graph(lambda client: _mail_call(
                    client, "me_mail_folders_mail_folder_messages_delta",
                    mailFolder_id=folder_id,
                    continuation_url=url,
                    page_size=OutlookSyncConfig.MESSAGE_PAGE_SIZE,
                    select=OutlookAPIFields.MESSAGE_SELECT_FIELDS,
                    expand=list(source_metadata().mail_expand()) or None,
                    filter=filter_string if filtered else None,
                    headers=headers,
                ))
                if first_page and _shared_mailbox.get() is not None and not response.success and _no_access(response.error):
                    raise _Refused(f"Delta query failed: {response.error}")
                first_page = False
                return response

            async for page_messages, new_delta_link, full_read, new_link_filtered in read_delta_pages(
                fetch_page, delta_link, folder_id, self.logger, shared_mailbox=_shared_mailbox.get() is not None,
                received_after=received_after_dt, is_stored=self._is_mail_stored, link_filtered=link_filtered,
            ):
                messages = page_messages
                # Apply client-side filtering for IS_BEFORE if needed
                if received_before_dt is not None and messages:
                    original_count = len(messages)
                    filtered_messages = []

                    for msg in messages:
                        # Get receivedDateTime from message
                        received_dt = msg.received_date_time
                        if received_dt is None:
                            # If no received date, include the message
                            filtered_messages.append(msg)
                            continue

                        # Compare datetime objects directly
                        if isinstance(received_dt, datetime):
                            # Ensure timezone-aware comparison
                            if received_dt.tzinfo is None:
                                received_dt = received_dt.replace(tzinfo=timezone.utc)
                            # Include message if received before the cutoff
                            if received_dt < received_before_dt:
                                filtered_messages.append(msg)
                        else:
                            filtered_messages.append(msg)

                    messages = filtered_messages
                    filtered_out = original_count - len(messages)
                    if filtered_out > 0:
                        self.logger.debug(
                            f"Client-side date filter applied: {original_count} -> {len(messages)} messages "
                            f"(filtered out {filtered_out} messages received after cutoff)"
                        )

                yield MessagesDeltaResult(
                    messages=messages, delta_link=new_delta_link, full_read=full_read, link_filtered=new_link_filtered,
                )

        except Exception as e:
            # Raise, not an empty result: the folder counts as failed and keeps its link.
            self.logger.debug(f"Error getting messages delta for folder {folder_id}: {e}", exc_info=True)
            raise

    async def _process_single_message(
        self, org_id: str, user: AppUser, message: Message, folder_id: str, folder_name: str,
        *, metadata_read: bool = False,
    ) -> tuple[list[RecordUpdate], bool]:
        """
        Process one message and its attachments together.

        Returns:
            Tuple of (updates, success) where success=True if processing completed without errors
        """
        updates = []

        try:
            message_id = message.id

            # Check if message is deleted
            additional_data = message.additional_data or {}
            # Any @removed reason ("deleted", or "changed" for an item that left this folder's
            # delta scope but may be restorable) means the item is no longer in this folder.
            # The caller deletes it once every folder was read (_save_folder_link).
            if isinstance(additional_data, dict) and '@removed' in additional_data:
                return [removed_mail_update(message_id)], True

            # Process email with attachments
            email_update = await self._process_single_email_with_folder(
                org_id, user.email, message, folder_id, metadata_read=metadata_read
            )
            if email_update and await self._nothing_to_write(email_update):
                email_update = None  # and no attachment listing
            if email_update:
                updates.append(email_update)

                current_attachment_ids: set[str] = set()
                if message.has_attachments:
                    email_permissions = await self._extract_email_permissions(message, None, user.email)
                    attachment_updates = await self._process_email_attachments_with_folder(
                        org_id, user, message, email_permissions, folder_id, folder_name,
                        parent_node_id=email_update.record.id, kept_ids=current_attachment_ids,
                    )
                    updates.extend(attachment_updates)
                    current_attachment_ids |= {u.external_record_id for u in attachment_updates}
                if not email_update.is_new and email_update.content_changed:
                    await self._drop_removed_attachments(message_id, current_attachment_ids)
            else:
                self.logger.debug(f"Skipping attachment processing for unchanged email {message_id}")

            return updates, True

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error processing message {message.id if message else 'unknown'}: {e}")
            if updates:
                # The mail is saved without a revision, so the next read takes it as changed
                # and lists its attachments again instead of skipping it as unchanged.
                updates[0].record.external_revision_id = None
            return updates, False

    async def _process_single_email_with_folder(
        self,
        org_id: str,
        user_email: str,
        message: Message,
        folder_id: str,
        existing_record: Record | None = None,
        *,
        metadata_read: bool = False,
    ) -> RecordUpdate | None:
        """Process a single email with folder information.

        Args:
            existing_record: Optional existing record to skip DB lookup (used during reindex)
            metadata_read: The read asked for the mail's source metadata; otherwise the record keeps what it holds
        """
        try:
            message_id = message.id

            # Skip DB lookup if existing_record is provided (reindex case)
            if existing_record is None:
                existing_record = await self._get_existing_record(org_id, message_id)
            # A mail back from Deleted Items is as it was. Taken as new, it is written, which takes it out of our trash.
            is_new = existing_record is None or in_connector_trash(existing_record)
            is_updated = False
            metadata_changed = False
            content_changed = False

            # From content, not changeKey: a read, flag or category change moves changeKey.
            current_revision = mail_content_revision(message)
            if not is_new:
                if existing_record.external_revision_id != current_revision:
                    content_changed = True
                    is_updated = True
                    self.logger.debug(f"Email {message_id} content changed")

                current_folder_id = folder_id
                existing_folder_id = existing_record.external_record_group_id
                if existing_folder_id and current_folder_id != existing_folder_id:
                    metadata_changed = True
                    is_updated = True
                    self.logger.debug(f"Email {message_id} moved from folder {existing_folder_id} to {current_folder_id}")

                if message.web_link and message.web_link != existing_record.weburl:  # one that could not be read before
                    metadata_changed = True
                    is_updated = True

            record_id = existing_record.id if existing_record else str(uuid.uuid4())

            # Create email record with folder information
            email_record = MailRecord(
                id=record_id,
                org_id=org_id,
                record_name=message.subject or OutlookDefaults.SUBJECT,
                record_type=RecordType.MAIL,
                external_record_id=message_id,
                external_revision_id=current_revision,
                version=0 if is_new else existing_record.version + (1 if content_changed else 0),
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.OUTLOOK_INDIVIDUAL,
                connector_id=self.connector_id,
                source_created_at=mail_sent_at(message),
                source_updated_at=datetime_to_epoch_ms(message.last_modified_date_time),
                weburl=message.web_link or '',
                mime_type=MimeTypes.HTML.value,
                parent_external_record_id=None,
                external_record_group_id=folder_id,
                record_group_type=RecordGroupType.MAILBOX,
                inherit_permissions=True,
                preview_renderable=False,
                subject=message.subject or OutlookDefaults.SUBJECT,
                from_email=mail_sender(message.from_),
                to_emails=[self._extract_email_from_recipient(r) for r in (message.to_recipients or [])],
                cc_emails=[self._extract_email_from_recipient(r) for r in (message.cc_recipients or [])],
                bcc_emails=[self._extract_email_from_recipient(r) for r in (message.bcc_recipients or [])],
                thread_id=message.conversation_id or '',
                is_parent=False,
                internet_message_id=message.internet_message_id or '',
                conversation_index=normalize_conversation_index(message.conversation_index),
                # The sync does not read the mailbox's Graph object id (it reads through /me, and a shared mailbox by
                # its address), and an address is never a mailbox id, so the mailbox stays unknown here.
                **mail_core_fields(message, None),
            )

            held = held_metadata(existing_record)
            fields = source_metadata().mail_metadata(message, held) if metadata_read else held
            if apply_source_metadata(email_record, existing_record, fields) and not is_new:
                metadata_changed = True
                is_updated = True

            # Apply indexing filter for mail records
            if not self.indexing_filters.is_enabled(IndexingFilterKey.MAILS, default=True):
                email_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            permissions = await self._extract_email_permissions(message, email_record.id, user_email)

            return RecordUpdate(
                record=email_record,
                is_new=is_new,
                is_updated=is_updated,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,
                permissions_changed=bool(permissions),
                new_permissions=permissions,
                external_record_id=message_id,
            )

        except Exception as e:
            self.logger.debug(f"Error processing email {message.id if message else 'unknown'}: {str(e)}")
            raise

    async def _drop_removed_attachments(self, message_id: str, current_attachment_ids: set[str]) -> None:
        """Delete attachment records of a mail whose attachment is no longer on the message.

        Only called after the attachment list was read successfully (a failed read raises
        before this), so an empty set means the mail really has no attachments left.
        """
        existing = await self.data_entities_processor.get_records_by_parent(
            self.connector_id, message_id, RecordType.FILE.value
        )
        for child in existing:
            if child.external_record_id not in current_attachment_ids:
                self.logger.debug("Attachment %s was removed from mail %s; deleting it", child.external_record_id, message_id)
                await self.data_entities_processor.delete_record_by_external_id(
                    self.connector_id, child.external_record_id
                )

    async def _extract_email_permissions(self, message: Message, record_id: str | None, inbox_owner_email: str) -> list[Permission]:
        """Mails inherit from their folder, which inherits from the app.

        The connector is app-level and only the creator passes the gate, so a
        grant on the mail would name the same person a second time.
        """
        del message, record_id, inbox_owner_email
        return []

    async def _create_attachment_record(
        self,
        org_id: str,
        attachment: Attachment,
        message_id: str,
        folder_id: str,
        parent_node_id: str,
        existing_record: Record | None = None,
        parent_weburl: str | None = None,
        author: SourcePerson | None = None,
    ) -> FileRecord | None:
        """Helper method to create a FileRecord from an attachment.

        Args:
            org_id: Organization ID
            attachment: Attachment data from Microsoft Graph API
            message_id: Parent message external ID (Graph message id)
            folder_id: Folder ID
            existing_record: Existing record if updating
            parent_weburl: Web URL of the parent mail
            parent_node_id: Internal record ID of the parent mail

        Returns:
            FileRecord: Created attachment record, or None if attachment should be skipped
        """
        attachment_id = attachment.id
        is_new = existing_record is None

        kind = unsynced_attachment_kind(attachment)
        if kind:
            self.logger.debug(f"Skipping attachment '{attachment.name}' (id: {attachment_id}) of mail {message_id}: {kind} has no file to index")
            return None

        # Check if content_type is available, skip attachment if not
        content_type = attachment.content_type
        if not content_type:
            file_name = attachment.name or OutlookDefaults.UNKNOWN_FOLDER_LABEL
            self.logger.warning(f"Skipping attachment '{file_name}' (id: {attachment_id}) - no content_type available")
            return None

        file_name, mime_type, extension = attachment_metadata_from_graph(
            attachment.name,
            content_type,
            OutlookDefaults.ATTACHMENT_NAME,
        )

        attachment_record_id = existing_record.id if existing_record else str(uuid.uuid4())
        revision = attachment.last_modified_date_time.isoformat() if attachment.last_modified_date_time else None

        attachment_record = FileRecord(
            id=attachment_record_id,
            org_id=org_id,
            record_name=file_name,
            record_type=RecordType.FILE,
            external_record_id=attachment_id,
            external_revision_id=revision,
            version=0 if is_new else existing_record.version + (1 if existing_record.external_revision_id != revision else 0),
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.OUTLOOK_INDIVIDUAL,
            connector_id=self.connector_id,
            source_created_at=datetime_to_epoch_ms(attachment.last_modified_date_time),
            source_updated_at=datetime_to_epoch_ms(attachment.last_modified_date_time),
            mime_type=mime_type,
            parent_external_record_id=message_id,
            parent_record_type=RecordType.MAIL,
            external_record_group_id=folder_id,
            record_group_type=RecordGroupType.MAILBOX,
            inherit_permissions=True,
            weburl=parent_weburl,
            is_file=True,
            size_in_bytes=attachment.size or 0,
            extension=extension,
            is_dependent_node=True,
            parent_node_id=parent_node_id,
            authored_by=author,
        )

        # Apply indexing filter for attachment records
        if not self.indexing_filters.is_enabled(IndexingFilterKey.ATTACHMENTS, default=True):
            attachment_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        cap_attachment_indexing(attachment_record, self.logger)

        return attachment_record

    async def _process_email_attachments_with_folder(
        self,
        org_id: str,
        user: AppUser,
        message: Message,
        email_permissions: list[Permission],
        folder_id: str,
        folder_name: str,
        parent_node_id: str,
        kept_ids: set[str] | None = None,
    ) -> list[RecordUpdate]:
        """Process email attachments with folder information.

        ``kept_ids`` gets the ids of listed attachments skipped this time (no content type),
        so a stored record of theirs is not taken as removed, here or by the sweep after a
        full sync.
        """
        attachment_updates = []

        try:
            message_id = message.id
            parent_weburl = message.web_link

            attachments = await self._get_message_attachments_external(message_id)

            for attachment in attachments:
                attachment_id = attachment.id
                existing_record = await self._get_existing_record(org_id, attachment_id)
                is_new = existing_record is None
                is_updated = False
                metadata_changed = False
                content_changed = False

                if not is_new:
                    current_revision = attachment.last_modified_date_time.isoformat() if attachment.last_modified_date_time else None
                    if existing_record.external_revision_id != current_revision:
                        content_changed = True
                        is_updated = True
                        self.logger.debug(f"Attachment {attachment_id} content changed (revision changed)")

                    current_folder_id = folder_id
                    existing_folder_id = existing_record.external_record_group_id
                    if existing_folder_id and current_folder_id != existing_folder_id:
                        metadata_changed = True
                        is_updated = True

                attachment_record = await self._create_attachment_record(
                    org_id,
                    attachment,
                    message_id,
                    folder_id,
                    parent_node_id,
                    existing_record,
                    parent_weburl,
                    author=mail_author(mail_sender(message.from_)),
                )

                # Skip if attachment was filtered out (e.g., no content_type)
                if not attachment_record:
                    if not unsynced_attachment_kind(attachment):
                        if kept_ids is not None:
                            kept_ids.add(attachment_id)
                        if existing_record:
                            self.data_entities_processor.note_kept_records(self.connector_id, [existing_record.id])
                    continue

                attachment_updates.append(RecordUpdate(
                    record=attachment_record,
                    is_new=is_new,
                    is_updated=is_updated,
                    is_deleted=False,
                    metadata_changed=metadata_changed,
                    content_changed=content_changed,
                    permissions_changed=bool(email_permissions),
                    new_permissions=email_permissions,
                    external_record_id=attachment_id,
                ))

            return attachment_updates

        except Exception as e:
            # Raise, not []: the mail would be saved without its attachments and the folder's
            # delta link would move past it.
            self.logger.debug(f"Error processing attachments for email {message.id if message else 'unknown'}: {e}")
            raise

    async def _get_message_attachments_external(self, message_id: str) -> list[Attachment]:
        """Get message attachments for authenticated user using /me API.

        Returns:
            List of Pydantic Attachment objects
        """
        if not self.external_outlook_client:
            raise Exception("External Outlook client not initialized")

        response: OutlookCalendarContactsResponse = await self._call_graph(lambda client: _mail_call(
            client, "me_messages_list_attachments",
            message_id=message_id,
            select=OutlookAPIFields.ATTACHMENT_SELECT_FIELDS,
        ))

        if not response.success:
            # Raise, not []: an empty list would drop the mail's attachment records.
            raise Exception(f"Failed to get attachments for message {message_id}: {response.error}")

        # response.data is AttachmentCollectionResponse with .value containing list[Attachment]
        page = response.data
        attachments = list(page.value or [])
        # The data source has no nextLink parameter for this call, so later pages go
        # through the Graph client it wraps (a failed page raises).
        followed: set[str] = set()
        while page.odata_next_link:
            next_link = page.odata_next_link
            if next_link in followed:
                raise Exception(f"Graph repeated an attachments nextLink for message {message_id}")
            followed.add(next_link)
            page = await self._call_graph(
                lambda client, url=next_link: client.client.me.messages.by_message_id(message_id).attachments.with_url(url).get()
            )
            attachments.extend(page.value or [])
        return attachments

    async def _get_existing_record(self, org_id: str, external_record_id: str) -> Record | None:
        """Get existing record from data store.

        A lookup error raises: returning None would save the item again under a new record id.
        """
        return await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, external_record_id
        )

    def _augment_email_html_with_metadata(self, email_body: str, record: MailRecord) -> str:
        """Augment email HTML with searchable recipient metadata.

        Prepends a hidden div containing email metadata (from, to, cc, bcc, subject)
        to the HTML content. This makes recipient information searchable while keeping
        the original email HTML intact and visually unaffected.

        Args:
            email_body: Original HTML content from email body
            record: MailRecord containing metadata (from, to, cc, bcc, subject)

        Returns:
            HTML string with prepended metadata div
        """
        metadata_parts = {
            "From": record.from_email,
            "To": ", ".join(record.to_emails) if record.to_emails else None,
            "CC": ", ".join(record.cc_emails) if record.cc_emails else None,
            "BCC": ", ".join(record.bcc_emails) if record.bcc_emails else None,
            "Subject": record.subject,
        }

        metadata_lines = [
            f"{key}: {html.escape(value)}"
            for key, value in metadata_parts.items()
            if value
        ]

        if metadata_lines:
            metadata_content = "<br>\n".join(metadata_lines)
            metadata_div = f'<div style="display:none;" class="email-metadata">{metadata_content}</div>\n'
            return metadata_div + email_body

        return email_body

    async def stream_record(self, record: Record) -> StreamingResponse:
        """Stream record content (email or attachment) using /me API."""
        token = None
        try:
            if not self.external_outlook_client:
                raise connector_not_ready(self.display_name)

            # Ensure we have fresh token before streaming operations
            await self._get_fresh_graph_client()
            token = _shared_mailbox.set(await self._record_mailbox(record))

            if record.record_type == RecordType.MAIL:
                # User email using /me API
                message = await self._get_message_by_id_external(record.external_record_id)
                if not message:
                    raise not_found_at_source(self.display_name)
                body_obj = message.body
                email_body = body_obj.content if body_obj and body_obj.content else ''
                # Augment with recipient metadata for indexing
                if isinstance(record, MailRecord):
                    email_body = self._augment_email_html_with_metadata(email_body, record)
                async def generate_email() -> AsyncGenerator[bytes, None]:
                    yield email_body.encode('utf-8')

                return StreamingResponse(generate_email(), media_type=OutlookMediaTypes.TEXT_HTML)

            elif record.record_type == RecordType.FILE:
                # User email attachment using /me API
                attachment_id = record.external_record_id
                parent_message_id = record.parent_external_record_id

                if not parent_message_id:
                    raise HTTPException(
                        status_code=HttpStatusCode.NOT_FOUND.value,
                        detail=OutlookHTTPDetails.NO_PARENT_MESSAGE,
                    )

                attachment = await self._open_attachment_stream(parent_message_id, attachment_id)

                filename = record.record_name or "attachment"
                return create_stream_record_response(
                    iter_graph_stream(attachment),
                    filename=filename,
                    mime_type=record.mime_type,
                    fallback_filename=f"record_{record.id}"
                )

            else:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=OutlookHTTPDetails.UNSUPPORTED_RECORD_TYPE,
                )

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error streaming record {record.id}: {e}")
            raise graph_stream_error(e, self.display_name) from e
        finally:
            if token is not None:
                _shared_mailbox.reset(token)

    async def _get_message_by_id_external(self, message_id: str) -> Message | None:
        """Get a specific message by ID for authenticated user using /me API.

        Returns None only when Graph succeeded but returned no message. Every
        failure raises: the caller turns None into a 404, and an expired token
        or a 429 must not be reported to the user as a deleted email.
        """
        if not self.external_outlook_client:
            raise connector_not_ready(self.display_name)

        response: OutlookCalendarContactsResponse = await self._call_graph(lambda client: _mail_call(
            client, "me_get_message", message_id=message_id
        ))

        if not response.success:
            self.logger.error(f"Failed to get message {message_id}: {response.error}")
            # MSGraphResponse has no HTTP status — do not invent a 404.
            raise RuntimeError(response.error or f"Failed to get message {message_id}")

        # response.data is Message Pydantic object
        return response.data

    async def _open_attachment_stream(self, message_id: str, attachment_id: str) -> httpx.Response:
        """Open a mail attachment's raw content (``/$value``) for streaming in chunks.

        On a 401 the token is renewed and the request sent once more. A failed status
        raises the mapped stream error, never an empty 200.
        """
        if not self.external_outlook_client:
            raise connector_not_ready(self.display_name)

        mailbox = _shared_mailbox.get()
        root = f"users/{quote(mailbox, safe='')}" if mailbox else "me"
        path = f"{root}/messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}/$value"
        response = await open_graph_stream(self.external_client, path)
        if response.status_code == HttpStatusCode.UNAUTHORIZED.value and await self._renew_token_after_401():
            await response.aclose()
            response = await open_graph_stream(self.external_client, path)
        if not response.is_success:
            self.logger.error(
                f"Failed to download attachment {attachment_id} for message {message_id}: HTTP {response.status_code}"
            )
        await raise_for_graph_stream(response, self.display_name)
        return response

    def get_signed_url(self, record: Record) -> str | None:
        """Get signed URL for record access. Not supported for Outlook."""
        return None


    async def handle_webhook_notification(self, org_id: str, notification: dict) -> bool:
        """Handle webhook notifications from Microsoft Graph."""
        try:
            return True
        except Exception as e:
            self.logger.error(f"Error handling webhook notification: {e}")
            return False


    async def cleanup(self) -> None:
        """Clean up resources used by the connector."""
        try:
            await close_graph_client(getattr(self, "_retired_graph_client", None), self.logger)
            self._retired_graph_client = None
            # Close the MSGraph client to properly close the HTTP transport
            if hasattr(self, 'external_client') and self.external_client:
                try:
                    underlying_client = self.external_client.get_client()
                    if hasattr(underlying_client, 'close'):
                        await underlying_client.close()
                except Exception as client_error:
                    self.logger.debug(f"Error closing MSGraph client: {client_error}")
                finally:
                    self.external_client = None

            self.external_outlook_client = None
            self.credentials = None
        except Exception as e:
            self.logger.error(f"Error during Outlook connector cleanup: {e}")


    async def run_incremental_sync(self) -> None:
        """Run incremental synchronization for Outlook emails."""
        # Delegate to full sync - incremental is handled by delta links
        await self.run_sync()

    async def reindex_records(self, records: list[Record]) -> None:
        """Reindex a list of Outlook records.

        This method:
        1. For each record, checks if it has been updated at the source
        2. If updated, upserts the record in DB
        3. Publishes reindex events for all records via data_entities_processor

        Args:
            records: List of properly typed Record instances (MailRecord, FileRecord, etc.)
        """
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Outlook records")

            # Ensure external client is initialized
            if not self.external_outlook_client:
                self.logger.error("External Outlook client not initialized. Call init() first.")
                raise Exception("External Outlook client not initialized. Call init() first.")

            # Process all records (personal connector only has user mailbox records)
            updated_records_with_permissions, non_updated_records = await self._reindex_user_mailbox_records(records)

            # Update DB and publish events for updated records
            if updated_records_with_permissions:
                await self.data_entities_processor.on_new_records(
                    updated_records_with_permissions, replace_permissions=True
                )
                self.logger.debug(f"Updated {len(updated_records_with_permissions)} records in DB that changed at source")

            # Publish reindex events for non-updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} non-updated records")

            self.logger.debug(f"Outlook reindex completed for {len(records)} records")

        except Exception as e:
            self.logger.error(f"Error during Outlook reindex: {e}")
            raise

    async def _reindex_user_mailbox_records(
        self, records: list[Record]
    ) -> tuple[list[tuple[Record, list[Permission]]], list[Record]]:
        """Reindex user mailbox records for creator. Checks source for updates using /me API.

        Returns:
            Tuple of (updated_records_with_permissions, non_updated_records)
        """
        if not records:
            return ([], [])

        updated_records_with_permissions: list[tuple[Record, list[Permission]]] = []
        non_updated_records: list[Record] = []

        try:
            self.logger.debug(f"Checking {len(records)} records at source for the creator")

            org_id = self.data_entities_processor.org_id

            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(
                        org_id, self.creator_email, record
                    )
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records_with_permissions.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue

            self.logger.debug(f"Completed source check: {len(updated_records_with_permissions)} updated, {len(non_updated_records)} unchanged")

        except Exception as e:
            self.logger.error(f"Error reindexing records: {e}")
            raise

        return (updated_records_with_permissions, non_updated_records)

    async def _check_and_fetch_updated_record(
        self, org_id: str, user_email: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch record from source and return data for reindexing using /me API.

        Args:
            org_id: Organization ID
            user_email: User email for permission extraction
            record: Record to check

        Returns:
            Tuple of (Record, List[Permission]) for processing via on_new_records
        """
        token = None
        try:
            token = _shared_mailbox.set(await self._record_mailbox(record))
            if record.record_type == RecordType.MAIL:
                return await self._check_and_fetch_updated_email(org_id, user_email, record)
            elif record.record_type == RecordType.FILE:
                return await self._check_and_fetch_updated_attachment(org_id, user_email, record)
            else:
                self.logger.warning(f"Unsupported record type for reindex: {record.record_type}")
                return None

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
            return None
        finally:
            if token is not None:
                _shared_mailbox.reset(token)

    async def _check_and_fetch_updated_email(
        self, org_id: str, user_email: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch email from source for reindexing using /me API."""
        try:
            message_id = record.external_record_id

            message = await self._get_message_by_id_external(message_id)
            if not message:
                self.logger.warning(f"Email {message_id} not found at source, may have been deleted")
                return None
            message.web_link = record.weburl  # as the sync linked it (_use_regular_links)

            folder_id = record.external_record_group_id or ""

            email_update = await self._process_single_email_with_folder(
                org_id, user_email, message, folder_id,
                existing_record=record  # Pass record to skip DB lookup
            )

            if not email_update or not email_update.record:
                return None

            if not email_update.is_new and not email_update.is_updated:
                self.logger.debug(f"Email {message_id} has not changed at source, skipping update")
                return None

            return (email_update.record, email_update.new_permissions or [])

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching email {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_attachment(
        self, org_id: str, user_email: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch attachment from source for reindexing using /me API."""
        try:
            attachment_id = record.external_record_id
            parent_message_id = record.parent_external_record_id

            if not parent_message_id:
                self.logger.warning(f"Attachment {attachment_id} has no parent message ID")
                return None

            message = await self._get_message_by_id_external(parent_message_id)
            if not message:
                self.logger.warning(f"Parent message {parent_message_id} not found at source")
                return None
            message.web_link = record.weburl  # as the sync linked it (_use_regular_links)

            attachments = await self._get_message_attachments_external(parent_message_id)

            attachment = None
            for att in attachments:
                if att.id == attachment_id:
                    attachment = att
                    break

            if not attachment:
                self.logger.warning(f"Attachment {attachment_id} not found in parent message")
                return None

            folder_id = record.external_record_group_id or ""

            is_updated = False
            current_revision = attachment.last_modified_date_time.isoformat() if attachment.last_modified_date_time else None
            if record.external_revision_id != current_revision:
                is_updated = True
                self.logger.debug(f"Attachment {attachment_id} has changed at source (revision changed)")

            if not is_updated:
                self.logger.debug(f"Attachment {attachment_id} has not changed at source, skipping update")
                return None

            email_permissions = await self._extract_email_permissions(message, None, user_email)
            parent_weburl = message.web_link

            parent_mail = await self._get_existing_record(org_id, parent_message_id)
            if not parent_mail:
                self.logger.warning(
                    f"Parent mail record not found in database for attachment {attachment_id} "
                    f"(parent message {parent_message_id}); sync the parent mail before reindexing attachments"
                )
                return None

            attachment_record = await self._create_attachment_record(
                org_id,
                attachment,
                parent_message_id,
                folder_id,
                parent_mail.id,
                existing_record=record,
                parent_weburl=parent_weburl,
                author=mail_author(mail_sender(message.from_)),
            )

            # Return None if attachment was filtered out
            if not attachment_record:
                return None

            return (attachment_record, email_permissions)

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching attachment {record.external_record_id}: {e}")
            return None


    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None
    ) -> FilterOptionsResponse:
        """Get dynamic filter options for the folders filter."""
        if filter_key == SyncFilterKey.FOLDERS.value:
            return await self._get_folder_options(page, limit, search, cursor)
        raise ValueError(f"Unsupported filter key: {filter_key}")

    async def _get_folder_options(
        self,
        page: int,
        limit: int,
        search: str | None,
        cursor: str | None = None
    ) -> FilterOptionsResponse:
        """Get list of available mail folders for the creator using API-level pagination.

        Uses cursor-based pagination with $top parameter. No $skip support.
        Page 1: calls API with top=limit
        Page 2+: uses cursor from previous response's @odata.nextLink
        """
        if not self.external_outlook_client:
            return FilterOptionsResponse(
                success=False,
                options=[],
                page=page,
                limit=limit,
                has_more=False,
                message="Outlook connector is not initialized"
            )

        if not self.creator_email:
            return FilterOptionsResponse(
                success=False,
                options=[],
                page=page,
                limit=limit,
                has_more=False,
                message="Creator email not available"
            )

        # Cap limit to max 100
        cap = max(1, min(limit, OutlookSyncConfig.MAX_FOLDER_PAGE_SIZE))

        # Ensure we have fresh token before folder options operations
        await self._get_fresh_graph_client()

        # Build OData filter for server-side search if provided
        odata_filter = None
        if search:
            search_term = search.strip()
            # Use startsWith for server-side filtering (contains is not supported on mailFolders)
            safe_search_term = escape_odata_string(search_term)
            odata_filter = f"startsWith({OutlookODataFields.DISPLAY_NAME}, '{safe_search_term}')"

        # Fetch single page using API-level pagination
        if cursor:
            # Use cursor for page 2+
            response: OutlookMailFoldersResponse = await self.external_outlook_client.me_list_mail_folders(
                next_url=cursor
            )
        else:
            # Page 1: use top parameter
            response: OutlookMailFoldersResponse = await self.external_outlook_client.me_list_mail_folders(
                includeHiddenFolders=None,
                filter=odata_filter,
                top=cap
            )

        if not response.success:
            return FilterOptionsResponse(
                success=False,
                options=[],
                page=page,
                limit=cap,
                has_more=False,
                message=response.error or "Failed to fetch folders"
            )

        # response.data is MailFolderCollectionResponse with .value containing list[MailFolder]
        raw_folders = response.data.value if response.data.value else []

        # Build folder options from this page only
        folder_options = []
        for folder in raw_folders:
            folder_id = folder.id
            folder_name = folder.display_name or OutlookDefaults.UNKNOWN_FOLDER_OPTION
            if folder_id:
                folder_options.append(FilterOption(id=folder_id, label=folder_name))

        # Extract next cursor from @odata.nextLink
        next_cursor = response.data.odata_next_link if response.data.odata_next_link else None
        has_more = next_cursor is not None

        return FilterOptionsResponse(
            success=True,
            options=folder_options,
            page=page,
            limit=cap,
            has_more=has_more,
            cursor=next_cursor
        )

    def _extract_email_from_recipient(self, recipient: Recipient | None) -> str:
        """Extract email address from a Recipient Pydantic object."""
        if not recipient:
            return ''

        # recipient is a Pydantic Recipient object
        email_addr = recipient.email_address
        if email_addr and hasattr(email_addr, 'address'):
            return email_addr.address or ''

        return ''


    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor,
        **kwargs,
    ) -> 'OutlookIndividualConnector':
        """Factory method to create and initialize OutlookIndividualConnector."""
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
