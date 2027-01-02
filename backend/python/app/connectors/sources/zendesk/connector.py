"""Zendesk connector implementation."""

# Zendesk API responses contain fields whose types vary by endpoint and account.
# ruff: noqa: ANN401

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import re
from collections import OrderedDict, defaultdict
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from functools import partial
from logging import Logger
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppGroups,
    CollectionNames,
    Connectors,
    ProgressStatus,
    RecordRelations,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsPass,
    DefinitionsUnreadable,
    finish_despite_cancel,
    read_definitions,
)
from app.connectors.core.attributes.type_gen_floor import type_gen_floor
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.base.connector.failure_notices import (
    note_token_accepted,
    notify_init_failed,
    switched_off_after_rejection,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.source_accounts import NOT_SOURCE_ACCOUNTS
from app.connectors.core.base.data_store.data_store import (
    DataStoreProvider,
    TransactionStore,
)
from app.connectors.core.base.error.stream_errors import (
    map_source_status,
    not_found_at_source,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO, IconPaths
from app.connectors.core.interfaces.connector.declaration import ConnectorDeclaration
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.connector_builder import (
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterField,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.zendesk import (
    custom_fields,
    oauth_urls,  # noqa: F401 - registers the OAuth URL rule the router and token refresh apply
)
from app.connectors.sources.zendesk.common.apps import ZendeskApp
from app.connectors.sources.zendesk.declaration import zendesk_declaration
from app.connectors.utils.value_mapper import ValueMapper
from app.ee.permission_sync.zendesk import (
    ALL_TICKETS_GROUP_ID,
    DEFAULT_INCREMENTAL_START_TIME,
    INCREMENTAL_SAFETY_LAG_SECONDS,
    PUBLIC_GROUPS_GROUP_ID,
    USERS_SYNC_POINT_KEY,
    ZendeskPermissionsMixin,
)
from app.models import entities
from app.models.blocks import (
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    ChildRecord,
    ChildType,
    DataFormat,
    GroupSubType,
    GroupType,
)
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    ItemType,
    MimeTypes,
    OriginTypes,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    Status,
    TicketRecord,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.models.work_state import StateCategory
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.values_pass import ChunkRead
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.http.address_guard import (
    AddressNotAllowedError,
    guarded_async_client,
)
from app.sources.client.http.http_request import HTTPRequest
from app.sources.client.http.http_retry import call_with_retry
from app.sources.client.zendesk.zendesk import (
    ZendeskClient,
    ZendeskConfigError,
    ZendeskResponse,
    redact_attachment_url,
)
from app.sources.external.zendesk.zendesk import ZendeskDataSource
from app.utils import error_class
from app.utils.api_call import ApiCallError
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import log_skipped_part
from app.utils.html_markdown import html_to_markdown_async
from app.utils.logging_fields import log_event
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms

SYNC_POINT_KEY = "zendesk_incremental"
ARTICLES_SYNC_POINT_KEY = "zendesk_articles_incremental"
HELP_CENTER_GROUPS_STATE_KEY = "zendesk_help_center_groups"
TICKET_GROUPS_STATE_KEY = "zendesk_ticket_groups"
ARTICLE_IDS_STATE_KEY = "zendesk_article_ids"
REDACTED_ATTACHMENT_NAME = "redacted.txt"
# Offset pagination stops at 10,000 records; this bounds a walk that never ends.
MAX_OFFSET_PAGES = 10_000
# The only roles synced as users. End users are never listed: a B2C desk has millions,
# and the grants they need come from what the ticket pages sideload.
STAFF_ROLES = ["agent", "admin"]
# Sideloaded users are looked up while their page is processed, so one page is all that
# has to fit. Bounded because the connector process outlives any one sync.
SIDELOADED_USER_CACHE_SIZE = 20_000
# The same bound for the names and metric sets the ticket pages sideload to name a ticket's built-in values.
SIDELOADED_NAME_CACHE_SIZE = 20_000
# Asked of the ticket pages only while values are written: they name a ticket's brand and form and carry its solved
# time. Sideloads the Tickets API lists for many tickets; ``slas`` is single-ticket only, so it is not asked.
# https://developer.zendesk.com/documentation/api-basics/working-with-data/side_loading/
VALUE_SIDELOADS = "organizations,brands,ticket_forms,metric_sets"
PAGE_SIZE = 100
# show_many returns at most 100 tickets per call.
SHOW_MANY_TICKETS_LIMIT = 100
# Matches the Jira connectors: cap how many records go into one on_new_records call.
BATCH_PROCESSING_SIZE = 100
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
# Stands in for the missing status of a request that got no answer, so it is retried.
TRANSPORT_ERROR_STATUS = 503
HTTP_ERROR_STATUS = 400
CDN_FETCH_TIMEOUT_SECONDS = 60.0
UNRELIABLE_MIME_TYPES = frozenset({"application/unknown", "application/octet-stream", "application/binary"})
# Zendesk reports trashed tickets in the incremental export under this status.
DELETED_TICKET_STATUS = "deleted"
# Zendesk's six status categories; every custom status sits in one of them.
TICKET_STATE_CATEGORIES = {
    "new": StateCategory.NOT_STARTED,
    "open": StateCategory.IN_PROGRESS,
    "pending": StateCategory.IN_PROGRESS,
    "hold": StateCategory.IN_PROGRESS,
    "solved": StateCategory.DONE,
    "closed": StateCategory.DONE,
}
UNASSIGNED_GROUP_ID = "unassigned_tickets"
# Per ticket folder, a group syncs before ticket model 3 granted the folder to, removed by
# the first sync after; still deleted with its folder, as some may outlive that sync.
FOLDER_CUSTOMERS_GROUP_PREFIX = "customers_"
FOLDER_CUSTOMER_GROUPS_DROPPED_AT = 3
# Bumped when what a stored ticket carries changes shape (its grants, or the fields it
# keeps); tickets synced before are re-read once so they carry the current ones.
# 3: no tags, agent-only status label, assignee or submitting agent; staff named as end users see
# them. A requester given READ reads the ticket's one stored copy.
TICKET_GRANT_MODEL = 3
# 4: model 3 plus the ticket's custom field values and built-in values (``custom_fields.BUILTIN_SPECS``). Only while
# values are written, so tickets are re-read once when writing starts, and not before. That re-read also gives the
# tickets synced before it their due date, which ships in the same release so that no ticket reads "no due date" for
# want of a read.
TICKET_VALUES_MODEL = 4
# The most tickets kept by id (``dueDatePendingIds``) to read again for the due date a run could not name because the
# account's time zone was unread. Past it ``dueDatesBeyondRetry`` asks for one full read once the zone reads again.
DUE_DATE_RETRY_CAP = 500
# Bumped when what indexing stores for an article changes while its body does not (2: a staff
# comment author is named by their alias). Part of the revision, so the articles an earlier model
# indexed are re-read once and, their revision moving, indexed again.
ARTICLE_CONTENT_MODEL = 2
# Base64 inflates by a third and the result is held in the record body.
MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024
# An attachment's address: its id (articles) or its token (tickets).
ATTACHMENT_PATH_PATTERN = re.compile(r'/(?:article_attachments|attachments/token)/([^/]+)(?:/[^/]*)?$')
IMG_SRC_PATTERN = re.compile(r'(<img\b[^>]*?\bsrc=["\'])([^"\']+)(["\'])', re.IGNORECASE)
# What the builder requests for team sync; the connector only ever reads.
REQUIRED_OAUTH_SCOPES = ("read",)
AUTH_FAILED_MESSAGE = (
    "Zendesk rejected the stored credentials and refreshing them failed. "
    "Re-authorize the connector."
)


NOT_ADMIN_MESSAGE = (
    "Zendesk is connected as {email}, whose role is {role}. The connector reads Zendesk's "
    "incremental ticket and user exports, which only admins may call, so reconnect it "
    "with a Zendesk admin account."
)


class AccountTimeZoneUnread(Exception):
    """The account's time zone, which names a task's due day, could not be read this run."""


class ZendeskAuthError(Exception):
    """Zendesk answered 401 even after a token refresh; the message is user-facing."""

    log_error_class = "auth_expired"


class ZendeskNotAdminError(ZendeskAuthError):
    """Zendesk accepts the sign-in, but its account is not an admin."""

    log_error_class = "forbidden"


@ConnectorBuilder("Zendesk")\
    .in_group(AppGroups.ZENDESK.value)\
    .with_description("Sync tickets, comments, attachments, articles, users, and groups from Zendesk")\
    .with_categories(["Help Desk", "Knowledge Base"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_auth([
        # OAuth only: Zendesk no longer issues API tokens and stops honouring the
        # existing ones on 2027-04-30.
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Zendesk",
            # Per-subdomain endpoints, but the registry takes literal URLs — the real
            # ones are collected as fields, as ServiceNow does.
            authorize_url="https://example.zendesk.com/oauth/authorizations/new",
            token_url="https://example.zendesk.com/oauth/tokens",
            redirect_uri="connectors/oauth/callback/Zendesk",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=["read"],
                agent=[],
            ),
            fields=[
                AuthField(
                    name="subdomain",
                    display_name="Subdomain",
                    placeholder="acme",
                    description="Your Zendesk subdomain (the acme in acme.zendesk.com)",
                    field_type="TEXT",
                    max_length=2000,
                ),
                AuthField(
                    name="authorizeUrl",
                    display_name="Authorize URL",
                    placeholder="https://acme.zendesk.com/oauth/authorizations/new",
                    description="OAuth authorize URL for your Zendesk subdomain",
                    field_type="URL",
                    max_length=2000,
                ),
                AuthField(
                    name="tokenUrl",
                    display_name="Token URL",
                    placeholder="https://acme.zendesk.com/oauth/tokens",
                    description="OAuth token URL for your Zendesk subdomain",
                    field_type="URL",
                    max_length=2000,
                ),
                CommonFields.client_id("Zendesk OAuth Client"),
                CommonFields.client_secret("Zendesk OAuth Client"),
            ],
            icon_path=IconPaths.connector_icon(Connectors.ZENDESK.value.lower()),
            app_group=AppGroups.ZENDESK.value,
            app_description="OAuth application for syncing Zendesk tickets, articles, users, and groups",
            app_categories=["Help Desk", "Knowledge Base"],
        ),
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.ZENDESK.value.lower()))
        .add_documentation_link(DocumentationLink(
            "Zendesk OAuth Setup",
            "https://developer.zendesk.com/documentation/ticketing/working-with-oauth/creating-and-using-oauth-tokens-with-the-api/",
            "setup",
        ))
        .add_documentation_link(DocumentationLink(
            "Pipeshub Documentation",
            "https://docs.pipeshub.com/connectors/zendesk/zendesk",
            "pipeshub",
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(False)
        .add_filter_field(FilterField(
            name="group_ids",
            display_name="Groups",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            description=(
                "Filter tickets by group (leave empty for all groups). Tickets with no "
                "group are included by an \"in\" filter only if Unassigned is selected."
            ),
            option_source_type=OptionSourceType.DYNAMIC,
        ))
        .add_filter_field(CommonFields.modified_date_filter(
            "Filter tickets and Help Center articles by modification date."
        ))
        .add_filter_field(CommonFields.created_date_filter(
            "Filter tickets and Help Center articles by creation date."
        ))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(FilterField(
            name="tickets",
            display_name="Index Tickets",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of tickets",
            default_value=True,
        ))
        .add_filter_field(FilterField(
            name="attachments",
            display_name="Index Attachments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of ticket and Help Center article attachments",
            default_value=True,
        ))
        .add_filter_field(FilterField(
            name="knowledge_base",
            display_name="Index Knowledge Base",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of Help Center articles",
            default_value=True,
        ))
    )\
    .build_decorator()
class ZendeskConnector(ZendeskPermissionsMixin, BaseConnector):
    """Zendesk connector for ingesting support tickets and Help Center articles."""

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
            ZendeskApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.source_accounts = data_entities_processor.source_accounts(connector_id)
        self.external_client: ZendeskClient | None = None
        self.data_source: ZendeskDataSource | None = None
        self.base_url: str | None = None
        self.connector_name = Connectors.ZENDESK
        self.value_mapper = ValueMapper()
        self.sync_filters: Any = None
        self.indexing_filters: Any = None
        self._user_id_to_data: dict[str, dict[str, Any]] = {}
        self._sideloaded_users: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._group_id_to_data: dict[str, dict[str, Any]] = {}
        self._section_id_to_data: dict[str, dict[str, Any]] = {}
        self._category_id_to_data: dict[str, dict[str, Any]] = {}
        self._org_id_to_data: dict[str, dict[str, Any]] = {}
        # Organizations Zendesk did not answer about this sync: their group is left as it is.
        self._unanswered_org_ids: set[str] = set()
        self._user_id_to_app_user: dict[str, AppUser] = {}
        self._rebuild_ticket_edges = False
        self._rebuild_article_edges = False
        self._refresh_ticket_grants = False
        self._clear_ticket_projections = False
        self._tickets_unsettled = False
        self._role_ticket_access: dict[str, str] = {}
        self._roles_complete = False
        self._custom_status_labels: dict[str, str] = {}
        # Custom status id -> the label agents see (``_fetch_custom_status_labels``), for the agent status value.
        self._custom_status_agent_labels: dict[str, str] = {}
        self._ticket_sync_complete = False
        # This run's custom field definitions (`_load_ticket_fields`); none until they are read.
        self._ticket_fields = DefinitionsPass(())
        self._ticket_fields_read = False
        # Lookup field id -> the object type it links (``custom_fields.LOOKUP_TARGETS``), from this run's field walk.
        self._lookup_targets: dict[str, str] = {}
        # Whether this run's field walk finished registering the fields or restricting the stored ones.
        self._ticket_fields_settled = False
        # The catalog generation this run started over: it restricts only that one (``AttributeKit.restrict_stored``).
        self._ticket_fields_generation: str | None = None
        self._ticket_values_unwritten = False
        # Built-in fields some ticket this run held a value of that could not be read (``builtin_values``).
        self._ticket_values_unread: set[str] = set()
        self._sideloaded_names: dict[str, OrderedDict[str, str]] = {
            "organizations": OrderedDict(), "brands": OrderedDict(), "ticket_forms": OrderedDict()}
        self._sideloaded_metric_sets: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # The account's time zone, which names a task's due day (``_due_date``); read once a run, when a ticket first has
        # a due date. ``False``: this run's read failed, so such tickets keep their stored due date and are read again.
        self._account_time_zone: ZoneInfo | bool | None = None
        # Tickets saved this run with their stored due date because the zone was unread (``dueDatePendingIds``).
        self._due_dates_unread: set[str] = set()
        # Tickets still set aside (pendingTicketIds) when the last ticket run ended: their values were never read.
        self._ticket_ids_pending = False
        self._stale_help_center_group_ids: list[str] = []
        self._current_help_center_group_ids: list[str] = []
        self._current_ticket_group_ids: list[str] = []
        self._deleted_ticket_group_ids: set[str] = set()
        self._skipped_this_sync: list[str] = []
        self._read_everything = True
        self._token_refresh_lock = asyncio.Lock()
        self.records_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=self.data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
        )

    async def init(self) -> bool:
        try:
            client = await ZendeskClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
            )
            self.external_client = client
            self.data_source = ZendeskDataSource(client)
            self.base_url = client.get_base_url()
            self.logger.info(f"Zendesk connector {self.connector_id} initialized")
            return True
        except ZendeskConfigError as e:
            self.logger.error(f"Failed to initialize Zendesk connector: {e}")
            raise ConnectorInitError(str(e)) from e
        except Exception as e:
            self.logger.error(f"Failed to initialize Zendesk connector: {e}", exc_info=True)
            return False

    async def on_background_init_failed(self, error: Exception | None) -> None:
        await notify_init_failed(self, "Zendesk", error)

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return zendesk_declaration()

    async def _get_fresh_datasource(self) -> ZendeskDataSource:
        """Resolve the data source for every Zendesk API call.

        Not re-initialising on failure: the factory never returns an uninitialised
        connector, so reaching here uninitialised is a bug. Also the single place an
        OAuth refresh belongs, hence callers re-resolve rather than hold one.
        """
        if not self.external_client or not self.data_source:
            raise RuntimeError("Zendesk data source is not initialized")
        rotated_token = await self._rotated_access_token()
        if rotated_token:
            # In place: a rebuilt client would leave the old connection pool open on
            # every rotation, and callers holding the client would keep the old token.
            self.external_client.get_client().set_access_token(rotated_token)
        return self.data_source

    async def _rotated_access_token(self) -> str | None:
        """The stored access token when it differs from the one in use, else None."""
        client = self.external_client.get_client()
        in_use = getattr(client, "access_token", None)
        if not in_use:
            return None
        try:
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config", use_cache=False
            )
        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.warning(f"Zendesk: could not re-read stored credentials: {e}")
            return None
        stored = ((config or {}).get("credentials") or {}).get("access_token")
        return stored if stored and stored != in_use else None

    async def run_sync(self) -> None:
        self._skipped_this_sync = []
        self._read_everything = True
        self._ticket_fields_settled = False
        self._ticket_fields_generation = None
        try:
            try:
                await self._read_ticket_fields_generation()
                await self._run_sync()
            finally:
                if not self._ticket_fields_settled:
                    # Stopped before the field walk finished: Zendesk may have hidden a field since, and the values
                    # stored tickets hold for it would keep reaching their readers under the old visibility. Drained
                    # even through a second cancel: its store write must end before the lease is released.
                    await finish_despite_cancel(self._restrict_unconfirmed_ticket_fields())
        except ZendeskAuthError as e:
            # A non-admin account's sign-in still works, so it does not count towards turning sync off.
            if isinstance(e, ZendeskNotAdminError) or not await switched_off_after_rejection(self, e):
                await self.notify(
                    type=NotificationType.CONNECTOR_AUTH_ERROR,
                    severity=NotificationSeverity.ERROR,
                    title=f"{self.display_name} connector needs to be re-authorized",
                    message=str(e),
                )
            raise
        except Exception as e:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.ERROR,
                title=f"{self.display_name} sync failed",
                message=(
                    f"The sync stopped due to an error: {str(e)[:200]}. Recent Zendesk "
                    "changes may not be in search yet. It is retried on the next sync."
                ),
            )
            raise
        note_token_accepted(self)
        if self._skipped_this_sync:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name} sync skipped some data",
                message=(
                    "Zendesk did not return everything, so this was left for the next "
                    f"sync: {'; '.join(sorted(set(self._skipped_this_sync)))}."
                ),
            )

    def _skip(self, what: str, *, left_unread: bool = True) -> None:
        self._skipped_this_sync.append(what)
        if left_unread:
            self._read_everything = False

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that left part of Zendesk unread unlinks nothing it did not write."""
        return FullSyncCoverage(complete=self._read_everything)

    async def _ensure_admin_account(self) -> None:
        """Stop with one actionable error when the connected account is not an admin.

        Otherwise every admin-only export fails on its own with a bare 403, and the run
        still ends as completed with nothing synced. A lookup that fails for any other
        reason does not block the sync: the exports report their own failures.
        """
        datasource = await self._get_fresh_datasource()
        response = await self._call_api_with_retry(
            datasource.show_current_user, "zendesk/show_current_user"
        )
        user = (
            self._extract_required_object(response.data, "user")
            if response is not None and response.success
            else None
        )
        if not user:
            self.logger.warning(
                "Zendesk: could not read the connected account (%s) — syncing anyway",
                response.error if response is not None else "retries exhausted",
            )
            return
        if user.get("role") != "admin":
            message = NOT_ADMIN_MESSAGE.format(
                email=user.get("email") or "an unknown account",
                role=user.get("role") or "unknown",
            )
            self.logger.debug("Zendesk: %s", message)
            raise ZendeskNotAdminError(message)

    async def _run_sync(self) -> None:
        self.logger.info(f"Starting Zendesk sync for connector {self.connector_id}")

        # Sideloads and visibility caches describe one source snapshot only. Reusing
        # them after a failed/partial run could keep a suspended user or deleted group.
        self._sideloaded_users.clear()
        self._group_id_to_data.clear()
        self._section_id_to_data.clear()
        self._category_id_to_data.clear()
        self._org_id_to_data.clear()
        self._unanswered_org_ids.clear()
        for names in self._sideloaded_names.values():
            names.clear()
        self._sideloaded_metric_sets.clear()
        self._account_time_zone = None
        self._due_dates_unread = set()

        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service,
            "zendesk",
            self.connector_id,
            self.logger,
        )
        await self._ensure_admin_account()

        # A full sync deletes the sync points and unlinks every node it did not write.
        # Skipping an unchanged record would leave it stranded: still in the graph,
        # attached to nothing, and never touched again because it will never look
        # changed. A missing checkpoint is the signal that just happened, so send
        # everything and let the processor rebuild the edges. One flag per stage — a
        # stage that never runs never writes a checkpoint, and would otherwise pin the
        # other stage's flag on forever.
        self._rebuild_ticket_edges = not (
            await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
        ).get("lastEndTime")
        self._rebuild_article_edges = not (
            await self.records_sync_point.read_sync_point(ARTICLES_SYNC_POINT_KEY)
        ).get("lastEndTime")
        if self._rebuild_ticket_edges or self._rebuild_article_edges:
            self.logger.info(
                "Zendesk: no sync point — resending unchanged records to rebuild edges "
                "(tickets=%s, articles=%s)",
                self._rebuild_ticket_edges, self._rebuild_article_edges,
            )

        users, user_email_map, users_complete = await self._fetch_users()
        # A deleted user ("false if the user has been deleted") and a suspended one ("these users cannot sign in")
        # are not linked (https://developer.zendesk.com/api-reference/ticketing/users/users/): linked, one sharing an
        # active user's address would read as that address changing hands. One linked before is withdrawn when the
        # export is complete, as is one the export no longer lists (deleted, or demoted to end user, who is never
        # linked). Restored, it is linked on the next read. An empty export withdraws nobody: it lists the admin.
        linkable = [
            u for u in users
            if (data := self._user_id_to_data.get(u.source_user_id, {})).get("active") is not False
            and not data.get("suspended")
        ]
        if linkable:
            await self.data_entities_processor.on_new_app_users(linkable)
        kept = {u.source_user_id for u in linkable}
        if not users_complete:
            # A cut export still withdraws the accounts its pages reported deleted or suspended.
            await self.data_entities_processor.withdraw_reported_unusable(
                self.connector_id, {u.source_user_id for u in users} - kept)
        elif users:
            # A failed withdrawal must not stop the group and role rewrites after it, which leave these users out.
            try:
                gone = [
                    u for u in await self.data_entities_processor.get_app_user_links(self.connector_id)
                    if u.source_user_id not in kept
                ]
                if gone:
                    await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Withdrawing suspended, deleted or demoted users failed; tried again next sync: {e}")
        self.logger.info(f"Zendesk: synced {len(users)} users")

        self._role_ticket_access, self._roles_complete = (
            await self._fetch_custom_role_ticket_access()
        )
        self._custom_status_labels = await self._fetch_custom_status_labels()

        group_record_groups, group_user_groups, memberships_complete = (
            await self._fetch_groups(user_email_map)
        )
        await self._sync_ticket_access_groups(
            group_user_groups, users_complete=users_complete, memberships_complete=memberships_complete
        )

        if group_record_groups:
            await self.data_entities_processor.on_new_record_groups(
                await self._prepare_ticket_folders(group_record_groups)
            )
        self.logger.info(f"Zendesk: synced {len(group_record_groups)} groups")

        org_count, orgs_complete = await self._sync_organizations(users_complete=users_complete)

        # Outside the gate below: the field list needs no user, group or organization, and a field Zendesk hid since
        # moves no ticket, so a run that skips the tickets must still confirm or restrict what stored values show.
        ticket_error: Exception | None = None
        try:
            await self._load_ticket_fields()
        except ZendeskAuthError as e:
            ticket_error = e
            log_skipped_part(self.logger, e, "Zendesk: ticket fields failed; continuing with Help Center sync")
        # Without those AppUserGroups (organizations' too) the grant is dropped, and the
        # advanced sync point would stop any later run repairing it.
        if ticket_error is not None:
            ticket_count = 0
            self._skip("tickets")
        elif users_complete and memberships_complete and orgs_complete:
            try:
                self._refresh_ticket_grants, users_checkpoint = (
                    await self._users_revoked_since_last_sync()
                )
                model_outdated = (
                    not self._rebuild_ticket_edges and await self._ticket_grants_outdated()
                )
                if model_outdated:
                    self.logger.info(
                        "Zendesk: tickets were stored by an older ticket model — re-reading every "
                        "ticket once to bring their grants and fields up to date"
                    )
                    self._refresh_ticket_grants = True
                elif not (self._rebuild_ticket_edges or self._refresh_ticket_grants) and (
                    await self._ticket_field_coverage_owed()
                ):
                    log_event(self.logger, "zendesk.ticket_fields.full_read_owed", connector_id=self.connector_id)
                    self._refresh_ticket_grants = True
                # A rewrite that leaves a ticket's source time where it was does not make its
                # projected values stale, so the values an older model projected are dropped here.
                # A sync that rebuilds every edge may follow a reset sync point, which forgot the model.
                self._clear_ticket_projections = model_outdated or self._rebuild_ticket_edges
                ticket_count = await self._sync_tickets()
                await self._record_ticket_field_coverage(
                    every_ticket_read=self._rebuild_ticket_edges or self._refresh_ticket_grants
                )
                if self._ticket_sync_complete:
                    await self.data_entities_processor.reap_external_app_users(
                        self.connector_id
                    )
                    await self._delete_removed_ticket_group_folders()
                    if users_checkpoint is not None:
                        await self.records_sync_point.update_sync_point(
                            USERS_SYNC_POINT_KEY, {"lastEndTime": users_checkpoint}
                        )
            except Exception as e:
                ticket_count = 0
                ticket_error = e
                log_skipped_part(
                    self.logger, e, "Zendesk: ticket sync failed; continuing with Help Center sync"
                )
        else:
            ticket_count = 0
            self._skip("tickets")
            self.logger.warning(
                "Zendesk: skipping ticket sync — group, all-tickets or organization data was "
                "not complete, so every ticket would land without that grant and the advanced sync "
                "point would stop any later run from repairing it"
            )
        article_count = await self._sync_help_center_articles()
        # Raised only now so the Help Center still syncs, but the run reads as failed.
        if ticket_error is not None:
            raise ticket_error
        self.logger.info(
            f"Zendesk sync completed for connector {self.connector_id}: "
            f"{len(users)} users, {len(group_record_groups)} groups, "
            f"{org_count} organizations, "
            f"{ticket_count} tickets, {article_count} articles"
        )

    async def _fetch_users(self) -> tuple[list[AppUser], dict[str, AppUser], bool]:
        """Agents and admins only — the people who can hold a group or all-tickets grant.

        The full list every sync, not just changed users: on_new_user_groups rebuilds
        membership from scratch, so a truncated one revokes access. Third value flags
        that. End users are left out; see STAFF_ROLES.
        """
        datasource = await self._get_fresh_datasource()
        users_data, complete = await self._fetch_paginated_list_checked(
            datasource.list_users, "users", roles_=STAFF_ROLES
        )

        # Rebuilt, not merged into: /users no longer lists someone who was deleted or
        # demoted, and a stale entry would keep their all-tickets access until restart.
        self._user_id_to_data = {}
        self._user_id_to_app_user = {}
        users: list[AppUser] = []
        user_email_map: dict[str, AppUser] = {}
        for user_data in users_data:
            app_user = self._to_app_user(user_data)
            if not app_user:
                continue
            users.append(app_user)
            user_email_map[app_user.source_user_id] = app_user
            user_email_map[app_user.email] = app_user
            self._user_id_to_data[app_user.source_user_id] = user_data
            self._user_id_to_app_user[app_user.source_user_id] = app_user

        return users, user_email_map, complete

    async def _ticket_grants_outdated(self) -> bool:
        """Whether the stored tickets carry grants or fields from an earlier model (see TICKET_GRANT_MODEL)."""
        state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
        return bool(state.get("lastEndTime")) and state.get("grantModel") != self._ticket_model()

    @staticmethod
    def _ticket_model() -> int:
        return TICKET_VALUES_MODEL if entities.writes_values(Connectors.ZENDESK) else TICKET_GRANT_MODEL

    def _page_checkpoint_model(self, saved_state: dict[str, Any], *, rebuild_over_stored: bool) -> int | None:
        """The model a mid-export checkpoint records. New pages carry the current grants, so a resumed first sync need
        not start over. A refresh counts only once it finishes, and so does a rebuild over stored tickets: resumed as
        current, the ones on later pages would keep what the older model stored. So does a first sync that writes
        values: resumed as current, no single run would read every ticket, and only such a run indexes their fields."""
        if (self._refresh_ticket_grants or rebuild_over_stored or self._tickets_unsettled
                or (self._rebuild_ticket_edges and entities.writes_claims(self.connector_name))):
            return saved_state.get("grantModel")
        return self._ticket_model()

    def _to_app_user(self, user_data: dict[str, Any]) -> AppUser | None:
        user_id = user_data.get("id")
        email = user_data.get("email")
        # Permissions resolve by email; a synthesised address matches nobody.
        if not user_id or not email:
            return None
        return AppUser(
            app_name=Connectors.ZENDESK,
            connector_id=self.connector_id,
            source_user_id=str(user_id),
            org_id=self.data_entities_processor.org_id,
            email=email,
            full_name=user_data.get("name") or email,
            is_active=bool(user_data.get("active", True)),
            source_created_at=self._parse_datetime(user_data.get("created_at")),
            source_updated_at=self._parse_datetime(user_data.get("updated_at")),
        )

    @staticmethod
    def _name_end_users_see(user_data: dict[str, Any]) -> str | None:
        """A staff member's alias when they have one: Zendesk shows end users that in place of
        their name, on tickets and in the Help Center."""
        if user_data.get("role") in ("agent", "admin") and user_data.get("alias"):
            return user_data["alias"]
        return user_data.get("name")

    def _user_data(self, user_id: int | str | None) -> dict[str, Any]:
        """A user's record: staff from the sync, anyone else from the page that named them."""
        key = str(user_id)
        return self._user_id_to_data.get(key) or self._sideloaded_users.get(key) or {}

    async def _fetch_groups(
        self,
        user_email_map: dict[str, AppUser],
    ) -> tuple[
        list[tuple[RecordGroup, list[Permission]]],
        list[tuple[AppUserGroup, list[AppUser]]],
        bool,
    ]:
        # Both lists are walked to the very end every sync, never windowed: they feed
        # a rebuild that deletes first, so a partial answer revokes access.
        datasource = await self._get_fresh_datasource()
        # Deleted groups too: a full sync forgets which folders existed, so this is
        # the only way to find a deleted group's folder and empty it.
        groups_data, groups_complete = await self._fetch_paginated_list_checked(
            datasource.list_groups,
            "groups",
            exclude_deleted=False,
        )
        self._deleted_ticket_group_ids = {
            f"group_{group['id']}" for group in groups_data
            if group.get("deleted") and group.get("id")
        }
        groups_data = [group for group in groups_data if not group.get("deleted")]
        members_by_group, public_groups_agents, memberships_complete = (
            await self._ticket_group_members(datasource, user_email_map)
        )

        record_groups: list[tuple[RecordGroup, list[Permission]]] = []
        user_groups: list[tuple[AppUserGroup, list[AppUser]]] = []
        self._current_ticket_group_ids = []
        for group_data in groups_data:
            group_id = str(group_data.get("id", ""))
            group_name = group_data.get("name") or f"Group {group_id}"
            if not group_id:
                continue
            # Cached before the filter check: _ticket_to_record reads this to tell an
            # unknown group from a deselected one, and only the former is a problem.
            self._group_id_to_data[group_id] = group_data
            if not self._is_group_allowed_by_filter(group_id):
                continue
            self._current_ticket_group_ids.append(f"group_{group_id}")

            source_created_at = self._parse_datetime(group_data.get("created_at"))
            source_updated_at = self._parse_datetime(group_data.get("updated_at"))
            user_group = AppUserGroup(
                app_name=Connectors.ZENDESK,
                connector_id=self.connector_id,
                source_user_group_id=f"group_{group_id}",
                name=group_name,
                org_id=self.data_entities_processor.org_id,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
            )
            group_members = list(members_by_group.get(group_id, []))
            if group_data.get("is_public") is not False:
                listed = {member.source_user_id for member in group_members}
                group_members += [
                    agent for agent in public_groups_agents if agent.source_user_id not in listed
                ]
            user_groups.append((user_group, group_members))

            record_group = RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=group_name,
                external_group_id=f"group_{group_id}",
                connector_name=Connectors.ZENDESK,
                connector_id=self.connector_id,
                group_type=RecordGroupType.PROJECT,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                web_url=self._agent_group_url(group_id),
            )
            permissions = [
                Permission(
                    external_id=f"group_{group_id}",
                    type=PermissionType.READ,
                    entity_type=EntityType.GROUP,
                ),
                self._all_tickets_permission(),
            ]
            record_groups.append((record_group, permissions))

        if self._is_group_allowed_by_filter(UNASSIGNED_GROUP_ID):
            record_groups.append(self._build_unassigned_record_group())

        # Both feed a rebuild-from-scratch that would revoke whatever fell off the end.
        return record_groups, user_groups, groups_complete and memberships_complete

    def _build_unassigned_record_group(self) -> tuple[RecordGroup, list[Permission]]:
        """Home for tickets with no usable group (every new ticket before triage).

        A record with no record group gets no App edge and drops out of the tree, so
        it would be visible to its requester alone.
        """
        record_group = RecordGroup(
            org_id=self.data_entities_processor.org_id,
            name="Unassigned",
            external_group_id=UNASSIGNED_GROUP_ID,
            connector_name=Connectors.ZENDESK,
            connector_id=self.connector_id,
            group_type=RecordGroupType.PROJECT,
        )
        return record_group, [self._all_tickets_permission(), self._public_groups_permission()]

    async def _prepare_ticket_folders(
        self, record_groups: list[tuple[RecordGroup, list[Permission]]]
    ) -> list[tuple[RecordGroup, list[Permission]]]:
        """The ticket folders, open to staff only.

        A folder is a Zendesk agent group, whose name end users are not shown; a ticket's
        requester, CCs and sharing organization read the ticket by its own grants. Written
        with every sync, so the customer and organization grants older syncs put on a
        folder are replaced.
        """
        state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
        # Earlier models opened each folder to a group of its customers, named after the agent
        # group; it grants nothing now but still joins the folder's name to those end users.
        # Also with no sync point (reset, or a first sync): only the model says they are gone.
        if (state.get("grantModel") or 0) < FOLDER_CUSTOMER_GROUPS_DROPPED_AT:
            for record_group, _ in record_groups:
                external_id = f"{FOLDER_CUSTOMERS_GROUP_PREFIX}{record_group.external_group_id}"
                # Raising: a group that could not be read would otherwise be kept as absent.
                if await self.data_entities_processor.get_user_group_by_external_id(
                    self.connector_id, external_id, raise_on_error=True
                ):
                    await self.data_entities_processor.on_user_group_deleted(external_id, self.connector_id)
        return record_groups

    def _ticket_field_kit(self) -> AttributeKit:
        return custom_fields.attribute_kit_for(self.connector_id, self.connector_name.value)

    async def _load_ticket_fields(self) -> None:
        """Read every ticket field and register the custom ones in the attribute catalog: one paged walk per run.

        A walk that stops short, a malformed page or a failed save keeps the catalog's fields and leaves the run without
        values, never failed: saved, a cut list would deprecate every field past the cut. Their stored visibility is not
        kept: Zendesk may have made a field staff-only or deactivated it since, and that change moves no ticket, so
        every stored field is restricted until a walk finishes.
        """
        self._ticket_fields = DefinitionsPass(())
        self._ticket_fields_read = False
        self._lookup_targets = {}
        self._ticket_values_unwritten = False
        self._ticket_values_unread = set()
        if self._ticket_fields_generation is None:
            # The run-start read failed; the lease is still this run's, so the walk can read it before it may restrict.
            await self._read_ticket_fields_generation()
        try:
            datasource = await self._get_fresh_datasource()
            fields, complete = await self._fetch_paginated_list_checked(
                datasource.list_ticket_fields, "ticket_fields"
            )
            if not complete:
                log_event(self.logger, "zendesk.ticket_fields.incomplete", level=logging.WARNING,
                          connector_id=self.connector_id, fields=len(fields))
                await self._restrict_unconfirmed_ticket_fields()
                return
            found = await self._ticket_field_kit().register(
                self.config_service, self.data_entities_processor.org_id,
                read_definitions([fields, list(custom_fields.BUILTIN_DEFINITIONS)]),
                floor=type_gen_floor(self.data_entities_processor.data_store_provider, self.connector_id, self.data_entities_processor.org_id),
            )
        except ZendeskAuthError:
            await self._restrict_unconfirmed_ticket_fields()
            raise
        except Exception as e:
            # A malformed answer (DefinitionsUnreadable) or a store outage: tickets still sync, without values.
            error_class.log_failure(
                self.logger, "zendesk.ticket_fields.not_registered", e, level=logging.WARNING,
                include_error_text=False, connector_id=self.connector_id,
                malformed=isinstance(e, DefinitionsUnreadable),
            )
            await self._restrict_unconfirmed_ticket_fields()
            return
        self._ticket_fields = found
        self._lookup_targets = {
            str(f["id"]): f["relationship_target_type"] for f in fields
            if isinstance(f, dict) and f.get("id") is not None and f.get("type") in custom_fields.LOOKUP_TYPES
            and f.get("relationship_target_type") in custom_fields.LOOKUP_TARGETS
        }
        self._ticket_fields_read = True
        self._ticket_fields_settled = True
        log_event(self.logger, "zendesk.ticket_fields.registered", connector_id=self.connector_id,
                  definitions=len(found.definitions), fetched=len(found.fetched), restricted=found.restricted,
                  left_out=found.left_out, refused=found.refused)

    async def _read_ticket_fields_generation(self) -> None:
        try:
            self._ticket_fields_generation = await self._ticket_field_kit().scope_generation(
                self.config_service, self.data_entities_processor.org_id)
        except Exception as e:
            # Not a reason to stop the sync: only an unfinished field walk needs it, and then restricts nothing.
            error_class.log_failure(self.logger, "zendesk.ticket_fields.generation_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)

    async def _restrict_unconfirmed_ticket_fields(self) -> None:
        """Every stored ticket field restricted, after a walk that did not confirm what Zendesk shows end users now."""
        if self._ticket_fields_generation is None:
            # Restricting over whatever is stored now could close the scope a run that took over has just confirmed.
            log_event(self.logger, "zendesk.ticket_fields.restrict_skipped", level=logging.WARNING,
                      connector_id=self.connector_id)
            self._ticket_fields_settled = True
            return
        try:
            await self._ticket_field_kit().restrict_stored(self.config_service, self.data_entities_processor.org_id,
                                                           only_over=self._ticket_fields_generation,
                                                           floor=type_gen_floor(self.data_entities_processor.data_store_provider, self.connector_id, self.data_entities_processor.org_id))
        except Exception as e:
            # Tickets still sync; the next run restricts again or registers what Zendesk shows.
            error_class.log_failure(self.logger, "zendesk.ticket_fields.restrict_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)
        # Reached by a save that returned or failed, never by a cancel: that leaves it to run_sync's finally. A failed
        # one is not repeated in this run; the next run restricts again.
        self._ticket_fields_settled = True

    def _set_ticket_values(self, record: TicketRecord, ticket_data: dict[str, Any],
                           existing: Record | None, updated_at: int | None) -> None:
        """The ticket's custom field values from the export page itself. A run that could not read the field list
        keeps what the stored ticket holds, or, when values go through claims, stores only the version read, so its
        values read as unknown, never as cleared."""
        if not entities.writes_values(Connectors.ZENDESK):
            return
        record.source_version = updated_at
        if self._ticket_fields_read:
            names = self._ticket_names()
            builtin, unread = custom_fields.builtin_values(ticket_data, names)
            lookups, lookup_unread = custom_fields.lookup_values(ticket_data, self._lookup_targets, names)
            self._ticket_values_unread |= unread | ({"lookup"} if lookup_unread else set())
            record.source_attributes = self._ticket_field_kit().values(
                {**ticket_data, custom_fields.BUILTIN_VALUES: builtin, custom_fields.LOOKUP_VALUES: lookups},
                self._ticket_fields.fetched)
        elif entities.writes_claims(self.connector_name):
            record.source_attributes = {}
        else:
            stored = getattr(existing, "source_attributes", None)
            record.source_attributes = stored if isinstance(stored, dict) else None

    def _ticket_names(self) -> custom_fields.TicketNames:
        return custom_fields.TicketNames(
            organizations=self._sideloaded_names["organizations"], brands=self._sideloaded_names["brands"],
            forms=self._sideloaded_names["ticket_forms"], metric_sets=self._sideloaded_metric_sets,
            user_name=self._user_name, group_name=self._group_name, agent_statuses=self._custom_status_agent_labels,
            organization_name=self._organization_name,
        )

    def _organization_name(self, organization_id: object) -> str | None:
        return str((self._org_id_to_data.get(str(organization_id)) or {}).get("name") or "").strip() or None

    def _user_name(self, user_id: object) -> str | None:
        return str(self._user_data(user_id).get("name") or "").strip() or None

    def _group_name(self, group_id: object) -> str | None:
        return str((self._group_id_to_data.get(str(group_id)) or {}).get("name") or "").strip() or None

    @staticmethod
    def _ticket_includes(base: str) -> str:
        """``base``, plus what names a ticket's built-in values while values are written."""
        if not entities.writes_values(Connectors.ZENDESK):
            return base
        return ",".join(dict.fromkeys([*base.split(","), *VALUE_SIDELOADS.split(",")]))

    async def _write_ticket_values(self, records: list[Record]) -> list[str]:
        """Values chunk 1 of tickets just upserted, as claims. Returns the tickets whose write failed: set aside and
        read again by id, since the export cursor moves past them."""
        if not (entities.writes_claims(self.connector_name) and self._ticket_fields_read):
            return []
        tickets = [r for r in records if isinstance(r, TicketRecord) and r.source_attributes is not None]
        if not tickets:
            return []
        reads = [ChunkRead(t.id, t.source_attributes or {}, int(t.source_version or t.source_updated_at or 0),
                           self._ticket_fields.read_gen) for t in tickets]
        written = await self._ticket_field_kit().write_first_chunk(
            self.data_entities_processor.data_store_provider, self._ticket_fields.fetched.values(), reads, self.logger,
        )
        if written:
            return []
        self._ticket_values_unwritten = True
        return [t.external_record_id for t in tickets]

    async def _record_ticket_field_coverage(self, *, every_ticket_read: bool) -> None:
        """Chunk 1's keys are indexed once one run read every ticket with the field list in hand, wrote every claim
        and left no ticket set aside; an incremental run reads only the tickets that changed, so it keeps what is
        indexed and adds nothing. A save of that complete coverage that fails clears the stored model, so the next
        run reads every ticket again."""
        if not (entities.writes_claims(self.connector_name) and self._ticket_fields_read):
            return
        complete = (every_ticket_read and self._ticket_sync_complete and not self._ticket_values_unwritten
                    and not self._ticket_ids_pending)
        # A value some ticket held that this run could not read is stored on that ticket as unreadable (unknown), so
        # it does not keep the key from ``indexed``: held back, a value that is never readable (a channel Zendesk added)
        # would owe a full read of every ticket on every run.
        if self._ticket_values_unread:
            log_event(self.logger, "zendesk.ticket_values.unread", level=logging.WARNING,
                      connector_id=self.connector_id, fields=",".join(sorted(self._ticket_values_unread)))
        saved = await self._ticket_field_kit().record_coverage(
            self.config_service, self.data_entities_processor.org_id, self._ticket_fields.definitions,
            self._ticket_fields.fetched.values(), complete=complete, log=self.logger,
        )
        if complete and not saved:
            # Recorded as current, the model would ask for no other full read, and only a full read indexes these keys.
            state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
            await self.records_sync_point.update_sync_point(SYNC_POINT_KEY, {**state, "grantModel": None})

    async def _ticket_field_coverage_owed(self) -> bool:
        """Whether this run must read every ticket because chunk 1 is not yet indexed and nothing stands in the way of a
        run indexing it now. The model records only that tickets were rewritten: a full read that left a ticket to
        retry, or that stopped between its last checkpoint and the coverage save, recorded it as current, and an
        incremental run never indexes these keys. While a ticket still waits for its retry, a full read could not index
        them either, so this waits for the retries to drain. Without the field list there is nothing to index."""
        if not (entities.writes_claims(self.connector_name) and self._ticket_fields_read
                and self._ticket_fields.fetched):
            return False
        state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
        if not state.get("lastEndTime") or state.get("pendingTicketIds"):
            return False
        try:
            stored = await CoverageStore(self.config_service).load_stored(
                self.data_entities_processor.org_id, self.connector_id
            )
        except Exception as e:
            # Unread, the run stays incremental and indexes nothing; the next run asks again.
            error_class.log_failure(self.logger, "zendesk.ticket_fields.coverage_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)
            return False
        return any(stored.get(d.key) != INDEXED for d in self._ticket_fields.fetched.values())

    async def _fetch_custom_status_labels(self) -> dict[str, str]:
        """Map custom status id -> the label end users see, e.g. "In Progress".

        A ticket's ``status`` is only the category ("open") its custom status sits in,
        so this is what tells "In Progress" from plain "Open". The end-user label, not the
        agent one: a ticket's requester and CCs read it too, and Zendesk shows them only
        that. Non-fatal: without it a ticket falls back to its category. The agent labels are
        kept beside it (``_custom_status_agent_labels``) for the staff-only agent status value;
        without them that value reads unknown.
        """
        self._custom_status_agent_labels = {}
        datasource = await self._get_fresh_datasource()
        try:
            response = await self._call_api_with_retry(
                datasource.list_custom_statuses, "zendesk/list_custom_statuses"
            )
        except httpx.HTTPStatusError as e:
            self.logger.warning("Zendesk: custom statuses unavailable (%s) — using status categories", e)
            return {}
        if response is None or not response.success:
            self.logger.info(
                "Zendesk: no custom statuses (HTTP %s) — using status categories",
                getattr(response, "status_code", None),
            )
            return {}
        statuses = self._extract_list(response.data, "custom_statuses")
        self._custom_status_agent_labels = {
            str(status["id"]): status["agent_label"]
            for status in statuses if status.get("id") is not None and status.get("agent_label")
        }
        return {
            str(status["id"]): status["end_user_label"]
            for status in statuses
            if status.get("id") is not None and status.get("end_user_label")
        }

    def _source_status(self, ticket_data: dict[str, Any]) -> str | None:
        label = self._custom_status_labels.get(str(ticket_data.get("custom_status_id")))
        return label or self._end_user_status(ticket_data)

    @staticmethod
    def _end_user_status(ticket_data: dict[str, Any]) -> str | None:
        """The status category as end users see it: Zendesk shows them an on-hold ticket as open."""
        status = ticket_data.get("status")
        return "open" if str(status or "").lower() == "hold" else status

    def _public_groups_permission(self) -> Permission:
        return Permission(
            external_id=PUBLIC_GROUPS_GROUP_ID,
            type=PermissionType.READ,
            entity_type=EntityType.GROUP,
        )

    def _person_group(self, external_id: str, name: str) -> AppUserGroup:
        return AppUserGroup(
            app_name=Connectors.ZENDESK,
            connector_id=self.connector_id,
            source_user_group_id=external_id,
            name=name,
            org_id=self.data_entities_processor.org_id,
        )

    def _all_tickets_permission(self) -> Permission:
        return Permission(
            external_id=ALL_TICKETS_GROUP_ID,
            type=PermissionType.READ,
            entity_type=EntityType.GROUP,
        )

    async def _sync_tickets(self) -> int:
        self._ticket_sync_complete = False
        self._ticket_ids_pending = False
        synced = 0
        removed = 0
        # A reset forgot which model wrote the stored tickets, so a rebuild over them counts only
        # once it finishes; a first sync over an empty store may resume from its last page.
        rebuild_over_stored = self._rebuild_ticket_edges and await self._store_holds_tickets()
        start_time = await self._get_start_time(ignore_checkpoint=self._refresh_ticket_grants)
        saved_state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
        reset_id = str(saved_state.get("resetId") or uuid4())
        if saved_state.get("resetId") != reset_id:
            await self.records_sync_point.update_sync_point(
                SYNC_POINT_KEY,
                {**saved_state, "resetId": reset_id},
            )
        cursor: str | None = (
            None if self._refresh_ticket_grants else saved_state.get("lastCursor")
        )
        if self._refresh_ticket_grants:
            self.logger.info(
                "Zendesk: users were deleted or suspended since the last sync — "
                "re-reading every ticket to withdraw their grants"
            )
        max_end_time = start_time
        complete = True
        seen_ticket_updated: dict[str, int] = {}
        # The export cursor moves past a ticket whose comments failed, so it is kept
        # here and re-read by id every sync until it goes through.
        retried_ids = [str(ticket_id) for ticket_id in saved_state.get("pendingTicketIds") or []]
        # Saved with their stored due date while the account's zone was unread: read again only once it reads, so a
        # lasting failure costs one settings call a run, not a read of every such ticket.
        due_carried = {str(ticket_id) for ticket_id in saved_state.get("dueDatePendingIds") or []} - set(retried_ids)
        due_beyond = bool(saved_state.get("dueDatesBeyondRetry"))
        due_full_read = False
        if (due_carried or due_beyond) and await self._account_zone_readable():
            retried_ids += sorted(due_carried)
            due_carried = set()
            # The tickets past the cap are not known by id: the full read that the cleared model asks for reaches them.
            due_full_read, due_beyond = due_beyond, False
        self._tickets_unsettled = False
        pending_ticket_ids = await self._retry_pending_tickets(retried_ids)
        rewritten_ids = set(retried_ids) - pending_ticket_ids
        while True:
            response = await self._call_incremental(
                "incremental_tickets",
                start_time=start_time,
                cursor=cursor,
                include=self._ticket_includes("users,groups,organizations"),
            )
            if (
                cursor
                and response is not None
                and response.status_code == HttpStatusCode.BAD_REQUEST.value
                and "InvalidCursor" in str(response.error)
            ):
                # Kept, the saved cursor fails every run and the sync never moves again.
                self.logger.warning(
                    "Zendesk: saved ticket cursor rejected — re-reading tickets from %s",
                    start_time,
                )
                await self.notify(
                    type=NotificationType.CONNECTOR_WARNING,
                    severity=NotificationSeverity.WARNING,
                    title=f"{self.display_name} connector restarted its ticket sync",
                    message=(
                        "Zendesk no longer accepts the saved sync position, so tickets "
                        "changed since the last completed sync are being read again."
                    ),
                )
                cursor = None
                continue
            if response is None or not response.success:
                error = response.error if response else "retries exhausted"
                self.logger.warning(f"Zendesk incremental_tickets failed: {error}")
                complete = False
                break
            if not response.data:
                self.logger.warning("Zendesk incremental_tickets returned no payload")
                complete = False
                break
            payload = response.data
            if not isinstance(payload, dict) or not isinstance(payload.get("tickets"), list):
                self.logger.warning("Zendesk incremental_tickets omitted tickets")
                complete = False
                break
            await self._cache_sideloads(payload)
            await self._add_sideloaded_org_members(payload)
            tickets = []
            for ticket in self._extract_list(payload, "tickets"):
                ticket_id = ticket.get("id")
                if ticket_id is None:
                    continue
                key = str(ticket_id)
                updated = self._parse_datetime(ticket.get("updated_at")) or 0
                if seen_ticket_updated.get(key, -1) >= updated:
                    continue
                seen_ticket_updated[key] = updated
                tickets.append(ticket)

            page_synced, page_removed, failed_ids = await self._process_ticket_batch(tickets)
            synced += page_synced
            removed += page_removed
            pending_ticket_ids.update(failed_ids)
            if failed_ids:
                self._skip("some tickets")

            # Commit the cursor only after every record and attachment on this page
            # has been stored. A crash replays at most the unfinished page.
            next_cursor = payload.get("after_cursor") or payload.get("cursor")
            if not payload.get("end_of_stream", True) and next_cursor and next_cursor != cursor:
                if not await self._sync_reset_is_current(SYNC_POINT_KEY, reset_id):
                    self.logger.warning(
                        "Zendesk: ignoring ticket checkpoint from a superseded sync"
                    )
                    self._skip("tickets")
                    return synced
                await self.records_sync_point.update_sync_point(
                    SYNC_POINT_KEY,
                    {
                        "lastEndTime": start_time,
                        "lastCursor": next_cursor,
                        "resetId": reset_id,
                        "pendingTicketIds": sorted(pending_ticket_ids),
                        **self._due_date_state(due_carried, beyond=due_beyond or due_full_read),
                        "grantModel": self._page_checkpoint_model(
                            saved_state, rebuild_over_stored=rebuild_over_stored
                        ),
                        "updatedAt": get_epoch_timestamp_in_ms(),
                    },
                )

            # Cursor export returns no end_time; resume from the newest ticket seen.
            for ticket_data in tickets:
                updated_ms = self._parse_datetime(ticket_data.get("updated_at"))
                if updated_ms:
                    max_end_time = max(max_end_time, updated_ms // 1000)

            if payload.get("end_of_stream", True):
                break
            if not next_cursor or next_cursor == cursor:
                self.logger.warning(
                    "Zendesk incremental_tickets stopped advancing before end_of_stream"
                )
                complete = False
                break
            cursor = next_cursor

        # Advancing past a truncated export skips every ticket the failed pages held,
        # permanently — the next run would start after tickets it never saw.
        if not complete:
            self._skip("tickets")
            self.logger.warning(
                "Zendesk: ticket export truncated — leaving the sync point at %s so the "
                "next run re-reads the missing window", start_time,
            )
            if await self._sync_reset_is_current(SYNC_POINT_KEY, reset_id):
                state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
                await self.records_sync_point.update_sync_point(
                    SYNC_POINT_KEY,
                    {**state, "pendingTicketIds": sorted(pending_ticket_ids),
                     **self._due_date_state(due_carried, beyond=due_beyond or due_full_read)},
                )
            return synced

        now_seconds = get_epoch_timestamp_in_ms() // 1000
        max_end_time = min(max_end_time, now_seconds - INCREMENTAL_SAFETY_LAG_SECONDS)
        if not await self._sync_reset_is_current(SYNC_POINT_KEY, reset_id):
            self.logger.warning(
                "Zendesk: ignoring ticket checkpoint from a superseded sync"
            )
            return synced
        # The export starts at the modified filter and leaves out what Zendesk no longer lists,
        # so a run that brings every stored ticket to the current model also settles those.
        if self._rebuild_ticket_edges or self._refresh_ticket_grants:
            outside_filters = await self._remove_records_outside_date_filters(RecordType.TICKET)
            settled = await self._sync_tickets_missing_from_export(
                set(seen_ticket_updated) | rewritten_ids
            )
            undeleted_ids = settled[4] if settled is not None else []
            if settled is None or outside_filters is None or undeleted_ids:
                # Recorded as done, the tickets the export left out, or a delete that failed, would
                # keep the older model's fields and grants: no later run settles them again.
                self._skip("tickets")
                pending_ticket_ids.update(undeleted_ids)
                state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
                await self.records_sync_point.update_sync_point(
                    SYNC_POINT_KEY,
                    {**state, "pendingTicketIds": sorted(pending_ticket_ids),
                     **self._due_date_state(due_carried, beyond=due_beyond or due_full_read)},
                )
                return synced
            removed += outside_filters
            page_synced, page_removed, failed_ids, unanswered_ids, _ = settled
            synced += page_synced
            removed += page_removed
            pending_ticket_ids.update(failed_ids)
            if failed_ids:
                self._skip("some tickets")
            # Kept as stored, they still hold what the model they were written by kept: retried
            # by id until Zendesk answers, which rewrites or removes them.
            pending_ticket_ids.update(unanswered_ids)
        await self.records_sync_point.update_sync_point(
            SYNC_POINT_KEY,
            {
                "lastEndTime": max_end_time,
                "lastCursor": None,
                "resetId": reset_id,
                "pendingTicketIds": sorted(pending_ticket_ids),
                **self._due_date_state(due_carried, beyond=due_beyond),
                # A retried ticket that raised, or a quarantined one whose stored copy could not be
                # deleted, may still hold what the older model stored. Cleared, the next run reads every ticket.
                "grantModel": (
                    None if due_full_read
                    else saved_state.get("grantModel") if self._tickets_unsettled else self._ticket_model()
                ),
                "updatedAt": get_epoch_timestamp_in_ms(),
            },
        )
        if self._tickets_unsettled:
            self._skip("some tickets")
        self._ticket_ids_pending = bool(pending_ticket_ids)
        self._ticket_sync_complete = not self._tickets_unsettled
        if removed:
            self.logger.info(
                f"Zendesk: removed {removed} tickets and attachments deleted at source or "
                "outside the filters"
            )
        return synced

    async def _process_ticket_batch(
        self, tickets: list[dict[str, Any]], *, replace_grants: bool = False, clear_projections: bool = False
    ) -> tuple[int, int, list[str]]:
        """Store tickets with their grants and attachments.

        Returns (stored, removed, ids set aside because their comments failed). A
        set-aside ticket is not written at all: storing it without its comments would
        leave its attachments on the grants it had before.
        """
        removable = await self._resolve_removable_record_ids(tickets)
        removed_ids = [record_id for ids in removable.values() for record_id in ids]
        failed_ids: list[str] = []
        # Cascade, not on_record_deleted: attachments are child records, and only
        # the cascade path emits the events that purge the vectors from Qdrant.
        if removed_ids and not await self._delete_records(removed_ids):
            # Set aside, they are retried by id, which removes them again.
            failed_ids.extend(removable)
            removed_ids = []

        records_with_permissions: list[tuple[Record, list[Permission]]] = []
        public_comments_by_ticket: dict[str, list[dict[str, Any]]] = {}
        external_emails: set[str] = set()
        for ticket_data in tickets:
            ticket_id = ticket_data.get("id")
            if ticket_id and self._is_ticket_in_scope(ticket_data):
                try:
                    comments = await self._fetch_public_comments(str(ticket_id))
                except Exception as e:
                    log_skipped_part(
                        self.logger, e, "Zendesk: setting ticket %s aside until its comments can be read: %s",
                        ticket_id, e,
                    )
                    failed_ids.append(str(ticket_id))
                    continue
                public_comments_by_ticket[str(ticket_id)] = comments
                if comments:
                    requester_email = self._user_data(ticket_data.get("requester_id")).get("email")
                    if requester_email:
                        external_emails.add(requester_email)
                    for collaborator_id in ticket_data.get("collaborator_ids") or []:
                        email = self._user_data(collaborator_id).get("email")
                        if email:
                            external_emails.add(email)
            try:
                record_tuple = await self._ticket_to_record(
                    ticket_data,
                    has_public_comment=bool(public_comments_by_ticket.get(str(ticket_id))),
                    include_unchanged=True,
                    comments=public_comments_by_ticket.get(str(ticket_id)),
                )
            except Exception as e:
                # Raised, it would fail the page every run and pin the cursor behind it.
                log_skipped_part(self.logger, e, "Zendesk: setting ticket %s aside", ticket_id)
                failed_ids.append(str(ticket_id))
                continue
            if record_tuple:
                records_with_permissions.append(record_tuple)
        saved_ids: set[str] = set()
        if records_with_permissions:
            for record, _ in records_with_permissions:
                if self._replaces_ticket_grants(record, replace_all=replace_grants):
                    # In the upsert's own transaction: added to the old grants, the ticket would stand readable by
                    # people Zendesk no longer lets see it until the replacement below, with this read's fields.
                    record.rewrite_permissions = True
            quarantined: set[str] = set()
            for start in range(0, len(records_with_permissions), BATCH_PROCESSING_SIZE):
                outcome = await self.data_entities_processor.on_new_records(
                    records_with_permissions[start:start + BATCH_PROCESSING_SIZE], report=True
                )
                saved_ids.update(record.id for record in outcome.saved)
                quarantined.update(outcome.quarantined)
            if quarantined:
                kept: list[tuple[Record, list[Permission]]] = []
                for record, permissions in records_with_permissions:
                    if record.id not in quarantined:
                        kept.append((record, permissions))
                    elif not await self._remove_quarantined_copy(record):
                        failed_ids.append(record.external_record_id)
                records_with_permissions = kept
            if self._clear_ticket_projections or clear_projections:
                # Only what was written: cleared, a record the processor left out (quarantined
                # after a schema rejection, or skipped) would be projected again from the copy the
                # older model stored. Raised, not set aside: the model is recorded only once every
                # written ticket was cleared.
                written = [record.id for record, _ in records_with_permissions if record.id in saved_ids]
                if written:
                    await self.data_entities_processor.clear_projected_properties(written)
            await self._replace_changed_record_permissions(
                records_with_permissions, replace_all=replace_grants
            )
            # Only after the grants: the upsert stamped this read's version, so until the claims land the old values
            # read as unknown, and a sync stopped before the grants were replaced never publishes the new ones.
            unwritten = await self._write_ticket_values(
                [record for record, _ in records_with_permissions if record.id in saved_ids]
            )
            failed_ids.extend(unwritten)
            # At sync time, not on the streaming path: an attachment is a record in
            # its own right and must exist even if its ticket is never indexed. This
            # is also what rebuilds their edges after a full sync wipes them, so an
            # unchanged ticket needs no forced reindex to get them back.
            for record, permissions in records_with_permissions:
                try:
                    await self._sync_ticket_attachments(
                        record,
                        permissions,
                        comments=public_comments_by_ticket.get(record.external_record_id, []),
                    )
                except Exception as e:
                    log_skipped_part(self.logger, e,
                        "Zendesk: attachments of ticket %s failed; retrying next sync",
                        record.external_record_id,
                    )
                    failed_ids.append(record.external_record_id)
        if external_emails:
            await self.data_entities_processor.on_external_app_users(
                sorted(external_emails), self.connector_id
            )
        return len(saved_ids), len(removed_ids), failed_ids

    async def _remove_quarantined_copy(self, record: Record) -> bool:
        """Delete the stored copy of a ticket the schema refused to rewrite; whether it is gone.

        That copy was written by an older model, so served it could show what the current one
        withholds, and the refusal repeats every run: the copy goes, not a retry. Until the delete
        succeeds the run records no model.
        """
        stored = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=record.external_record_id,
        )
        if stored is None:
            return True
        if await self._delete_records(await self._with_attachment_ids(stored)):
            log_event(
                self.logger, "zendesk.ticket.quarantined_copy_removed", level=logging.WARNING,
                connector_id=self.connector_id, ticket_id=record.external_record_id, record_id=stored.id,
            )
            return True
        log_event(
            self.logger, "zendesk.ticket.quarantined_copy_kept", level=logging.ERROR,
            connector_id=self.connector_id, ticket_id=record.external_record_id, record_id=stored.id,
            outcome="failure",
        )
        self._tickets_unsettled = True
        return False

    async def _retry_pending_tickets(self, ticket_ids: list[str]) -> set[str]:
        """Re-read set-aside tickets by id; returns the ones that still fail."""
        still_pending: set[str] = set()
        if not ticket_ids:
            return still_pending
        datasource = await self._get_fresh_datasource()
        for ticket_id in ticket_ids:
            try:
                response = await self._call_api_with_retry(
                    datasource.show_ticket,
                    "zendesk/show_ticket",
                    ticket_id=int(ticket_id),
                    include=self._ticket_includes("users"),
                )
            except Exception as e:
                log_skipped_part(self.logger, e, "Zendesk: retry of ticket %s failed: %s", ticket_id, e)
                still_pending.add(ticket_id)
                continue
            if response.status_code == HttpStatusCode.NOT_FOUND.value:
                existing = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=ticket_id,
                )
                if existing and not await self._delete_records(
                    await self._with_attachment_ids(existing)
                ):
                    still_pending.add(ticket_id)
                continue
            ticket = (
                self._extract_required_object(response.data, "ticket")
                if response.success
                else {}
            )
            if not ticket:
                self.logger.warning(
                    "Zendesk: retry of ticket %s got no ticket: %s", ticket_id, response.error
                )
                still_pending.add(ticket_id)
                continue
            await self._cache_sideloads(response.data)
            # Set aside, it missed whatever grant change the run it failed in made.
            # A ticket set aside during a model refresh is retried after the model was recorded,
            # so its projection is cleared here; the few retried tickets make that cheap.
            try:
                _, _, failed_ids = await self._process_ticket_batch(
                    [ticket], replace_grants=True, clear_projections=True
                )
            except ZendeskAuthError:
                raise
            except Exception as e:
                # Raised, one ticket whose write or projection clear keeps failing would stop every
                # later sync before its export: it stays pending, tried once a run, and the run
                # records no model.
                error_class.log_skipped_failure(
                    self.logger, "zendesk.pending_ticket.retry_failed", e,
                    include_error_text=False, connector_id=self.connector_id, ticket_id=ticket_id,
                )
                self._tickets_unsettled = True
                still_pending.add(ticket_id)
                continue
            still_pending.update(failed_ids)
        return still_pending

    async def _store_holds_tickets(self) -> bool:
        """Whether this connector has stored tickets; unknown counts as yes."""
        try:
            async with self.data_store_provider.transaction() as tx_store:
                held = await tx_store.get_records_by_record_type(
                    self.connector_id, RecordType.TICKET.value
                )
        except Exception as e:
            self.logger.warning(
                "Zendesk: could not list stored tickets (%s); counting the store as holding some",
                type(e).__name__,
            )
            return True
        return bool(held)

    async def _sync_tickets_missing_from_export(
        self, exported_ids: set[str]
    ) -> tuple[int, int, list[str], list[str], list[str]] | None:
        """Settle each stored ticket a complete rebuild or refresh export did not return.

        Absence alone is not deletion: the export holds back the last minute, so a ticket
        edited moments ago is missing from it. Zendesk is asked for each one by id.
        Returned: it is synced like the rest. Not returned: it is gone; the unlink after a
        full sync takes it, and a refresh deletes it. No answer: it is kept as stored.

        Returns (stored, removed, ids set aside because their comments failed, ids kept
        unanswered, ids gone at the source whose delete failed), or None when the stored
        tickets could not be listed.
        """
        try:
            async with self.data_store_provider.transaction() as tx_store:
                held = await tx_store.get_records_by_record_type(
                    self.connector_id, RecordType.TICKET.value
                )
        except Exception as e:
            self.logger.warning(
                "Zendesk: could not list stored tickets (%s); this sync unlinks nothing and "
                "records no ticket model", type(e).__name__,
            )
            return None
        missing = {
            record.external_record_id: record
            for record in held
            if record.external_record_id not in exported_ids
            and str(record.external_record_id).isdigit()
        }
        if not missing:
            return 0, 0, [], [], []
        synced = 0
        removed = 0
        failed_ids: list[str] = []
        unanswered_ids: list[str] = []
        undeleted_ids: list[str] = []
        datasource = await self._get_fresh_datasource()
        ids = sorted(missing, key=int)
        for start in range(0, len(ids), SHOW_MANY_TICKETS_LIMIT):
            chunk = ids[start:start + SHOW_MANY_TICKETS_LIMIT]
            try:
                response = await self._call_api_with_retry(
                    datasource.show_multiple_tickets,
                    "zendesk/show_multiple_tickets",
                    ids=",".join(chunk),
                    include=self._ticket_includes("users,groups,organizations"),
                )
            except Exception as e:
                self.logger.warning(f"Zendesk: show_multiple_tickets failed: {e}")
                response = None
            payload = response.data if response is not None and response.success else None
            answered = payload.get("tickets") if isinstance(payload, dict) else None
            # A malformed entry may be any of the requested tickets: unknown is not gone.
            if not isinstance(answered, list) or not all(
                isinstance(ticket, dict) and ticket.get("id") is not None for ticket in answered
            ):
                self.logger.warning(
                    f"Zendesk did not answer for {len(chunk)} tickets left out of the "
                    "export; keeping them as stored"
                )
                if self._rebuild_ticket_edges:
                    await self._keep_tickets([missing[ticket_id] for ticket_id in chunk])
                unanswered_ids.extend(chunk)
                continue
            await self._cache_sideloads(payload)
            await self._add_sideloaded_org_members(payload)
            chunk_set = set(chunk)
            tickets = [ticket for ticket in answered if str(ticket["id"]) in chunk_set]
            chunk_synced, chunk_removed, chunk_failed = await self._process_ticket_batch(tickets)
            synced += chunk_synced
            removed += chunk_removed
            failed_ids.extend(chunk_failed)
            if not self._rebuild_ticket_edges:
                # No unlink follows a refresh, so a ticket Zendesk no longer has is deleted here.
                gone = sorted(chunk_set - {str(ticket["id"]) for ticket in tickets}, key=int)
                gone_ids: list[str] = []
                for ticket_id in gone:
                    gone_ids.extend(await self._with_attachment_ids(missing[ticket_id]))
                if gone_ids:
                    if await self._delete_records(gone_ids):
                        removed += len(gone_ids)
                    else:
                        undeleted_ids.extend(gone)
        return synced, removed, failed_ids, unanswered_ids, undeleted_ids

    async def _delete_records(self, record_ids: list[str]) -> bool:
        """Cascade-delete records; whether every one went. The processor answers a failed delete
        instead of raising, so a caller that took it as done would never try again.

        Every caller removes what Zendesk no longer has or the filters no longer admit, so a
        record already in the trash goes too: refused, it would be retried for ever.
        """
        result = await self.data_entities_processor.on_records_deleted_cascade(
            record_ids, self.connector_id, include_trashed_roots=True
        )
        return (
            isinstance(result, dict)
            and result.get("success") is True
            and not result.get("failed_records")
        )

    async def _keep_tickets(self, records: list[Record]) -> None:
        """Keep unanswered stored tickets and their attachments through a full sync's unlink.

        A failed keep reports the run incomplete instead, so nothing is unlinked.
        """
        try:
            record_ids: list[str] = []
            for record in records:
                record_ids.extend(await self._with_attachment_ids(record))
            self.data_entities_processor.note_kept_records(self.connector_id, record_ids)
        except Exception as e:
            self._skip("tickets")
            self.logger.warning(
                f"Zendesk: could not keep {len(records)} stored tickets; "
                f"this full sync unlinks nothing: {e}"
            )

    async def _replace_changed_record_permissions(
        self,
        records_with_permissions: list[tuple[Record, list[Permission]]],
        *,
        replace_all: bool = False,
    ) -> None:
        """Swap the grants of tickets that already existed for the ones just computed.

        on_new_records only adds permission edges, so a ticket moved to another group
        or reassigned to another requester would keep the old grants and stay readable
        by people Zendesk no longer lets see it.
        """
        for record, permissions in records_with_permissions:
            if self._replaces_ticket_grants(record, replace_all=replace_all):
                await self.data_entities_processor.on_updated_record_permissions(
                    record, permissions
                )

    def _replaces_ticket_grants(self, record: Record, *, replace_all: bool) -> bool:
        """Whether this ticket's stored grants are swapped for the ones just computed, not added to.

        A rebuild too: a missing sync point does not mean a full sync is running (a first run stopped before its first
        checkpoint, or a full sync stopped early, leaves stored tickets behind), and outside one an add keeps the grants
        of readers Zendesk no longer lets see the ticket."""
        return replace_all or record.version > 0 or self._refresh_ticket_grants

    def _is_deleted_ticket(self, ticket_data: dict[str, Any]) -> bool:
        return str(ticket_data.get("status") or "").lower() == DELETED_TICKET_STATUS

    def _is_ticket_in_scope(self, ticket_data: dict[str, Any]) -> bool:
        """Whether this ticket belongs in the graph at all under the current filters."""
        if self._is_deleted_ticket(ticket_data):
            return False
        # A groupless ticket is filed under Unassigned, which an "in" group filter
        # keeps only when Unassigned is one of the chosen groups.
        group_id = ticket_data.get("group_id")
        if not self._is_group_allowed_by_filter(str(group_id) if group_id else UNASSIGNED_GROUP_ID):
            return False
        return self._is_allowed_by_date_filters(
            self._parse_datetime(ticket_data.get("created_at")),
            self._parse_datetime(ticket_data.get("updated_at")),
        )

    async def _resolve_removable_record_ids(self, tickets: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Record ids for tickets that must not stay in the graph.

        Deleted at source, or no longer admitted by the filters. Skipping them instead
        leaves the records unreachable but still answering queries from the vector store.
        """
        record_ids: dict[str, list[str]] = {}
        removable = [t for t in tickets if t.get("id") and not self._is_ticket_in_scope(t)]
        if not removable:
            return record_ids
        for ticket_data in removable:
            existing = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=str(ticket_data["id"]),
            )
            if existing:
                record_ids[str(ticket_data["id"])] = await self._with_attachment_ids(existing)
        return record_ids

    async def _remove_records_outside_date_filters(self, record_type: RecordType) -> int | None:
        """Remove stored records a narrowed date filter no longer admits.

        The modified filter moves the export's start forward, so a full sync never
        re-reads, and so never removes, anything last changed before it. Returns how many
        were removed, or None when the delete failed.
        """
        if not any(
            self.sync_filters
            and self.sync_filters.get(key)
            and isinstance(self.sync_filters.get(key).get_value(default=None), tuple)
            for key in (SyncFilterKey.CREATED, SyncFilterKey.MODIFIED)
        ):
            return 0
        async with self.data_store_provider.transaction() as tx_store:
            held = await tx_store.get_records_by_record_type(
                self.connector_id, record_type.value
            )
        removed_ids: list[str] = []
        for record in held:
            if not self._is_allowed_by_date_filters(
                record.source_created_at, record.source_updated_at
            ):
                removed_ids.extend(await self._with_attachment_ids(record))
        if removed_ids and not await self._delete_records(removed_ids):
            self.logger.warning(
                "Zendesk: removing %d %s records outside the date filters failed",
                len(removed_ids), record_type.value,
            )
            return None
        return len(removed_ids)

    async def _with_attachment_ids(self, record: Record) -> list[str]:
        """The record's id plus its attachments', for a cascade delete.

        Found by parent id, not by edge: a full sync wipes the ATTACHMENT edges the
        cascade follows, and a ticket the new filters drop would leave its files behind.
        """
        children = await self.data_entities_processor.get_records_by_parent(
            self.connector_id,
            record.external_record_id,
            record_type=RecordType.FILE.value,
        )
        return [record.id, *(child.id for child in children)]

    async def _ticket_to_record(
        self,
        ticket_data: dict[str, Any],
        *,
        has_public_comment: bool = True,
        include_unchanged: bool = False,
        comments: list[dict[str, Any]] | None = None,
    ) -> tuple[Record, list[Permission]] | None:
        ticket_id = ticket_data.get("id")
        group_id = ticket_data.get("group_id")
        if not ticket_id:
            return None
        # Guarded here rather than only at the call site so no caller can resurrect a
        # ticket the same page just removed.
        if not self._is_ticket_in_scope(ticket_data):
            return None

        created_at = self._parse_datetime(ticket_data.get("created_at"))
        updated_at = self._parse_datetime(ticket_data.get("updated_at"))

        existing_record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id,
            external_record_id=str(ticket_id),
        )

        requester = self._user_data(ticket_data.get("requester_id"))
        submitter = self._user_data(ticket_data.get("submitter_id"))
        submitted_by_requester = (
            ticket_data.get("submitter_id") is not None
            and str(ticket_data.get("submitter_id")) == str(ticket_data.get("requester_id"))
        )
        unchanged = bool(
            existing_record
            and existing_record.source_updated_at == updated_at
            and not self._rebuild_ticket_edges
        )
        if unchanged and not include_unchanged:
            return None

        record_id = existing_record.id if existing_record else str(uuid4())
        if existing_record is None:
            version = 0
        else:
            version = existing_record.version + (0 if unchanged else 1)
        shown_status = self._end_user_status(ticket_data)
        status = self.value_mapper.map_status(shown_status) or Status.UNKNOWN
        # Zendesk's priority is optional: a ticket without one has none, stored as no value, so the record query counts
        # it under ``priority missing: true``. ``UNKNOWN`` was written for it before (read as not known until re-read).
        priority = self.value_mapper.map_priority(ticket_data.get("priority"))
        item_type = self.value_mapper.map_type(ticket_data.get("type")) or ItemType.UNKNOWN
        # A group we never synced would be auto-created unnamed, org-less and App-less.
        known_group = group_id is not None and str(group_id) in self._group_id_to_data
        external_group_id = f"group_{group_id}" if known_group else UNASSIGNED_GROUP_ID
        if group_id and not known_group:
            self.logger.warning(
                "Zendesk: ticket %s references unknown group %s — filing it under "
                "Unassigned rather than inventing a group", ticket_id, group_id,
            )

        record = TicketRecord(
            id=record_id,
            org_id=self.data_entities_processor.org_id,
            record_name=ticket_data.get("subject") or f"Zendesk ticket {ticket_id}",
            record_type=RecordType.TICKET,
            external_record_id=str(ticket_id),
            external_revision_id=(
                self._ticket_content_revision(ticket_data, comments)
                if comments is not None
                else str(updated_at) if updated_at else None
            ),
            external_record_group_id=external_group_id,
            record_group_type=RecordGroupType.PROJECT,
            # Each ticket carries its own grants (its requester, CCs and sharing organization
            # read it); inheriting the folder's would open every ticket to all of its staff.
            inherit_permissions=False,
            version=version,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.ZENDESK,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            weburl=self._ticket_web_url(ticket_id),
            created_at=get_epoch_timestamp_in_ms(),
            updated_at=get_epoch_timestamp_in_ms(),
            source_created_at=created_at,
            source_updated_at=updated_at,
            status=status,
            source_status=self._source_status(ticket_data),
            state_category=TICKET_STATE_CATEGORIES.get(str(shown_status or "").lower()),
            priority=priority,
            type=item_type,
            # The requester, CCs and sharing organization read the ticket, so it keeps only what
            # Zendesk shows them all: no tags, no assignee and no submitting agent (staff are kept
            # by their access grants, not on the ticket), and staff named as end users see them.
            reporter_email=requester.get("email"),
            reporter_name=self._name_end_users_see(requester),
            reporter_source_id=str(ticket_data.get("requester_id")) if ticket_data.get("requester_id") else None,
            creator_name=self._name_end_users_see(submitter) if submitted_by_requester else None,
            creator_source_timestamp=created_at,
            due_date=await self._due_date(ticket_data.get("due_at"), str(ticket_id), existing_record),
            related_external_records=self._parse_ticket_links(ticket_data),
            preview_renderable=False,
        )
        self._apply_indexing_filter(record, IndexingFilterKey.TICKETS)
        self._set_ticket_values(record, ticket_data, existing_record, updated_at)
        if unchanged:
            # The stored node is an untyped Record the Neo4j upsert rejects, so the
            # typed record is rebuilt; keeping the status avoids re-queueing it.
            record.indexing_status = existing_record.indexing_status
        if await self._copies_no_source_access():
            return record, []
        organization_id = ticket_data.get("organization_id")
        # An unanswered org's grant opens no new access: only a stored copy that
        # already carries it keeps it. Such orgs are rare, so this read is too.
        keeps_org_grant = bool(
            has_public_comment
            and existing_record
            and str(organization_id) in self._unanswered_org_ids
            and await self._has_stored_org_grant(existing_record.id, organization_id)
        )
        permissions = self._record_permissions(
            group_id,
            requester,
            organization_id,
            collaborators=ticket_data.get("collaborator_ids") or [],
            include_customer_access=has_public_comment,
            assignee_id=ticket_data.get("assignee_id"),
            requester_id=ticket_data.get("requester_id"),
            keeps_org_grant=keeps_org_grant,
        )
        return record, permissions

    async def _due_date(self, value: object, ticket_id: str, existing: Record | None) -> int | None:
        """A task's due date as the midnight UTC that starts its day in the account's time zone. Zendesk returns
        ``due_at`` to end users too (Requests API), so every reader of the ticket may see it.

        Written only with the ticket values (``entities.writes_values``), whose first run re-reads every ticket: written
        earlier, the tickets no run re-read would read "no due date" beside ones that have it.

        Zendesk takes a date only and stores an instant "based on the time zone of the user who set the due time", so
        the UTC date of that instant is the day before for anyone east of UTC+12. The account's zone is the one every
        user profile starts with. While the zone cannot be read the ticket keeps its stored due date, so its content and
        grants are still saved, and it is read again by id once a run reads the zone. Raises when the instant cannot be
        read, since a due date left out would read as none."""
        if not entities.writes_values(Connectors.ZENDESK):
            return None
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if not isinstance(value, str):
            raise ValueError("due_at is not a timestamp")
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            day = parsed.date()
        else:
            try:
                zone = await self._account_zone()
            except AccountTimeZoneUnread:
                kept = await self._stored_due_date(ticket_id, existing)
                self._due_dates_unread.add(ticket_id)
                return kept
            day = parsed.astimezone(zone).date()
        return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)

    async def _stored_due_date(self, ticket_id: str, existing: Record | None) -> int | None:
        """The due date the stored ticket holds. The external-id lookup gives a base ``Record``, which carries none, so
        the typed ticket is read. A read that fails raises: the ticket is then set aside, never saved without its date."""
        if existing is None:
            return None
        typed = await self.data_entities_processor.get_typed_record_by_external_id(
            self.connector_id, ticket_id, raise_on_error=True)
        if typed is None:
            return None
        if not isinstance(typed, TicketRecord):
            raise TypeError("the stored record of a ticket is not a ticket")
        return typed.due_date

    async def _account_zone_readable(self) -> bool:
        try:
            await self._account_zone()
        except AccountTimeZoneUnread:
            return False
        return True

    def _due_date_state(self, carried: set[str], *, beyond: bool) -> dict[str, Any]:
        """The sync point's record of tickets saved without their due date: ``carried`` from earlier runs that were
        not read again, and this run's. Bounded; past the cap ``dueDatesBeyondRetry`` stands for the rest."""
        pending = sorted(carried | self._due_dates_unread)
        return {
            "dueDatePendingIds": pending[:DUE_DATE_RETRY_CAP],
            "dueDatesBeyondRetry": beyond or len(pending) > DUE_DATE_RETRY_CAP,
        }

    async def _account_zone(self) -> ZoneInfo:
        """The account's IANA time zone (``localization.iana_time_zone`` of the account settings), read once a run."""
        if isinstance(self._account_time_zone, ZoneInfo):
            return self._account_time_zone
        if self._account_time_zone is False:
            raise AccountTimeZoneUnread
        # Which step failed, and Zendesk's status: a refused read (403, a token without account_settings:read) needs
        # an admin, a settings answer naming no zone does not. Zendesk's own error text stays out of the log.
        reason, status = "unanswered", None
        try:
            response = await self._call_api_with_retry(self._show_account_settings, "zendesk/account_settings")
            status = response.status_code
            if not response.success:
                reason = "refused"
                raise AccountTimeZoneUnread("the account settings read was refused")
            data = response.data if isinstance(response.data, dict) else {}
            name = ((data.get("settings") or {}).get("localization") or {}).get("iana_time_zone")
            if not isinstance(name, str) or not name.strip():
                reason = "no_zone"
                raise AccountTimeZoneUnread("the account settings name no time zone")
            reason = "unknown_zone"
            zone = ZoneInfo(name.strip())
        except ZendeskAuthError:
            raise
        except Exception as e:
            self._account_time_zone = False
            error_class.log_failure(self.logger, "zendesk.account_time_zone.unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id, reason=reason,
                                    status_code=status)
            raise AccountTimeZoneUnread from e
        self._account_time_zone = zone
        return zone

    async def _show_account_settings(self) -> ZendeskResponse:
        """``GET /api/v2/account/settings`` (allowed for agents)."""
        datasource = await self._get_fresh_datasource()
        response = await datasource.http.execute(HTTPRequest(url=f"{self.base_url}/account/settings.json", method="GET"))
        ok = response.status < HTTP_ERROR_STATUS
        return ZendeskResponse(
            success=ok,
            data=response.json() if ok and response.is_json else None,
            error=None if ok else response.text()[:300],
            status_code=response.status,
            headers=response.headers,
        )

    async def _has_stored_org_grant(self, record_id: str, organization_id: Any) -> bool:
        """Whether the stored ticket already carries its organization's org_ grant.

        Every stored copy of the group is checked: older syncs could leave several
        with the same external id, and the grant may sit on any of them. A read that
        fails raises, so the ticket is set aside with its stored grant untouched
        rather than rewritten without it.
        """
        groups = CollectionNames.GROUPS.value
        async with self.data_store_provider.transaction() as tx_store:
            copies = await tx_store.get_nodes_by_filters(
                groups,
                {"connectorId": self.connector_id, "externalGroupId": f"org_{organization_id}"},
                raise_on_error=True,
            )
            for doc in copies or []:
                edge = await tx_store.get_edge(
                    doc.get("_key") or doc.get("id"),
                    groups,
                    record_id,
                    CollectionNames.RECORDS.value,
                    CollectionNames.PERMISSION.value,
                    raise_on_error=True,
                )
                if edge is not None:
                    return True
        return False

    def _parse_ticket_links(self, ticket_data: dict[str, Any]) -> list[RelatedExternalRecord]:
        """Map Zendesk's ticket-to-ticket links onto RecordRelations.

        Zendesk names its link types structurally rather than as free text, so these
        map directly instead of going through ``map_relationship_type``. Targets that
        have not synced yet are fine — the processor stands up a placeholder record.
        """
        links: list[tuple[Any, RecordRelations]] = [
            # problem_id sits on the incident and names its cause, so this edge
            # runs incident -> problem. The incident is also the ticket Zendesk
            # touches when the link changes, so it is the one that owns the edge.
            (ticket_data.get("problem_id"), RecordRelations.CAUSED_BY),
            # Only populated once the source ticket is closed.
            *((fid, RecordRelations.RELATED) for fid in ticket_data.get("followup_ids") or []),
        ]
        via_source = ((ticket_data.get("via") or {}).get("source") or {}).get("from") or {}
        links.append((via_source.get("ticket_id"), RecordRelations.RELATED))

        related: list[RelatedExternalRecord] = []
        seen: set[str] = set()
        self_id = str(ticket_data.get("id"))
        for target_id, relation_type in links:
            if not target_id:
                continue
            external_id = str(target_id)
            # A ticket linking to itself would be an edge the traversal never leaves.
            if external_id == self_id or external_id in seen:
                continue
            seen.add(external_id)
            related.append(RelatedExternalRecord(
                external_record_id=external_id,
                record_type=RecordType.TICKET,
                relation_type=relation_type,
            ))
        return related

    async def _sync_help_center_articles(self) -> int:
        # Sections first: a record with no record group is unreachable from the App.
        if not await self._sync_help_center_sections():
            return 0

        article_state = await self.records_sync_point.read_sync_point(
            ARTICLES_SYNC_POINT_KEY
        )
        # Incremental reads only return changed articles, so an unchanged one would keep what an
        # older model indexed for it.
        model_outdated = bool(article_state.get("lastEndTime")) and (
            article_state.get("articleModel") != ARTICLE_CONTENT_MODEL
        )
        if model_outdated:
            self.logger.info(
                "Zendesk: articles were indexed by an older article model — re-reading every "
                "article once to index them again"
            )
        start_time = await self._get_start_time(
            ARTICLES_SYNC_POINT_KEY, ignore_checkpoint=model_outdated
        )
        reset_id = str(article_state.get("resetId") or uuid4())
        if article_state.get("resetId") != reset_id:
            await self.records_sync_point.update_sync_point(
                ARTICLES_SYNC_POINT_KEY,
                {**article_state, "resetId": reset_id},
            )
        articles, articles_complete, max_end_time = await self._fetch_incremental_articles(
            start_time
        )
        if not articles_complete:
            # A short list would read as "deleted" to the removal pass below, and
            # advancing past a truncated window would skip those articles for good.
            self._skip("Help Center articles")
            self.logger.warning(
                "Zendesk: article export truncated — leaving the sync point at %s so the "
                "next run re-reads the missing window", start_time,
            )
            return 0
        # Articles have no retry list, so a failure holds the checkpoint back instead.
        article_failed = False
        removed_ids = await self._resolve_removable_article_ids(articles)
        if removed_ids and not await self._delete_records(removed_ids):
            article_failed = True
        elif removed_ids:
            self.logger.info(
                f"Zendesk: removed {len(removed_ids)} articles and attachments no longer "
                "published org-wide"
            )
        await self._remove_vanished_articles()

        await self._resolve_missing_sections(articles)

        records_with_permissions: list[tuple[Record, list[Permission]]] = []
        for article_data in articles:
            try:
                record_tuple = await self._article_to_record(
                    article_data, include_unchanged=True
                )
            except Exception as e:
                log_skipped_part(self.logger, e,
                    "Zendesk: skipping article %s this sync", article_data.get("id")
                )
                article_failed = True
                continue
            if record_tuple:
                records_with_permissions.append(record_tuple)
        for start in range(0, len(records_with_permissions), BATCH_PROCESSING_SIZE):
            await self.data_entities_processor.on_new_records(
                records_with_permissions[start:start + BATCH_PROCESSING_SIZE]
            )
        # After the articles are published, so the parent exists before its children.
        for record, permissions in records_with_permissions:
            existing_children = await self.data_entities_processor.get_records_by_parent(
                self.connector_id,
                record.external_record_id,
                record_type=RecordType.FILE.value,
            )
            try:
                children = await self._build_article_attachment_child_records(
                    record.external_record_id.removeprefix("article_"),
                    record,
                    permissions,
                    refresh_permissions=True,
                )
            except ZendeskAuthError:
                raise
            except Exception as e:
                log_skipped_part(self.logger, e,
                    "Zendesk: attachments of %s failed this sync", record.external_record_id
                )
                article_failed = True
                continue
            current_ids = {child.child_id for child in children}
            stale_ids = [
                child.id for child in existing_children if child.id not in current_ids
            ]
            if stale_ids and not await self._delete_records(stale_ids):
                article_failed = True

        if article_failed:
            self._skip("Help Center articles")
            self.logger.warning(
                "Zendesk: some articles failed — leaving the sync point at %s so the "
                "next run re-reads them", start_time,
            )
            return len(records_with_permissions)
        now_seconds = get_epoch_timestamp_in_ms() // 1000
        max_end_time = min(max_end_time, now_seconds - INCREMENTAL_SAFETY_LAG_SECONDS)
        if not await self._sync_reset_is_current(ARTICLES_SYNC_POINT_KEY, reset_id):
            self.logger.warning(
                "Zendesk: ignoring article checkpoint from a superseded sync"
            )
            return 0
        # A re-read for a new article model starts at the modified filter too, so an article
        # older than it would keep what the older model indexed.
        if self._rebuild_article_edges or model_outdated:
            removed_articles = await self._remove_records_outside_date_filters(
                RecordType.WEBPAGE
            )
            if removed_articles is None:
                # Recorded as done, those articles would keep what the older model indexed.
                self._skip("Help Center articles")
                return 0
            if removed_articles:
                self.logger.info(
                    f"Zendesk: removed {removed_articles} articles and attachments "
                    "outside the date filters"
                )
        remaining_stale_groups = await self._delete_empty_record_groups(
            self._stale_help_center_group_ids
        )
        await self.records_sync_point.update_sync_point(
            ARTICLES_SYNC_POINT_KEY,
            {
                "lastEndTime": max_end_time,
                "resetId": reset_id,
                "articleModel": ARTICLE_CONTENT_MODEL,
                "updatedAt": get_epoch_timestamp_in_ms(),
            },
        )
        await self.records_sync_point.update_sync_point(
            HELP_CENTER_GROUPS_STATE_KEY,
            {
                "groupIds": sorted(
                    set(self._current_help_center_group_ids)
                    | set(remaining_stale_groups)
                ),
                "updatedAt": get_epoch_timestamp_in_ms(),
            },
        )
        return len(records_with_permissions)

    async def _delete_empty_record_groups(
        self, external_group_ids: list[str], *, with_customer_groups: bool = False
    ) -> list[str]:
        """Delete removed folders once their records and child folders have moved.

        Returns the ones still holding something, to be retried next sync.
        ``with_customer_groups``: ticket folders, whose customer group goes with them.
        """
        remaining: list[str] = []
        for external_group_id in external_group_ids:
            async with self.data_store_provider.transaction() as tx_store:
                group = await tx_store.get_record_group_by_external_id(
                    connector_id=self.connector_id,
                    external_id=external_group_id,
                )
                if not group:
                    continue
                records = await tx_store.get_records_by_status(
                    org_id=self.data_entities_processor.org_id,
                    connector_id=self.connector_id,
                    status_filters=None,
                    limit=1,
                    record_group_id=group.id,
                )
                edges = await tx_store.get_edges_to_node(
                    f"{CollectionNames.RECORD_GROUPS.value}/{group.id}",
                    CollectionNames.BELONGS_TO.value,
                )
                has_child_groups = any(
                    (edge.get("_from") or "").startswith(
                        f"{CollectionNames.RECORD_GROUPS.value}/"
                    )
                    for edge in edges
                )
            if records or has_child_groups:
                remaining.append(external_group_id)
                continue
            deleted = await self.data_entities_processor.on_record_group_deleted(
                external_group_id,
                self.connector_id,
            )
            if not deleted:
                remaining.append(external_group_id)
            elif with_customer_groups:
                await self.data_entities_processor.on_user_group_deleted(
                    f"{FOLDER_CUSTOMERS_GROUP_PREFIX}{external_group_id}", self.connector_id
                )
        return remaining

    async def _remove_vanished_articles(self) -> None:
        """Delete articles Zendesk stopped listing, once Zendesk confirms each one.

        The incremental export never reports a deletion or an archive: the article just
        stops appearing, and its record would otherwise be served indefinitely.
        """
        datasource = await self._get_fresh_datasource()
        listed, complete = await self._fetch_paginated_list_checked(
            datasource.list_articles, "articles", offset_only=True
        )
        if not complete:
            self._skip("deleted Help Center articles", left_unread=False)
            self.logger.warning(
                "Zendesk: article list truncated — skipping the deleted-article check"
            )
            return
        current = {str(a["id"]) for a in listed if a.get("id") is not None}
        state = await self.records_sync_point.read_sync_point(ARTICLE_IDS_STATE_KEY)
        if "articleIds" in state:
            previous = set(state["articleIds"] or [])
        else:
            # A full sync wipes this list; an article archived before it would never be
            # compared again, so start from the articles the graph still holds.
            async with self.data_store_provider.transaction() as tx_store:
                held = await tx_store.get_records_by_record_type(
                    self.connector_id, RecordType.WEBPAGE.value
                )
            previous = {
                r.external_record_id.removeprefix("article_") for r in held
                if (r.external_record_id or "").startswith("article_")
            }
        removed_ids: list[str] = []
        removed_article_ids: list[str] = []
        for article_id in sorted(previous - current):
            try:
                response = await self._call_api_with_retry(
                    datasource.show_article,
                    "zendesk/show_article",
                    article_id=int(article_id),
                )
            except httpx.HTTPStatusError as e:
                self.logger.warning(
                    "Zendesk: could not confirm article %s is gone: %s", article_id, e
                )
                current.add(article_id)
                continue
            if response.status_code != HttpStatusCode.NOT_FOUND.value:
                article = (
                    self._extract_required_object(response.data, "article")
                    if response.success
                    else {}
                )
                if not article or self._is_article_in_scope(article):
                    # Still live, or unconfirmed: look again next sync.
                    current.add(article_id)
                    continue
            existing = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=f"article_{article_id}",
            )
            if existing:
                removed_ids.extend(await self._with_attachment_ids(existing))
                removed_article_ids.append(article_id)
        if removed_ids and not await self._delete_records(removed_ids):
            # Kept in the list, they are confirmed and deleted again next sync.
            current.update(removed_article_ids)
        elif removed_ids:
            self.logger.info(
                f"Zendesk: removed {len(removed_ids)} articles and attachments deleted or "
                "archived at source"
            )
        await self.records_sync_point.update_sync_point(
            ARTICLE_IDS_STATE_KEY,
            {"articleIds": sorted(current), "updatedAt": get_epoch_timestamp_in_ms()},
        )

    async def _delete_removed_ticket_group_folders(self) -> None:
        """Remove the folder of a group Zendesk deleted, or the filter dropped.

        Only after a complete ticket pass, which is what moves a deleted group's
        changed tickets under Unassigned.
        """
        previous = await self.records_sync_point.read_sync_point(TICKET_GROUPS_STATE_KEY)
        current = set(self._current_ticket_group_ids)
        # A filter change forces a full sync, which wipes the saved state above, so
        # the groups the filter now drops are named from the source as well.
        deselected = {
            f"group_{group_id}"
            for group_id in self._group_id_to_data
            if not self._is_group_allowed_by_filter(group_id)
        }
        if not self._is_group_allowed_by_filter(UNASSIGNED_GROUP_ID):
            deselected.add(UNASSIGNED_GROUP_ID)
        stale = sorted(
            (set(previous.get("groupIds") or []) | deselected | self._deleted_ticket_group_ids)
            - current
        )
        remaining = (
            await self._delete_empty_record_groups(stale, with_customer_groups=True)
            if stale else []
        )
        if remaining:
            # Zendesk does not touch a deleted group's tickets, so the export never
            # re-files them; re-read them here or the folder outlives its group.
            ticket_ids = await self._ticket_ids_in_groups(remaining)
            await self._keep_due_dates_for_reread(ticket_ids)
            await self._retry_pending_tickets(ticket_ids)
            remaining = await self._delete_empty_record_groups(
                remaining, with_customer_groups=True
            )
        await self.records_sync_point.update_sync_point(
            TICKET_GROUPS_STATE_KEY,
            {
                "groupIds": sorted(current | set(remaining)),
                "updatedAt": get_epoch_timestamp_in_ms(),
            },
        )

    async def _keep_due_dates_for_reread(self, ticket_ids: list[str]) -> None:
        """While the account's zone is unread, put the tickets the group cleanup is about to re-read on
        ``dueDatePendingIds`` first. The re-read saves each one under its new group with its stored due date; recorded
        only after it, a run stopped in between would leave a ticket no later run reads again (its group is gone, and
        it is unchanged). A ticket without a due date costs one read once the zone reads."""
        if not (entities.writes_values(Connectors.ZENDESK) and ticket_ids) or await self._account_zone_readable():
            return
        state = await self.records_sync_point.read_sync_point(SYNC_POINT_KEY)
        carried = {str(ticket_id) for ticket_id in state.get("dueDatePendingIds") or []}
        if set(ticket_ids) <= carried:
            return
        await self.records_sync_point.update_sync_point(
            SYNC_POINT_KEY,
            {**state, **self._due_date_state(carried | set(ticket_ids),
                                             beyond=bool(state.get("dueDatesBeyondRetry")))},
        )

    async def _ticket_ids_in_groups(self, external_group_ids: list[str]) -> list[str]:
        ticket_ids: list[str] = []
        for external_group_id in external_group_ids:
            async with self.data_store_provider.transaction() as tx_store:
                group = await tx_store.get_record_group_by_external_id(
                    connector_id=self.connector_id, external_id=external_group_id
                )
                after_key: str | None = None
                while group:
                    records = await tx_store.get_records_by_status(
                        org_id=self.data_entities_processor.org_id,
                        connector_id=self.connector_id,
                        status_filters=None,
                        limit=BATCH_PROCESSING_SIZE,
                        record_group_id=group.id,
                        after_key=after_key,
                    )
                    if not records or records[-1].id == after_key:
                        break
                    ticket_ids.extend(
                        r.external_record_id for r in records
                        if getattr(r.record_type, "value", r.record_type) == RecordType.TICKET.value
                    )
                    if len(records) < BATCH_PROCESSING_SIZE:
                        break
                    after_key = records[-1].id
        return ticket_ids

    async def _sync_reset_is_current(self, sync_point_key: str, reset_id: str) -> bool:
        state = await self.records_sync_point.read_sync_point(sync_point_key)
        return state.get("resetId") == reset_id

    async def _fetch_incremental_articles(
        self, start_time: int
    ) -> tuple[list[dict[str, Any]], bool, int]:
        """Walk the Help Center incremental export from ``start_time``.

        Not ``list_articles``: that pages by offset and Zendesk 400s past 10,000
        records, so a large Help Center could never finish a first sync.
        """
        articles: list[dict[str, Any]] = []
        articles_by_id: dict[str, dict[str, Any]] = {}
        max_end_time = start_time
        complete = True
        while True:
            response = await self._call_incremental(
                "incremental_articles", start_time=start_time
            )
            if response is None or not response.success:
                error = response.error if response else "retries exhausted"
                self.logger.warning(f"Zendesk incremental_articles failed: {error}")
                complete = False
                break
            if not response.data:
                self.logger.warning("Zendesk incremental_articles returned no payload")
                complete = False
                break
            payload = response.data
            if not isinstance(payload, dict) or not isinstance(payload.get("articles"), list):
                self.logger.warning("Zendesk incremental_articles omitted articles")
                complete = False
                break
            await self._cache_sideloads(payload)
            page_articles = self._extract_list(payload, "articles")
            for article in page_articles:
                article_id = article.get("id")
                if article_id is None:
                    continue
                key = str(article_id)
                previous = articles_by_id.get(key)
                article_updated = self._parse_datetime(article.get("updated_at")) or 0
                previous_updated = (
                    self._parse_datetime(previous.get("updated_at")) or 0
                    if previous
                    else -1
                )
                if article_updated >= previous_updated:
                    articles_by_id[key] = article
            end_time = payload.get("end_time")
            if end_time:
                max_end_time = max(max_end_time, int(end_time))
            if self._export_finished(payload):
                break
            next_start = self._next_export_start(
                start_time, end_time, page_has_items=bool(page_articles)
            )
            if next_start is None:
                self.logger.warning(
                    "Zendesk incremental_articles stopped advancing before its last page"
                )
                complete = False
                break
            start_time = next_start
        articles.extend(articles_by_id.values())
        return articles, complete, max_end_time

    @staticmethod
    def _export_finished(payload: dict[str, Any]) -> bool:
        """Whether a time-based export page is the last one.

        The Support exports say so with end_of_stream. The Help Center one carries no
        such field: a null next_page is its last page.
        """
        end_of_stream = payload.get("end_of_stream")
        if end_of_stream is None:
            return not payload.get("next_page")
        return bool(end_of_stream)

    def _next_export_start(
        self, start_time: int, end_time: Any, *, page_has_items: bool
    ) -> int | None:
        """Where a time-based export resumes, or None when it cannot go on.

        Normally the page's end_time. A page that ends on the second it started on
        holds a second's worth of items, and asking again returns the same page for
        ever, so the export steps one second on. Only a page that carried items may
        step: anything else is an export that is not moving.
        """
        if not end_time:
            return None
        end_time = int(end_time)
        if end_time > start_time:
            return end_time
        if end_time < start_time or not page_has_items:
            return None
        # shortcut: items of that second beyond the page are left until they next change;
        # the Help Center export has no cursor form to page within a second.
        next_start = start_time + 1
        # Zendesk rejects a start_time inside the last minute; the next sync resumes.
        if next_start > get_epoch_timestamp_in_ms() // 1000 - INCREMENTAL_SAFETY_LAG_SECONDS:
            return None
        self._skip("Help Center articles")
        return next_start

    async def _stores_help_center(self) -> bool:
        """Whether a category, section or article is stored. Then a 404 may be a Help Center this account
        can no longer read, so it counts as unread and nothing is removed for it."""
        groups = await self.data_entities_processor.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value, {"connectorId": self.connector_id},
            ["externalGroupId"], raise_on_error=True,
        )
        if any(str(g.get("externalGroupId")).startswith(("category_", "section_")) for g in groups):
            return True
        # An article whose section was not listed is stored without one (_article_to_record).
        return bool(await self.data_entities_processor.get_records_by_record_type(
            self.connector_id, RecordType.WEBPAGE
        ))

    async def _sync_help_center_sections(self) -> bool:
        """Publish the Help Center tree: category -> section -> subsection.

        Zendesk nests up to five section levels under a flat top-level category, and
        ``parent_external_group_id`` is what turns that into RecordGroup edges. Filed
        flat, a subsection's articles land under an invented group with no org and no
        edge to the App: present in the graph, unreachable in the UI.
        """
        datasource = await self._get_fresh_datasource()
        refused: list[int | None] = []
        categories, categories_complete = await self._fetch_paginated_list_checked(
            datasource.list_categories, "categories", refused=refused
        )
        if not categories_complete:
            if not categories and refused == [HttpStatusCode.NOT_FOUND.value] and not await self._stores_help_center():
                self.logger.info("Zendesk: this account has no Help Center")
                return False
            self._skip("Help Center")
            self.logger.warning(
                "Zendesk: category list truncated - sections would be filed under a "
                "parent that does not exist yet, so skipping this pass"
            )
            return False
        sections, sections_complete = await self._fetch_paginated_list_checked(
            datasource.list_sections, "sections"
        )
        if not sections_complete:
            self._skip("Help Center")
            self.logger.warning(
                "Zendesk: section list truncated - articles under the missing sections "
                "would be filed under an invented record group, so skipping this pass"
            )
            return False

        previous_groups = await self.records_sync_point.read_sync_point(
            HELP_CENTER_GROUPS_STATE_KEY
        )
        self._current_help_center_group_ids = [
            *(f"category_{category['id']}" for category in categories if category.get("id")),
            *(f"section_{section['id']}" for section in sections if section.get("id")),
        ]
        previous_ids = set(previous_groups.get("groupIds") or [])
        self._stale_help_center_group_ids = sorted(
            previous_ids - set(self._current_help_center_group_ids),
            key=lambda external_id: external_id.startswith("category_"),
        )

        record_groups: list[tuple[RecordGroup, list[Permission]]] = []
        for category_data in categories:
            category_id = category_data.get("id")
            if not category_id:
                continue
            self._category_id_to_data[str(category_id)] = category_data
            record_groups.append(self._category_record_group(category_data))
        section_map = {
            str(section.get("id")): section
            for section in sections
            if section.get("id")
        }
        for section_data in sorted(
            sections, key=lambda item: self._section_depth(item, section_map)
        ):
            section_id = section_data.get("id")
            if not section_id:
                continue
            self._section_id_to_data[str(section_id)] = section_data
            record_groups.append(self._section_record_group(section_data))

        if record_groups:
            await self._detach_moved_section_edges(record_groups)
            await self.data_entities_processor.on_new_record_groups(record_groups)
        self.logger.info(
            f"Zendesk: synced {len(categories)} Help Center categories and "
            f"{len(sections)} sections"
        )
        return True

    def _category_record_group(
        self, category_data: dict[str, Any]
    ) -> tuple[RecordGroup, list[Permission]]:
        category_id = category_data.get("id")
        return (
            RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=category_data.get("name") or f"Category {category_id}",
                external_group_id=f"category_{category_id}",
                connector_name=Connectors.ZENDESK,
                connector_id=self.connector_id,
                group_type=RecordGroupType.KB,
                description=category_data.get("description") or None,
                source_created_at=self._parse_datetime(category_data.get("created_at")),
                source_updated_at=self._parse_datetime(category_data.get("updated_at")),
                web_url=category_data.get("html_url"),
            ),
            self._kb_permissions(),
        )

    def _section_record_group(
        self, section_data: dict[str, Any]
    ) -> tuple[RecordGroup, list[Permission]]:
        section_id = section_data.get("id")
        # A subsection hangs off its parent section, a top-level one off its category.
        parent_section_id = section_data.get("parent_section_id")
        category_id = section_data.get("category_id")
        if parent_section_id:
            parent = f"section_{parent_section_id}"
        elif category_id:
            parent = f"category_{category_id}"
        else:
            parent = None
        return (
            RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=section_data.get("name") or f"Section {section_id}",
                external_group_id=f"section_{section_id}",
                parent_external_group_id=parent,
                connector_name=Connectors.ZENDESK,
                connector_id=self.connector_id,
                group_type=RecordGroupType.KB,
                description=section_data.get("description") or None,
                source_created_at=self._parse_datetime(section_data.get("created_at")),
                source_updated_at=self._parse_datetime(section_data.get("updated_at")),
                web_url=section_data.get("html_url"),
            ),
            self._kb_permissions(),
        )

    def _kb_permissions(self) -> list[Permission]:
        """Categories and sections carry no ACL of their own in Zendesk - visibility is
        derived from the articles inside them, and only public articles are synced."""
        return [Permission(
            type=PermissionType.READ,
            entity_type=EntityType.ORG,
            external_id=self.data_entities_processor.org_id,
        )]

    async def _resolve_missing_sections(self, articles: list[dict[str, Any]]) -> None:
        """Fetch any section an article references that the section list did not return.

        Zendesk does not document whether ``list_sections`` includes subsections, and
        on some tenants it does not. Without this, those articles are filed under a
        record group the processor invents - unnamed, org-less and with no edge to the
        App, so the article never appears in the UI.
        """
        wanted = {
            str(article["section_id"])
            for article in articles
            if article.get("section_id")
            and str(article["section_id"]) not in self._section_id_to_data
        }
        if not wanted:
            return
        self.logger.info(
            f"Zendesk: {len(wanted)} section(s) referenced by articles were missing from "
            "the section list - resolving them individually"
        )
        datasource = await self._get_fresh_datasource()
        resolved: list[tuple[RecordGroup, list[Permission]]] = []
        pending = list(wanted)
        while pending:
            section_id = pending.pop()
            if section_id in self._section_id_to_data:
                continue
            response = await self._call_api_with_retry(
                datasource.show_section,
                "zendesk/show_section",
                section_id=int(section_id),
            )
            if not response.success or not response.data:
                raise RuntimeError(
                    f"Could not resolve Zendesk section {section_id}: {response.error}"
                )
            section_data = self._extract_required_object(response.data, "section")
            if not section_data.get("id"):
                raise RuntimeError(
                    f"Zendesk returned no section object for section {section_id}"
                )
            self._section_id_to_data[section_id] = section_data
            external_group_id = f"section_{section_id}"
            if external_group_id not in self._current_help_center_group_ids:
                self._current_help_center_group_ids.append(external_group_id)
            resolved.append(self._section_record_group(section_data))
            # Walk up: an unlisted subsection's parent may be unlisted too.
            parent_section_id = section_data.get("parent_section_id")
            if parent_section_id and str(parent_section_id) not in self._section_id_to_data:
                pending.append(str(parent_section_id))
        if resolved:
            await self._detach_moved_section_edges(resolved)
            await self.data_entities_processor.on_new_record_groups(
                sorted(
                    resolved,
                    key=lambda item: self._section_depth(
                        self._section_id_to_data[
                            item[0].external_group_id.removeprefix("section_")
                        ],
                        self._section_id_to_data,
                    ),
                )
            )

    async def _detach_moved_section_edges(
        self, groups: list[tuple[RecordGroup, list[Permission]]]
    ) -> None:
        """Replace a section's old parent/app edge when its hierarchy changes."""
        async def detach(tx_store: TransactionStore) -> None:
            for group, _ in groups:
                existing = await tx_store.get_record_group_by_external_id(
                    connector_id=self.connector_id,
                    external_id=group.external_group_id,
                )
                if (
                    not existing
                    or existing.parent_external_group_id == group.parent_external_group_id
                ):
                    continue
                node_id = f"{CollectionNames.RECORD_GROUPS.value}/{existing.id}"
                edges = await tx_store.get_edges_from_node(
                    node_id, CollectionNames.BELONGS_TO.value
                )
                for edge in edges:
                    target = edge.get("_to") or ""
                    collection, _, target_id = target.partition("/")
                    if collection not in {
                        CollectionNames.RECORD_GROUPS.value,
                        CollectionNames.APPS.value,
                    } or not target_id:
                        continue
                    await tx_store.delete_edge(
                        existing.id,
                        CollectionNames.RECORD_GROUPS.value,
                        target_id,
                        collection,
                        CollectionNames.BELONGS_TO.value,
                    )

        await self.data_store_provider.execute_in_transaction(detach)

    @staticmethod
    def _section_depth(
        section_data: dict[str, Any], sections_by_id: dict[str, dict[str, Any]]
    ) -> int:
        depth = 0
        parent_id = section_data.get("parent_section_id")
        seen = {str(section_data.get("id"))}
        while parent_id and str(parent_id) in sections_by_id:
            parent_key = str(parent_id)
            if parent_key in seen:
                break
            seen.add(parent_key)
            depth += 1
            parent_id = sections_by_id[parent_key].get("parent_section_id")
        return depth

    def _is_article_in_scope(self, article_data: dict[str, Any]) -> bool:
        """Whether this article may be published to the whole tenant.

        user_segment_id is the article's entire ACL and segments are not synced, so one
        that becomes restricted must lose the org-wide grant it already has.
        """
        if (
            article_data.get("draft")
            or article_data.get("published") is False
            or str(article_data.get("status") or "").lower()
            in {"draft", "archived", "deleted", "unpublished"}
        ):
            return False
        if article_data.get("user_segment_id") is not None or article_data.get("user_segment_ids"):
            return False
        return self._is_allowed_by_date_filters(
            self._parse_datetime(article_data.get("created_at")),
            self._parse_datetime(article_data.get("updated_at")),
        )

    async def _resolve_removable_article_ids(self, articles: list[dict[str, Any]]) -> list[str]:
        """Record ids for articles that must not stay published."""
        record_ids: list[str] = []
        removable = [a for a in articles if a.get("id") and not self._is_article_in_scope(a)]
        if not removable:
            return record_ids
        for article_data in removable:
            existing = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=f"article_{article_data['id']}",
            )
            if existing:
                record_ids.extend(await self._with_attachment_ids(existing))
        return record_ids

    async def _article_to_record(
        self,
        article_data: dict[str, Any],
        *,
        include_unchanged: bool = False,
    ) -> tuple[Record, list[Permission]] | None:
        article_id = article_data.get("id")
        if not article_id:
            return None

        if not self._is_article_in_scope(article_data):
            return None

        created_at = self._parse_datetime(article_data.get("created_at"))
        updated_at = self._parse_datetime(article_data.get("updated_at"))

        existing_record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id,
            external_record_id=f"article_{article_id}",
        )
        unchanged = bool(
            existing_record
            and existing_record.source_updated_at == updated_at
            and not self._rebuild_article_edges
        )
        if unchanged and not include_unchanged:
            return None

        record_id = existing_record.id if existing_record else str(uuid4())
        if existing_record is None:
            version = 0
        else:
            version = existing_record.version + (0 if unchanged else 1)
        # Guarded like _ticket_to_record: an unknown section would be auto-created
        # by the processor with no org and no App edge, hiding the article.
        section_id = article_data.get("section_id")
        known_section = section_id is not None and str(section_id) in self._section_id_to_data
        external_group_id = f"section_{section_id}" if known_section else None
        if section_id and not known_section:
            self.logger.warning(
                "Zendesk: article %s references unknown section %s - filing it "
                "without a record group rather than inventing one", article_id, section_id,
            )
        record = WebpageRecord(
            id=record_id,
            org_id=self.data_entities_processor.org_id,
            record_name=article_data.get("title") or f"Zendesk article {article_id}",
            record_type=RecordType.WEBPAGE,
            external_record_id=f"article_{article_id}",
            external_revision_id=self._content_revision(
                article_data.get("body") or "", ARTICLE_CONTENT_MODEL
            ),
            external_record_group_id=external_group_id,
            record_group_type=RecordGroupType.KB if external_group_id else None,
            version=version,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.ZENDESK,
            connector_id=self.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            weburl=article_data.get("html_url") or article_data.get("url"),
            created_at=get_epoch_timestamp_in_ms(),
            updated_at=get_epoch_timestamp_in_ms(),
            source_created_at=created_at,
            source_updated_at=updated_at,
            preview_renderable=False,
        )
        self._apply_indexing_filter(record, IndexingFilterKey.KNOWLEDGE_BASE)
        if unchanged:
            record.indexing_status = existing_record.indexing_status
        # Restricted articles were filtered out above, so ORG is the right grant.
        return record, self._article_permissions()

    def _article_permissions(self) -> list[Permission]:
        return [
            Permission(
                type=PermissionType.READ,
                entity_type=EntityType.ORG,
                external_id=self.data_entities_processor.org_id,
            )
        ]

    async def stream_record(
        self,
        record: Record,
        user_id: str | None = None,
        convertTo: str | None = None,
    ) -> StreamingResponse:
        # After a restart the first download can arrive before any sync loaded these.
        if self.indexing_filters is None:
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service,
                "zendesk",
                self.connector_id,
                self.logger,
            )
        # A linked ticket that has not synced yet: nothing was checked against the filters.
        if getattr(record, "is_placeholder", False) is True:
            raise not_found_at_source(self.display_name)
        try:
            if record.record_type == RecordType.FILE:
                # Attachment bytes are not a BlocksContainer.
                return create_stream_record_response(
                    await self._process_file_for_streaming(record),
                    filename=record.record_name,
                    mime_type=record.mime_type or MimeTypes.UNKNOWN.value,
                    fallback_filename=record.external_record_id,
                )

            if record.record_type == RecordType.TICKET:
                content = await self._process_ticket_blockgroups_for_streaming(record)
            elif record.record_type == RecordType.WEBPAGE:
                content = await self._process_article_blockgroups_for_streaming(record)
            else:
                raise ValueError(f"Unsupported Zendesk record type: {record.record_type}")
        except ZendeskAuthError as e:
            # 409 reconnect, never 401: the frontend treats a 401 as its own session ending.
            raise map_source_status(
                HttpStatusCode.UNAUTHORIZED.value, connector=self.display_name
            ) from e
        return StreamingResponse(iter([content]), media_type=MimeTypes.BLOCKS.value)

    async def _fetch_public_comments(self, ticket_id: str) -> list[dict[str, Any]]:
        """A ticket's public comments, oldest first.

        public=False is an internal agent note. This ticket grants the requester READ,
        so indexing one would hand it to the customer.
        """
        datasource = await self._get_fresh_datasource()
        comments, complete = await self._fetch_paginated_list_checked(
            datasource.list_comments,
            "comments",
            ticket_id=int(ticket_id),
            sort_order="asc",
            include="users",
        )
        if not complete:
            raise RuntimeError(
                f"Failed to read every comment for Zendesk ticket {ticket_id}"
            )
        return [comment for comment in comments if comment.get("public") is True]

    async def _sync_ticket_attachments(
        self,
        ticket_record: Record,
        permissions: list[Permission],
        *,
        comments: list[dict[str, Any]] | None = None,
    ) -> None:
        """Publish the ticket's comment attachments as records during the sync.

        Zendesk hangs attachments off comments rather than the ticket, and the
        incremental export cannot sideload them, so this costs one call per changed
        ticket. Jira gets the same records for free from ``fields.attachment``.
        """
        if comments is None:
            comments = await self._fetch_public_comments(ticket_record.external_record_id)
        existing_children = await self.data_entities_processor.get_records_by_parent(
            self.connector_id,
            ticket_record.external_record_id,
            record_type=RecordType.FILE.value,
        )
        current_ids: set[str] = set()
        for comment in comments:
            children = await self._build_attachment_child_records(
                comment, ticket_record, permissions, refresh_permissions=True
            )
            current_ids.update(child.child_id for child in children)
        stale_ids = [child.id for child in existing_children if child.id not in current_ids]
        if stale_ids and not await self._delete_records(stale_ids):
            # Raised to the caller, which sets the ticket aside for a retry by id.
            raise RuntimeError("Zendesk: removed attachments of a ticket could not be deleted")

    async def _process_ticket_blockgroups_for_streaming(self, record: Record) -> bytes:
        comments = await self._fetch_public_comments(record.external_record_id)
        permissions: list[Permission] = []
        if any(comment.get("attachments") for comment in comments):
            permissions = await self._fetch_ticket_permissions(record.external_record_id)
        block_groups: list[BlockGroup] = []
        # A reply quotes the images of the comments before it.
        attachments = [item for comment in comments for item in comment.get("attachments") or []]
        for index, comment in enumerate(comments):
            body = comment.get("html_body") or comment.get("body") or ""
            if "<" in body and ">" in body:
                body = await html_to_markdown_async(await self._inline_images_as_base64(body, attachments))
            children_records = await self._build_attachment_child_records(
                comment, record, permissions, publish_records=False
            )
            author = self._user_data(comment.get("author_id"))
            author_id = comment.get("author_id")
            author_name = (
                "Zendesk"
                if str(author_id) == "-1"
                else self._name_end_users_see(author) or author_id or "Unknown"
            )
            is_description = index == 0
            block_groups.append(BlockGroup(
                id=str(uuid4()),
                index=index,
                parent_index=None if is_description else 0,
                name="Description" if is_description else f"Comment by {author_name}",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.CONTENT if is_description else GroupSubType.COMMENT,
                description="Ticket description" if is_description else "Ticket comment",
                source_group_id=str(comment.get("id") or f"{record.external_record_id}_{index}"),
                data=body,
                format=DataFormat.MARKDOWN,
                weburl=record.weburl,
                requires_processing=True,
                children_records=children_records or None,
            ))
        if not block_groups:
            block_groups.append(BlockGroup(
                id=str(uuid4()),
                index=0,
                name=record.record_name,
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.CONTENT,
                source_group_id=f"{record.external_record_id}_description",
                data=f"# {record.record_name}",
                format=DataFormat.MARKDOWN,
                weburl=record.weburl,
                requires_processing=True,
            ))
        self._populate_block_group_children(block_groups)
        return BlocksContainer(blocks=[], block_groups=block_groups).model_dump_json(indent=2).encode("utf-8")

    async def _process_article_blockgroups_for_streaming(self, record: Record) -> bytes:
        datasource = await self._get_fresh_datasource()
        article_id = record.external_record_id.replace("article_", "")
        response = await self._call_api_with_retry(
            datasource.show_article,
            "zendesk/show_article",
            article_id=int(article_id),
        )
        if not response.success or not response.data:
            raise Exception(f"Failed to fetch Zendesk article {article_id}")
        article = self._extract_required_object(response.data, "article")
        if not article or str(article.get("id")) != str(article_id):
            raise Exception(f"Zendesk returned no article {article_id}")
        if not self._is_article_in_scope(article):
            raise not_found_at_source(self.display_name)
        body = article.get("body") or ""
        attachments = await self._article_attachments(article_id)
        body_md = await html_to_markdown_async(await self._inline_images_as_base64(body, attachments)) if body else ""
        children_records = await self._build_article_attachment_child_records(
            article_id,
            record,
            self._article_permissions(),
            publish_records=False,
            attachments=attachments,
        )
        block_groups: list[BlockGroup] = [BlockGroup(
            id=str(uuid4()),
            index=0,
            name=article.get("title") or record.record_name,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description="Article body",
            source_group_id=str(article_id),
            data=body_md,
            format=DataFormat.MARKDOWN,
            weburl=record.weburl,
            requires_processing=True,
            children_records=children_records or None,
        )]

        # Comments hang off the body the way ticket comments hang off the description.
        # An article comment has no ACL of its own: it is readable by whoever can read
        # the article, and only org-wide-public articles are synced.
        comments, comments_complete = await self._fetch_paginated_list_checked(
            datasource.list_article_comments,
            "comments",
            article_id=int(article_id),
            sort_order="asc",
        )
        if not comments_complete:
            # Streaming the body alone would present the article as if it had no comments.
            raise RuntimeError(
                f"Failed to read every comment for Zendesk article {article_id}"
            )
        for index, comment in enumerate(comments, start=1):
            comment_body = comment.get("body") or ""
            if "<" in comment_body and ">" in comment_body:
                comment_body = await html_to_markdown_async(
                    await self._inline_images_as_base64(comment_body, attachments)
                )
            author = self._user_data(comment.get("author_id"))
            author_id = comment.get("author_id")
            author_name = (
                "Zendesk"
                if str(author_id) == "-1"
                else self._name_end_users_see(author) or author_id or "Unknown"
            )
            block_groups.append(BlockGroup(
                id=str(uuid4()),
                index=index,
                parent_index=0,
                name=f"Comment by {author_name}",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.COMMENT,
                description="Article comment",
                source_group_id=str(comment.get("id") or f"{article_id}_comment_{index}"),
                data=comment_body,
                format=DataFormat.MARKDOWN,
                weburl=comment.get("html_url") or record.weburl,
                requires_processing=True,
            ))

        self._populate_block_group_children(block_groups)
        return BlocksContainer(blocks=[], block_groups=block_groups).model_dump_json(indent=2).encode("utf-8")

    async def _inline_images_as_base64(self, html: str, attachments: list[dict[str, Any]]) -> str:
        """``attachments``: what Zendesk lists on the article or ticket being read. Only those are fetched with the
        connector's credential, by the address Zendesk gave: whoever wrote the text chose the one in it, and could name
        an image they may not open."""
        if not html or "<img" not in html.lower():
            return html
        datasource = await self._get_fresh_datasource()
        listed = {
            key: str(item["content_url"])
            for item in attachments if item.get("content_url")
            for key in (self._attachment_key(str(item["content_url"])), str(item.get("id"))) if key
        }
        resolved: dict[str, str] = {}
        for match in IMG_SRC_PATTERN.finditer(html):
            url = match.group(2)
            if url in resolved or url.startswith("data:"):
                continue
            # Same host rule as a download: tenant host gets the token, the shared CDN
            # gets a bare client. Skipping the CDN would drop the image entirely, since
            # an embedded image is deliberately not given a FileRecord.
            if not self._is_safe_zendesk_asset_url(url):
                continue
            data_uri = await self._fetch_image_as_data_uri(datasource, url, listed.get(self._attachment_key(url) or ""))
            if data_uri:
                resolved[url] = data_uri
        if not resolved:
            return html
        return IMG_SRC_PATTERN.sub(
            lambda m: f"{m.group(1)}{resolved.get(m.group(2), m.group(2))}{m.group(3)}",
            html,
        )

    @staticmethod
    def _attachment_key(url: str) -> str | None:
        match = ATTACHMENT_PATH_PATTERN.search(urlparse(url).path)
        return match.group(1) if match else None

    async def _fetch_image_as_data_uri(
        self, datasource: ZendeskDataSource, url: str, listed_url: str | None
    ) -> str | None:
        safe_url = redact_attachment_url(url)
        try:
            status, raw, mime = await self._fetch_asset(datasource, url, listed_url)
            if status >= HTTP_ERROR_STATUS:
                self.logger.warning(f"Zendesk inline image {safe_url} returned {status}")
                return None
            if len(raw) > MAX_INLINE_IMAGE_BYTES:
                self.logger.warning(f"Skipping oversized Zendesk inline image ({len(raw)} bytes): {safe_url}")
                return None
            if not mime.startswith("image/"):
                return None
            return f"data:{mime};base64,{base64.b64encode(raw).decode('utf-8')}"
        except Exception as e:
            self.logger.warning(
                f"Could not inline Zendesk image {safe_url}: {redact_attachment_url(str(e))}"
            )
            return None

    async def _build_attachment_child_records(
        self,
        comment: dict[str, Any],
        parent_record: Record,
        permissions: list[Permission],
        *,
        refresh_permissions: bool = False,
        publish_records: bool = True,
    ) -> list[ChildRecord]:
        # An attachment has no ACL of its own — it inherits its comment's.
        if comment.get("public") is not True:
            return []
        return await self._emit_attachment_records(
            comment.get("attachments") or [],
            parent_record,
            f"ticket_{parent_record.external_record_id}_comment_{comment.get('id')}",
            permissions,
            rebuild_edges=self._rebuild_ticket_edges,
            refresh_permissions=refresh_permissions,
            publish_records=publish_records,
        )

    async def _article_attachments(self, article_id: str) -> list[dict[str, Any]]:
        datasource = await self._get_fresh_datasource()
        attachments, complete = await self._fetch_paginated_list_checked(
            datasource.list_article_attachments,
            "article_attachments",
            article_id=int(article_id),
        )
        if not complete:
            raise RuntimeError(
                f"Failed to read every attachment for Zendesk article {article_id}"
            )
        return attachments

    async def _build_article_attachment_child_records(
        self,
        article_id: str,
        parent_record: Record,
        permissions: list[Permission],
        *,
        refresh_permissions: bool = False,
        publish_records: bool = True,
        attachments: list[dict[str, Any]] | None = None,
    ) -> list[ChildRecord]:
        """FileRecords for an article's non-inline attachments.

        Inline ones are already embedded in the body as base64 by
        ``_inline_images_as_base64``; emitting them again would index them twice.
        """
        return await self._emit_attachment_records(
            attachments if attachments is not None else await self._article_attachments(article_id),
            parent_record,
            parent_record.external_record_id,
            permissions,
            rebuild_edges=self._rebuild_article_edges,
            refresh_permissions=refresh_permissions,
            publish_records=publish_records,
        )

    async def _emit_attachment_records(
        self,
        attachments: list[dict[str, Any]],
        parent_record: Record,
        external_id_prefix: str,
        permissions: list[Permission],
        *,
        rebuild_edges: bool,
        refresh_permissions: bool = False,
        publish_records: bool = True,
    ) -> list[ChildRecord]:
        """Publish FileRecords for a parent's attachments and return their child links.

        One attachment has one home: an image referenced from the content is embedded
        there as base64, everything else becomes a record. Never both.

        ``permissions`` are the parent's own grants. The record group only carries the
        group grants; the requester and shared-org grants live on the parent record, so
        without them an end user can read a ticket but not its attachments.
        ``refresh_permissions`` replaces the grants of attachments that already exist —
        only the sync path, which knows the parent's current grants, asks for it.
        """
        child_records: list[ChildRecord] = []
        records_with_permissions: list[tuple[Record, list[Permission]]] = []
        existing_records: list[Record] = []
        for attachment in attachments:
            attachment_id = attachment.get("id")
            content_url = attachment.get("content_url")
            if not attachment_id or not content_url:
                continue
            if self._is_embedded_image(attachment):
                continue
            # Redaction swaps the file for a placeholder with no downloadable content.
            if attachment.get("file_name") == REDACTED_ATTACHMENT_NAME:
                continue
            # _resolve_attachment_url splits on the suffix, so it has to stay last.
            external_id = f"{external_id_prefix}_attachment_{attachment_id}"
            existing_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=external_id,
            )
            # A download only links records the sync made; one it can't link yet would
            # be a child id that never exists.
            if existing_record is None and not publish_records:
                continue
            record_id = existing_record.id if existing_record else str(uuid4())
            version = 0 if existing_record is None else existing_record.version
            file_name = attachment.get("file_name") or attachment.get("mapped_content_url") or f"attachment_{attachment_id}"
            file_record = FileRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=file_name,
                record_type=RecordType.FILE,
                external_record_id=external_id,
                # Attachments never change, but the processor rewrites a stored record only
                # when this changes: without it a move updates the edges and leaves the
                # record's own group id stale, and the vector payload keeps both groups.
                external_revision_id=f"{attachment_id}:{parent_record.external_record_group_id}",
                parent_external_record_id=parent_record.external_record_id,
                # Omitted, the processor writes PARENT_CHILD instead of ATTACHMENT.
                parent_record_type=parent_record.record_type,
                external_record_group_id=parent_record.external_record_group_id,
                record_group_type=parent_record.record_group_type,
                inherit_permissions=parent_record.inherit_permissions,
                version=version,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.ZENDESK,
                connector_id=self.connector_id,
                mime_type=self._attachment_mime_type(attachment),
                # Parent page, not content_url: that URL is a bearer capability and
                # weburl is readable from metadata. Re-fetched per download instead.
                weburl=parent_record.weburl,
                is_file=True,
                extension=self._extension(file_name),
                size_in_bytes=attachment.get("size"),
                source_created_at=parent_record.source_created_at,
                source_updated_at=parent_record.source_updated_at,
            )
            self._apply_indexing_filter(file_record, IndexingFilterKey.ATTACHMENTS)
            # Attachments lost their edges to the same wipe, so a rebuild pass has to
            # resend the existing ones too, not just the new ones.
            # An attachment takes its parent's group, so a ticket moved to another
            # group has to drag its existing attachments along.
            moved = (
                existing_record is not None
                and existing_record.external_record_group_id
                != file_record.external_record_group_id
            )
            if existing_record is not None and refresh_permissions:
                # Replaced in the upsert that re-links it: added, its former readers would keep it (a rebuild need
                # not be a full sync).
                file_record.rewrite_permissions = True
                existing_records.append(file_record)
            if existing_record is None or rebuild_edges or moved:
                records_with_permissions.append((file_record, permissions))
            child_records.append(ChildRecord(
                child_type=ChildType.RECORD,
                child_id=record_id,
                child_name=file_name,
            ))
        if records_with_permissions and publish_records:
            await self.data_entities_processor.on_new_records(records_with_permissions)
        # on_new_records only adds edges, so a grant the parent lost would linger.
        for file_record in existing_records:
            await self.data_entities_processor.on_updated_record_permissions(
                file_record, permissions
            )
        return child_records

    async def _process_file_for_streaming(self, record: Record) -> AsyncGenerator[bytes, None]:
        """Open the download before returning, so a source error becomes a real status."""
        attachment_id = (record.external_record_id or "").rsplit("_attachment_", 1)[-1]
        if not attachment_id.isdigit():
            raise ValueError(
                f"Unrecognised Zendesk attachment record id: {record.external_record_id}"
            )
        if not await self._is_attachment_currently_public(record):
            raise not_found_at_source(self.display_name)
        content_url = await self._resolve_attachment_url(record)
        if not content_url:
            raise ValueError("Zendesk attachment missing content URL")
        if not self._is_safe_zendesk_asset_url(content_url):
            raise ValueError(
                f"Refusing to fetch Zendesk attachment from untrusted host: {urlparse(content_url).hostname}"
            )

        datasource = await self._get_fresh_datasource()
        # Same host rule as _fetch_asset; httpx drops the header on a cross-host redirect.
        headers = dict(datasource.http.headers) if self._is_tenant_api_url(content_url) else None
        client = guarded_async_client(
            follow_redirects=True, timeout=CDN_FETCH_TIMEOUT_SECONDS, headers=headers
        )
        try:
            response = await client.send(client.build_request("GET", content_url), stream=True)
        except BaseException:
            await client.aclose()
            raise
        if response.status_code >= HTTP_ERROR_STATUS:
            await response.aclose()
            await client.aclose()
            raise map_source_status(response.status_code, connector=self.display_name)

        async def chunks() -> AsyncGenerator[bytes, None]:
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        return chunks()

    async def _is_attachment_currently_public(self, record: Record) -> bool:
        """Re-check the parent visibility before serving bytes cached as a record."""
        external_id = record.external_record_id or ""
        attachment_id = external_id.rsplit("_attachment_", 1)[-1]
        if not attachment_id.isdigit():
            return False
        datasource = await self._get_fresh_datasource()
        if external_id.startswith("article_"):
            article_id = external_id.removeprefix("article_").split("_attachment_", 1)[0]
            response = await self._call_api_with_retry(
                datasource.show_article,
                "zendesk/show_article_for_attachment",
                article_id=int(article_id),
            )
            article = (
                self._extract_required_object(response.data, "article")
                if response.success and response.data
                else {}
            )
            if not article or not self._is_article_in_scope(article):
                return False
            attachments, complete = await self._fetch_paginated_list_checked(
                datasource.list_article_attachments,
                "article_attachments",
                article_id=int(article_id),
            )
            return complete and any(str(item.get("id")) == attachment_id for item in attachments)

        ticket_id = external_id.split("_attachment_", 1)[0]
        # Ticket attachment IDs are prefixed with the comment identity.
        match = re.search(r"ticket_(\d+)_comment_(\d+)$", ticket_id)
        if not match:
            return False
        comments = await self._fetch_public_comments(match.group(1))
        return any(
            str(comment.get("id")) == match.group(2)
            and any(str(item.get("id")) == attachment_id for item in comment.get("attachments") or [])
            for comment in comments
        )

    async def _fetch_asset(
        self, datasource: ZendeskDataSource, url: str, listed_url: str | None
    ) -> tuple[int, bytes, str]:
        """Fetch a Zendesk asset, sending the token only to this tenant's own host and for a listed attachment.

        The shared CDN is reachable by other tenants, so it gets a client that never
        held the credential — ``HTTPClient`` merges its own headers back in, so passing
        an empty dict cannot withhold it.
        """
        if listed_url and self._is_tenant_api_url(url) and self._is_tenant_api_url(listed_url):
            response = await datasource.http.execute(HTTPRequest(url=listed_url, method="GET"))
            return response.status, response.bytes(), response.content_type
        async with guarded_async_client(
            follow_redirects=True, timeout=CDN_FETCH_TIMEOUT_SECONDS
        ) as cdn_client:
            cdn_response = await cdn_client.get(url)
        mime = (cdn_response.headers.get("content-type") or "").split(";")[0].strip()
        return cdn_response.status_code, cdn_response.content, mime

    async def _resolve_attachment_url(self, record: Record) -> str | None:
        """Ask Zendesk for the attachment's current content_url.

        Fetched per download so the capability never sits in the graph beside
        metadata that is readable more widely than the file itself.
        """
        external_id = record.external_record_id or ""
        attachment_id = external_id.rsplit("_attachment_", 1)[-1]
        if not attachment_id.isdigit():
            raise ValueError(
                f"Unrecognised Zendesk attachment record id: {record.external_record_id}"
            )
        datasource = await self._get_fresh_datasource()
        # Article attachments have their own path; /attachments/{id} 404s for those ids.
        is_article_attachment = external_id.startswith("article_")
        if is_article_attachment:
            response = await self._call_api_with_retry(
                datasource.show_article_attachment,
                "zendesk/show_article_attachment",
                attachment_id=int(attachment_id),
            )
        else:
            response = await self._call_api_with_retry(
                datasource.show_attachment,
                "zendesk/show_attachment",
                attachment_id=int(attachment_id),
            )
        if not response.success or not response.data:
            raise Exception(
                f"Failed to resolve Zendesk attachment {attachment_id}: {response.error}"
            )
        key = "article_attachment" if is_article_attachment else "attachment"
        attachment = self._extract_required_object(response.data, key)
        if not attachment or not attachment.get("content_url"):
            raise ValueError(
                f"Zendesk returned no content URL for attachment {attachment_id}"
            )
        return attachment.get("content_url")

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None,
    ) -> FilterOptionsResponse:
        options: list[FilterOption] = []
        if filter_key == SyncFilterKey.GROUP_IDS.value:
            datasource = await self._get_fresh_datasource()
            groups, complete = await self._fetch_paginated_list_checked(
                datasource.list_groups,
                "groups",
                exclude_deleted=True,
            )
            if not complete:
                return FilterOptionsResponse(
                    success=False,
                    options=[],
                    page=page,
                    limit=limit,
                    has_more=False,
                    message="Could not load Zendesk groups. Try again shortly.",
                )
            for group in groups:
                group_id = group.get("id")
                group_name = group.get("name", "")
                if not group_id or not group_name:
                    continue
                if search and search.lower() not in group_name.lower():
                    continue
                options.append(FilterOption(id=str(group_id), label=group_name))
            # Tickets with no group are filed under Unassigned; offering it lets an "in"
            # filter keep them, which no list of real groups can.
            unassigned = "Unassigned (tickets with no group)"
            if not search or search.lower() in unassigned.lower():
                options.append(FilterOption(id=UNASSIGNED_GROUP_ID, label=unassigned))

        start_idx = (page - 1) * limit
        end_idx = start_idx + limit
        return FilterOptionsResponse(
            success=True,
            options=options[start_idx:end_idx],
            page=page,
            limit=limit,
            has_more=len(options) > end_idx,
        )

    async def run_incremental_sync(self) -> None:
        await self.run_sync()

    async def test_connection_and_access(self) -> bool:
        """Raises ConnectorInitError so the user sees why, not a generic failure."""
        host = f"{self._subdomain()}.zendesk.com"
        try:
            response = await self._call_api(self._show_current_token)
        except (ZendeskAuthError, AddressNotAllowedError) as e:
            raise ConnectorInitError(str(e)) from e
        except httpx.HTTPStatusError as e:
            raise ConnectorInitError(
                f"Zendesk at {host} is unavailable (HTTP {e.response.status_code}). Try again later."
            ) from e
        except httpx.HTTPError as e:
            raise ConnectorInitError(
                f"Could not reach {host}. Check the subdomain is correct."
            ) from e

        if response.status_code == HttpStatusCode.NOT_FOUND.value:
            raise ConnectorInitError(
                f"No Zendesk account found at {host}. Check the subdomain is correct."
            )
        if response.status_code == HttpStatusCode.FORBIDDEN.value:
            # Zendesk refuses token introspection itself without "read" and names the
            # missing scope in the body.
            raise ConnectorInitError(
                f"{self._zendesk_error_description(response.error)} "
                "Re-authorize the connector and approve read access."
            )
        if not response.success:
            self.logger.error(f"Zendesk connection test failed: {response.error}")
            message = f"Zendesk connection test failed (HTTP {response.status_code}): {response.error}"
            raise ConnectorInitError(message) from ApiCallError(message, status_code=response.status_code)

        granted = set((response.data or {}).get("token", {}).get("scopes") or [])
        missing = [scope for scope in REQUIRED_OAUTH_SCOPES if scope not in granted]
        if missing:
            raise ConnectorInitError(
                f"The Zendesk token is missing the required scope(s): {', '.join(missing)}. "
                f"Granted: {', '.join(sorted(granted)) or 'none'}. "
                "Re-authorize the connector and approve read access."
            )
        return True

    @staticmethod
    def _zendesk_error_description(body: str | None) -> str:
        try:
            parsed = json.loads(body or "")
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("description"):
            return f"Zendesk: {str(parsed['description']).rstrip('.')}."
        return "Zendesk denied access with this token."

    async def get_signed_url(self, record: Record) -> str | None:
        # Zendesk's content_url is a bearer link, so downloads are proxied by stream_record.
        return None

    async def handle_webhook_notification(self, notification: dict) -> None:
        pass

    async def reindex_records(self, record_results: list[Record]) -> None:
        # Index events only: on_new_records would re-run permission handling.
        if not record_results:
            return
        await self.data_entities_processor.reindex_existing_records(record_results)

    async def cleanup(self) -> None:
        if self.external_client:
            internal_client = self.external_client.get_client()
            if internal_client and hasattr(internal_client, "close"):
                await internal_client.close()

    async def _call_api(self, api_method: Any, **kwargs: Any) -> Any:
        """Re-raise a retryable status as the exception ``call_with_retry`` acts on.

        The data source folds HTTP errors into a ``ZendeskResponse`` instead of
        raising, so a 429 would otherwise never be retried. The response headers ride
        along on the synthesised exception because ``call_with_retry`` reads
        ``Retry-After`` off it — the incremental exports allow 10 requests a minute,
        far longer than the 0.5s/1.0s fallback backoff.
        """
        response = await api_method(**kwargs)
        if response.status_code == HttpStatusCode.UNAUTHORIZED.value:
            # Raised rather than returned: callers treat a failed response as a short
            # page and carry on, which would end the sync as "completed".
            if not await self._refresh_after_unauthorized():
                raise ZendeskAuthError(AUTH_FAILED_MESSAGE)
            response = await api_method(**kwargs)
            if response.status_code == HttpStatusCode.UNAUTHORIZED.value:
                raise ZendeskAuthError(AUTH_FAILED_MESSAGE)
        status = response.status_code
        # No status at all is a request that never got an answer (reset, timeout).
        if not response.success and (status is None or status in RETRYABLE_STATUS_CODES):
            request = httpx.Request("GET", getattr(api_method, "__name__", "zendesk"))
            raise httpx.HTTPStatusError(
                f"Zendesk HTTP {status}: {response.error}",
                request=request,
                response=httpx.Response(
                    status or TRANSPORT_ERROR_STATUS, request=request, headers=response.headers or {}
                ),
            )
        return response

    async def _call_api_with_retry(self, api_method: Any, label: str, **kwargs: Any) -> Any:
        """Apply the list call retry path to a single-record Zendesk request."""
        return await call_with_retry(
            partial(self._call_api, api_method, **kwargs),
            logger=self.logger,
            label=label,
        )

    async def _refresh_after_unauthorized(self) -> bool:
        """Get a working access token after a 401, refreshing only if nobody else has.

        The token is swapped into the live client rather than rebuilding it, so the
        bound data-source method the caller retries picks it up.
        """
        client = self.external_client.get_client() if self.external_client else None
        if client is None or not hasattr(client, "set_access_token"):
            return False
        token_at_entry = client.access_token
        async with self._token_refresh_lock:
            if client.access_token != token_at_entry:
                return True
            try:
                config = await self.config_service.get_config(
                    f"/services/connectors/{self.connector_id}/config", use_cache=False
                )
                credentials = (config or {}).get("credentials") or {}
                stored_token = credentials.get("access_token")
                if stored_token and stored_token != token_at_entry:
                    client.set_access_token(stored_token)
                    return True
                refresh_token = credentials.get("refresh_token")
                if not refresh_token:
                    self.logger.warning("Zendesk: 401 and no refresh token stored")
                    return False
                refresh_service = startup_service.get_token_refresh_service()
                if not refresh_service:
                    self.logger.error("Zendesk: token refresh service unavailable after a 401")
                    return False
                token = await refresh_service.refresh_now(
                    self.connector_id, self.connector_name.value, refresh_token
                )
            except SecretUnavailable:
                raise
            except Exception as e:
                log_refresh_failure(self.logger, EVENT_CHECK_FAILED, e)
                return False
            if not token or not token.access_token:
                return False
            client.set_access_token(token.access_token)
            self.logger.info("Zendesk: refreshed the access token after a 401")
            return True

    async def _show_current_token(self) -> ZendeskResponse:
        datasource = await self._get_fresh_datasource()
        response = await datasource.http.execute(
            HTTPRequest(url=f"{self.base_url}/oauth/tokens/current.json", method="GET")
        )
        ok = response.status < HTTP_ERROR_STATUS
        return ZendeskResponse(
            success=ok,
            data=response.json() if ok else None,
            error=None if ok else response.text()[:300],
            status_code=response.status,
            headers=response.headers,
        )

    async def _call_page(self, api_method: Any, page: int, **kwargs: Any) -> Any:
        return await self._call_api(api_method, page=page, per_page=PAGE_SIZE, **kwargs)

    async def _call_cursor_page(self, api_method: Any, after: str | None, **kwargs: Any) -> Any:
        return await self._call_api(
            api_method, page_size=PAGE_SIZE, page_after=after, **kwargs
        )

    async def _call_incremental(self, method_name: str, **kwargs: Any) -> Any:
        """Incremental exports are capped at 10 req/min, so 429s are routine here.

        Resolved per page, not per stage: at that rate a large export outlives the
        ~30 minute OAuth token. Returns None once retries are exhausted, which the
        caller must treat as a truncated export.
        """
        datasource = await self._get_fresh_datasource()
        try:
            return await call_with_retry(
                partial(self._call_api, getattr(datasource, method_name), **kwargs),
                logger=self.logger,
                label=f"zendesk/{method_name}",
            )
        except httpx.HTTPStatusError as e:
            error_class.log_skipped_part(self.logger, e, f"Zendesk {method_name} gave up after retries: {e}")
            return None

    async def _fetch_paginated_list(self, api_method: Any, key: str, **kwargs: Any) -> list[dict[str, Any]]:
        items, _ = await self._fetch_paginated_list_checked(api_method, key, **kwargs)
        return items

    async def _fetch_paginated_list_checked(
        self, api_method: Any, key: str, *, offset_only: bool = False,
        refused: list[int | None] | None = None, **kwargs: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        """Walk an endpoint to the end, reporting whether it got there.

        Cursor pagination (``page[size]``/``page[after]``) has no ceiling; offset
        pagination 400s past 10,000 records, which would cap a large tenant. Zendesk
        ignores the cursor params on endpoints that do not support them and answers
        offset-style — the missing ``meta`` block identifies that, so the walk carries
        on by page number instead of stopping short.

        Callers that rebuild state from the full result — group membership above all —
        must not treat a truncated list as authoritative, hence the second value.
        ``refused`` is given the status of a page Zendesk refused.
        """
        label = getattr(api_method, "__name__", key)
        results: list[dict[str, Any]] = []
        after: str | None = None
        page = 1
        # offset_only: the datasource method takes no page[size]/page[after] at all.
        by_cursor = not offset_only
        seen_ids: set[str] = set()
        seen_offset_pages: set[tuple[str, ...]] = set()
        while True:
            if page > MAX_OFFSET_PAGES:
                self.logger.warning(
                    "Zendesk %s passed %s pages without reaching the end", label, MAX_OFFSET_PAGES
                )
                return results, False
            where = f"cursor {after}" if by_cursor else f"page {page}"
            call = (
                partial(self._call_cursor_page, api_method, after, **kwargs)
                if by_cursor
                else partial(self._call_page, api_method, page, **kwargs)
            )
            try:
                response = await call_with_retry(
                    call, logger=self.logger, label=f"zendesk/{label} {where}"
                )
            except httpx.HTTPStatusError as e:
                log_skipped_part(self.logger, e, f"Zendesk {label} {where} gave up: {e}")
                return results, False
            if not response.success:
                self.logger.warning(f"Zendesk {label} {where} failed: {response.error}")
                if refused is not None:
                    refused.append(response.status_code)
                return results, False
            if not response.data:
                self.logger.warning(
                    "Zendesk %s %s returned no usable payload", label, where
                )
                return results, False
            if isinstance(response.data, dict):
                value = response.data.get(key)
                # A lone object passed here would read as a complete list of one, and the walk's caller retires
                # whatever it no longer lists.
                if not isinstance(value, list):
                    self.logger.warning(
                        "Zendesk %s %s omitted the expected %s list",
                        label,
                        where,
                        key,
                    )
                    return results, False
            elif not isinstance(response.data, list):
                self.logger.warning(
                    "Zendesk %s %s returned an unexpected payload type", label, where
                )
                return results, False
            # Sideloads ride in the same payload; dropped, authors render as raw ids.
            await self._cache_sideloads(response.data)
            items = self._extract_list(response.data, key)
            raw_items = response.data.get(key) if isinstance(response.data, dict) else response.data
            if isinstance(raw_items, list) and len(items) != len(raw_items):
                # Dropped, an entry that is not an object would read as one the source no longer lists.
                self.logger.warning("Zendesk %s %s held an entry that is not an object", label, where)
                return results, False
            if not items:
                more = response.data.get("meta") if isinstance(response.data, dict) else None
                if by_cursor and isinstance(more, dict) and more.get("has_more"):
                    self.logger.warning("Zendesk %s %s was empty but said more pages follow", label, where)
                    return results, False
                break
            item_ids = tuple(
                str(item.get("id")) for item in items if item.get("id") is not None
            )
            if not by_cursor and item_ids:
                if item_ids in seen_offset_pages:
                    self.logger.warning(
                        "Zendesk %s repeated offset page %s before the end", label, page
                    )
                    return results, False
                seen_offset_pages.add(item_ids)
            for item in items:
                item_id = item.get("id")
                if item_id is not None:
                    normalized_id = str(item_id)
                    if normalized_id in seen_ids:
                        continue
                    seen_ids.add(normalized_id)
                results.append(item)

            meta = response.data.get("meta") if isinstance(response.data, dict) else None
            if by_cursor and not isinstance(meta, dict):
                # The endpoint ignored the cursor params and served page 1 offset-style;
                # that page is already collected, so just continue by number.
                by_cursor = False
            if by_cursor:
                if not meta.get("has_more"):
                    break
                next_after = meta.get("after_cursor")
                # More pages remain but the cursor cannot reach them: the list is short,
                # and a repeated cursor would otherwise loop forever.
                if not next_after or next_after == after:
                    self.logger.warning(
                        f"Zendesk {label} stopped advancing before the last page ({where})"
                    )
                    return results, False
                after = next_after
            else:
                if isinstance(response.data, dict) and "next_page" in response.data:
                    # Authoritative: an endpoint may cap per_page below PAGE_SIZE, so a
                    # short page alone does not mean the last one.
                    if response.data.get("next_page") is None:
                        break
                elif len(items) < PAGE_SIZE:
                    break
                page += 1
        return results, True

    def _extract_list(self, payload: Any, key: str) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                return [value]
        return []

    def _extract_object(self, payload: Any, key: str) -> dict[str, Any]:
        if isinstance(payload, dict):
            value = payload.get(key)
            if isinstance(value, dict):
                return value
            return payload
        return {}

    def _extract_required_object(self, payload: Any, key: str) -> dict[str, Any]:
        """Return only the named API object; malformed 200s are not empty records."""
        if isinstance(payload, dict) and isinstance(payload.get(key), dict):
            return payload[key]
        return {}

    async def _cache_sideloads(self, payload: dict[str, Any]) -> None:
        end_users: list[tuple[str, str]] = []
        for user in self._extract_list(payload, "users"):
            if user.get("id") is not None:
                key = str(user["id"])
                self._sideloaded_users[key] = user
                self._sideloaded_users.move_to_end(key)
                if (user.get("role") == "end-user" and user.get("email") and user.get("active") is not False
                        and not user.get("suspended")):
                    end_users.append((user["email"], key))
        while len(self._sideloaded_users) > SIDELOADED_USER_CACHE_SIZE:
            self._sideloaded_users.popitem(last=False)
        # End users are never listed (STAFF_ROLES), yet a ticket grants them by address and id. Each one a page
        # names goes through the address check before its grants are written, so an address that passed to another
        # account (Zendesk keeps a deleted user's tickets: active is "false if the user has been deleted",
        # https://developer.zendesk.com/api-reference/ticketing/users/users/) loses the earlier account's grants.
        # A deleted or suspended user is granted nothing, so it is left out and never takes an address back.
        # shortcut: the check's saved state grows with every end user a page names; on a desk with millions of
        # end users its buckets grow large. Upgrade by keeping that state in a table.
        # Without a licence no grant is written (``_ticket_to_record``), so a failed read must not stop the content.
        if (end_users and self.connector_name not in NOT_SOURCE_ACCOUNTS
                and not await self._copies_no_source_access()
                and not await self.source_accounts.before_grants(end_users)):
            raise RuntimeError("The stored users could not be read; this page's grants are not written this run")
        for group in self._extract_list(payload, "groups"):
            if group.get("id") is not None and not group.get("deleted"):
                self._group_id_to_data[str(group["id"])] = group
        self._cache_value_sideloads(payload)

    def _cache_value_sideloads(self, payload: dict[str, Any]) -> None:
        """The names and metric sets a page sideloads, kept by id. Merged rather than replaced: other calls (a
        ticket's comments) sideload too, between a ticket page and its tickets."""
        if not isinstance(payload, dict):
            return
        for key, names in self._sideloaded_names.items():
            for item in self._extract_list({key: payload.get(key)}, key):
                name = str(item.get("name") or "").strip()
                if item.get("id") is not None and name:
                    names[str(item["id"])] = name
                    names.move_to_end(str(item["id"]))
            while len(names) > SIDELOADED_NAME_CACHE_SIZE:
                names.popitem(last=False)
        metric_sets = self._extract_list({"metric_sets": payload.get("metric_sets")}, "metric_sets")
        # Asked of one ticket, a sideload may come as one object.
        single = payload.get("metric_set")
        if isinstance(single, dict):
            metric_sets = [*metric_sets, single]
        for metric_set in metric_sets:
            if metric_set.get("ticket_id") is not None:
                self._sideloaded_metric_sets[str(metric_set["ticket_id"])] = metric_set
                self._sideloaded_metric_sets.move_to_end(str(metric_set["ticket_id"]))
        while len(self._sideloaded_metric_sets) > SIDELOADED_NAME_CACHE_SIZE:
            self._sideloaded_metric_sets.popitem(last=False)

    async def _get_start_time(
        self, sync_point_key: str = SYNC_POINT_KEY, *, ignore_checkpoint: bool = False
    ) -> int:
        sync_point = (
            {} if ignore_checkpoint
            else await self.records_sync_point.read_sync_point(sync_point_key)
        )
        start_time = sync_point.get("lastEndTime") or DEFAULT_INCREMENTAL_START_TIME
        modified_filter = self.sync_filters.get(SyncFilterKey.MODIFIED) if self.sync_filters else None
        if modified_filter:
            value = modified_filter.get_value(default=None)
            if isinstance(value, tuple) and value[0]:
                start_time = max(int(start_time), int(value[0] / 1000))
        return int(start_time)

    def _is_group_allowed_by_filter(self, group_id: str) -> bool:
        if not self.sync_filters:
            return True
        group_filter = self.sync_filters.get(SyncFilterKey.GROUP_IDS)
        if not group_filter:
            return True
        selected_group_ids = group_filter.get_value(default=[])
        if not selected_group_ids:
            return True
        filter_set = {str(gid) for gid in selected_group_ids}
        operator = group_filter.get_operator()
        operator_value = operator.value if hasattr(operator, "value") else str(operator)
        return group_id not in filter_set if operator_value == "not_in" else group_id in filter_set

    def _apply_indexing_filter(self, record: Record, key: IndexingFilterKey) -> None:
        """Mark a record as not-to-be-indexed when its content type is switched off.

        Turning a type off must not stop it syncing: the record, its edges and its
        permissions still belong in the graph, and dropping it would strand whatever
        already pointed at it. AUTO_INDEX_OFF is what suppresses the indexing event
        (``data_source_entities_processor.py:1136``), and a later reindex can override.
        """
        if self.indexing_filters and not self.indexing_filters.is_enabled(key):
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

    def _is_allowed_by_date_filters(
        self,
        created_at: int | None,
        updated_at: int | None,
    ) -> bool:
        if not self.sync_filters:
            return True

        created_filter = self.sync_filters.get(SyncFilterKey.CREATED)
        if created_filter:
            created_range = created_filter.get_value(default=None)
            if (
                isinstance(created_range, tuple)
                and not self._timestamp_in_range(created_at, created_range)
            ):
                return False

        modified_filter = self.sync_filters.get(SyncFilterKey.MODIFIED)
        if modified_filter:
            modified_range = modified_filter.get_value(default=None)
            if (
                isinstance(modified_range, tuple)
                and not self._timestamp_in_range(updated_at, modified_range)
            ):
                return False

        return True

    def _timestamp_in_range(
        self,
        timestamp: int | None,
        date_range: tuple[int | None, int | None],
    ) -> bool:
        if timestamp is None:
            return True
        start, end = date_range
        if start is not None and timestamp < start:
            return False
        return not (end is not None and timestamp > end)

    def _parse_datetime(self, value: Any) -> int | None:
        if not value:
            return None
        if isinstance(value, (int, float)):
            return int(value * 1000) if value < 10_000_000_000 else int(value)
        if isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                # Zendesk's API speaks UTC; a naive value must not take the host's zone.
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except ValueError:
                return None
        return None

    def _ticket_web_url(self, ticket_id: Any) -> str | None:
        subdomain = self._subdomain()
        return f"https://{subdomain}.zendesk.com/agent/tickets/{ticket_id}" if subdomain else None

    def _agent_group_url(self, group_id: str) -> str | None:
        subdomain = self._subdomain()
        return f"https://{subdomain}.zendesk.com/admin/people/team/groups/{group_id}" if subdomain else None

    def _subdomain(self) -> str | None:
        if not self.external_client:
            return None
        try:
            return self.external_client.get_subdomain()
        except Exception:
            return None

    def _is_tenant_api_url(self, url: str) -> bool:
        """True only for this connector's own Zendesk host — any ``*.zendesk.com``
        would otherwise receive this tenant's API token."""
        subdomain = self._subdomain()
        if not subdomain:
            return False
        parsed = urlparse(url)
        return (
            parsed.scheme == "https"
            and (parsed.hostname or "").lower() == f"{subdomain.lower()}.zendesk.com"
        )

    def _is_safe_zendesk_asset_url(self, url: str) -> bool:
        if self._is_tenant_api_url(url):
            return True
        parsed = urlparse(url)
        # Shared pre-signed CDN: safe to fetch from, never to authenticate to.
        return parsed.scheme == "https" and (parsed.hostname or "").lower().endswith(
            (".zdusercontent.com", ".zendeskusercontent.com")
        )

    @staticmethod
    def _is_embedded_image(attachment: dict[str, Any]) -> bool:
        """Whether this attachment already lives in the body as a base64 data URI.

        Zendesk marks an attachment referenced from the content ``inline``, and
        ``_inline_images_as_base64`` embeds the image ones. A record for those would
        index the same bytes twice. An inline non-image — a linked PDF — is not
        embedded by anything, so it still needs its own record.
        """
        return bool(attachment.get("inline")) and ZendeskConnector._attachment_mime_type(
            attachment
        ).startswith("image/")

    @staticmethod
    def _content_revision(*parts: Any) -> str:
        # The title is not hashed: a rename updates the record without re-indexing it.
        return hashlib.sha256(
            json.dumps(parts, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    def _ticket_content_revision(
        self, ticket_data: dict[str, Any], comments: list[dict[str, Any]]
    ) -> str:
        if not comments:
            # The streamed body falls back to the subject, so it is the content here.
            return self._content_revision(ticket_data.get("subject") or "")
        return self._content_revision([
            (
                comment.get("id"),
                comment.get("html_body") or comment.get("body") or "",
                [attachment.get("id") for attachment in comment.get("attachments") or []],
                # The first comment is headed "Description", which names nobody.
                *(self._heading_alias(comment.get("author_id")) if index else ()),
            )
            for index, comment in enumerate(comments)
        ])

    def _heading_alias(self, author_id: object) -> tuple[str, ...]:
        """The alias a comment heading shows in place of its author's name, when it shows one.

        Indexing stores the heading, so a heading that changed must change the revision, or the
        stored one keeps naming the agent. Only an alias is hashed: hashing every author's name
        would re-index every ticket once.
        """
        if str(author_id) == "-1":
            return ()
        author = self._user_data(author_id)
        shown = self._name_end_users_see(author)
        return (shown,) if shown and shown != author.get("name") else ()

    @staticmethod
    def _attachment_mime_type(attachment: dict[str, Any]) -> str:
        """Zendesk reports application/unknown for files uploaded without a type."""
        content_type = attachment.get("content_type")
        if content_type and content_type not in UNRELIABLE_MIME_TYPES:
            return content_type
        guessed, _ = mimetypes.guess_type(attachment.get("file_name") or "", strict=False)
        return guessed or content_type or MimeTypes.UNKNOWN.value

    def _extension(self, file_name: str) -> str | None:
        if "." not in file_name:
            return None
        return file_name.rsplit(".", 1)[-1].lower()

    def _populate_block_group_children(self, block_groups: list[BlockGroup]) -> None:
        children_by_parent: dict[int, list[int]] = defaultdict(list)
        for block_group in block_groups:
            if block_group.parent_index is not None:
                children_by_parent[block_group.parent_index].append(block_group.index)
        for block_group in block_groups:
            child_indices = children_by_parent.get(block_group.index)
            if child_indices:
                block_group.children = BlockGroupChildren.from_indices(block_group_indices=sorted(child_indices))

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor: DataSourceEntitiesProcessor,
        **kwargs: object,
    ) -> "BaseConnector":
        """Factory method to create ZendeskConnector instance"""
        return ZendeskConnector(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
