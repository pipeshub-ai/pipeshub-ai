"""
Confluence Data Center Connector

Scaffold copied from Confluence Cloud; implementation will target Confluence Data Center.

Authentication: API token (personal access token or HTTP basic with API token).
"""

import asyncio
import re
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from logging import Logger
from typing import Any, Literal, Optional
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AccessRule,
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO, IconPaths
from app.connectors.core.registry.auth_builder import AuthBuilder, AuthType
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
    FilterCollection,
    FilterField,
    FilterOperator,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.sources.atlassian.core.apps import ConfluenceDataCenterApp
from app.connectors.sources.atlassian.core.confluence_access import (
    _is_folder,
    apply_page_access_to_dependents,
    group_key,
    listing_modified_after,
    ChildrenUnreadable,
    read_all_pages,
    read_page,
    repeats,
    unresolved_principal_permission,
    user_key,
    v1_next_start,
)
from app.connectors.sources.atlassian.core.confluence_access import (
    content_id as listed_item_id,
)
from app.connectors.sources.atlassian.core.confluence_access import (
    principal_id as listed_principal_id,
)
from app.connectors.sources.atlassian.core.confluence_dc_removal import (
    ConfluenceDataCenterRemovalMixin,
    ContentListing,
    FailedItem,
    item_last_modified_when,
    item_revision_marker,
    stored_map,
)
from app.connectors.sources.atlassian.core.confluence_html import prepare_streaming_html
from app.connectors.sources.atlassian.core.confluence_sync import (
    save_synced_records,
    synced,
)
from app.connectors.sources.atlassian.core.people import confluence_people
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.models.entities import (
    AppUser,
    AppUserGroup,
    CommentRecord,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    WebpageRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.confluence.confluence import (
    ConfluenceClient as ExternalConfluenceClient,
)
from app.sources.client.http.http_retry import call_with_retry
from app.sources.external.confluence.confluence import ConfluenceDataSource
from app.utils.api_call import ApiCallError
from app.utils.streaming import create_stream_record_response

# How far back each incremental sync re-reads before its checkpoint. CQL reads dates
# in the site's time zone, not UTC; the admin's date filters are used as set.
TIME_OFFSET_HOURS = 24

# Expand parameters for fetching pages and blogposts with required metadata
# Includes: ancestors, history, space, attachments, and comments
CONTENT_EXPAND_PARAMS = (
    "ancestors,"
    "history.lastUpdated,"
    "space,"
    "children.attachment,"
    "children.attachment.history.lastUpdated,"
    "children.attachment.version,"
    "childTypes.comment"
)

# Single-item v1 GET /content/{id} expand (streaming + reindex)
CONTENT_V1_SINGLE_EXPAND = (
    "body.export_view,version,history,space,ancestors"
)

# ------------------------------------------------------------------------------
# API Compatibility Mode
# ------------------------------------------------------------------------------
# Set to True to use Data Center v1 APIs (name-based group members, v1 space permissions).
# Set to False to use Cloud v2 APIs (ID-based group members, v2 space permissions).
# This allows testing the connector with Cloud instances before deploying to DC.
#
# When USE_DATA_CENTER_APIS = False:
#   - Space permissions: GET /wiki/api/v2/spaces/{id}/permissions (cursor-paginated)
#   - Group members: GET /wiki/rest/api/group/{id}/membersByGroupId
#   - User ID field: accountId (Cloud)
#
# When USE_DATA_CENTER_APIS = True:
#   - Space permissions: GET /wiki/rest/api/space/{key}/permissions (no pagination)
#   - Group members: GET /wiki/rest/api/group/{name}/member (offset-paginated)
#   - User ID field: userKey (DC), with accountId fallback for Cloud compatibility
# ------------------------------------------------------------------------------
USE_DATA_CENTER_APIS = True
CONTENT_V1_COMMENT_EXPAND = (
    "body.storage,body.export_view,version,history.lastUpdated,extensions.inlineProperties"
)
CONTENT_V1_ATTACHMENT_EXPAND = "version,history,metadata,extensions"

# Constant for pseudo-user group prefix
PSEUDO_USER_GROUP_PREFIX = "[Pseudo-User]"

# The super group: "access all spaces" and "access all pages, including pages with view restrictions"; its
# "permissions can't be edited" (https://confluence.atlassian.com/doc/global-permissions-overview-138709.html).
SUPER_GROUP = "confluence-administrators"
# The groups that hold "Can use" by default (https://confluence.atlassian.com/doc/confluence-groups-139478.html).
CAN_USE_GROUPS = ("confluence-users", SUPER_GROUP)

# GET /rest/api/admin/users/list/active is in the published REST docs from 9.3.0 (absent from 9.0.0-9.2.1 and the
# 8.x docs) to 11.1.0, the newest published; a newer release is asked too, and a refusal links nobody.
ACTIVE_USER_LIST_SINCE = (9, 3)
# GET /rest/api/permissions, which lists who holds "Can use", is in the published docs from 9.2.5 (absent from 9.2.4).
CAN_USE_LIST_SINCE = (9, 2, 5)


@ConnectorBuilder("Confluence Data Center")\
    .in_group("Atlassian")\
    .with_description("Sync pages, spaces, and users from Confluence Data Center")\
    .with_categories(["Knowledge Management", "Collaboration"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_auth([
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            AuthField(
                name="baseUrl",
                display_name="Base URL",
                placeholder="https://confluence.yourcompany.com",
                description="The base URL of your Confluence Data Center instance",
                field_type="URL",
                required=True,
                max_length=2000,
                is_secret=False,
            ),
            AuthField(
                name="apiToken",
                display_name="Personal Access Token",
                placeholder="your-personal-access-token",
                description="Confluence Data Center personal access token (PAT)",
                field_type="PASSWORD",
                required=True,
                max_length=2000,
                is_secret=True,
            ),
        ]),
        AuthBuilder.type(AuthType.BASIC_AUTH).fields([
            AuthField(
                name="baseUrl",
                display_name="Base URL",
                placeholder="https://confluence.yourcompany.com",
                description="The base URL of your Confluence Data Center instance",
                field_type="URL",
                required=True,
                max_length=2000,
                is_secret=False,
            ),
            AuthField(
                name="username",
                display_name="Username",
                placeholder="your-username",
                description="Confluence username for basic authentication",
                field_type="TEXT",
                required=True,
                max_length=500,
                is_secret=False,
            ),
            AuthField(
                name="password",
                display_name="Password",
                placeholder="your-password",
                description="Confluence password for basic authentication",
                field_type="PASSWORD",
                required=True,
                max_length=2000,
                is_secret=True,
            ),
        ])
    ])\
    .with_info(
        "Important: In order for users to get access to Confluence data, each user needs to make their email visible in their Confluence account settings. Users can do this by going to their Confluence profile settings and switching email visibility to Public."
        + "\n\n"
        + CONNECTOR_EMAIL_IDENTITY_INFO
    )\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.CONFLUENCE.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Personal access tokens (Confluence Server / Data Center)",
            "https://confluence.atlassian.com/doc/using-personal-access-tokens-1007111435.html",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/confluence/confluence',
            'pipeshub'
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
        .add_filter_field(FilterField(
            name="space_keys",
            display_name="Space Name",
            description="Filter pages and blogposts by space name",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC
        ))
        .add_filter_field(FilterField(
            name="page_ids",
            display_name="Page Name",
            description="Filter specific pages by their name.",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC
        ))
        .add_filter_field(FilterField(
            name="blogpost_ids",
            display_name="Blogpost Name",
            description="Filter specific blogposts by their name.",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter pages and blogposts by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter pages and blogposts by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        # Indexing filters - Pages
        .add_filter_field(FilterField(
            name="pages",
            display_name="Index Pages",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of pages",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="page_attachments",
            display_name="Index Page Attachments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of page attachments",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="page_comments",
            display_name="Index Page Comments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of page comments",
            default_value=True
        ))
        # Indexing filters - Blogposts
        .add_filter_field(FilterField(
            name="blogposts",
            display_name="Index Blogposts",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of blogposts",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="blogpost_attachments",
            display_name="Index Blogpost Attachments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of blogpost attachments",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="blogpost_comments",
            display_name="Index Blogpost Comments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of blogpost comments",
            default_value=True
        ))
        .with_admin_access_required(True, personal_connector_type="Confluence Data Center Personal")
    )\
    .build_decorator()
class ConfluenceDataCenterConnector(ConfluenceDataCenterRemovalMixin, BaseConnector):
    """
    Confluence Data Center Connector

    Syncs spaces, users, pages, and blogposts using Confluence REST **v1** only.
    Folders are not synced — DC CQL does not support ``type=folder`` (Cloud-only).

    Authentication: Personal Access Token (Bearer) or HTTP Basic (username/password).
    OAuth is not supported.
    """

    user_link_steps = ("_sync_users", "_sync_user_groups")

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
        """Initialize the Confluence Data Center connector."""
        super().__init__(
            ConfluenceDataCenterApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        # Client instances
        self.external_client: Optional[ExternalConfluenceClient] = None
        self.data_source: Optional[ConfluenceDataSource] = None
        self.connector_id: str = connector_id
        # This run's user listing, for the authenticator's link; None until _sync_users builds one.
        self._user_listing: SourceUserListing | None = None

        # Initialize sync points for incremental sync
        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider,
            )

        self.pages_sync_point = _create_sync_point(SyncDataPointType.RECORDS)
        self._space_listing_complete = False
        # The source id of the account the connector signs in with, once read this run.
        self._authenticated_source_user_id: Optional[str] = None
        # Set when a sync carried on past a part of Confluence it could not read (full_sync_coverage).
        self._sync_read_incomplete = False
        # Spaces this sync wrote to the graph; one whose permissions couldn't be read is listed but not saved.
        self._saved_space_ids: set[str] = set()
        # Items the by-id syncs of the current space listing failed to save; counted in failedPages.
        self._id_sync_failed_items: list[FailedItem] = []
        self.audit_log_sync_point = _create_sync_point(SyncDataPointType.RECORDS)

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # Cache for server version (fetched once during first space sync)
        self._server_version: Optional[tuple[int, ...]] = None
        self._server_version_unreadable = False   # _server_version is the assumed fallback, not the server's

    async def init(self) -> bool:
        """Initialize the Confluence Data Center connector with credentials and client.

        Base URL origin and usage
        -------------------------
        The user supplies the Confluence instance root URL (``baseUrl``) in the
        connector's CONFIGURE form, e.g. ``https://confluence.example.com``.

        ``ExternalConfluenceClient.build_from_services`` stores it as ``self.base_url``
        without modification for DC auth types (PAT and BASIC_AUTH) — i.e. plain host,
        no ``/wiki/api/v2`` suffix. (For Cloud Basic-with-email the same builder does
        append ``/wiki/api/v2``; this connector exposes only DC-shaped auth fields.)

        All endpoint paths are resolved through
        ``ConfluenceDataSource._v1_rest_api_base()``, which handles all three URL
        shapes (DC plain host, Cloud ``/wiki``, Cloud ``/wiki/api/v2``) and produces
        the correct ``/rest/api`` base. No v2 endpoints are called from this
        connector when ``USE_DATA_CENTER_APIS`` is True.
        """
        try:
            self.logger.info("🔧 Initializing Confluence Data Center connector...")

            # Build client from services (handles config loading, base URL, API token internally)
            self.external_client = await ExternalConfluenceClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id
            )

            # Initialize data source
            self.data_source = ConfluenceDataSource(self.external_client)

            self.logger.info("✅ Confluence Data Center connector initialized successfully")
            return True

        except Exception as e:
            self.logger.error(f"❌ Failed to initialize Confluence Data Center connector: {e}", exc_info=True)
            return False

    async def _get_fresh_datasource(self) -> ConfluenceDataSource:
        """
        Return a ConfluenceDataSource backed by the configured client.

        This connector supports API token auth only; credentials are fixed at init time.
        """
        if not self.external_client:
            raise connector_not_ready(self.display_name)

        return ConfluenceDataSource(self.external_client)

    async def test_connection_and_access(self) -> bool:
        """Test connection and access to Confluence API."""
        try:
            if not self.external_client:
                self.logger.error("External client not initialized")
                return False

            # Test by fetching spaces with a limit of 1 (v1 REST)
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_spaces_v1(limit=1)

            if not response or response.status != HttpStatusCode.SUCCESS.value:
                status = response.status if response else None
                raise ApiCallError(f"listing spaces returned {status or 'no response'}", status_code=status)

            self.logger.info("✅ Confluence connector connection test passed")
            return True

        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error(f"Connection test failed: {e}", exc_info=True)
            return False

    async def _register_authenticated_identity(self) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        if not self.data_source:
            return
        email, source_user_id = "", None
        self._authenticated_source_user_id = None
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_current_user_v1()
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                return
            data = response.json() or {}
            source_user_id = data.get("userKey") or data.get("key")
            email = (data.get("email") or "").strip()
            if not email and data.get("username"):
                # Data Center usually omits email on /user/current; the profile call carries it
                detail = await datasource.get_user_v1(username=data["username"])
                if detail and detail.status == HttpStatusCode.SUCCESS.value:
                    email = ((detail.json() or {}).get("email") or "").strip()
        except Exception as e:
            self.logger.debug("Could not read the authenticated Confluence account: %s", e)
            return
        # Confluence has just let this account in ("Can use" is what lets a user log in).
        self._authenticated_source_user_id = source_user_id
        await self.register_authenticated_source_user(
            email or None, source_user_id,
            listing=self._user_listing,
        )

    async def run_sync(self) -> None:
        """
        Run full synchronization of Confluence Data Center data.

        Sync order:
        1. Users and Groups (global, includes group memberships)
        2. Spaces
            - Permissions
        3. Pages (per space)
            - Permissions
            - Attachments
            - Comments (inline, footer)
        4. Blogposts (per space)
            - Permissions
            - Attachments
            - Comments (inline, footer)
        """
        self._sync_read_incomplete = False
        try:
            org_id = self.data_entities_processor.org_id
            self.logger.info(f"🚀 Starting Confluence Data Center sync for org: {org_id}")

            # Ensure client is initialized
            if not self.external_client or not self.data_source:
                raise Exception("Confluence client not initialized. Call init() first.")

            # Reset so a value left by an earlier run never counts as this run's listing.
            self._user_listing = None
            await self.drop_authenticator_link_if_listed()

            # Load sync and indexing filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "confluencedatacenter", self.connector_id, self.logger
            )

            # Step 1: Sync users
            async with self.removing_listed_authenticator_link_on_failure():
                await self._sync_users()
            await self._register_authenticated_identity()

            # Step 2: Sync groups and memberships
            await self._sync_user_groups()

            # Step 3: Sync spaces
            spaces = await self._sync_spaces()
            await self._remove_spaces_out_of_scope(spaces)

            # Step 4: Sync pages and blogposts per space, then remove what left the source
            await self._sync_spaces_content(spaces)

            # Step 5: Sync permission changes from audit log
            # This catches permission changes that don't update content's lastModified
            await self._sync_permission_changes_from_audit_log()

            # Step 6: Backfill placeholder ancestors that out-of-scope sync filters left
            # unreconciled (metadata + permissions only; they remain non-indexed stubs).
            await self._sweep_placeholder_records(org_id)

            self.logger.info("✅ Confluence sync completed successfully")

        except Exception as e:
            self.logger.error(f"❌ Error during Confluence sync: {e}", exc_info=True)
            raise

    # Bound the per-level source fanout; Confluence is rate-limited.
    _PLACEHOLDER_SWEEP_CONCURRENCY = 5
    # Runaway backstop only — `visited` already guarantees termination.
    _PLACEHOLDER_SWEEP_SAFETY_MAX = 10000

    async def _sweep_placeholder_records(self, org_id: str) -> None:
        """Backfill ancestors that sync filters left as placeholder stubs.

        A page only carries its own restrictions; those on an ancestor stay on the
        ancestor. When the ancestor was filtered out, its stub is RESTRICTED with no
        grants and hides everything under it, so each stub is fetched from source
        (metadata + permissions, still ``is_placeholder`` so it is never indexed),
        walking up parent by parent until a real record or the space root.
        Keyed by external id and idempotent: an interrupted sweep finishes next sync.
        """
        visited: set[str] = set()
        frontier: list[Record] = []
        for stub in await self.data_entities_processor.get_placeholder_records(self.connector_id):
            if stub.external_record_id not in visited:
                visited.add(stub.external_record_id)
                frontier.append(stub)

        total = 0
        while frontier:
            self.logger.info(f"Placeholder sweep: backfilling {len(frontier)} ancestor stub(s)")
            results = await self._fetch_ancestor_level(org_id, frontier)

            backfills: list[tuple[Record, list[Permission]]] = []
            for stub, result in zip(frontier, results):
                if result:
                    record, permissions = result
                else:
                    # Re-submit the stub so its BELONGS_TO / PARENT_CHILD edges, which a
                    # full sync deletes, come back; access stays fail-closed.
                    record, permissions = stub, []
                record.is_placeholder = True
                backfills.append((record, permissions))

            # Also writes the next level's parent stubs via _handle_parent_record.
            await self.data_entities_processor.on_new_records(backfills)

            next_frontier: list[Record] = []
            for record, _ in backfills:
                parent_ext_id = record.parent_external_record_id
                if not parent_ext_id or not record.parent_record_type or parent_ext_id in visited:
                    continue
                visited.add(parent_ext_id)
                parent_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, parent_ext_id
                )
                if parent_record is not None and parent_record.is_placeholder:
                    next_frontier.append(parent_record)

            total += len(frontier)
            if total > self._PLACEHOLDER_SWEEP_SAFETY_MAX:
                self.logger.error(
                    f"Placeholder sweep exceeded safety bound ({self._PLACEHOLDER_SWEEP_SAFETY_MAX}); aborting"
                )
                break
            frontier = next_frontier

    async def _fetch_ancestor_level(
        self, org_id: str, frontier: list[Record]
    ) -> list[tuple[Record, list[Permission]] | None]:
        """Fetch one frontier level from source, aligned with ``frontier``; None when gone.

        Placeholders carry no external_revision_id, so ``_check_and_fetch_updated_record``
        always treats them as changed.
        """
        semaphore = asyncio.Semaphore(self._PLACEHOLDER_SWEEP_CONCURRENCY)

        async def fetch_one(stub: Record) -> tuple[Record, list[Permission]] | None:
            # DC has no folder API, and a FILE stub would otherwise go to the attachment fetch.
            if _is_folder(stub):
                return None
            async with semaphore:
                try:
                    return await self._check_and_fetch_updated_record(org_id, stub)
                except Exception as e:
                    self.logger.warning(
                        f"Placeholder sweep: failed to fetch {stub.external_record_id} "
                        f"({stub.record_type}): {e}"
                    )
                    return None

        return await asyncio.gather(*[fetch_one(stub) for stub in frontier])

    async def _sync_users(self) -> None:
        """
        Sync users from Confluence using offset-based pagination.

        DC (USE_DATA_CENTER_APIS = True):  GET /rest/api/admin/users/list/active
        Cloud (USE_DATA_CENTER_APIS = False): GET /rest/api/search/user?cql=type=user

        Filters out users without email addresses.
        """
        try:
            self.logger.info("Starting user synchronization...")

            active_list = False
            can_use: Optional[set[str]] = None  # source ids that hold "Can use", where the release lists them
            if USE_DATA_CENTER_APIS:
                if self._server_version_unreadable:
                    self._server_version = None   # a version a past run could not read is asked for again
                    self._server_version_unreadable = False
                server_version = await self._get_server_version()
                if self._server_version_unreadable:
                    self.logger.error(
                        "The Confluence Data Center version could not be read, so it is unknown whether the server "
                        "can tell active users from disabled ones; no user is linked this run"
                    )
                    # A run that linked nobody for a transient reason must not unlink everyone.
                    self._sync_read_incomplete = True
                    return
                # /rest/api/user/list returns "Disabled users" too, and its Person entries carry no documented status
                # (https://developer.atlassian.com/server/confluence/rest/v1110/api-group-user/). Data Center allows
                # duplicate emails, so a linked disabled account would read as its address changing hands and take
                # the active account's grants. The active list "will exclude users that are: anonymous, deactivated,
                # externally deleted, shadowed, unlicensed"
                # (https://developer.atlassian.com/server/confluence/rest/v1110/api-group-admin-users/).
                # shortcut: the list "relies on search index and might not be accurate when site reindex is in
                # progress": a sync during a reindex can still link a just-disabled account, or withdraw an active
                # one it misses, until the next sync after the reindex.
                active_list = server_version[:2] >= ACTIVE_USER_LIST_SINCE
                if not active_list and server_version[:3] >= CAN_USE_LIST_SINCE:
                    # From 9.2.5, GET /rest/api/permissions "Returns list of permissions granted to users and
                    # groups"; "Can use" is the `application use` pair ("Supported targetType and operationKey
                    # pairs: * application use", https://developer.atlassian.com/server/confluence/9.3.0.swagger.v3.json).
                    # A user who holds it neither directly nor through a group is not linked.
                    can_use = await self._can_use_holders()
                    if can_use is None:
                        # Neither link a user it can't check nor drop one it can't prove lost "Can use".
                        self._sync_read_incomplete = True
                        return
            # Pagination variables
            batch_size = 200 if USE_DATA_CENTER_APIS else 100
            start = 0
            listed_users: set = set()
            total_synced = 0
            total_skipped = 0
            listed: set[str] = set()      # source ids of the active users listed, for the withdrawal below
            read_complete = True
            # Whether /user/list names deactivated users is not documented, so the listing proves the
            # authenticator present but never absent. A user without an email is an unidentified row.
            listing = self._user_listing = SourceUserListing(includes_inactive=False)

            # Paginate through all users
            while True:
                datasource = await self._get_fresh_datasource()

                if active_list:
                    response = await datasource.get_active_users_v1(start=start, limit=batch_size)
                elif USE_DATA_CENTER_APIS:
                    # shortcut: before 9.3 the REST docs give no way to tell a disabled user from an enabled one:
                    # /rest/api/user/list lists "Disabled users" and the user status has no documented values
                    # (https://developer.atlassian.com/server/confluence/9.1.0.swagger.v3.json, to 9.2.x), so a
                    # disabled user is linked and keeps their access; before 9.2.5 so is a user without "Can use".
                    # The active users list of 9.3 and later tells them apart.
                    response = await datasource.get_user_list_v1(start=start, limit=batch_size)
                else:
                    # Cloud: Use CQL search
                    response = await datasource.search_users(
                        cql="type=user",
                        start=start,
                        limit=batch_size
                    )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.error(f"❌ Failed to fetch users: {response.status if response else 'No response'}")
                    self._sync_read_incomplete = True
                    read_complete = False
                    listing.cut("a user page could not be read")
                    break

                response_data = response.json()
                # An unread page (no results list, a user without an id, an empty page that links onward) withdraws
                # nobody this run.
                page = read_page(response_data, user_key if USE_DATA_CENTER_APIS else None)
                if page is None:
                    self.logger.error("Failed to fetch users: the user listing is not a page of results read in full")
                    self._sync_read_incomplete = True
                    read_complete = False
                    listing.cut("a user page was not read in full")
                    break
                users_data = page.results
                if repeats(users_data, lambda u: user_key(u) or u.get("accountId"), listed_users):
                    self.logger.error("Failed to fetch users: the user listing repeated a page")
                    self._sync_read_incomplete = True
                    read_complete = False
                    listing.cut("the user listing repeated a page")
                    break

                if not users_data:  # read_page refuses an empty page that links onward
                    listing.finish()
                    break

                # Transform users (skip users without email)
                app_users = []
                for user_result in users_data:
                    # DC returns flat user objects; Cloud /search/user wraps in 'user' key
                    if USE_DATA_CENTER_APIS:
                        user_data = user_result
                        # "`type`: The type of user (e.g., `known`, `anonymous`)" (same page as above); on the active
                        # list any other or missing value is not a user we can vouch for, so it is not linked.
                        if active_list and user_data.get("type") != "known":
                            total_skipped += 1
                            continue
                        source_id = user_data.get("userKey") or user_data.get("key")
                        if can_use is not None and source_id not in can_use:
                            total_skipped += 1
                            continue
                        if source_id and (active_list or can_use is not None):
                            listed.add(source_id)
                    else:
                        # Flatten: merge nested 'user' dict with top-level fields
                        user_data = {**user_result.get("user", {}), **{k: v for k, v in user_result.items() if k != "user"}}

                    # Skip if no email
                    email = user_data.get("email", "").strip()
                    listing.add_row(email or None, user_data.get("userKey") or user_data.get("accountId"))
                    if not email:
                        self.logger.warning(f"Skipping user creation with name : {user_data.get('displayName')}, Reason: No email found for the user")
                        total_skipped += 1
                        continue

                    app_user = self._transform_to_app_user(user_data)
                    if app_user:
                        app_users.append(app_user)

                # Save batch to database
                if app_users:
                    await self.data_entities_processor.on_new_app_users(app_users)
                    total_synced += len(app_users)
                    self.logger.info(f"Synced {len(app_users)} users (batch starting at {start})")

                    # For each user with email, migrate pseudo-group permissions (Confluence-specific)
                    for user in app_users:
                        if user.email and "@" in user.email and user.source_user_id:
                            try:
                                await self.data_entities_processor.migrate_group_to_user_by_external_id(
                                    group_external_id=user.source_user_id,
                                    user_email=user.email,
                                    connector_id=self.connector_id
                                )
                            except Exception as e:
                                # Log error but continue with other users
                                self.logger.warning(
                                    f"Failed to migrate pseudo-group permissions for user {user.email}: {e}",
                                    exc_info=True
                                )
                                continue

                # The active list documents no maximum page size, so a page shorter than asked for may not be the last.
                next_start = v1_next_start(response_data, start, len(users_data), batch_size, use_link_offset=False)
                if next_start is None:
                    listing.finish()
                    break
                start = next_start

            # A linked account the complete active list no longer shows was disabled, unlicensed or deleted since: it
            # loses the connector, as it is not linked either. A cut or empty list withdraws nobody. Enabled again, it
            # is linked on the next read. The account the connector signs in with keeps its link.
            if (active_list or can_use is not None) and read_complete and listed:
                gone = [
                    u for u in await self.data_entities_processor.get_app_user_links(self.connector_id)
                    if u.source_user_id not in listed and u.source_user_id != self._authenticated_source_user_id
                ]
                if gone:
                    await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone)

            self.logger.info(f"✅ User sync complete. Synced: {total_synced}, Skipped (no email or not a known user): {total_skipped}")

        except Exception as e:
            self.logger.error(f"❌ User sync failed: {e}", exc_info=True)
            raise

    async def _sync_user_groups(self) -> None:
        """
        Sync user groups and their memberships from Confluence.

        Steps:
        1. Fetch all groups with pagination
        2. For each group, fetch all members with pagination
        3. Create group and membership records
        """
        try:
            self.logger.info("Starting user group synchronization...")

            # Pagination variables for groups
            batch_size = 50
            start = 0
            listed_groups: set = set()
            total_groups_synced = 0
            total_memberships_synced = 0

            # Paginate through all groups
            while True:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_groups(
                    start=start,
                    limit=batch_size
                )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.error(f"❌ Failed to fetch groups: {response.status if response else 'No response'}")
                    self._sync_read_incomplete = True
                    break

                response_data = response.json()
                page = read_page(response_data, group_key)
                if page is None:
                    # The groups after it would be left unwritten, and a full sync would unlink them.
                    self.logger.error("Failed to fetch groups: a page of the group listing was not read in full")
                    self._sync_read_incomplete = True
                    break
                groups_data = page.results
                if repeats(groups_data, group_key, listed_groups):
                    self.logger.error("Failed to fetch groups: the group listing repeated a page")
                    self._sync_read_incomplete = True
                    break

                if not groups_data:
                    break

                # Process each group and its members
                for group_data in groups_data:
                    try:
                        group_id = group_data.get("id")
                        group_name = group_data.get("name")

                        if not group_name:
                            # Listed but not nameable by name, the key Data Center uses: unread, not absent.
                            self._sync_read_incomplete = True
                            continue

                        self.logger.debug(f"  Processing group: {group_name} ({group_id})")

                        # Fetch members: name-based (DC) or ID-based (Cloud) based on flag
                        member_emails = await self._fetch_group_members(
                            group_name=group_name,
                            group_id=group_id
                        )
                        if member_emails is None:
                            # Saving the group now would replace its members with an empty list.
                            self.logger.warning(
                                f"Keeping the stored members of group {group_name}: its member list could not be read"
                            )
                            await self._keep_group_as_stored(group_id or group_name)
                            continue

                        # Create user group
                        user_group = self._transform_to_user_group(group_data)
                        if not user_group:
                            self._sync_read_incomplete = True  # not written, so a full sync must not unlink it
                            continue

                        # Get AppUser objects for members
                        try:
                            app_users = await self._get_app_users_by_emails(member_emails)
                        except Exception as lookup_error:
                            # Saving the group now would replace its members with an empty list.
                            self.logger.warning(
                                f"Keeping the stored members of group {group_name}: "
                                f"its members could not be looked up ({lookup_error})"
                            )
                            await self._keep_group_as_stored(group_id or group_name)
                            continue

                        # Save group with members
                        await self.data_entities_processor.on_new_user_groups([(user_group, app_users)])
                        total_groups_synced += 1
                        total_memberships_synced += len(app_users)
                        self.logger.debug(f"Group {group_name}: {len(app_users)} members")

                    except Exception as group_error:
                        self.logger.error(f"❌ Failed to process group {group_data.get('name')}: {group_error}")
                        self._sync_read_incomplete = True
                        continue

                next_start = v1_next_start(response_data, start, len(groups_data), batch_size, use_link_offset=False)
                if next_start is None:
                    break
                start = next_start

            self.logger.info(f"✅ Group sync complete. Groups: {total_groups_synced}, Memberships: {total_memberships_synced}")

        except Exception as e:
            self.logger.error(f"❌ Group sync failed: {e}", exc_info=True)
            raise

    async def _keep_group_as_stored(self, external_group_id: str) -> None:
        """Note a group whose members could not be read kept as stored, so a full sync leaves its links."""
        try:
            await self.data_entities_processor.note_kept_user_group(self.connector_id, external_group_id)
        except Exception as e:
            self.logger.warning(f"Could not note group {external_group_id} kept; this full sync unlinks nothing: {e}")
            self._sync_read_incomplete = True

    async def _sync_spaces(self) -> list[RecordGroup]:
        """
        Sync spaces from Confluence with permissions using cursor-based pagination.

        Steps:
        1. Fetch all spaces with cursor pagination
        2. Apply exclusion filters if NOT_IN operator is used
        3. For each space, fetch permissions
        4. Create RecordGroup with Permission objects
        """
        try:
            self.logger.info("Starting space synchronization...")

            # Get sync filter values for API
            space_keys_filter = self.sync_filters.get(SyncFilterKey.SPACE_KEYS)
            included_space_keys = None
            excluded_space_keys = None

            # Determine filter mode
            if space_keys_filter is not None:
                filter_operator = space_keys_filter.get_operator()
                if filter_operator == FilterOperator.IN:
                    included_space_keys = space_keys_filter.get_value()
                    self.logger.info(f"Filtering to include space keys: {included_space_keys}")
                elif filter_operator == FilterOperator.NOT_IN:
                    excluded_space_keys = space_keys_filter.get_value()
                    self.logger.info(f"Filtering to exclude space keys: {excluded_space_keys}")

            # Pagination: v1 REST uses start/limit; _links.next may include cursor or start.
            batch_size = 25
            start_offset = 0
            total_spaces_synced = 0
            total_permissions_synced = 0
            base_url = None  # Extract from first response
            record_groups = []
            self._space_listing_complete = False
            self._saved_space_ids = set()
            self._spaces_listed = 0
            # A listed space that couldn't be processed would look like one that left.
            skipped_a_space = False
            listed_space_ids: set[str] = set()

            while True:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_spaces_v1(
                    limit=batch_size,
                    start=start_offset,
                    keys=included_space_keys,
                    expand="permissions,history",
                    status="current",
                )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.error(f"❌ Failed to fetch spaces: {response.status if response else 'No response'}")
                    break

                response_data = response.json()
                page = read_page(response_data)
                if page is None:
                    self.logger.error("A page of the space listing was not read in full; no space is removed this sync")
                    break
                spaces_data = page.results
                listed_count = len(spaces_data)
                page_space_ids = {str(s.get("id")) for s in spaces_data}
                if spaces_data and page_space_ids <= listed_space_ids:
                    # The same page again: the offset is being ignored, so the rest can't be read.
                    self.logger.error("The space listing repeated a page; no space is removed this sync")
                    break
                listed_space_ids |= page_space_ids
                self._spaces_listed += listed_count

                # Extract base URL from first response
                if not base_url and response_data.get("_links", {}).get("base"):
                    base_url = response_data["_links"]["base"]
                    self.logger.debug(f"Base URL extracted: {base_url}")

                if not spaces_data:
                    # Only a missing next link ends the listing; an empty page that points further is a failed read.
                    self._space_listing_complete = (
                        not (response_data.get("_links") or {}).get("next") and not skipped_a_space
                    )
                    break

                # Apply client-side exclusion filter if NOT_IN
                if excluded_space_keys:
                    original_count = len(spaces_data)
                    spaces_data = [
                        space for space in spaces_data
                        if space.get("key") not in excluded_space_keys
                    ]
                    filtered_count = original_count - len(spaces_data)
                    if filtered_count > 0:
                        self.logger.debug(f"Filtered out {filtered_count} excluded spaces from batch")

                # Process each space
                record_groups_with_permissions = []
                for space_data in spaces_data:
                    try:
                        space_id = space_data.get("id")
                        space_name = space_data.get("name")
                        space_key = space_data.get("key")

                        if not space_id or not space_name or not space_key:
                            skipped_a_space = True
                            continue

                        self.logger.debug(f"Processing space: {space_name} ({space_id})")

                        # Space permissions: v1 (DC) or v2 (Cloud) based on USE_DATA_CENTER_APIS
                        permissions = await self._fetch_space_permissions(
                            space_key_or_id=str(space_key),
                            space_name=str(space_name),
                            space_id=str(space_id)
                        )

                        # Create RecordGroup for space
                        record_group = self._transform_to_space_record_group(space_data, base_url)
                        if not record_group:
                            skipped_a_space = True
                            continue

                        record_groups.append(record_group)
                        total_spaces_synced += 1
                        if permissions is None:
                            # Saving the space replaces its grants; keep them and still sync its content.
                            self.logger.warning(
                                f"Keeping the stored access of space {space_name}: its permissions could not be read"
                            )
                            await self.data_entities_processor.note_kept_record_group(
                                self.connector_id, record_group.external_group_id
                            )
                            continue

                        total_permissions_synced += len(permissions)
                        record_groups_with_permissions.append((record_group, permissions))
                        self.logger.debug(f"Space {space_name}: {len(permissions)} permissions")

                    except Exception as space_error:
                        skipped_a_space = True
                        self.logger.error(f"❌ Failed to process space {space_data.get('name')}: {space_error}")
                        continue

                # Save batch to database
                if record_groups_with_permissions:
                    await self.data_entities_processor.on_new_record_groups(record_groups_with_permissions)
                    self._saved_space_ids.update(str(g.external_group_id) for g, _ in record_groups_with_permissions)
                    self.logger.info(f"Synced batch of {len(record_groups_with_permissions)} spaces")

                # The next page starts after the spaces listed (counted before the exclusion filter): ``start`` is
                # the index of the first item and ``limit`` "may be restricted by fixed system limits".
                next_start = v1_next_start(response_data, start_offset, listed_count, batch_size, use_link_offset=False)
                if next_start is None:
                    self._space_listing_complete = not skipped_a_space
                    break
                start_offset = next_start

            self.logger.info(f"✅ Space sync complete. Spaces: {total_spaces_synced}, Permissions: {total_permissions_synced}")
            if not self._space_listing_complete:
                self._sync_read_incomplete = True

            return record_groups

        except Exception as e:
            self.logger.error(f"❌ Space sync failed: {e}", exc_info=True)
            raise

    async def _fetch_space_homepage_info(
        self, space_key: str
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Return (homepage_id, title, last_modified) from GET /rest/api/space?expand=homepage."""
        try:
            datasource = await self._get_fresh_datasource()
            space_resp = await datasource.get_spaces_v1(
                keys=[space_key], limit=1, expand="homepage"
            )
            if not space_resp or space_resp.status != HttpStatusCode.SUCCESS.value:
                self._sync_read_incomplete = True  # the homepage it can't place may be the one the search misses
                return None, None, None
            space_page = read_page(space_resp.json())
            if space_page is None:
                self._sync_read_incomplete = True
                return None, None, None
            if not space_page.results:
                return None, None, None
            space_results = space_page.results
            homepage = space_results[0].get("homepage") or {}
            homepage_id = str(homepage.get("id")) if homepage.get("id") else None
            homepage_title = homepage.get("title")
            homepage_last_modified: Optional[str] = None
            if homepage_id:
                hp_resp = await datasource.get_content_v1(
                    homepage_id,
                    expand="history.lastUpdated,version,space",
                )
                if hp_resp and hp_resp.status == HttpStatusCode.SUCCESS.value:
                    hp_data = hp_resp.json()
                    homepage_last_modified = item_last_modified_when(hp_data)
                    homepage_title = hp_data.get("title") or homepage_title
            return homepage_id, homepage_title, homepage_last_modified
        except Exception as e:
            self.logger.warning(
                "Failed to fetch space homepage for %s: %s", space_key, e
            )
            self._sync_read_incomplete = True
            return None, None, None

    async def _backfill_space_homepage_from_api(
        self,
        space_homepage_id: str,
        space_key: str,
        record_type: RecordType,
        content_indexing_enabled: bool,
    ) -> int:
        """Sync space homepage via GET /content/{id} when CQL search omits it."""
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_content_v1(
                space_homepage_id,
                expand=CONTENT_EXPAND_PARAMS,
            )
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(
                    "Failed to backfill space homepage %s for space %s: HTTP %s",
                    space_homepage_id,
                    space_key,
                    response.status if response else "no response",
                )
                await self._note_homepage_unread(space_homepage_id)
                return 0

            item_data = response.json()
            item_id = item_data.get("id")
            item_title = item_data.get("title")
            if not item_id or not item_title:
                return 0
            if self._listed_item_filtered_out(str(item_id), self._listed_item(item_data, "current"), record_type):
                # Removal would take it out again next sync; both follow the same filter check.
                self.logger.info("Not backfilling space homepage %s: the sync filters leave it out", item_id)
                return 0

            existing_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=item_id,
            )
            # None means the ACL could not be read — skip rather than write the
            # page as STRICT, which would expose a restricted one to the space.
            permissions = await self._fetch_page_permissions(item_id)
            if permissions is None:
                self.logger.warning("Skipping space homepage %s: its restrictions could not be read", item_id)
                if existing_record:
                    self._sync_read_incomplete = True
                return 0
            webpage_record_update = await self._process_webpage_with_update(
                item_data, record_type, existing_record, permissions
            )
            if not webpage_record_update.record:
                return 0

            webpage_record = webpage_record_update.record
            if not content_indexing_enabled:
                webpage_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            # A READ restriction keeps inheriting and is recorded as RESTRICTED
            # instead; EDIT-only stays STRICT.
            webpage_record.access_rule = (
                AccessRule.RESTRICTED
                if any(p.type == PermissionType.READ for p in permissions)
                else AccessRule.STRICT
            )

            await save_synced_records(
                self.data_entities_processor,
                [synced(webpage_record, permissions, existing_record)],
            )
            self.logger.info(
                "Backfilled space homepage %s (%s) for space %s — omitted from CQL search",
                item_title,
                item_id,
                space_key,
            )
            return 1
        except Exception as e:
            self.logger.error(
                "Failed to backfill homepage %s for space %s: %s",
                space_homepage_id,
                space_key,
                e,
                exc_info=True,
            )
            await self._note_homepage_unread(space_homepage_id)
            return 0

    async def _sync_content(
        self,
        space_key: str,
        record_type: RecordType,
        *,
        defer_checkpoint: bool = False,
        only_ids: list[str] | None = None,
    ) -> ContentListing:
        """
        Unified sync for pages and blogposts from Confluence using v1 API.

        Uses cursor-based pagination with modification time filtering for incremental sync.
        Creates WebpageRecord for each content item with attachments, comments, and permissions.

        Args:
            space_key: The space key to sync content from
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST
            defer_checkpoint: Leave the checkpoint to the caller, which holds it while
                the space's removals or re-syncs are unfinished.
            only_ids: Sync only these items, whatever their last modified time, still
                within the sync filters; the checkpoint is neither read nor moved.

        Returns:
            What the listing read, for removing records the source no longer has.
        """
        # Derive content_type from record_type for logging and sync point
        content_type = "page" if record_type == RecordType.CONFLUENCE_PAGE else "blogpost"

        try:
            self.logger.info(f"Starting {content_type} synchronization for space {space_key}...")
            # Get indexing filter settings based on content type (default=True means index if not configured)
            content_ids_filter = None
            if record_type == RecordType.CONFLUENCE_PAGE:
                content_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.PAGES)
                content_comments_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.PAGE_COMMENTS)
                content_attachments_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.PAGE_ATTACHMENTS)
                content_ids_filter = self.sync_filters.get(SyncFilterKey.PAGE_IDS)
            else:  # CONFLUENCE_BLOGPOST
                content_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.BLOGPOSTS)
                content_comments_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.BLOGPOST_COMMENTS)
                content_attachments_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.BLOGPOST_ATTACHMENTS)
                content_ids_filter = self.sync_filters.get(SyncFilterKey.BLOGPOST_IDS)

            # Get content IDs filter based on content type
            content_ids = None
            content_ids_operator_str = None
            if content_ids_filter is not None:
                content_ids = content_ids_filter.get_value()
                content_ids_operator = content_ids_filter.get_operator()
                # Extract operator value string for datasource
                content_ids_operator_str = content_ids_operator.value if hasattr(content_ids_operator, 'value') else str(content_ids_operator)
                if content_ids:
                    action = "Excluding" if content_ids_operator_str == "not_in" else "Including"
                    self.logger.info(f"🔍 Filter: {action} {content_type}s by IDs: {content_ids}")
            if only_ids is not None:
                # The caller already kept only items the id filter admits.
                content_ids, content_ids_operator_str = list(only_ids), "in"

            # Get last sync checkpoint (use content_type as suffix)
            sync_point_key = generate_record_sync_point_key(
                RecordType.WEBPAGE.value, f"confluence_{content_type}s", space_key
            )
            last_sync_data = None if only_ids is not None else await self.pages_sync_point.read_sync_point(sync_point_key)
            last_sync_time = last_sync_data.get("last_sync_time") if last_sync_data else None
            if last_sync_time:
                self.logger.info(f"🔄 Incremental sync: Fetching {content_type}s modified after {last_sync_time}")

            # Build date filter parameters from sync filters
            # Get modified filter
            modified_filter = self.sync_filters.get(SyncFilterKey.MODIFIED)
            modified_after = None
            modified_before = None

            if modified_filter:
                modified_after, modified_before = modified_filter.get_datetime_iso()

            # Get created filter
            created_filter = self.sync_filters.get(SyncFilterKey.CREATED)
            created_after = None
            created_before = None

            if created_filter:
                created_after, created_before = created_filter.get_datetime_iso()

            filter_modified_after = modified_after
            modified_after = listing_modified_after(filter_modified_after, last_sync_time, TIME_OFFSET_HOURS)
            if filter_modified_after and last_sync_time:
                self.logger.info(f"🔄 Using latest modified_after: {modified_after} (filter: {filter_modified_after}, checkpoint: {last_sync_time} less {TIME_OFFSET_HOURS}h)")
            elif filter_modified_after:
                self.logger.info(f"🔍 Using filter: Fetching {content_type}s modified after {modified_after}")
            elif last_sync_time:
                self.logger.info(f"🔄 Incremental sync: Fetching {content_type}s modified after {modified_after}")
            else:
                self.logger.info(f"🆕 Full sync: Fetching all {content_type}s (first time)")

            # Log other filters if set
            if modified_before:
                self.logger.info(f"🔍 Filter: Fetching {content_type}s modified before {modified_before}")
            if created_after:
                self.logger.info(f"🔍 Filter: Fetching {content_type}s created after {created_after}")
            if created_before:
                self.logger.info(f"🔍 Filter: Fetching {content_type}s created before {created_before}")

            space_homepage_id: Optional[str] = None
            homepage_modified: Optional[str] = None
            homepage_seen_in_search = False
            if record_type == RecordType.CONFLUENCE_PAGE and only_ids is None:
                space_homepage_id, _, homepage_modified = await self._fetch_space_homepage_info(space_key)

            # Pagination variables
            # Supports both offset-based (start/limit) and cursor-based pagination
            batch_size = 50
            pagination_token: Optional[str] = None
            total_synced = 0
            total_attachments_synced = 0
            total_comments_synced = 0
            total_permissions_synced = 0
            listing_complete = True
            seen: set[str] = set()
            listed_item_ids: set[Optional[str]] = set()
            failed_items: list[FailedItem] = []
            # Items given up on, id -> last modified then; skipped until it changes.
            given_up = stored_map((last_sync_data or {}).get("givenUpPages"))
            if space_homepage_id and homepage_modified and given_up.get(space_homepage_id) == homepage_modified:
                # Unchanged since it was given up on, so a backfill would only fail again.
                self.logger.info("Not backfilling space homepage %s: given up on until it changes", space_homepage_id)
                space_homepage_id = None

            if record_type == RecordType.CONFLUENCE_PAGE and space_homepage_id:
                homepage_in_db = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=space_homepage_id,
                )
                if not homepage_in_db:
                    backfilled = await self._backfill_space_homepage_from_api(
                        space_homepage_id,
                        space_key,
                        record_type,
                        content_indexing_enabled,
                    )
                    if backfilled:
                        total_synced += backfilled
                        homepage_seen_in_search = True

            # Paginate through all content items
            while True:
                datasource = await self._get_fresh_datasource()

                # Determine pagination parameters based on token type
                start_offset, cursor_token = self._split_pagination_token(pagination_token)

                if record_type == RecordType.CONFLUENCE_PAGE:
                    response = await datasource.get_pages_v1(
                        modified_after=modified_after,
                        modified_before=modified_before,
                        created_after=created_after,
                        created_before=created_before,
                        start=start_offset,
                        cursor=cursor_token,
                        limit=batch_size,
                        space_key=space_key,
                        page_ids=content_ids,
                        page_ids_operator=content_ids_operator_str,
                        # By id, each item was checked against the filter itself; its subtree wasn't.
                        include_children=only_ids is None,
                        order_by="lastModified",
                        sort_order="asc",
                        expand=CONTENT_EXPAND_PARAMS,
                    )
                else:  # CONFLUENCE_BLOGPOST
                    response = await datasource.get_blogposts_v1(
                        modified_after=modified_after,
                        modified_before=modified_before,
                        created_after=created_after,
                        created_before=created_before,
                        start=start_offset,
                        cursor=cursor_token,
                        limit=batch_size,
                        space_key=space_key,
                        blogpost_ids=content_ids,
                        blogpost_ids_operator=content_ids_operator_str,
                        order_by="lastModified",
                        sort_order="asc",
                        expand=CONTENT_EXPAND_PARAMS,
                    )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.error(f"❌ Failed to fetch {content_type}s: {response.status if response else 'No response'}")
                    listing_complete = False
                    break

                response_data = response.json()
                page = read_page(response_data, listed_item_id)
                if page is None:
                    self.logger.error(f"A page of the {content_type} listing of space {space_key} was not read in full")
                    listing_complete = False
                    break
                items_data = page.results
                page_item_ids = {listed_item_id(i) for i in items_data}
                if items_data and page_item_ids <= listed_item_ids:
                    # The same page again: the offset is being ignored, so the rest can't be read.
                    self.logger.error(f"The {content_type} listing of space {space_key} repeated a page")
                    listing_complete = False
                    break
                listed_item_ids |= page_item_ids

                # Extract api_base_url from response root for URL construction
                api_base_url = page.base

                if not items_data:
                    break


                # Transform items to WebpageRecords with permissions
                records_with_permissions = []
                for item_data in items_data:
                    try:
                        item_id = item_data.get("id")
                        item_title = item_data.get("title")
                        if not item_id:
                            continue
                        # Before anything can skip it: an item that fails or is given up on still exists.
                        seen.add(str(item_id))

                        if (
                            record_type == RecordType.CONFLUENCE_PAGE
                            and space_homepage_id
                            and str(item_id) == space_homepage_id
                        ):
                            homepage_seen_in_search = True

                        # After the homepage check, so a skipped homepage isn't mistaken for one missing from search.
                        item_marker = item_revision_marker(item_data)
                        if str(item_id) in given_up:
                            if item_marker and given_up[str(item_id)] == item_marker:
                                continue
                            del given_up[str(item_id)]

                        if not item_title:
                            # Counted as failed, so it holds the checkpoint and is read again, within the retry limit.
                            self.logger.warning(f"Could not save {content_type} {item_id} in space {space_key}: it has no title")
                            failed_items.append((str(item_id), "", item_marker or ""))
                            continue

                        self.logger.debug(f"Processing {content_type}: {item_title} ({item_id})")

                        # Check if record exists in DB
                        existing_record = await self.data_entities_processor.get_record_by_external_id(
                            connector_id=self.connector_id,
                            external_record_id=item_id
                        )

                        # Fetch page permissions. None means the ACL could not be
                        # read — skip rather than write the page as STRICT, which
                        # would expose a restricted one to the whole space.
                        permissions = await self._fetch_page_permissions(item_id)
                        if permissions is None:
                            self.logger.warning(f"Skipping {content_type} {item_id} this run: its restrictions could not be read")
                            listing_complete = False
                            continue
                        total_permissions_synced += len(permissions)

                        # Transform to WebpageRecord with update tracking
                        webpage_record_update = await self._process_webpage_with_update(
                            item_data, record_type, existing_record, permissions, api_base_url
                        )

                        if not webpage_record_update.record:
                            # Skipping it would leave it unlisted: a full sync would unlink it and no later sync
                            # read it again. It is synced again by id instead.
                            failed_items.append((str(item_id), str(item_title or ""), item_revision_marker(item_data) or ""))
                            continue

                        webpage_record = webpage_record_update.record

                        # Set indexing status based on filter
                        if not content_indexing_enabled:
                            webpage_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

                        # A READ restriction keeps inheriting and is recorded as
                        # RESTRICTED instead; EDIT-only stays STRICT.
                        webpage_record.access_rule = (
                            AccessRule.RESTRICTED
                            if any(p.type == PermissionType.READ for p in permissions)
                            else AccessRule.STRICT
                        )

                        # Add item to batch. A content change publishes updateRecord.
                        records_with_permissions.append(synced(webpage_record, permissions, existing_record))
                        total_synced += 1
                        self.logger.debug(f"{content_type.capitalize()} {item_title}: {len(permissions)} permissions")

                        # Extract space_id for children
                        space_data = item_data.get("space", {})
                        space_id = str(space_data.get("id")) if space_data.get("id") else None

                        # Get parent_node_id for dependent nodes (comments and attachments)
                        parent_node_id = webpage_record.id

                        # Process attachments first (keep list in memory for comment embedded attachment resolution)
                        children = item_data.get("children")
                        inline = read_page(children.get("attachment"), listed_item_id) if isinstance(children, dict) else None

                        # Confluence cuts the inline expansion at ~5-25 items. One that is cut (a size past its
                        # results, even with none listed, or a next link) or unreadable is fetched on its own.
                        if inline is None or inline.next_url:
                            self.logger.debug(
                                f"Inline attachments of {content_type} {item_title} are not complete; fetching separately"
                            )
                            # Fetch all attachments via separate pagination
                            page_attachments, fetched_api_base_url = await self._fetch_all_attachments(item_id)
                            # Use fetched base URL if we don't already have one
                            if not api_base_url and fetched_api_base_url:
                                api_base_url = fetched_api_base_url
                        else:
                            # Use inline results if complete
                            page_attachments = inline.results

                        if page_attachments:
                            self.logger.debug(f"Found {len(page_attachments)} attachments for {content_type} {item_title}")

                            for attachment in page_attachments:
                                try:
                                    attachment_id = attachment.get("id")
                                    if not attachment_id:
                                        continue

                                    # Check if attachment exists in DB
                                    existing_attachment = await self.data_entities_processor.get_record_by_external_id(
                                        connector_id=self.connector_id,
                                        external_record_id=attachment_id
                                    )

                                    attachment_record = self._transform_to_attachment_file_record(
                                        attachment,
                                        item_id,
                                        space_id,
                                        existing_record=existing_attachment,
                                        parent_node_id=parent_node_id,
                                        api_base_url=api_base_url
                                    )

                                    if not attachment_record:
                                        raise ChildrenUnreadable(f"attachment {attachment_id} could not be built")
                                    if attachment_record:
                                        # Set indexing status based on filter
                                        if not content_attachments_indexing_enabled:
                                            attachment_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                                        # Attachments follow the page's access through inheritance.
                                        attachment_record.inherit_permissions = True
                                        attachment_record.rewrite_permissions = True
                                        records_with_permissions.append(
                                            synced(attachment_record, [], existing_attachment)
                                        )
                                        total_attachments_synced += 1
                                        self.logger.debug(f"Attachment: {attachment_record.record_name}")

                                except Exception as att_error:
                                    # Dropping it would save the page as if it had no such attachment.
                                    self.logger.error(f"❌ Failed to process attachment: {att_error}")
                                    self._sync_read_incomplete = True
                                    raise ChildrenUnreadable(
                                        f"an attachment of {content_type} {item_title} could not be processed"
                                    ) from att_error

                        # Process comments (always fetch; DC /content/search omits childTypes.comment even when present)
                        self.logger.debug(f"Fetching comments for {content_type} {item_title}...")

                        # Fetch comments (footer and inline) with page attachments for embedded resolution
                        for comment_type in ["footer", "inline"]:
                            comments = await self._fetch_comments_recursive(
                                item_id,
                                item_title,
                                comment_type,
                                permissions,
                                space_id,
                                content_type,
                                parent_node_id=parent_node_id,
                                page_attachments=page_attachments,
                                attachments_indexing_enabled=content_attachments_indexing_enabled
                            )
                            # Comments already have indexing status set; just count them
                            # (Note: comments now includes attachment records too)
                            comment_count = sum(1 for rec, *_ in comments if rec.record_type in [RecordType.COMMENT, RecordType.INLINE_COMMENT])
                            if not content_comments_indexing_enabled:
                                for rec, *_ in comments:
                                    if rec.record_type in (RecordType.COMMENT, RecordType.INLINE_COMMENT):
                                        rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                            for comment_record, *_ in comments:
                                # Comments follow the page's access through inheritance.
                                comment_record.inherit_permissions = True
                            records_with_permissions.extend(comments)
                            total_comments_synced += comment_count

                    except Exception as item_error:
                        self.logger.error(f"❌ Failed to process {content_type} {item_data.get('title')}: {item_error}")
                        failed_items.append((
                            str(item_data.get("id")),
                            str(item_data.get("title")),
                            item_revision_marker(item_data) or "",
                        ))
                        continue

                # Save batch to database
                if records_with_permissions:
                    await save_synced_records(self.data_entities_processor, records_with_permissions)
                    self.logger.info(f"Synced batch of {len(records_with_permissions)} items ({content_type}s + attachments + comments)")

                # Every Data Center release documents only start/limit here, and the limit "may be restricted by
                # fixed system limits": the next page starts after the items read, whatever offset the link names.
                next_start = v1_next_start(response_data, start_offset or 0, len(items_data), batch_size, use_link_offset=False)
                if next_start is None:
                    break
                pagination_token = str(next_start)

            if (
                record_type == RecordType.CONFLUENCE_PAGE
                and space_homepage_id
                and not homepage_seen_in_search
            ):
                backfilled = await self._backfill_space_homepage_from_api(
                    space_homepage_id,
                    space_key,
                    record_type,
                    content_indexing_enabled,
                )
                if backfilled:
                    total_synced += backfilled


            if not listing_complete:
                self.logger.warning(
                    f"Keeping the {content_type}s checkpoint for space {space_key}: not everything in "
                    "this window could be read, so the next sync reads it again"
                )
            elif only_ids is None and not defer_checkpoint:
                await self._save_content_checkpoint(
                    sync_point_key, last_sync_data, failed_items, given_up, content_type, space_key,
                    synced_any=total_synced > 0,
                )

            self.logger.info(f"✅ {content_type.capitalize()} sync complete. {content_type.capitalize()}s: {total_synced}, Attachments: {total_attachments_synced}, Comments: {total_comments_synced}, Permissions: {total_permissions_synced}")
            # A given-up item the search didn't return again is unchanged; syncing it by id would only fail again.
            return ContentListing(
                full=not last_sync_time, complete=listing_complete, seen=frozenset(seen | set(given_up)),
                checkpoint_key=sync_point_key, last_sync_data=last_sync_data, failed=tuple(failed_items),
                given_up=given_up, synced_any=total_synced > 0,
            )

        except Exception as e:
            self.logger.error(f"❌ {content_type.capitalize()} sync failed: {e}", exc_info=True)
            raise

    async def _sync_spaces_content(self, spaces: list[RecordGroup]) -> None:
        """Sync each space's pages and blog posts, then remove what left the source.

        A space's page or blog post checkpoint moves only once that space's
        removals for that type have succeeded, so a failed read or delete is
        repeated by the next sync. An item that failed to save holds it too, for
        at most ``MAX_FAILED_PAGE_ATTEMPTS`` syncs before it is given up on.
        """
        for space in spaces:
            for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
                self.logger.info(f"Syncing {record_type.value} records for space: {space.name} ({space.short_name})")
                listing = await self._sync_content(space.short_name, record_type, defer_checkpoint=True)
                self._id_sync_failed_items = []
                settled = await self._reconcile_space_content(space, record_type, listing)
                # A listing read from a checkpoint (left over when a full sync could not forget it) did not list the
                # unchanged pages before its window, so a full sync must not unlink what it did not see. A failed
                # delete or a never-stored item that failed does not count: the reconcile marks only stored items at risk.
                if not listing.complete or not listing.full:
                    self._sync_read_incomplete = True
                if not listing.complete:
                    continue
                content_type = "page" if record_type == RecordType.CONFLUENCE_PAGE else "blogpost"
                if not settled:
                    self.logger.warning(
                        f"Keeping the {content_type}s checkpoint for space {space.short_name}: some removals or "
                        "re-syncs could not be checked or made, so the next sync repeats them"
                    )
                await self._save_content_checkpoint(
                    listing.checkpoint_key, listing.last_sync_data, [*listing.failed, *self._id_sync_failed_items],
                    dict(listing.given_up or {}), content_type, space.short_name,
                    synced_any=listing.synced_any, hold=not settled,
                )

    async def _sync_content_by_ids(self, space: RecordGroup, record_type: RecordType, ids: list[str]) -> bool:
        result = await self._sync_content(space.short_name, record_type, defer_checkpoint=True, only_ids=ids)
        self._id_sync_failed_items.extend(result.failed)
        return result.complete and not result.failed

    async def _refresh_archived_page_access(self, page: Record) -> bool:
        """Write an archived page's restrictions as the audit pass does; the search never re-reads it."""
        permissions = await self._fetch_page_permissions(page.external_record_id)
        if permissions is None:
            return False
        record = await self.data_entities_processor.get_typed_record_by_external_id(
            self.connector_id, page.external_record_id
        )
        if record is None:
            return False
        # A READ restriction keeps inheriting and is recorded as RESTRICTED instead; EDIT-only stays STRICT.
        record.access_rule = (
            AccessRule.RESTRICTED if any(p.type == PermissionType.READ for p in permissions) else AccessRule.STRICT
        )
        record.rewrite_permissions = True
        await self.data_entities_processor.on_new_records([(record, permissions)])
        await apply_page_access_to_dependents(
            self.data_entities_processor,
            self.connector_id,
            page.external_record_id,
            permissions,
            inherits_space=record.inherit_permissions,
        )
        return True

    async def _sync_permission_changes_from_audit_log(self) -> None:
        """
        Sync permission changes for pages/blogs using Confluence DC Auditing API.

        This method tracks permission changes that don't update the content's
        lastModified timestamp, ensuring we capture:
        - Content restriction added (user/group gets access)
        - Content restriction removed (user/group loses access)

        Flow:
        1. Get last audit sync time
        2. If first run (no checkpoint): Initialize with current time and skip (permissions already synced)
        3. If subsequent run: Fetch audit events since last sync
        4. Extract unique content IDs from audit records
        5. For each content ID: Check if exists in DB and update permissions
        6. Update audit log sync point with current timestamp

        Note: First run initializes checkpoint but skips permission sync because
        the initial content sync (_sync_content) already synced all permissions.
        """
        try:
            self.logger.info("🔍 Starting permission sync from audit log...")

            # Sync point key for audit log
            audit_sync_key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "permissions", "audit_log")

            # Get last audit sync timestamp
            last_audit_sync = await self.audit_log_sync_point.read_sync_point(audit_sync_key)
            last_sync_time_ms = last_audit_sync.get("last_sync_time_ms") if last_audit_sync else None

            # Current time as checkpoint
            current_time_ms = int(datetime.now().timestamp() * 1000)

            # First run: Initialize checkpoint and skip (permissions already synced during content sync)
            if last_sync_time_ms is None:
                self.logger.info(
                    "🆕 First audit log sync - initializing checkpoint to current time and skipping. "
                    "Permissions already synced during content sync."
                )

                # Save initial checkpoint
                await self.audit_log_sync_point.update_sync_point(
                    audit_sync_key,
                    {"last_sync_time_ms": current_time_ms}
                )
                return

            self.logger.info(f"🔄 Fetching audit events from {last_sync_time_ms} to {current_time_ms}")

            # Fetch audit events and extract content IDs that had permission changes
            content_ids = await self._fetch_permission_audit_content_ids(last_sync_time_ms, current_time_ms)

            if content_ids is None:
                self.logger.warning(
                    "Keeping the audit log checkpoint: the audit log could not be read in full, "
                    "so the next sync reads this window again"
                )
                return

            if not content_ids:
                self.logger.info("✅ No permission changes found in audit log")
                # Update sync point even if no changes
                await self.audit_log_sync_point.update_sync_point(
                    audit_sync_key,
                    {"last_sync_time_ms": current_time_ms}
                )
                return

            self.logger.info(f"📋 Found {len(content_ids)} content IDs with permission changes")

            # Sync permissions by content IDs (only if exists in DB)
            await self._sync_content_permissions_by_ids(content_ids)

            # Update audit log sync point with current time
            await self.audit_log_sync_point.update_sync_point(
                audit_sync_key,
                {"last_sync_time_ms": current_time_ms}
            )

            self.logger.info("✅ Permission sync from audit log completed")

        except Exception as e:
            self.logger.error(f"❌ Permission sync from audit log failed: {e}", exc_info=True)
            raise

    async def _fetch_permission_audit_content_ids(
        self,
        start_date_ms: int,
        end_date_ms: int
    ) -> Optional[list[str]]:
        """
        Fetch audit events from DC Auditing API and extract content IDs with permission changes.

        Uses /rest/auditing/1.0/events with pageCursor pagination.
        Filters for:
        - category = "Pages and Blogs" (DC End user activity)
        - scope = content (pages/blogs, not global or space-level)

        Args:
            start_date_ms: Start timestamp in milliseconds (Unix epoch * 1000)
            end_date_ms: End timestamp in milliseconds (Unix epoch * 1000)

        Returns:
            List of unique content IDs (pages/blogs) that had permission changes, or None
            when a page of the audit log could not be read.
        """
        content_ids_set: set[str] = set()
        batch_size = 100
        page_cursor: Optional[str] = None
        followed_cursors: set[str] = set()

        # Convert millisecond timestamps to ISO-8601 UTC format
        # To the millisecond: a "to" cut to the second left a change made in the window's last second (a sync that
        # starts right after it) to the next sync, an interval late.
        def iso_ms(ms: int) -> str:
            return datetime.fromtimestamp(ms // 1000, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + f"{ms % 1000:03d}Z"

        from_date, to_date = iso_ms(start_date_ms), iso_ms(end_date_ms)

        while True:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_auditing_events_v1(
                from_date=from_date,
                to_date=to_date,
                limit=batch_size,
                page_cursor=page_cursor,
                categories="Pages and Blogs"  # Filter server-side to reduce noise
            )

            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"⚠️ Failed to fetch audit events: {response.status if response else 'No response'}")
                return None

            # Documented as {"entities": [...], "pagingInfo": {"lastPage": true, "nextPageCursor": {"cursor": ...}}}
            # (https://confluence.atlassian.com/jiracore/audit-log-improvements-for-developers-1019401815.html).
            # Anything else, an empty page included, says nothing about whether this is the last: unread.
            response_data = response.json()
            audit_records = response_data.get("entities") if isinstance(response_data, dict) else None
            paging_info = response_data.get("pagingInfo") if isinstance(response_data, dict) else None
            if not isinstance(audit_records, list) or not all(isinstance(r, dict) for r in audit_records) \
                    or not isinstance(paging_info, dict) or not isinstance(paging_info.get("lastPage"), bool):
                self.logger.warning("An audit log page came back in an unknown shape; this window is read again next sync")
                return None

            # Process each audit record
            for record in audit_records:
                content_id = self._extract_content_id_from_audit_record(record)
                if content_id:
                    content_ids_set.add(content_id)

            if paging_info["lastPage"]:
                break
            
            # Documented as an object, "nextPageCursor": {"cursor": "string"}
            # (https://confluence.atlassian.com/jiracore/audit-log-improvements-for-developers-1019401815.html).
            page_cursor = paging_info.get("nextPageCursor")
            if isinstance(page_cursor, dict):
                page_cursor = page_cursor.get("cursor")
            if not page_cursor or page_cursor in followed_cursors:
                # A page that is not the last but names no next one, or one already read: the rest can't be read.
                self.logger.warning("The audit log page names no new next page; this window is read again next sync")
                return None
            followed_cursors.add(page_cursor)

        return list(content_ids_set)

    # Data Center page/blog restriction events use category "Pages and Blogs"
    # (End user activity — Advanced coverage), not "Permissions" (space/global only).
    # The object types are not documented; the events are named "Page ..." and "Blog post ..."
    # (https://confluence.atlassian.com/conf100/audit-log-events-in-confluence-1627458064.html), so every spelling
    # is accepted: an event the filter missed would leave a changed restriction unread.
    _AUDIT_CONTENT_OBJECT_TYPES = frozenset({"page", "blog", "blogpost", "blog post"})
    _AUDIT_SPACE_OBJECT_TYPES = frozenset({"space"})

    def _extract_content_title_from_audit_record(self, record: dict[str, Any]) -> Optional[str]:
        """
        Extract content title from an audit record if it's a content permission change.

        Filters for:
        - category is "Pages and blogs" (case-insensitive — DC End user activity)
        - Has a Page or Blog/BlogPost in associatedObjects (content-level permission)
        - Has a Space in associatedObjects (confirms it's content, not global)

        Args:
            record: Raw audit log record

        Returns:
            Content title (page/blog) or None if not a content permission change
        """
        category = (record.get("category") or "").lower()
        if category != "pages and blogs":
            return None

        associated_objects = record.get("associatedObjects") or []

        has_space = any(
            (obj.get("objectType") or "").lower() in self._AUDIT_SPACE_OBJECT_TYPES
            for obj in associated_objects
        )
        content_obj = next(
            (
                obj for obj in associated_objects
                if (obj.get("objectType") or "").lower() in self._AUDIT_CONTENT_OBJECT_TYPES
            ),
            None,
        )

        # Content restriction must have both page/blog AND space
        if not has_space or not content_obj:
            return None

        return content_obj.get("name")

    @staticmethod
    def _normalize_audit_record(record: dict[str, Any]) -> dict[str, Any]:
        """
        Normalize audit record to unified internal shape for both Cloud and DC.

        Handles:
        - Cloud: category at top level, associatedObjects, objectType
        - DC: category in type.category, affectedObjects, type (case-insensitive)

        Args:
            record: Raw audit record from either Cloud or DC API

        Returns:
            Normalized record with consistent keys:
            {
                "category": str,
                "objects": [{"name": str, "type": str, "id": str|None}, ...]
            }
        """
        # Extract category
        if "type" in record and isinstance(record["type"], dict):
            # DC Auditing API: category in type.category
            category = (record["type"].get("category") or "").lower()
        else:
            # Cloud or legacy: category at top level
            category = (record.get("category") or "").lower()

        # Extract objects list
        objects = record.get("affectedObjects") or record.get("associatedObjects") or []

        # Normalize each object
        normalized_objects = []
        for obj in objects:
            obj_type = (obj.get("type") or obj.get("objectType") or "").lower()
            normalized_objects.append({
                "name": obj.get("name"),
                "type": obj_type,
                "id": obj.get("id")
            })

        return {
            "category": category,
            "objects": normalized_objects
        }

    def _extract_content_id_from_audit_record(self, record: dict[str, Any]) -> Optional[str]:
        """
        Extract content ID from a DC audit record if it's a content permission change.

        Filters for:
        - category is "Pages and blogs" (case-insensitive — DC End user activity)
        - Has a Page or Blog/BlogPost in affectedObjects (content-level permission)
        - Has a Space in affectedObjects (confirms it's content, not global)
        - Content object must have an ID field

        Args:
            record: Raw audit event record from DC Auditing API

        Returns:
            Content ID (page/blog) or None if not a content permission change or ID missing
        """
        normalized = self._normalize_audit_record(record)
        
        if normalized["category"] != "pages and blogs":
            return None

        objects = normalized["objects"]

        has_space = any(
            obj["type"] in self._AUDIT_SPACE_OBJECT_TYPES
            for obj in objects
        )
        content_obj = next(
            (
                obj for obj in objects
                if obj["type"] in self._AUDIT_CONTENT_OBJECT_TYPES
            ),
            None,
        )

        # Content restriction must have both page/blog AND space
        if not has_space or not content_obj:
            return None

        # Return ID if present (DC provides IDs, Cloud does not)
        return content_obj.get("id")


    async def _sync_content_permissions_by_titles(self, titles: list[str]) -> None:
        """
        Search for content by titles and sync their current permissions.

        IMPORTANT: This method ONLY updates permissions for records that already exist in the database.
        It will NOT create new records, ensuring sync filters are respected.

        For each found content item:
        1. Check if record exists in DB (by external_record_id)
        2. If exists: Fetch current permissions and update
        3. If not exists: Skip (record was filtered out during initial sync)

        Args:
            titles: List of content titles to search for
        """
        if not titles:
            return

        # Batch titles to avoid CQL query size limits (process 50 at a time)
        batch_size = 50
        total_synced = 0
        total_skipped = 0
        total_permissions = 0
        has_failures = False

        for i in range(0, len(titles), batch_size):
            batch_titles = titles[i:i + batch_size]

            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.search_content_by_titles(
                    titles=batch_titles,
                    expand="version,space,history.lastUpdated,ancestors"
                )

                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(f"⚠️ Failed to search content by titles: {response.status if response else 'No response'}")
                    continue

                page = read_page(response.json(), listed_item_id)
                if page is None:
                    self.logger.warning(f"The content found by titles was not read in full (batch {i // batch_size + 1})")
                    has_failures = True
                    continue
                content_items = page.results

                # Extract api_base_url from response root for URL construction
                api_base_url = page.base

                if not content_items:
                    self.logger.debug(f"No content found for titles batch {i // batch_size + 1}")
                    continue

                # Process each content item
                records_with_permissions = []
                for item_data in content_items:
                    try:
                        item_id = item_data.get("id")
                        item_title = item_data.get("title")
                        item_type = item_data.get("type", "").lower()

                        if not item_id or not item_title:
                            continue

                        # Determine record type
                        if item_type == "page":
                            record_type = RecordType.CONFLUENCE_PAGE
                        elif item_type == "blogpost":
                            record_type = RecordType.CONFLUENCE_BLOGPOST
                        else:
                            self.logger.debug(f"Skipping unknown content type: {item_type}")
                            continue

                        # Check if record exists in database (respects sync filters)
                        existing_record = await self.data_entities_processor.get_record_by_external_id(
                            connector_id=self.connector_id,
                            external_record_id=item_id
                        )

                        if not existing_record:
                            # Record doesn't exist - it was filtered out during initial sync
                            self.logger.debug(
                                f"Skipping {item_type} '{item_title}' ({item_id}) - "
                                f"not in database (filtered out during sync)"
                            )
                            total_skipped += 1
                            continue

                        self.logger.debug(f"Updating permissions for {item_type}: {item_title} ({item_id})")

                        # Transform to WebpageRecord
                        webpage_record = self._transform_to_webpage_record(item_data, record_type, api_base_url=api_base_url)
                        if not webpage_record:
                            continue

                        # Fetch current permissions. None means unreadable — skip.
                        permissions = await self._fetch_page_permissions(item_id)
                        if permissions is None:
                            self.logger.warning(f"Restrictions for {item_id} could not be read; keeping what is stored")
                            has_failures = True
                            continue
                        total_permissions += len(permissions)

                        # A READ restriction keeps inheriting and is recorded as
                        # RESTRICTED instead; EDIT-only stays STRICT.
                        webpage_record.access_rule = (
                            AccessRule.RESTRICTED
                            if any(p.type == PermissionType.READ for p in permissions)
                            else AccessRule.STRICT
                        )

                        # Add to batch for update
                        records_with_permissions.append((webpage_record, permissions))
                        total_synced += 1

                    except Exception as item_error:
                        self.logger.error(f"❌ Failed to sync permissions for {item_data.get('title')}: {item_error}")
                        has_failures = True
                        continue

                # Update batch in database
                if records_with_permissions:
                    await self.data_entities_processor.on_new_records(records_with_permissions)
                    self.logger.info(f"Updated permissions for {len(records_with_permissions)} content items")

            except Exception as batch_error:
                self.logger.error(f"❌ Failed to process titles batch: {batch_error}")
                has_failures = True
                continue

        if has_failures:
            raise ValueError("Failed to sync permissions for some content items")

        if total_skipped > 0:
            self.logger.info(f"🔍 Skipped {total_skipped} items not in database (filtered during sync)")

        self.logger.info(f"✅ Permission sync complete. Items updated: {total_synced}, Permissions: {total_permissions}")

    async def _sync_content_permissions_by_ids(self, content_ids: list[str]) -> None:
        """
        Fetch content by IDs and sync their current permissions.

        IMPORTANT: This method ONLY updates permissions for records that already exist in the database.
        It will NOT create new records, ensuring sync filters are respected.

        For each content ID:
        1. Check if record exists in DB (by external_record_id)
        2. If exists: Fetch current content metadata and permissions, then update
        3. If not exists: Skip (record was filtered out during initial sync)

        Args:
            content_ids: List of Confluence content IDs to sync
        """
        if not content_ids:
            return

        # Deduplicate IDs
        unique_ids = list(set(content_ids))
        
        total_synced = 0
        total_skipped = 0
        total_permissions = 0
        has_failures = False

        self.logger.info(f"🔄 Syncing permissions for {len(unique_ids)} content items by ID")

        for content_id in unique_ids:
            try:
                # Check if record exists in database first (respects sync filters)
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=content_id
                )

                if not existing_record:
                    # Record doesn't exist - it was filtered out during initial sync
                    self.logger.debug(
                        f"Skipping content {content_id} - not in database (filtered out during sync)"
                    )
                    total_skipped += 1
                    continue

                # Fetch content metadata
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_content_v1(
                    content_id=content_id,
                    expand="version,space,history.lastUpdated,ancestors"
                )

                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    if response and response.status == HttpStatusCode.NOT_FOUND.value:
                        self.logger.info(f"Content {content_id} not found (likely deleted), skipping permission sync")
                        continue
                    self.logger.warning(
                        f"⚠️ Failed to fetch content {content_id}: "
                        f"{response.status if response else 'No response'}"
                    )
                    has_failures = True
                    continue

                item_data = response.json()
                item_title = item_data.get("title")
                item_type = item_data.get("type", "").lower()

                if not item_title:
                    self.logger.warning(f"⚠️ Content {content_id} has no title, skipping")
                    continue

                # Determine record type
                if item_type == "page":
                    record_type = RecordType.CONFLUENCE_PAGE
                elif item_type == "blogpost":
                    record_type = RecordType.CONFLUENCE_BLOGPOST
                else:
                    self.logger.debug(f"Skipping unknown content type: {item_type}")
                    continue

                self.logger.debug(f"Updating permissions for {item_type}: {item_title} ({content_id})")

                # Transform to WebpageRecord
                webpage_record = self._transform_to_webpage_record(item_data, record_type)
                if not webpage_record:
                    continue

                # Fetch current permissions. None means unreadable — skip.
                permissions = await self._fetch_page_permissions(content_id)
                if permissions is None:
                    self.logger.warning(f"Restrictions for {content_id} could not be read; keeping what is stored")
                    has_failures = True
                    continue
                total_permissions += len(permissions)

                # A READ restriction keeps inheriting and is recorded as
                # RESTRICTED instead; EDIT-only stays STRICT.
                webpage_record.access_rule = (
                    AccessRule.RESTRICTED
                    if any(p.type == PermissionType.READ for p in permissions)
                    else AccessRule.STRICT
                )
                webpage_record.rewrite_permissions = True

                # Update in database
                await self.data_entities_processor.on_new_records([(webpage_record, permissions)])
                # Its stored files and comments would otherwise keep the page's old access.
                await apply_page_access_to_dependents(
                    self.data_entities_processor,
                    self.connector_id,
                    content_id,
                    permissions,
                    inherits_space=webpage_record.inherit_permissions,
                )
                total_synced += 1

            except Exception as item_error:
                self.logger.error(f"❌ Failed to sync permissions for content {content_id}: {item_error}")
                has_failures = True
                continue

        if has_failures:
            raise ValueError("Failed to sync permissions for some content items")

        if total_skipped > 0:
            self.logger.info(f"🔍 Skipped {total_skipped} items not in database (filtered during sync)")

        self.logger.info(f"✅ Permission sync complete. Items updated: {total_synced}, Permissions: {total_permissions}")

    # Restrictions are read this many users and groups at a time, for at most this many pages.
    _RESTRICTION_PAGE = 200
    _RESTRICTION_MAX_PAGES = 50

    async def _fetch_page_permissions(self, page_id: str) -> Optional[list[Permission]]:
        """
        Read restrictions set on this page itself, as Permissions; None when they can't be read in full.

        ``GET /rest/api/content/{id}/restriction/byOperation/read`` is in the REST docs of every release from
        9.1.0 to 11.1.0 (https://developer.atlassian.com/server/confluence/rest/v910/api-group-content-restrictions/),
        unlike ``relevantViewRestrictions``, which 9.1.0 to 9.2.4 do not have. It lists only the page's own
        restrictions: "the inherited permissions are not listed"
        (https://jira.atlassian.com/browse/CONFSERVER-99749). Those on an ancestor stay on the ancestor, which
        this page inherits. Edit restrictions don't limit viewing and are not read.
        """
        seen: set[tuple[str, str]] = set()
        users: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []
        start = 0
        try:
            for _ in range(self._RESTRICTION_MAX_PAGES):
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_content_restriction_by_operation_v1(
                    page_id, "read", start=start, limit=self._RESTRICTION_PAGE
                )
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.error(
                        f"Could not read view permissions for page {page_id}: "
                        f"{response.status if response else 'No response'}"
                    )
                    return None
                data = response.json()
                restrictions = data.get("restrictions") if isinstance(data, dict) else None
                if not isinstance(restrictions, dict) or data.get("operation") != "read":
                    # A body that isn't the documented OperationRestriction is not "unrestricted".
                    self.logger.error(f"View permissions of page {page_id} came back in an unknown shape")
                    return None
                new = False
                next_starts: list[int] = []
                for kind, out, identify in (("user", users, user_key), ("group", groups, group_key)):
                    listing = restrictions.get(kind)
                    entries_page = read_page(listing, identify)
                    if entries_page is None:
                        # A listing that is missing, cut short, or names someone without an id is unread, not empty.
                        self.logger.error(f"View permissions of page {page_id} came back without a readable {kind} list")
                        return None
                    entries = entries_page.results
                    for entry in entries:
                        key = (kind, identify(entry))
                        if key not in seen:
                            seen.add(key)
                            new = True
                            out.append(entry)
                    # The page size Confluence used, which a system limit may set below ours. Each list goes on while
                    # it links onward or (PageResponseObject documents no links) comes back full; never past its rows.
                    size = listing.get("limit") if isinstance(listing.get("limit"), int) and listing["limit"] > 0 \
                        else self._RESTRICTION_PAGE
                    following = v1_next_start(listing, start, len(entries), size, use_link_offset=False)
                    if following is not None:
                        next_starts.append(following)
                if not next_starts:
                    break
                if not new:
                    # More is said to follow, yet the page named nobody new: a server ignoring start. Saving what
                    # it read as the whole allow-list could drop the rest; keep the stored access.
                    self.logger.error(f"View permissions of page {page_id} repeat a page; they can't be read to the end")
                    return None
                start = min(next_starts)
            else:
                self.logger.error(f"View permissions of page {page_id} have more than {self._RESTRICTION_MAX_PAGES} pages")
                return None

            permissions: list[Permission] = []
            if users or groups:
                permissions = await self._transform_page_restriction_to_permissions({
                    "operation": "read",
                    "restrictions": {"user": {"results": users}, "group": {"results": groups}},
                })
                # confluence-administrators "access all pages, including pages with view restrictions".
                permissions.extend(await self._group_permissions((SUPER_GROUP,)))
            self.logger.debug(f"Found {len(permissions)} view permissions for page {page_id}")
            return permissions

        except Exception as e:
            # Not []: an unreadable ACL is not an absent ACL. See the docstring.
            self.logger.error(
                f"Could not read view permissions for page {page_id}: {e}"
            )
            return None

    async def _fetch_all_attachments(self, content_id: str) -> tuple[list[dict[str, Any]], Optional[str]]:
        """
        Fetch all attachments for a content item using separate pagination.

        Used when inline attachment expansion is truncated (Confluence limits inline
        children expansion to ~5-25 items depending on version/config).

        Args:
            content_id: The page or blogpost ID

        Returns:
            Tuple of (list of attachment data dictionaries, api_base_url from response)
        """
        async def fetch(start: int, limit: int) -> object:
            datasource = await self._get_fresh_datasource()
            return await datasource.get_content_attachments_v1(
                content_id=content_id, start=start, limit=limit, expand="version,history,container"
            )

        listing = await read_all_pages(fetch, listed_item_id)
        if listing is None:
            # The attachments it did not read would read as gone to a full sync.
            self.logger.warning(f"The attachments of content {content_id} were not read in full")
            self._sync_read_incomplete = True
            raise ChildrenUnreadable(f"the attachments of content {content_id} were not read in full")
        return listing

    async def _fetch_attachment_file_records(
        self,
        comment_id: str,
        comment_record_type: RecordType,
        comment_node_id: str,
        parent_space_id: Optional[str],
        attachments_indexing_enabled: bool,
        permissions: list[Permission]
    ) -> list[tuple[FileRecord, list[Permission]]]:
        """
        Fetch and transform attachment file records for a comment.

        Args:
            comment_id: External record ID of the comment
            comment_record_type: RecordType.COMMENT or RecordType.INLINE_COMMENT
            comment_node_id: Internal record ID of the comment
            parent_space_id: Space ID from parent page
            attachments_indexing_enabled: Whether attachments should be indexed
            permissions: Permissions inherited from parent page

        Returns:
            List of (FileRecord, permissions) tuples
        """
        try:
            attachments, attachment_api_base_url = await self._fetch_all_attachments(comment_id)
            if not attachments:
                return []

            records_with_permissions = []
            for attachment_data in attachments:
                attachment_id = attachment_data.get("id")
                existing_attachment = None
                if attachment_id:
                    existing_attachment = await self.data_entities_processor.get_record_by_external_id(
                        connector_id=self.connector_id,
                        external_record_id=attachment_id,
                    )
                file_record = self._transform_to_attachment_file_record(
                    attachment_data=attachment_data,
                    parent_external_record_id=comment_id,
                    parent_external_record_group_id=parent_space_id,
                    parent_node_id=comment_node_id,
                    parent_record_type=comment_record_type,
                    api_base_url=attachment_api_base_url,
                    existing_record=existing_attachment,
                )
                if file_record:
                    # Apply indexing filter
                    if not attachments_indexing_enabled:
                        file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                    file_record.inherit_permissions = True
                    file_record.rewrite_permissions = True
                    records_with_permissions.append(synced(file_record, [], existing_attachment))

            return records_with_permissions

        except ChildrenUnreadable:
            raise
        except Exception as e:
            # One it could not save would read as gone to a full sync, and no later sync would read it again.
            self.logger.error(f"❌ Failed to fetch attachment file records for comment {comment_id}: {e}")
            self._sync_read_incomplete = True
            raise ChildrenUnreadable(f"the attachments of comment {comment_id} could not be processed") from e

    async def _fetch_comments_recursive(
        self,
        page_id: str,
        page_title: str,
        comment_type: str,
        page_permissions: list[Permission],
        parent_space_id: Optional[str],
        parent_type: str = "page",
        parent_node_id: Optional[str] = None,
        page_attachments: Optional[list[dict[str, Any]]] = None,
        attachments_indexing_enabled: bool = True
    ) -> list[tuple[Record, list[Permission]]]:
        """
        Recursively fetch all comments (footer or inline) for a page or blogpost.

        Fetches top-level comments and all nested replies in a flat list, plus their attachments.
        Each comment inherits permissions from the parent.

        Args:
            page_id: The page/blogpost ID
            page_title: The page/blogpost title (for logging)
            comment_type: "footer" or "inline"
            page_permissions: Permissions inherited from parent
            parent_space_id: Space ID for external_record_group_id
            parent_type: "page" or "blogpost" (determines which API to call)
            parent_node_id: Internal record ID of parent page
            page_attachments: List of page attachment data for resolving embedded filenames
            attachments_indexing_enabled: Whether comment attachments should be indexed

        Returns:
            List of tuples (Record, permissions list) for comments and their attachments
        """
        try:
            all_comments = []

            self.logger.debug(f"Fetching {comment_type} comments for {parent_type}: {page_title}")

            # v1: GET .../content/{id}/child/comment (footer + inline); filter by extensions.location
            async def fetch(start: int, limit: int) -> object:
                datasource = await self._get_fresh_datasource()
                return await datasource.get_content_comments_v1(
                    content_id=str(page_id), start=start, limit=limit, depth="",
                )

            listing = await read_all_pages(fetch, listed_item_id)
            if listing is None:
                # The ones it did not read would read as gone to a full sync: keep what is stored.
                self.logger.warning(f"The {comment_type} comments of {page_title} were not read in full")
                self._sync_read_incomplete = True
                raise ChildrenUnreadable(f"The {comment_type} comments of {page_title} were not read in full")
            comments_data, base_url = listing

            for comment_data in comments_data:
                loc = (comment_data.get("extensions") or {}).get("location") or "footer"
                if comment_type == "inline" and loc != "inline":
                    continue
                if comment_type == "footer" and loc == "inline":
                    continue

                try:
                    cid = comment_data.get("id")
                    if not cid:
                        continue
                    comment_id_str = str(cid)

                    existing_comment = await self.data_entities_processor.get_record_by_external_id(
                        connector_id=self.connector_id,
                        external_record_id=comment_id_str,
                    )

                    normalized = self._normalize_v1_comment_for_transform(comment_data, comment_type)
                    comment_record = self._transform_to_comment_record(
                        normalized,
                        page_id,
                        parent_space_id,
                        comment_type,
                        None,
                        base_url=base_url,
                        existing_record=existing_comment,
                        parent_node_id=parent_node_id,
                    )

                    if comment_record is None and (normalized.get("version") or {}).get("authorId"):
                        # It had what a comment record needs, so building it failed: unknown, not skipped. (One
                        # without an author, as an anonymous comment, is never stored, so skipping it loses nothing.)
                        self._sync_read_incomplete = True
                        raise ChildrenUnreadable(f"comment {comment_id_str} could not be built")
                    if comment_record:
                        comment_record.inherit_permissions = True
                        comment_record.rewrite_permissions = True
                        all_comments.append(synced(comment_record, [], existing_comment))

                        # Sync comment attachments (explicit child attachments)
                        comment_record_type = RecordType.INLINE_COMMENT if comment_type == "inline" else RecordType.COMMENT
                        comment_file_records = await self._fetch_attachment_file_records(
                            comment_id=comment_id_str,
                            comment_record_type=comment_record_type,
                            comment_node_id=comment_record.id,
                            parent_space_id=parent_space_id,
                            attachments_indexing_enabled=attachments_indexing_enabled,
                            permissions=page_permissions
                        )
                        all_comments.extend(comment_file_records)

                        # Extract and resolve embedded attachments from comment body.storage
                        body = comment_data.get("body", {})
                        storage = body.get("storage", {})
                        body_storage_html = storage.get("value", "")
                        
                        if body_storage_html:
                            embedded_filenames = self._extract_storage_attachment_filenames(body_storage_html)
                            
                            if embedded_filenames:
                                # Build combined attachment list for resolution (comment attachments + page attachments)
                                comment_attachments_data, comment_api_base_url = await self._fetch_all_attachments(comment_id_str)
                                # Use base_url from parent comment list response if comment attachments don't have one
                                effective_base_url = comment_api_base_url or base_url
                                combined_attachments = comment_attachments_data + (page_attachments or [])
                                
                                # Track already-synced attachment IDs to avoid duplicates
                                synced_attachment_ids = {
                                    rec[0].external_record_id 
                                    for rec in comment_file_records
                                }
                                
                                # Resolve each embedded filename and create FileRecord if not already synced
                                for filename in embedded_filenames:
                                    attachment_id = self._resolve_attachment_by_filename(filename, combined_attachments)
                                    
                                    if attachment_id and attachment_id not in synced_attachment_ids:
                                        # Find the attachment data
                                        attachment_data = next(
                                            (att for att in combined_attachments if att.get("id") == attachment_id),
                                            None
                                        )
                                        
                                        if attachment_data:
                                            # Check if attachment already exists in DB (e.g., page attachment)
                                            existing_attachment = await self.data_entities_processor.get_record_by_external_id(
                                                connector_id=self.connector_id,
                                                external_record_id=attachment_id
                                            )
                                            
                                            if not existing_attachment:
                                                # Create FileRecord for embedded attachment
                                                file_record = self._transform_to_attachment_file_record(
                                                    attachment_data=attachment_data,
                                                    parent_external_record_id=comment_id_str,
                                                    parent_external_record_group_id=parent_space_id,
                                                    parent_node_id=comment_record.id,
                                                    parent_record_type=comment_record_type,
                                                    api_base_url=effective_base_url
                                                )
                                                
                                                if file_record:
                                                    if not attachments_indexing_enabled:
                                                        file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                                                    file_record.inherit_permissions = True
                                                    file_record.rewrite_permissions = True
                                                    all_comments.append((file_record, []))
                                                    synced_attachment_ids.add(attachment_id)

                    children = await self._fetch_comment_children_recursive(
                        comment_id_str,
                        comment_type,
                        page_id,
                        parent_space_id,
                        page_permissions,
                        parent_node_id=parent_node_id,
                        page_attachments=page_attachments,
                        attachments_indexing_enabled=attachments_indexing_enabled
                    )
                    all_comments.extend(children)

                except ChildrenUnreadable:
                    raise
                except Exception as comment_error:
                    # Dropping it would save the rest as the whole list: the page is synced again by id instead.
                    self.logger.error(f"❌ Failed to process comment {comment_data.get('id')}: {comment_error}")
                    self._sync_read_incomplete = True
                    raise ChildrenUnreadable(f"comment {comment_data.get('id')} could not be processed") from comment_error


            self.logger.debug(f"✓ Fetched {len(all_comments)} {comment_type} comments (including replies) for page {page_title}")
            return all_comments

        except ChildrenUnreadable:
            raise
        except Exception as e:
            self.logger.error(f"❌ Failed to fetch {comment_type} comments for page {page_title}: {e}")
            self._sync_read_incomplete = True
            raise ChildrenUnreadable(f"the {comment_type} comments of {page_title} could not be read") from e

    async def _fetch_comment_children_recursive(
        self,
        comment_id: str,
        comment_type: str,
        page_id: str,
        parent_space_id: Optional[str],
        page_permissions: list[Permission],
        parent_node_id: Optional[str] = None,
        page_attachments: Optional[list[dict[str, Any]]] = None,
        attachments_indexing_enabled: bool = True
    ) -> list[tuple[Record, list[Permission]]]:
        """
        Recursively fetch all children (replies) of a comment.

        Args:
            comment_id: The parent comment ID
            comment_type: "footer" or "inline"
            page_id: The parent page ID
            parent_space_id: Space ID for external_record_group_id
            page_permissions: Permissions inherited from parent page
            parent_node_id: Internal record ID of parent page
            page_attachments: List of page attachment data for resolving embedded filenames
            attachments_indexing_enabled: Whether comment attachments should be indexed

        Returns:
            List of tuples (Record, permissions list) for comments and their attachments
        """
        try:
            all_children = []

            async def fetch(start: int, limit: int) -> object:
                datasource = await self._get_fresh_datasource()
                return await datasource.get_content_comments_v1(
                    content_id=str(comment_id), start=start, limit=limit, depth="",
                )

            listing = await read_all_pages(fetch, listed_item_id)
            if listing is None:
                # The ones it did not read would read as gone to a full sync: keep what is stored.
                self.logger.warning(f"The replies to comment {comment_id} were not read in full")
                self._sync_read_incomplete = True
                raise ChildrenUnreadable(f"The replies to comment {comment_id} were not read in full")
            children_data, base_url = listing

            for child_data in children_data:
                try:
                    cid = child_data.get("id")
                    if not cid:
                        continue
                    child_id_str = str(cid)

                    existing_child = await self.data_entities_processor.get_record_by_external_id(
                        connector_id=self.connector_id,
                        external_record_id=child_id_str,
                    )

                    normalized = self._normalize_v1_comment_for_transform(child_data, comment_type)
                    child_record = self._transform_to_comment_record(
                        normalized,
                        page_id,
                        parent_space_id,
                        comment_type,
                        comment_id,
                        base_url=base_url,
                        existing_record=existing_child,
                        parent_node_id=parent_node_id,
                    )

                    if child_record is None and (normalized.get("version") or {}).get("authorId"):
                        # It had what a comment record needs, so building it failed: unknown, not skipped. (One
                        # without an author, as an anonymous comment, is never stored, so skipping it loses nothing.)
                        self._sync_read_incomplete = True
                        raise ChildrenUnreadable(f"comment {child_id_str} could not be built")
                    if child_record:
                        child_record.inherit_permissions = True
                        child_record.rewrite_permissions = True
                        all_children.append(synced(child_record, [], existing_child))

                        # Sync comment attachments (explicit child attachments)
                        child_record_type = RecordType.INLINE_COMMENT if comment_type == "inline" else RecordType.COMMENT
                        child_file_records = await self._fetch_attachment_file_records(
                            comment_id=child_id_str,
                            comment_record_type=child_record_type,
                            comment_node_id=child_record.id,
                            parent_space_id=parent_space_id,
                            attachments_indexing_enabled=attachments_indexing_enabled,
                            permissions=page_permissions
                        )
                        all_children.extend(child_file_records)

                        # Extract and resolve embedded attachments from comment body.storage
                        body = child_data.get("body", {})
                        storage = body.get("storage", {})
                        body_storage_html = storage.get("value", "")
                        
                        if body_storage_html:
                            embedded_filenames = self._extract_storage_attachment_filenames(body_storage_html)
                            
                            if embedded_filenames:
                                # Build combined attachment list for resolution
                                child_attachments_data, child_api_base_url = await self._fetch_all_attachments(child_id_str)
                                # Use base_url from parent comment list response if child attachments don't have one
                                effective_base_url = child_api_base_url or base_url
                                combined_attachments = child_attachments_data + (page_attachments or [])
                                
                                # Track already-synced attachment IDs
                                synced_attachment_ids = {
                                    rec[0].external_record_id 
                                    for rec in child_file_records
                                }
                                
                                # Resolve each embedded filename and create FileRecord if not already synced
                                for filename in embedded_filenames:
                                    attachment_id = self._resolve_attachment_by_filename(filename, combined_attachments)
                                    
                                    if attachment_id and attachment_id not in synced_attachment_ids:
                                        # Find the attachment data
                                        attachment_data = next(
                                            (att for att in combined_attachments if att.get("id") == attachment_id),
                                            None
                                        )
                                        
                                        if attachment_data:
                                            # Check if attachment already exists in DB
                                            existing_attachment = await self.data_entities_processor.get_record_by_external_id(
                                                connector_id=self.connector_id,
                                                external_record_id=attachment_id
                                            )
                                            
                                            if not existing_attachment:
                                                # Create FileRecord for embedded attachment
                                                file_record = self._transform_to_attachment_file_record(
                                                    attachment_data=attachment_data,
                                                    parent_external_record_id=child_id_str,
                                                    parent_external_record_group_id=parent_space_id,
                                                    parent_node_id=child_record.id,
                                                    parent_record_type=child_record_type,
                                                    api_base_url=effective_base_url
                                                )
                                                
                                                if file_record:
                                                    if not attachments_indexing_enabled:
                                                        file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                                                    file_record.inherit_permissions = True
                                                    file_record.rewrite_permissions = True
                                                    all_children.append((file_record, []))
                                                    synced_attachment_ids.add(attachment_id)

                    grandchildren = await self._fetch_comment_children_recursive(
                        child_id_str,
                        comment_type,
                        page_id,
                        parent_space_id,
                        page_permissions,
                        parent_node_id=parent_node_id,
                        page_attachments=page_attachments,
                        attachments_indexing_enabled=attachments_indexing_enabled
                    )
                    all_children.extend(grandchildren)

                except ChildrenUnreadable:
                    raise
                except Exception as child_error:
                    # Dropping it would save the rest as the whole list: the page is synced again by id instead.
                    self.logger.error(f"❌ Failed to process child comment {child_data.get('id')}: {child_error}")
                    self._sync_read_incomplete = True
                    raise ChildrenUnreadable(f"reply {child_data.get('id')} could not be processed") from child_error


            return all_children

        except ChildrenUnreadable:
            raise
        except Exception as e:
            self.logger.error(f"❌ Failed to fetch children for comment {comment_id}: {e}")
            self._sync_read_incomplete = True
            raise ChildrenUnreadable(f"the replies to comment {comment_id} could not be read") from e

    def _transform_to_comment_record(
        self,
        comment_data: dict[str, Any],
        page_id: str,
        parent_space_id: Optional[str],
        comment_type: str,
        parent_comment_id: Optional[str],
        base_url: Optional[str] = None,
        existing_record: Optional[Record] = None,
        parent_node_id: Optional[str] = None
    ) -> Optional[CommentRecord]:
        """
        Transform Confluence comment data to CommentRecord entity.

        Args:
            comment_data: Raw comment data from Confluence API
            page_id: Parent page external_record_id
            parent_space_id: Space ID from parent page
            comment_type: "footer" or "inline"
            parent_comment_id: Parent comment ID (None for top-level comments)
            base_url: Base URL from response level (v2 API) - if None, will extract from _links.self (v1 API)
            existing_record: Optional existing record to check for updates
            parent_node_id: Internal record ID of parent page

        Returns:
            CommentRecord object or None if transformation fails
        """
        try:
            comment_id = comment_data.get("id")
            title = comment_data.get("title", "")

            if not comment_id:
                return None

            # Extract author accountId
            author = comment_data.get("version", {}).get("authorId")
            if not author:
                self.logger.warning(f"Comment {comment_id} has no author - skipping")
                return None

            # Parse timestamps
            source_created_at = None

            created_at_str = comment_data.get("version", {}).get("createdAt")
            if created_at_str:
                source_created_at = self._parse_confluence_datetime(created_at_str)

            # Extract resolution status (for inline comments)
            resolution_status = None
            if comment_type == "inline":
                is_resolved = comment_data.get("resolutionStatus", False)
                resolution_status = "resolved" if is_resolved else "open"

            # Extract inline original selection (for inline comments)
            inline_original_selection = None
            if comment_type == "inline":
                inline_properties = comment_data.get("properties", {})
                if inline_properties:
                    inline_original_selection = inline_properties.get("inlineOriginalSelection")

            # Determine parent record ID and type
            parent_external_record_id = parent_comment_id if parent_comment_id else page_id
            parent_record_type = RecordType.COMMENT if parent_comment_id else RecordType.WEBPAGE

            # Determine record ID and version
            is_new = existing_record is None
            comment_record_id = str(uuid.uuid4()) if is_new else existing_record.id

            version_number = comment_data.get("version", {}).get("number", 0)

            # Calculate version based on changes
            record_version = 0
            if not is_new:
                # Check if content changed (version number changed)
                if str(version_number) != existing_record.external_revision_id:
                    record_version = existing_record.version + 1
                else:
                    record_version = existing_record.version

            # Construct web URL for comment
            links = comment_data.get("_links", {})
            web_url = self._construct_web_url(links, base_url)

            return CommentRecord(
                id=comment_record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=title,
                record_type=RecordType.INLINE_COMMENT if comment_type == "inline" else RecordType.COMMENT,
                external_record_id=comment_id,
                external_revision_id=str(version_number) if version_number else None,
                version=record_version,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                mime_type=MimeTypes.HTML.value,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=parent_record_type,
                external_record_group_id=parent_space_id,
                record_group_type=RecordGroupType.CONFLUENCE_SPACES,
                source_created_at=source_created_at,
                source_updated_at=source_created_at,
                weburl=web_url,
                author_source_id=author,
                resolution_status=resolution_status,
                comment_selection=inline_original_selection,
                is_dependent_node=True,  # Comments are dependent nodes
                parent_node_id=parent_node_id,  # Internal record ID of parent page
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform comment: {e}")
            return None

    def _construct_web_url(self, links: dict[str, Any], base_url: Optional[str] = None) -> Optional[str]:
        """
        Construct web URL from _links dictionary.

        Supports both v1 and v2 API response formats:
        - v2 API: base_url is at response level (passed as parameter)
        - v1 API: base_url needs to be extracted from _links.self

        Args:
            links: The _links dictionary from API response
            base_url: Optional base URL from response level (v2 API)

        Returns:
            Constructed web URL or None if not possible
        """
        web_path = links.get("webui")
        if not web_path:
            return None

        # Use base_url from parameter (v2 API - from response level)
        if base_url:
            return f"{base_url}{web_path}"

        # Fall back to v1 format (extract from _links.self)
        self_link = links.get("self")
        if self_link and "://" in self_link:
            # Cloud pattern: /wiki/
            if "/wiki/" in self_link:
                extracted_base_url = self_link.split("/wiki/")[0] + "/wiki"
                return f"{extracted_base_url}{web_path}"
            # DC pattern: /rest/api/
            if "/rest/api/" in self_link:
                extracted_base_url = self_link.split("/rest/api/")[0]
                return f"{extracted_base_url}{web_path}"

        return None

    def _normalize_v1_comment_for_transform(
        self, comment_data: dict[str, Any], comment_type: str
    ) -> dict[str, Any]:
        """Map v1 REST comment JSON into fields ``_transform_to_comment_record`` expects (v2-oriented)."""
        normalized = dict(comment_data)
        if normalized.get("id") is not None:
            normalized["id"] = str(normalized["id"])
        version = dict(comment_data.get("version") or {})
        by = version.get("by") or {}
        if by and not version.get("authorId"):
            version["authorId"] = (
                by.get("accountId") or by.get("username") or by.get("userKey") or by.get("key") or ""
            )
        if version.get("when") and not version.get("createdAt"):
            version["createdAt"] = version["when"]
        if version.get("number") is None:
            version["number"] = 1
        normalized["version"] = version

        extensions = comment_data.get("extensions") or {}
        if comment_type == "inline":
            ip = extensions.get("inlineProperties") or {}
            props = dict(comment_data.get("properties") or {})
            if ip.get("originalSelection") is not None:
                props["inlineOriginalSelection"] = ip.get("originalSelection")
            normalized["properties"] = props
            res = extensions.get("resolution")
            if isinstance(res, dict) and "resolved" in res:
                normalized["resolutionStatus"] = bool(res.get("resolved"))
        return normalized

    @staticmethod
    def _split_pagination_token(token: Optional[str]) -> tuple[Optional[int], Optional[str]]:
        """
        Split a pagination token into offset (int) or cursor (str) components.
        
        Handles both offset-based pagination (Data Center, Cloud v1) and 
        cursor-based pagination (Cloud v2).
        
        Args:
            token: Pagination token from _links.next (could be "123" or "base64cursor")
            
        Returns:
            Tuple of (start_offset, cursor_token) where one is None
        """
        if not token:
            return None, None
        try:
            return int(token), None
        except (TypeError, ValueError):
            return None, token

    def _pagination_token_from_next_link(self, next_link: Optional[str]) -> Optional[str]:
        """Return ``cursor`` or ``start`` token from a v1/v2 ``_links.next`` URL for filter pagination."""
        if not next_link:
            return None
        try:
            parsed = urlparse(next_link)
            qp = parse_qs(parsed.query)
            if qp.get("cursor"):
                return qp.get("cursor", [None])[0]
            if qp.get("start"):
                return qp.get("start", [None])[0]
            return None
        except Exception:
            return None

    @staticmethod
    def _parse_server_version_numbers(data: dict) -> tuple[int, ...]:
        """Parse ``versionNumbers`` or dotted ``version`` from server-information JSON."""
        version_numbers = data.get("versionNumbers") or []
        if isinstance(version_numbers, list) and version_numbers:
            return tuple(int(v) for v in version_numbers)

        version_str = data.get("version")
        if isinstance(version_str, str) and version_str:
            parts = [int(part) for part in version_str.split(".") if part.isdigit()]
            if parts:
                return tuple(parts)

        return ()

    @staticmethod
    def _extract_storage_attachment_filenames(body_storage_html: str) -> list[str]:
        """
        Extract attachment filenames from Confluence storage HTML.
        
        Parses ri:attachment tags with ri:filename attributes from comment/page body.
        Example: <ri:attachment ri:filename="Screenshot 2025-10-09 104312.PNG" />
        
        Args:
            body_storage_html: HTML content from body.storage.value
            
        Returns:
            Deduplicated list of filenames found in the HTML
        """
        if not body_storage_html:
            return []
        
        # Match ri:filename="..." in ri:attachment tags
        # Handles both self-closing tags and nested within ac:image
        pattern = r'ri:filename="([^"]+)"'
        matches = re.findall(pattern, body_storage_html)
        
        # Dedupe while preserving order
        seen = set()
        filenames = []
        for filename in matches:
            if filename not in seen:
                seen.add(filename)
                filenames.append(filename)
        
        return filenames

    @staticmethod
    def _resolve_attachment_by_filename(
        filename: str,
        attachments: list[dict[str, Any]]
    ) -> Optional[str]:
        """
        Resolve attachment ID by filename from an attachment list.
        
        Matches attachment["title"] case-insensitively (same logic as Cloud connector).
        
        Args:
            filename: Filename to search for (from ri:filename)
            attachments: List of attachment data dictionaries with "id" and "title" keys
            
        Returns:
            Attachment external_record_id (e.g., "att123") if found, None otherwise
        """
        if not filename or not attachments:
            return None
        
        filename_lower = filename.lower()
        for attachment in attachments:
            attachment_title = attachment.get("title", "")
            if attachment_title.lower() == filename_lower:
                return attachment.get("id")
        
        return None

    @staticmethod
    def _resolve_page_id_from_comment_json(
        comment_data: dict[str, Any],
        fallback_parent_id: Optional[str] = None
    ) -> Optional[str]:
        """
        Extract parent page/blogpost ID from comment JSON.
        
        Args:
            comment_data: Comment JSON from Confluence API
            fallback_parent_id: Optional fallback ID (from record.parent_external_record_id)
            
        Returns:
            Page ID if found, None otherwise
        """
        container = comment_data.get("container") or {}
        if container.get("type") in ("page", "blogpost"):
            page_id = container.get("id")
            if page_id:
                return str(page_id)
        
        return fallback_parent_id

    async def _resolve_attachment_parent_context(
        self,
        record: Record,
        attachment_data: Optional[dict[str, Any]] = None
    ) -> Optional[tuple[str, RecordType, Optional[str], str]]:
        """
        Resolve attachment parent context for reindex.
        
        Args:
            record: FileRecord being reindexed
            attachment_data: Optional attachment metadata from API (may contain container info)
            
        Returns:
            Tuple of (immediate_parent_external_id, parent_record_type, parent_node_id, page_id_for_permissions)
            or None if resolution fails
        """
        try:
            immediate_parent_id = record.parent_external_record_id
            if not immediate_parent_id:
                self.logger.warning(f"Attachment {record.external_record_id} has no parent_external_record_id")
                return None
            
            # Determine parent_record_type (default to WEBPAGE for legacy records)
            parent_record_type = record.parent_record_type or RecordType.WEBPAGE
            
            # Page parent case
            if parent_record_type == RecordType.WEBPAGE:
                parent_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=immediate_parent_id
                )
                parent_node_id = parent_record.id if parent_record else None
                return (immediate_parent_id, parent_record_type, parent_node_id, immediate_parent_id)
            
            # Comment parent case
            if parent_record_type in (RecordType.COMMENT, RecordType.INLINE_COMMENT):
                # Get comment's internal node ID
                comment_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=immediate_parent_id
                )
                parent_node_id = comment_record.id if comment_record else None
                
                # Resolve page ID for permissions
                page_id = None
                
                # Try to extract from attachment_data container if available
                if attachment_data:
                    container = attachment_data.get("container") or {}
                    if container.get("type") in ("page", "blogpost"):
                        page_id = str(container.get("id")) if container.get("id") else None
                
                # If not found, fetch comment to get container
                if not page_id:
                    datasource = await self._get_fresh_datasource()
                    response = await datasource.get_content_v1(
                        content_id=str(immediate_parent_id),
                        expand="container"
                    )
                    if response and response.status == HttpStatusCode.SUCCESS.value:
                        comment_data = response.json()
                        page_id = self._resolve_page_id_from_comment_json(comment_data)
                
                # Final fallback: check record's parent if it's a WEBPAGE
                if not page_id and comment_record:
                    if comment_record.parent_record_type == RecordType.WEBPAGE:
                        page_id = comment_record.parent_external_record_id
                
                if not page_id:
                    self.logger.warning(
                        f"Attachment {record.external_record_id}: could not resolve page ID from comment {immediate_parent_id}"
                    )
                    return None
                
                return (immediate_parent_id, parent_record_type, parent_node_id, page_id)
            
            self.logger.warning(
                f"Attachment {record.external_record_id}: unsupported parent_record_type {parent_record_type}"
            )
            return None
            
        except Exception as e:
            self.logger.error(
                f"Error resolving attachment parent context for {record.external_record_id}: {e}",
                exc_info=True
            )
            return None

    async def _get_server_version(self) -> tuple[int, ...]:
        """
        Get Confluence server version as tuple (e.g. (9, 1, 0)).

        Caches the result after first call. Used to check if DC version supports
        certain endpoints (e.g. space permissions REST requires DC 9.1+).

        Returns:
            Version tuple like (9, 1, 0) for DC 9.1.0, or (0,) if probe fails.
        """
        if self._server_version is not None:
            return self._server_version

        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_server_information()

            if response and response.status == HttpStatusCode.SUCCESS.value:
                data = response.json()
                parsed_version = self._parse_server_version_numbers(data)
                if parsed_version:
                    self._server_version = parsed_version
                    version_str = data.get("version", "unknown")
                    deployment_type = data.get("deploymentType", "unknown")
                    self.logger.info(
                        f"Confluence server version: {version_str} ({deployment_type}), "
                        f"parsed as {self._server_version}"
                    )
                    return self._server_version

            # Fallback: assume modern version if probe fails
            self.logger.warning(
                "Failed to probe Confluence server version, assuming modern (>= 9.1)"
            )
            self._server_version = (9, 1, 0)
            self._server_version_unreadable = True
            return self._server_version

        except Exception as e:
            self.logger.warning(
                f"Error probing Confluence server version: {e}, assuming modern (>= 9.1)"
            )
            self._server_version = (9, 1, 0)
            self._server_version_unreadable = True
            return self._server_version

    async def _fetch_space_permissions(
        self, space_key_or_id: str, space_name: str, space_id: Optional[str] = None
    ) -> Optional[list[Permission]]:
        """Fetch space permissions using v1 (DC) or v2 (Cloud) API based on USE_DATA_CENTER_APIS.

        When USE_DATA_CENTER_APIS = True (Data Center mode):
          Uses ``GET /wiki/rest/api/space/{spaceKey}/permissions`` (v1).
          Response is a flat JSON array — no pagination needed.
          Each entry has subjects.user/group lists with "operation" field.

          **DC version check:** This endpoint requires DC 9.1+ (CONFSERVER-78176).
          On older DC instances, raises explicit error instead of silently dropping permissions.

        When USE_DATA_CENTER_APIS = False (Cloud mode):
          Uses ``GET /wiki/api/v2/spaces/{id}/permissions`` (v2).
          Response has cursor-paginated {"results": [...]} structure.
          Each entry has principal.id + operation.key fields.

        Args:
            space_key_or_id: Space key (for v1) or space ID (for v2)
            space_name: Space name for logging
            space_id: Optional numeric space ID (required for v2 Cloud mode)

        Returns:
            The space's permissions, or None when they could not be read.
        """
        try:
            permissions: list[Permission] = []
            datasource = await self._get_fresh_datasource()

            if USE_DATA_CENTER_APIS:
                # Check DC version first
                server_version = await self._get_server_version()
                if server_version < (9, 1):
                    version_str = ".".join(map(str, server_version))
                    self.logger.error(
                        f"❌ Confluence Data Center version {version_str} does not support "
                        f"REST space permissions (requires 9.1+, CONFSERVER-78176). "
                        f"Space '{space_name}' will have no permissions. "
                        f"Upgrade DC to 9.1+ or implement JSON-RPC fallback."
                    )
                    # A permanent limit of this server, not a failed read: there are no grants to keep.
                    return []

                # DC v1: GET /rest/api/space/{key}/permissions (no pagination)
                response = await datasource.get_space_permissions_v1(space_key=space_key_or_id)

                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(
                        "Failed to fetch space permissions for %s (HTTP %s)",
                        space_name,
                        response.status if response else "no response",
                    )
                    return None

                perm_entries = response.json()
                if not isinstance(perm_entries, list):
                    # A body that isn't the documented list is unread, not "no grants": the space keeps its stored grants.
                    self.logger.warning(
                        "Unexpected space permissions response shape for %s: expected list, got %s",
                        space_name,
                        type(perm_entries).__name__,
                    )
                    return None

                grants: list[tuple[dict[str, Any], str, Optional[str]]] = []
                for entry in perm_entries:
                    subjects = self._space_permission_subjects(entry)
                    if subjects is None:
                        # An entry it can't read may grant someone: the space keeps its stored grants this run.
                        self.logger.error("A space permission of %s came back in an unknown shape; its stored access is kept", space_name)
                        return None
                    grants.extend(subjects)
                # "View gives you permission to access the content in this space"
                # (https://confluence.atlassian.com/doc/space-permissions-overview-139521.html): another space
                # permission held without View opens nothing.
                viewers = {
                    self._space_subject_key(subject) for subject, operation_key, target_type in grants
                    if operation_key == "read" and target_type == "space"
                }
                for subject, operation_key, target_type in grants:
                    if self._space_subject_key(subject) in viewers:
                        permissions.extend(
                            await self._transform_v1_space_permission_entry(subject, operation_key, target_type)
                        )
                # confluence-administrators "access all spaces", whatever the space's own permissions say.
                permissions.extend(await self._group_permissions((SUPER_GROUP,)))

            else:
                # Cloud v2: GET /api/v2/spaces/{id}/permissions (cursor-paginated)
                if not space_id:
                    self.logger.warning(
                        "Cannot fetch Cloud v2 space permissions: space_id missing for %s", space_name
                    )
                    return None  # unread, not "no grants": the space keeps its stored ones

                try:
                    space_id_int = int(space_id)
                except (TypeError, ValueError):
                    self.logger.warning(
                        "Cannot fetch Cloud v2 space permissions: non-numeric space_id %r for %s",
                        space_id,
                        space_name,
                    )
                    return None  # unread, not "no grants": the space keeps its stored ones

                batch_size = 100
                cursor: Optional[str] = None

                while True:
                    response = await datasource.get_space_permissions_assignments(
                        id=space_id_int,
                        limit=batch_size,
                        cursor=cursor,
                    )

                    if not response or response.status != HttpStatusCode.SUCCESS.value:
                        self.logger.warning(
                            "Failed to fetch Cloud v2 space permissions for %s (HTTP %s)",
                            space_name,
                            response.status if response else "no response",
                        )
                        return None

                    page = read_page(response.json(), listed_principal_id)
                    if page is None:
                        self.logger.warning("Cloud v2 space permissions of %s were not read in full", space_name)
                        return None
                    permissions_data = page.results

                    if not permissions_data:
                        break

                    for perm_data in permissions_data:
                        permission = await self._transform_v2_space_permission(perm_data)
                        if permission:
                            permissions.append(permission)

                    next_url = page.next_url
                    if not next_url:
                        break

                    cursor = self._extract_cursor_from_next_link(next_url)
                    if not cursor:
                        # A next page it can't follow: the grants after it are unread, not absent.
                        self.logger.warning("Cloud v2 space permissions of %s: the next page can't be followed", space_name)
                        return None

            return permissions

        except Exception as e:
            self.logger.error(
                "Failed to fetch permissions for space %s: %s",
                space_name,
                e,
                exc_info=True,
            )
            return None

    def _extract_cursor_from_next_link(self, next_url: str) -> Optional[str]:
        """
        Extract cursor value from _links.next URL.

        Args:
            next_url: The next URL from API response
            Example: "/wiki/api/v2/spaces?limit=20&cursor=eyJ..."

        Returns:
            Cursor string or None if not found
        """
        try:
            if not next_url:
                return None

            parsed = urlparse(next_url)
            query_params = parse_qs(parsed.query)

            # Get cursor value (could be list if multiple, take first)
            cursor_values = query_params.get("cursor", [])
            if cursor_values:
                return cursor_values[0]

            return None

        except Exception as e:
            self.logger.error(f"❌ Failed to extract cursor from URL '{next_url}': {e}")
            return None

    @staticmethod
    def _space_permission_subjects(entry: object) -> Optional[list[tuple[dict[str, Any], str, Optional[str]]]]:
        """Each (subject, operation key, target type) one space permission entry grants; None for an entry of
        neither shape.

        Every published Data Center spec (9.1.0 to 11.1.0) documents ``SpacePermission`` as one ``subject`` and
        ``operation: {targetType, operationKey}``
        (https://developer.atlassian.com/server/confluence/11.1.0.swagger.v3.json). Confluence Cloud's v1 shape,
        bundled ``subjects.user/group.results`` with ``operation.operation`` and ``anonymousAccess``, is read the
        same way, so neither shape can grant past the View check.
        """
        if not isinstance(entry, dict) or not isinstance(entry.get("operation"), dict):
            return None
        operation = entry["operation"]
        operation_key = operation.get("operationKey") or operation.get("operation")
        if not isinstance(operation_key, str) or not operation_key:
            return None
        target_type = operation.get("targetType")
        if isinstance(entry.get("subject"), dict):
            subject = entry["subject"]
            identify = {"user": user_key, "group": group_key}.get(subject.get("type"))
            if identify is not None and not identify(subject):
                return None  # a user or group it can't name is unread, not nobody
            subjects = [subject]
        elif isinstance(entry.get("subjects"), dict) or entry.get("anonymousAccess") is True:
            bundled = entry.get("subjects") or {}
            subjects = []
            for kind, identify in (("user", user_key), ("group", group_key)):
                # A listing that isn't there names nobody of that kind; one that is there must be read in full, and
                # each subject in it must say who it is.
                listing = read_page(bundled.get(kind, {"results": []}), identify)
                if listing is None:
                    return None
                subjects += [{**r, "type": kind} for r in listing.results]
            if entry.get("anonymousAccess") is True:
                subjects.append({"type": "anonymous"})
        else:
            return None
        return [(subject, operation_key, target_type) for subject in subjects]

    @staticmethod
    def _space_subject_key(subject: object) -> Optional[tuple[str, str]]:
        """Who a space permission names: (type, user key or group name)."""
        if not isinstance(subject, dict):
            return None
        kind = subject.get("type")
        if kind == "user":
            return kind, str(subject.get("userKey") or subject.get("key") or subject.get("accountId")
                             or subject.get("username") or "")
        if kind == "group":
            return kind, str(subject.get("name") or subject.get("id") or "")
        return str(kind), ""

    async def _can_use_holders(self) -> Optional[set[str]]:
        """The source ids of the users who hold "Can use", directly or through a group; None when they can't be
        read in full. Group members come from GET /rest/api/group/{name}/member, read page by page."""
        datasource = await self._get_fresh_datasource()
        response = await datasource.get_global_permissions_v1()
        entries = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
        if not isinstance(entries, list):
            self.logger.error("Could not read who holds the Confluence \"Can use\" permission; no user is linked this run")
            return None
        holders: set[str] = set()
        for entry in entries:
            operation = (entry or {}).get("operation") or {}
            if (operation.get("targetType"), operation.get("operationKey")) != ("application", "use"):
                continue
            subject = (entry or {}).get("subject") or {}
            if subject.get("type") == "user" and (subject.get("userKey") or subject.get("key")):
                holders.add(str(subject.get("userKey") or subject.get("key")))
            elif subject.get("type") == "group" and subject.get("name"):
                start = 0
                listed_members: set = set()
                while True:
                    response = await datasource.get_group_members_by_name(group_name=subject["name"], start=start, limit=200)
                    data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
                    member_page = read_page(data, user_key)
                    if member_page is None:
                        self.logger.error(f"Could not read the members of {subject['name']}, which holds \"Can use\"")
                        return None
                    members = member_page.results
                    if repeats(members, user_key, listed_members):
                        self.logger.error(f"The members of {subject['name']}, which holds \"Can use\", repeat a page")
                        return None
                    holders.update(user_key(m) for m in members)
                    try:
                        next_start = v1_next_start(data, start, len(members), 200, use_link_offset=False)
                    except ValueError as e:
                        self.logger.error(f"The members of {subject['name']}, which holds \"Can use\", were cut short: {e}")
                        return None
                    if next_start is None:
                        break
                    start = next_start
        if self._authenticated_source_user_id and self._authenticated_source_user_id not in holders:
            # The account the connector signs in with holds "Can use", or it could not have logged in: a list that
            # leaves it out is not the one the docs describe.
            self.logger.error("The \"Can use\" list leaves out the connector's own account; no user is linked this run")
            return None
        return holders

    async def _group_permissions(self, names: tuple[str, ...]) -> list[Permission]:
        """READ for each of these groups that the user sync saved; a group it didn't save grants nothing."""
        out = []
        for name in names:
            permission = await self._create_permission_from_principal("group", name, PermissionType.READ)
            if permission:
                out.append(permission)
        return out

    async def _logged_in_user_permissions(self) -> list[Permission]:
        """Who an anonymous View reaches: "allowing anonymous access in a space will allow all logged in users to
        see that space, even if your site is not Public"
        (https://confluence.atlassian.com/doc/assign-space-permissions-139460.html). Logging in takes "Can use",
        "the most basic permission that allows users to log in", held through confluence-users ("In most
        sites, this is the group that provides permission to log in to Confluence") or confluence-administrators
        (https://confluence.atlassian.com/doc/global-permissions-overview-138709.html,
        https://confluence.atlassian.com/doc/confluence-groups-139478.html). Never the whole PipesHub org: that
        would reach people without a Confluence login.
        shortcut: "Can use" granted to another group or to one user is not read, so they miss anonymous spaces;
        from 9.2.5, GET /rest/api/permissions lists every holder; read it when a site needs that.
        """
        return await self._group_permissions(CAN_USE_GROUPS)

    async def _create_permission_from_principal(
        self,
        principal_type: str,
        principal_id: str,
        permission_type: PermissionType,
        create_pseudo_group_if_missing: bool = False
    ) -> Optional[Permission]:
        """
        Create Permission object from principal data (user or group).

        This is a common function used by both space and page permission processing.

        Args:
            principal_type: "user" or "group"
            principal_id: accountId for users, groupId for groups (or group name as fallback)
            permission_type: Mapped PermissionType enum
            create_pseudo_group_if_missing: If True and user not found, create a
                pseudo-group to preserve the permission. Used for record-level

        Returns:
            Permission object or None if principal not found in DB
        """
        try:
            if principal_type == "user":
                entity_type = EntityType.USER
                # Lookup user by source_user_id (accountId)
                user = await self.data_entities_processor.get_user_by_source_id(
                    source_user_id=principal_id,
                    connector_id=self.connector_id,
                    raise_on_error=True,
                )
                if user:
                    return Permission(
                        email=user.email,
                        type=permission_type,
                        entity_type=entity_type
                    )

                # User not found - check if pseudo-group exists or should be created
                if create_pseudo_group_if_missing:
                    # Check for existing pseudo-group
                    pseudo_group = await self.data_entities_processor.get_user_group_by_external_id(
                        connector_id=self.connector_id,
                        external_id=principal_id,
                        raise_on_error=True,
                    )

                    if not pseudo_group:
                        # Create pseudo-group on-the-fly
                        pseudo_group = await self._create_pseudo_group(principal_id)
                    else:
                        self.data_entities_processor.note_kept_user_groups(self.connector_id, [pseudo_group])

                    if pseudo_group:
                        self.logger.debug(
                            f"Using pseudo-group for user {principal_id} (no email available)"
                        )
                        return Permission(
                            external_id=pseudo_group.source_user_group_id,
                            type=permission_type,
                            entity_type=EntityType.GROUP
                        )

                self.logger.debug(f"  ⚠️ User {principal_id} not found in DB, skipping permission")
                return None

            elif principal_type == "group":
                entity_type = EntityType.GROUP
                # Lookup group by source_user_group_id
                group = await self.data_entities_processor.get_user_group_by_external_id(
                    connector_id=self.connector_id,
                    external_id=principal_id,
                    raise_on_error=True,
                )
                if group:
                    return Permission(
                        external_id=group.source_user_group_id,
                        type=permission_type,
                        entity_type=entity_type
                    )

                # Group not found by ID - try fallback by name
                # (DC space permissions may return only 'name' without UUID 'id')
                self.logger.debug(
                    f"  ⚠️ Group {principal_id} not found by ID, trying name fallback"
                )
                async with self.data_store_provider.transaction() as tx_store:
                    groups = await tx_store.get_nodes_by_filters(
                        collection=CollectionNames.GROUPS.value,
                        filters={"connectorId": self.connector_id, "name": principal_id},
                        raise_on_error=True,
                    )
                if len(groups) > 1:
                    # Granting to one of several same-named groups could give the space to the wrong members.
                    self.logger.warning(
                        f"  ⚠️ Group name {principal_id} matches {len(groups)} groups, skipping permission"
                    )
                    return None
                if groups and groups[0].get("externalGroupId"):
                    external_group_id = groups[0]["externalGroupId"]
                    self.logger.debug(
                        f"  ✓ Found group by name: {principal_id} -> {external_group_id}"
                    )
                    return Permission(
                        external_id=external_group_id,
                        type=permission_type,
                        entity_type=entity_type
                    )

                self.logger.debug(f"  ⚠️ Group {principal_id} not found in DB (by ID or name), skipping permission")
                return None

            return None

        except Exception as e:
            # A failed lookup is not a missing principal: the caller keeps the stored access instead of writing an
            # ACL without this grant.
            self.logger.error(f"❌ Failed to create permission from principal: {e}")
            raise

    async def _create_pseudo_group(self, account_id: str) -> Optional[AppUserGroup]:
        """
        Create a pseudo-group for a user without email.

        This preserves permissions for users who don't have email addresses yet.
        The pseudo-group uses the user's accountId as source_user_group_id.

        Args:
            account_id: Confluence user accountId

        Returns:
            Created AppUserGroup or None if creation fails
        """
        try:
            pseudo_group = AppUserGroup(
                app_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                source_user_group_id=account_id,
                name=f"{PSEUDO_USER_GROUP_PREFIX} {account_id}",
                org_id=self.data_entities_processor.org_id,
            )

            # Save to database (empty members list)
            await self.data_entities_processor.on_new_user_groups([(pseudo_group, [])])
            self.logger.info(f"Created pseudo-group for user without email: {account_id}")

            return pseudo_group

        except Exception as e:
            self.logger.error(f"Failed to create pseudo-group for {account_id}: {e}")
            return None

    async def _transform_v1_space_permission_entry(
        self, subject: dict[str, Any], operation_key: str, target_type: Optional[str]
    ) -> list[Permission]:
        """The Permissions one subject of a space permission gets (see ``_space_permission_subjects``).

        Anonymous View reaches the logged-in users (``_logged_in_user_permissions``); a user is named by
        ``userKey`` (Data Center) or ``accountId``; a group by ``name`` or ``id``.
        """
        try:
            subject_type = subject.get("type")
            if subject_type == "anonymous":
                if operation_key == "read" and target_type in (None, "space"):
                    return await self._logged_in_user_permissions()
                return []
            permission_type = self._map_confluence_permission(operation_key, target_type)
            if subject_type == "user":
                principal = subject.get("userKey") or subject.get("accountId") or subject.get("key")
            elif subject_type == "group":
                principal = subject.get("name") or subject.get("id")
            else:
                return []
            if not principal:
                return []
            permission = await self._create_permission_from_principal(subject_type, principal, permission_type)
            return [permission] if permission else []
        except Exception as e:
            # Raised on: the space keeps its stored grants rather than losing this one (_fetch_space_permissions).
            self.logger.error(f"❌ Failed to transform v1 space permission entry: {e}")
            raise

    async def _transform_v2_space_permission(self, perm_data: dict[str, Any]) -> Optional[Permission]:
        """Transform Confluence Cloud v2 space permission to Permission object.

        Used only when USE_DATA_CENTER_APIS = False (Cloud testing mode).

        Cloud v2 shape:
          {
            "principal": {
              "type": "user" | "group",
              "id": "<accountId or groupId>"
            },
            "operation": {
              "key": "read",           # v2 uses "key", not "operation"
              "targetType": "space"
            }
          }

        Maps Confluence operations to PermissionType:
        - administer → OWNER
        - read → READ
        - create/delete (comment) → COMMENT
        - create/delete/archive (page/blogpost/attachment) → WRITE
        - restrict_content/export → OTHER
        - delete (space) → OWNER
        """
        try:
            principal = perm_data.get("principal", {})
            operation = perm_data.get("operation", {})

            principal_type = principal.get("type")  # "user" or "group"
            principal_id = principal.get("id")  # accountId or groupId
            operation_key = operation.get("key")  # e.g., "read", "administer"
            target_type = operation.get("targetType")  # e.g., "space", "page"

            if not principal_type or not principal_id or not operation_key:
                return None

            # Map Confluence permission to PermissionType
            permission_type = self._map_confluence_permission(operation_key, target_type)

            # Use common function to create permission
            return await self._create_permission_from_principal(
                principal_type,
                principal_id,
                permission_type
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform Cloud v2 space permission: {e}")
            return None

    def _map_confluence_permission(self, operation_key: str, target_type: str) -> PermissionType:
        """
        Map Confluence operation to PermissionType enum.

        Mapping logic:
        - administer → OWNER
        - read → READ
        - create/delete (comment) → COMMENT
        - create/delete/archive (page/blogpost/attachment) → WRITE
        - restrict_content/export → OTHER
        - delete (space) → OWNER

        Args:
            operation_key: Operation key (e.g., "read", "create", "delete")
            target_type: Target type (e.g., "space", "page", "comment")

        Returns:
            PermissionType enum value
        """
        # Administer = OWNER
        if operation_key == "administer":
            return PermissionType.OWNER

        # Read = READ
        if operation_key == "read":
            return PermissionType.READ

        # Delete space = OWNER
        if operation_key == "delete" and target_type == "space":
            return PermissionType.OWNER

        # Commenting grants no more than read access.
        if target_type == "comment" and operation_key in ["create", "delete"]:
            return PermissionType.READ

        # Page/blogpost/attachment operations = WRITE
        if target_type in ["page", "blogpost", "attachment"]:
            if operation_key in ["create", "delete", "archive"]:
                return PermissionType.WRITE

        # Everything else = READ
        return PermissionType.READ

    def _map_page_permission(self, operation: str) -> PermissionType:
        """
        Map page restriction operation to PermissionType enum.

        Page restrictions only have two operations:
        - read → READ
        - update → WRITE

        Args:
            operation: Operation string ("read" or "update")

        Returns:
            PermissionType enum value
        """
        if operation == "read":
            return PermissionType.READ
        elif operation == "update":
            return PermissionType.WRITE
        else:
            return PermissionType.READ

    async def _transform_page_restriction_to_permissions(
        self,
        restriction_data: dict[str, Any]
    ) -> list[Permission]:
        """
        Transform page restriction data (from v1 API) to Permission objects.
        Creates pseudo-groups for users without email to preserve permissions.

        The v1 API returns restrictions in this format:
        {
            "operation": "read" | "update",
            "restrictions": {
                "user": {
                    # Cloud v1: accountId is the stable user identifier
                    "results": [{"type": "known", "accountId": "...", "displayName": "..."}]
                    # DC v1:    userKey is the stable user identifier; accountId absent
                    # "results": [{"type": "known", "userKey": "...", "username": "...", "displayName": "..."}]
                },
                "group": {
                    # Cloud: id + name present; DC: often name only
                    "results": [{"type": "group", "name": "...", "id": "..."}]
                }
            }
        }

        Args:
            restriction_data: Single restriction object with operation and restrictions

        Returns:
            List of Permission objects
        """
        permissions = []

        try:
            operation = restriction_data.get("operation")
            if operation != "read":
                return permissions

            # Map operation to PermissionType
            permission_type = self._map_page_permission(operation)

            restrictions = restriction_data.get("restrictions", {})

            # Process user restrictions - create pseudo-group if user not found
            user_restrictions = restrictions.get("user", {})
            user_results = user_restrictions.get("results", [])

            for user_data in user_results:
                # The same identifier the restriction read validated (userKey, key, accountId or username): one it
                # accepted is never dropped here. One that names no synced user stays an unresolved grant, so the
                # page stays restricted instead of falling back to its space.
                principal_id = user_key(user_data)
                if principal_id:
                    permission = await self._create_permission_from_principal(
                        "user",
                        principal_id,
                        permission_type,
                        create_pseudo_group_if_missing=True  # Enable pseudo-group creation for record-level permissions
                    )
                    permissions.append(permission or unresolved_principal_permission(principal_id, permission_type))
                else:
                    # Dropping it could leave the restriction with no grants, which reads as open.
                    permissions.append(unresolved_principal_permission("unidentified-user", permission_type))

            # Process group restrictions
            group_restrictions = restrictions.get("group", {})
            group_results = group_restrictions.get("results", [])

            for group_data in group_results:
                # By id when the entry has one (a stored name may be an old one), else by name, which Data Center
                # often gives alone; the lookup falls back to name.
                group_id = group_data.get("id")
                principal_id = group_id if isinstance(group_id, str) and group_id else group_key(group_data)
                if principal_id:
                    permission = await self._create_permission_from_principal(
                        "group",
                        principal_id,
                        permission_type,
                        create_pseudo_group_if_missing=False  # Groups don't need pseudo-groups
                    )
                    permissions.append(permission or unresolved_principal_permission(principal_id, permission_type))
                else:
                    # Dropping it could leave the restriction with no grants, which reads as open.
                    permissions.append(unresolved_principal_permission("unidentified-group", permission_type))

        except Exception as e:
            self.logger.error(f"❌ Failed to transform page restriction: {e}")
            raise

        return permissions

    def _transform_to_space_record_group(
        self,
        space_data: dict[str, Any],
        base_url: Optional[str] = None
    ) -> Optional[RecordGroup]:
        """
        Transform Confluence space data to RecordGroup entity.

        Args:
            space_data: Raw space data from Confluence API
            base_url: Base URL from API response (_links.base)

        Returns:
            RecordGroup object or None if transformation fails
        """
        try:
            space_id = space_data.get("id")
            space_name = space_data.get("name")
            space_description = space_data.get("description", "")
            space_key = space_data.get("key", "")

            if not space_id or not space_name:
                return None

            # Parse timestamps.
            # Cloud v2: top-level "createdAt" field (ISO 8601)
            # Cloud v1 / DC v1: "history.createdDate" (requires expand=history on the spaces call)
            # DC v1 does NOT have a top-level "createdAt"; always use history.createdDate on DC.
            source_created_at = None
            created_at_str = (
                space_data.get("createdAt")                                # Cloud v2 / Cloud v1 (if present)
                or space_data.get("history", {}).get("createdDate")        # Cloud v1 / DC v1 via expand=history
            )
            if created_at_str:
                source_created_at = self._parse_confluence_datetime(created_at_str)

            # Construct web URL: base + webui
            web_url = None
            if base_url:
                webui = space_data.get("_links", {}).get("webui")
                if webui:
                    web_url = f"{base_url}{webui}"

            return RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=space_name,
                short_name=space_key,
                description=space_description,
                external_group_id=str(space_id),
                connector_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                group_type=RecordGroupType.CONFLUENCE_SPACES,
                web_url=web_url,
                source_created_at=source_created_at,
                source_updated_at=source_created_at,  # Confluence doesn't provide updated timestamp for spaces
                # Every space carries its own permission list, so app access
                # alone must never reveal one: it inherits from the App, but the
                # restriction means a grant is needed as well.
                # Inheritance is not optional: it defaults to False, and without
                # the edge the inherited half of the RESTRICTED rule is never
                # met, so the space becomes invisible to everyone.
                inherit_permissions=True,
                access_rule=AccessRule.RESTRICTED,
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform space: {e}")
            return None

    def _transform_to_webpage_record(
        self,
        data: dict[str, Any],
        record_type: RecordType,
        existing_record: Optional[Record] = None,
        api_base_url: Optional[str] = None
    ) -> Optional[WebpageRecord]:
        """
        Unified transform for page/blogpost data to WebpageRecord.

        Args:
            data: Raw data from Confluence API
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST
            existing_record: Optional existing record to check for updates
            api_base_url: Optional base URL from response level (_links.base)

        Returns:
            WebpageRecord object or None if transformation fails
        """
        # Derive content_type for logging
        if record_type == RecordType.CONFLUENCE_PAGE:
            content_type = "page"
        elif record_type == RecordType.CONFLUENCE_BLOGPOST:
            content_type = "blogpost"
        else:
            content_type = "content"

        try:
            item_id = data.get("id")
            item_title = data.get("title")

            if not item_id or not item_title:
                return None

            # Parse timestamps - v1 vs v2 have different structures
            source_created_at = None
            source_updated_at = None
            version_number = 0

            # Try v2 format first (createdAt at top level)
            created_at_v2 = data.get("createdAt")
            if created_at_v2:
                source_created_at = self._parse_confluence_datetime(created_at_v2)
            else:
                # Fall back to v1 format (history.createdDate)
                history = data.get("history", {})
                created_date = history.get("createdDate")
                if created_date:
                    source_created_at = self._parse_confluence_datetime(created_date)

            # Try v2 format for updated date and version (version.createdAt, version.number)
            version_data = data.get("version", {})
            if isinstance(version_data, dict):
                version_created_at = version_data.get("createdAt")
                if version_created_at:
                    source_updated_at = self._parse_confluence_datetime(version_created_at)
                version_number = version_data.get("number", 0)

            # Fall back to v1 format (history.lastUpdated.when, history.lastUpdated.number)
            if not source_updated_at:
                history = data.get("history", {})
                last_updated = history.get("lastUpdated", {})
                if isinstance(last_updated, dict):
                    updated_when = last_updated.get("when")
                    if updated_when:
                        source_updated_at = self._parse_confluence_datetime(updated_when)
                    if not version_number:
                        version_number = last_updated.get("number", 0)

            # Extract space ID - v2 has spaceId at top level, v1 has space.id
            external_record_group_id = None
            space_id_v2 = data.get("spaceId")  # v2 format
            if space_id_v2:
                external_record_group_id = str(space_id_v2)
            else:
                # v1 format
                space_data = data.get("space", {})
                space_id = space_data.get("id")
                external_record_group_id = str(space_id) if space_id else None

            if not external_record_group_id:
                self.logger.warning(f"{content_type.capitalize()} {item_id} has no space - skipping")
                return None

            # Extract parent ID and type — v2: parentId + parentType; v1: last ancestor (+ type when expanded)
            parent_external_record_id = None
            parent_type_str: Optional[str] = None
            parent_id_v2 = data.get("parentId")
            parent_type_v2 = data.get("parentType")
            if parent_id_v2:
                parent_external_record_id = str(parent_id_v2)
                parent_type_str = parent_type_v2
            else:
                ancestors = data.get("ancestors", [])
                if ancestors and len(ancestors) > 0:
                    direct_parent = ancestors[-1]
                    parent_external_record_id = direct_parent.get("id")
                    parent_type_str = direct_parent.get("type")

            # Construct web URL using unified helper
            links = data.get("_links", {})
            web_url = self._construct_web_url(
                links,
                api_base_url or links.get("base")
            )

            # Cloud v2 / DC v1: parent may be folder, page, or blogpost — map to RecordType for graph edges.
            # When ancestor ``type`` is missing (older expands), fall back to same type as this record.
            parent_record_type = None
            if parent_external_record_id:
                if parent_type_str == "folder":
                    parent_record_type = RecordType.FILE
                elif parent_type_str == "page":
                    parent_record_type = RecordType.CONFLUENCE_PAGE
                elif parent_type_str == "blogpost":
                    parent_record_type = RecordType.CONFLUENCE_BLOGPOST
                else:
                    parent_record_type = record_type

            # Determine record ID and version
            is_new = existing_record is None
            record_id = str(uuid.uuid4()) if is_new else existing_record.id

            # Calculate version based on changes
            record_version = 0
            if not is_new:
                # Check if content changed (version number changed)
                if str(version_number) != existing_record.external_revision_id:
                    record_version = existing_record.version + 1
                else:
                    record_version = existing_record.version

            return WebpageRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=item_title,
                record_type=record_type,
                external_record_id=item_id,
                external_revision_id=str(version_number) if version_number else None,
                version=record_version,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                record_group_type=RecordGroupType.CONFLUENCE_SPACES,
                external_record_group_id=external_record_group_id,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=parent_record_type,
                weburl=web_url,
                mime_type=MimeTypes.HTML.value,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                is_dependent_node=False,  # Pages are root nodes
                parent_node_id=None,  # Pages have no parent node
                **confluence_people(data),
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform {content_type}: {e}")
            return None

    def _transform_to_attachment_file_record(
        self,
        attachment_data: dict[str, Any],
        parent_external_record_id: str,
        parent_external_record_group_id: Optional[str],
        existing_record: Optional[Record] = None,
        parent_node_id: Optional[str] = None,
        parent_record_type: RecordType = RecordType.WEBPAGE,
        api_base_url: Optional[str] = None
    ) -> Optional[FileRecord]:
        """
        Transform Confluence attachment to FileRecord entity.
        Supports both v1 and v2 API response formats.

        Args:
            attachment_data: Raw attachment data from v1 (children.attachment.results) or v2 API
            parent_external_record_id: Parent page/comment external_record_id
            parent_external_record_group_id: Space ID from parent page
            existing_record: Optional existing record to check for updates
            parent_node_id: Internal record ID of parent page/comment
            parent_record_type: RecordType of parent (WEBPAGE, COMMENT, or INLINE_COMMENT)
            api_base_url: Optional base URL from response level (_links.base)

        Returns:
            FileRecord object or None if transformation fails
        """
        try:
            # Get attachment ID - both v1 and v2 use "id" field with "att" prefix
            attachment_id = attachment_data.get("id")
            if not attachment_id:
                return None
            # Get filename - same field in both v1 and v2
            file_name = attachment_data.get("title")
            if not file_name:
                return None

            # Clean query params from filename if present
            if '?' in file_name:
                file_name = file_name.split('?')[0]

            # Parse timestamps - v1 vs v2 have different structures
            source_created_at = None
            source_updated_at = None
            version_number = 0

            # Try v2 format first (createdAt at top level)
            created_at_v2 = attachment_data.get("createdAt")
            if created_at_v2:
                source_created_at = self._parse_confluence_datetime(created_at_v2)
            else:
                # Fall back to v1 format (history.createdDate)
                history = attachment_data.get("history", {})
                created_date = history.get("createdDate")
                if created_date:
                    source_created_at = self._parse_confluence_datetime(created_date)

            # Try v2 format for updated date and version (version.createdAt, version.number)
            version_data = attachment_data.get("version", {})
            if isinstance(version_data, dict):
                version_created_at = version_data.get("createdAt")
                if version_created_at:
                    source_updated_at = self._parse_confluence_datetime(version_created_at)
                version_number = version_data.get("number", 0)

            # Fall back to v1 format (history.lastUpdated.when, history.lastUpdated.number)
            if not source_updated_at or not version_number:
                history = attachment_data.get("history", {})
                last_updated = history.get("lastUpdated", {})
                if isinstance(last_updated, dict):
                    if not source_updated_at:
                        updated_when = last_updated.get("when")
                        if updated_when:
                            source_updated_at = self._parse_confluence_datetime(updated_when)
                    if not version_number:
                        version_number = last_updated.get("number", 0)

            # Extract file size - v2 has it at top level, v1 in extensions
            file_size = attachment_data.get("fileSize")  # v2 format
            if file_size is None:
                extensions = attachment_data.get("extensions", {})
                file_size = extensions.get("fileSize")  # v1 format

            # Extract mime type - v2 has it at top level (mediaType), v1 in extensions or metadata
            media_type = attachment_data.get("mediaType")  # v2 format
            if not media_type:
                extensions = attachment_data.get("extensions", {})
                media_type = extensions.get("mediaType")  # v1 format (extensions)
            if not media_type:
                metadata = attachment_data.get("metadata", {})
                media_type = metadata.get("mediaType")  # v1 format (metadata)

            mime_type = None
            if media_type:
                # Try to map to MimeTypes enum
                for mime in MimeTypes:
                    if mime.value == media_type:
                        mime_type = mime
                        break

                # If not found in enum, use the raw value
                if not mime_type:
                    mime_type = media_type

            # Extract extension from filename
            extension = None
            if '.' in file_name:
                extension = file_name.split('.')[-1].lower()

            # Construct web URL using helper method
            links = attachment_data.get("_links", {})
            web_url = self._construct_web_url(links, api_base_url or links.get("base"))

            # Determine record ID and version
            is_new = existing_record is None
            attachment_record_id = str(uuid.uuid4()) if is_new else existing_record.id

            # Calculate version based on changes
            record_version = 0
            if not is_new:
                # Check if content changed (version number changed)
                if str(version_number) != existing_record.external_revision_id:
                    record_version = existing_record.version + 1
                else:
                    record_version = existing_record.version

            return FileRecord(
                id=attachment_record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=file_name,
                record_type=RecordType.FILE,
                external_record_id=attachment_id,
                external_revision_id=str(version_number) if version_number else None,
                version=record_version,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                mime_type=mime_type,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=parent_record_type,
                external_record_group_id=parent_external_record_group_id,
                record_group_type=RecordGroupType.CONFLUENCE_SPACES,
                weburl=web_url,
                is_file=True,
                size_in_bytes=file_size,
                extension=extension,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                is_dependent_node=True,  # Attachments are dependent nodes
                parent_node_id=parent_node_id,  # Internal record ID of parent page/comment
                **confluence_people(attachment_data),
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform attachment: {e}")
            return None

    async def _process_webpage_with_update(
        self,
        data: dict[str, Any],
        record_type: RecordType,
        existing_record: Optional[Record],
        permissions: list[Permission],
        api_base_url: Optional[str] = None
    ) -> RecordUpdate:
        """Process webpage with change detection.

        Args:
            data: Raw data from Confluence API
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST
            existing_record: Existing record from database (if any)
            permissions: Permissions for the record
            api_base_url: Optional base URL from response level (_links.base)

        Returns:
            RecordUpdate object with change tracking
        """
        # Transform with existing record context
        webpage_record = self._transform_to_webpage_record(
            data, record_type, existing_record, api_base_url
        )
        if webpage_record:
            webpage_record.rewrite_permissions = True

        if not webpage_record:
            return RecordUpdate(
                record=None,
                is_new=False,
                is_updated=False,
                is_deleted=False,
                content_changed=False,
                metadata_changed=False,
                permissions_changed=False,
                new_permissions=None,
                external_record_id=None
            )

        # Detect changes
        is_new = existing_record is None
        content_changed = False
        metadata_changed = False

        if not is_new:
            # Check if version changed (content update)
            version_data = data.get("version", {})
            if isinstance(version_data, dict):
                current_version = version_data.get("number")
            else:
                current_version = version_data

            if str(current_version) != existing_record.external_revision_id:
                content_changed = True

            # Check if parent changed (moved between pages / folders)
            current_parent_v2 = data.get("parentId")
            current_parent_v1 = None
            ancestors = data.get("ancestors", [])
            if ancestors and len(ancestors) > 0:
                current_parent_v1 = ancestors[-1].get("id")
            current_parent = current_parent_v2 or current_parent_v1

            if current_parent != existing_record.parent_external_record_id:
                metadata_changed = True

        return RecordUpdate(
            record=webpage_record,
            is_new=is_new,
            is_updated=content_changed or metadata_changed,
            is_deleted=False,
            content_changed=content_changed,
            metadata_changed=metadata_changed,
            permissions_changed=bool(permissions),
            new_permissions=permissions,
            external_record_id=webpage_record.external_record_id
        )

    async def _fetch_group_members(
        self, group_name: str, group_id: Optional[str] = None
    ) -> Optional[list[str]]:
        """Fetch all members of a group and return their email addresses.

        When USE_DATA_CENTER_APIS = True (Data Center mode):
          Uses ``GET /rest/api/group/{groupName}/member`` (name-based).
          Preferred for DC because DC groups may not have stable UUID-style IDs.

        When USE_DATA_CENTER_APIS = False (Cloud mode):
          Uses ``GET /rest/api/group/{id}/membersByGroupId`` (ID-based).
          Cloud groups always have numeric/UUID IDs.

        Email resolution for DC:
          Cloud: ``email`` is always present in the member listing.
          DC v1: ``email`` may be absent for some users (e.g. LDAP-synced accounts).
          When email is missing we attempt a follow-up ``GET /rest/api/user?key={userKey}``
          to resolve the full profile, which usually includes email.

          Elastic's reference implementation identifies DC users by ``userKey``/
          ``username`` and skips email entirely.  Our connector requires email, so
          we fall back to the user-detail call and skip if still absent.

        Args:
            group_name: The group name (used for name-based endpoint in DC mode)
            group_id: Optional group ID (required for ID-based endpoint in Cloud mode)

        Returns:
            List of resolved email addresses for group members, or None when the
            member list could not be read in full.
        """
        try:
            member_emails = []
            batch_size = 200
            start = 0
            listed: set = set()

            while True:
                datasource = await self._get_fresh_datasource()

                if USE_DATA_CENTER_APIS:
                    # DC: name-based endpoint
                    response = await datasource.get_group_members_by_name(
                        group_name=group_name,
                        start=start,
                        limit=batch_size
                    )
                else:
                    # Cloud: ID-based endpoint
                    if not group_id:
                        self.logger.warning(
                            "Cannot fetch Cloud group members: group_id missing for %s", group_name
                        )
                        return None
                    response = await datasource.get_group_members(
                        group_id=group_id,
                        start=start,
                        limit=batch_size
                    )

                if response and response.status == HttpStatusCode.NOT_FOUND.value:
                    if start:
                        # It existed a moment ago, when its first members came back: the rest is unread.
                        self.logger.warning("Keeping the stored members of group %s: it was not found part way", group_name)
                        return None
                    # The group no longer exists, so it has no members to keep.
                    self.logger.warning("Group %s was not found while reading its members", group_name)
                    return []

                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(
                        "⚠️ Failed to fetch members for group %s: HTTP %s",
                        group_name,
                        response.status if response else "no response",
                    )
                    return None

                response_data = response.json()
                # A member is named by user key or, where the listing gives no key, by email.
                page = read_page(response_data, (lambda m: user_key(m) or m.get("email")) if USE_DATA_CENTER_APIS else None)
                if page is None:
                    # Saving the members read so far would drop the ones on the pages it never read.
                    self.logger.warning(f"Keeping the stored members of group {group_name}: a page of them was not read in full")
                    return None
                members_data = page.results
                if repeats(members_data, lambda m: user_key(m) or m.get("email"), listed):
                    self.logger.warning(f"Keeping the stored members of group {group_name}: a page of them repeats")
                    return None

                if not members_data:
                    break

                for member_data in members_data:
                    email = member_data.get("email", "").strip()

                    if not email:
                        # Resolve email via GET /user when the listing omits it.
                        # Cloud: use ?accountId=... (passing accountId as ?key= returns 400).
                        # DC:    use ?key=... with userKey (or legacy key).
                        if USE_DATA_CENTER_APIS:
                            user_identifier = (
                                member_data.get("userKey")
                                or member_data.get("key")
                                or member_data.get("accountId")
                            )
                            lookup_as: Literal["key", "accountId"] = "key"
                        else:
                            account_id = member_data.get("accountId")
                            if account_id:
                                user_identifier = account_id
                                lookup_as = "accountId"
                            else:
                                user_identifier = (
                                    member_data.get("key")
                                    or member_data.get("userKey")
                                )
                                lookup_as = "key"
                        if not user_identifier:
                            # Named only by username, which the email lookup can't take: skipping them would drop
                            # their access through the group.
                            self.logger.warning("Keeping the stored members of group %s: a member has no user key", group_name)
                            return None
                        if user_identifier:
                            email = await self._resolve_user_email(
                                user_identifier, datasource, lookup_as=lookup_as
                            )
                            if email is None:
                                # Dropping this member would take away their access through the group.
                                self.logger.warning(
                                    "Keeping the stored members of group %s: the email of member %s could not be looked up",
                                    group_name,
                                    user_identifier,
                                )
                                return None

                    if email:
                        member_emails.append(email)
                    else:
                        self.logger.debug(
                            "Skipping group member '%s' in group '%s': no email found",
                            member_data.get("displayName") or member_data.get("username", "unknown"),
                            group_name,
                        )

                next_start = v1_next_start(response_data, start, len(members_data), batch_size, use_link_offset=False)
                if next_start is None:
                    break
                start = next_start

            return member_emails

        except Exception as e:
            self.logger.error(f"❌ Failed to fetch members for group {group_name}: {e}")
            return None

    async def _resolve_user_email(
        self,
        user_identifier: str,
        datasource: Any,
        *,
        lookup_as: Literal["key", "accountId"] = "key",
    ) -> Optional[str]:
        """Resolve a user's email via ``GET /rest/api/user``.

        ``lookup_as`` must match how Confluence identifies the user:
        - ``key``: Data Center ``userKey`` / legacy username (``?key=``).
        - ``accountId``: Confluence Cloud Atlassian account id (``?accountId=``).

        When ``USE_DATA_CENTER_APIS`` is False (Cloud testing), callers should pass
        ``lookup_as="accountId"`` whenever the identifier is a Cloud ``accountId``;
        using ``?key=`` with an ``accountId`` value returns HTTP 400 on Cloud.

        Returns an empty string when the user has no email or is not visible to us
        (a 4xx other than 401 or 429), and None when the lookup itself failed (no response,
        401, 429, 5xx or a network error), so the caller can keep what is stored.
        """
        try:
            response = await datasource.get_user_by_key(
                user_identifier, lookup_as=lookup_as
            )
        except Exception as e:
            self.logger.warning(
                "Email lookup failed (%s=%s): %s", lookup_as, user_identifier, e
            )
            return None
        if not response:
            return None
        if response.status == HttpStatusCode.SUCCESS.value:
            user_data = response.json()
            return (user_data.get("email") or "").strip() if isinstance(user_data, dict) else ""
        if (
            response.status in (HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.TOO_MANY_REQUESTS.value)
            or response.status >= HttpStatusCode.INTERNAL_SERVER_ERROR.value
        ):
            return None
        return ""

    async def _get_app_users_by_emails(self, emails: list[str]) -> list[AppUser]:
        """
        Get AppUser objects by their email addresses from database.

        Args:
            emails: List of user email addresses

        Returns:
            List of AppUser objects found in database

        Raises:
            Whatever the database read raised. A failed read is not "none of
            these people are users": a group saved from it would lose its members.
        """
        if not emails:
            return []

        # Fetch all users from database
        all_app_users = await self.data_entities_processor.get_all_app_users(
            connector_id=self.connector_id, raise_on_error=True
        )

        self.logger.debug(f"Fetched {len(all_app_users)} total users from database for email lookup")

        # Create email lookup map
        email_set = set(emails)

        # Filter users by email
        filtered_users = [user for user in all_app_users if user.email in email_set]

        if len(filtered_users) < len(emails):
            missing_count = len(emails) - len(filtered_users)
            self.logger.debug(f"  ⚠️ {missing_count} user(s) not found in database")

        return filtered_users

    def _transform_to_app_user(self, user_data: dict[str, Any]) -> Optional[AppUser]:
        """
        Transform Confluence user data to AppUser entity.

        Args:
            user_data: Raw user data from Confluence API

        Returns:
            AppUser object or None if transformation fails
        """
        try:
            # User identity field differs between Cloud and Data Center:
            # Cloud v1/v2: "accountId" — a UUID-style string, always present
            # DC v1:       "userKey"   — a legacy key (e.g. "~admin"); "accountId" is absent
            # Older DC:    "key"       — some versions expose the same value under "key"
            source_user_id = (
                user_data.get("accountId")  # Cloud
                or user_data.get("userKey") # DC v1
                or user_data.get("key")     # older DC fallback
            )
            email = user_data.get("email", "").strip()

            if not source_user_id or not email:
                return None

            # Parse lastModified timestamp
            source_updated_at = None
            last_modified = user_data.get("lastModified")
            if last_modified:
                source_updated_at = self._parse_confluence_datetime(last_modified)

            return AppUser(
                app_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                source_user_id=source_user_id,
                org_id=self.data_entities_processor.org_id,
                email=email,
                full_name=user_data.get("displayName") or email,
                is_active=False,
                source_updated_at=source_updated_at,
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform user: {e}")
            return None

    def _transform_to_user_group(
        self,
        group_data: dict[str, Any]
    ) -> Optional[AppUserGroup]:
        """
        Transform Confluence group data to AppUserGroup entity.

        Args:
            group_data: Raw group data from Confluence API

        Returns:
            AppUserGroup object or None if transformation fails
        """
        try:
            group_name = group_data.get("name")
            if not group_name:
                return None
            # DC often returns name only; use name as stable group identifier
            group_id = group_data.get("id") or group_name

            return AppUserGroup(
                app_name=Connectors.CONFLUENCE_DATA_CENTER,
                connector_id=self.connector_id,
                source_user_group_id=group_id,
                name=group_name,
                org_id=self.data_entities_processor.org_id,
            )

        except Exception as e:
            self.logger.error(f"❌ Failed to transform group: {e}")
            return None

    def _parse_confluence_datetime(self, datetime_str: str) -> Optional[int]:
        """
        Parse Confluence datetime string to epoch timestamp in milliseconds.

        Confluence format: "2025-11-13T07:51:50.526Z" (ISO 8601 with Z suffix)

        Args:
            datetime_str: Confluence datetime string

        Returns:
            int: Epoch timestamp in milliseconds or None if parsing fails
        """
        try:
            # Parse ISO 8601 format: '2025-11-13T07:51:50.526Z'
            # Replace 'Z' with '+00:00' for proper ISO format parsing
            dt = datetime.fromisoformat(datetime_str.replace('Z', '+00:00'))
            return int(dt.timestamp() * 1000)
        except Exception as e:
            self.logger.warning(f"Failed to parse datetime '{datetime_str}': {e}")
            return None

    async def get_signed_url(self, record: Record) -> str:
        """Get a signed URL for a record (not implemented for Confluence)."""
        # Confluence attachments use API access, not signed URLs
        return ""

    async def stream_record(self, record: Record) -> StreamingResponse:
        """
        Stream record content (page HTML, comment HTML, or attachment file) from Confluence.

        For pages (WebpageRecord): Fetches HTML content from page body.export_view
        For comments (CommentRecord): Fetches HTML content from comment body.storage.value
        For attachments (FileRecord): Downloads file from attachment download URL

        Args:
            record: The record to stream (page, comment, or attachment)

        Returns:
            StreamingResponse: Streaming response with page/comment HTML or file content
        """
        try:
            self.logger.info(f"📥 Streaming record: {record.record_name} ({record.external_record_id})")

            if record.record_type in [RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST]:
                # Page or blogpost - fetch HTML content based on record type
                html_content = await self._fetch_page_content(record.external_record_id, record.record_type)

                async def generate_page() -> AsyncGenerator[bytes, None]:
                    yield html_content.encode('utf-8')

                return StreamingResponse(
                    generate_page(),
                    media_type='text/html',
                    headers={"Content-Disposition": f'inline; filename="{record.external_record_id}.html"'}
                )

            elif record.record_type in [RecordType.COMMENT, RecordType.INLINE_COMMENT]:
                # Comment - fetch HTML content based on comment type
                html_content = await self._fetch_comment_content(record)

                async def generate_comment() -> AsyncGenerator[bytes, None]:
                    yield html_content.encode('utf-8')

                return StreamingResponse(
                    generate_comment(),
                    media_type='text/html',
                    headers={"Content-Disposition": f'inline; filename="comment_{record.external_record_id}.html"'}
                )

            elif record.record_type == RecordType.FILE:
                filename = record.record_name or f"{record.external_record_id}"
                return create_stream_record_response(
                    self._fetch_attachment_content(record),
                    filename=filename,
                    mime_type=record.mime_type,
                    fallback_filename=f"record_{record.id}"
                )

            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported record type for streaming: {record.record_type}"
                )

        except HTTPException:
            raise  # Re-raise HTTP exceptions as-is
        except Exception as e:
            self.logger.error(f"❌ Failed to stream record: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _fetch_page_content(self, page_id: str, record_type: RecordType) -> str:
        """
        Fetch page or blogpost HTML from Confluence using v1 unified content API.

        Args:
            page_id: The page or blogpost ID
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST

        Returns:
            str: HTML content of the page/blogpost

        Raises:
            HTTPException: If content not found or fetch fails
        """
        try:
            self.logger.debug(f"Fetching content for {page_id} (type: {record_type})")

            if record_type not in (
                RecordType.CONFLUENCE_PAGE,
                RecordType.CONFLUENCE_BLOGPOST,
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported record type: {record_type}"
                )

            datasource = await self._get_fresh_datasource()
            response = await call_with_retry(
                lambda: datasource.get_content_v1(
                    content_id=str(page_id),
                    expand=CONTENT_V1_SINGLE_EXPAND,
                ),
                logger=self.logger,
                label=f"content/{page_id}",
            )

            # call_with_retry returns (rather than raises) on non-retryable
            # statuses, so the failure has to be mapped here or 401/403 would
            # reach the user as "this page was deleted".
            if not response:
                raise not_found_at_source(self.display_name)

            if response.status != HttpStatusCode.SUCCESS.value:
                raise map_source_status(response.status, connector=self.display_name)

            response_data = response.json()
            body = response_data.get("body", {}) or {}
            export_view = body.get("export_view") or {}
            html_content = str(export_view.get("value") or "")

            if not html_content:
                self.logger.warning(f"Content {page_id} has no body")
                html_content = "<p>No content available</p>"

            async def _download(url: str, _image_context):
                return await datasource.fetch_authenticated_binary(url)

            html_content = await prepare_streaming_html(
                html_content,
                response_data,
                _download,
                logger=self.logger,
            )

            self.logger.debug(f"✅ Fetched {len(html_content)} bytes of HTML for {page_id}")
            return html_content

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Failed to fetch content: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _fetch_comment_content(self, record: CommentRecord) -> str:
        """
        Fetch comment HTML content from Confluence based on record type.

        Args:
            record: CommentRecord with external_record_id and record_type

        Returns:
            str: HTML content of the comment

        Raises:
            HTTPException: If comment not found or fetch fails
        """
        try:
            comment_id = record.external_record_id
            self.logger.debug(f"Fetching comment content for {comment_id} (type: {record.record_type})")

            datasource = await self._get_fresh_datasource()

            if record.record_type not in (RecordType.COMMENT, RecordType.INLINE_COMMENT):
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported comment type: {record.record_type}"
                )

            response = await call_with_retry(
                lambda: datasource.get_content_v1(
                    content_id=str(comment_id),
                    expand=CONTENT_V1_COMMENT_EXPAND,
                ),
                logger=self.logger,
                label=f"comment/{comment_id}",
            )

            if not response:
                raise not_found_at_source(self.display_name)

            if response.status != HttpStatusCode.SUCCESS.value:
                raise map_source_status(response.status, connector=self.display_name)

            response_data = response.json()

            body = response_data.get("body", {}) or {}
            export_view = body.get("export_view") or {}
            html_content = str(export_view.get("value") or "")

            if not html_content:
                self.logger.warning(f"Comment {comment_id} has no content")
                html_content = "<p>No content available</p>"

            async def _download(url: str, _image_context):
                return await datasource.fetch_authenticated_binary(url)

            html_content = await prepare_streaming_html(
                html_content,
                response_data,
                _download,
                title=record.record_name,
                logger=self.logger,
            )

            self.logger.debug(f"✅ Fetched {len(html_content)} bytes of HTML for comment {comment_id}")
            return html_content

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Failed to fetch comment content: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _fetch_attachment_content(self, record: Record) -> AsyncGenerator[bytes, None]:
        """
        Stream attachment file content from Confluence.

        Downloads the full file with retry before yielding so transient upstream
        failures never corrupt a partially-sent HTTP response.

        Args:
            record: Record with external_record_id and parent_external_record_id

        Yields:
            bytes: File content in 8KB chunks

        Raises:
            HTTPException: If attachment not found or download fails
        """
        attachment_id = record.external_record_id
        parent_content_id = record.parent_external_record_id

        if not attachment_id:
            raise HTTPException(
                status_code=400,
                detail=f"No attachment ID available for record {record.id}"
            )

        if not parent_content_id:
            raise HTTPException(
                status_code=400,
                detail=f"No parent content ID available for attachment {attachment_id}"
            )

        try:
            datasource = await self._get_fresh_datasource()

            meta_response = await call_with_retry(
                lambda: datasource.get_content_v1(
                    content_id=str(attachment_id),
                    expand="",
                ),
                logger=self.logger,
                label=f"attachment_meta/{attachment_id}",
            )

            if not meta_response:
                raise not_found_at_source(self.display_name)

            if meta_response.status != HttpStatusCode.SUCCESS.value:
                raise map_source_status(meta_response.status, connector=self.display_name)

            download_path = (meta_response.json() or {}).get("_links", {}).get("download")
            if not download_path:
                raise HTTPException(
                    status_code=404,
                    detail=f"No download link for attachment {attachment_id}",
                )

            async def _read_attachment_bytes() -> bytes:
                chunks: list[bytes] = []
                async for chunk in datasource.download_attachment_from_link(download_path):
                    chunks.append(chunk)
                return b"".join(chunks)

            data = await call_with_retry(
                _read_attachment_bytes,
                logger=self.logger,
                label=f"attachment/{attachment_id}",
            )
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(
                f"Failed to download attachment {attachment_id}: {e}",
                exc_info=True,
            )
            raise to_stream_error(e, connector=self.display_name) from e

        chunk_size = 8192
        for offset in range(0, len(data), chunk_size):
            yield data[offset : offset + chunk_size]

    async def run_incremental_sync(self) -> None:
        """Run incremental sync (delegates to full sync)."""
        await self.run_sync()

    async def reindex_records(self, records: list[Record]) -> None:
        """Reindex a list of Confluence records.

        This method:
        1. For each record, checks if it has been updated at the source
        2. If updated, upserts the record in DB
        3. Publishes reindex events for all records via data_entities_processor

        Args:
            records: List of properly typed Record instances (WebpageRecord, FileRecord, CommentRecord, etc.)
        """
        try:
            if not records:
                self.logger.info("No records to reindex")
                return

            self.logger.info(f"Starting reindex for {len(records)} Confluence records")

            # Ensure external clients are initialized
            if not self.external_client or not self.data_source:
                self.logger.error("External API clients not initialized. Call init() first.")
                raise Exception("External API clients not initialized. Call init() first.")

            # Check records at source for updates
            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []
            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(org_id, record)
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    self.logger.error(f"Error checking record {record.id} at source: {e}")
                    continue

            # Update DB and publish updateRecord events for records that changed at source
            if updated_records:
                for updated_record, permissions in updated_records:
                    # Update record content and publish updateRecord event
                    await self.data_entities_processor.on_record_content_update(updated_record)

                    # Update permissions if they exist
                    if permissions or updated_record.rewrite_permissions:
                        await self.data_entities_processor.on_updated_record_permissions(
                            updated_record, list(permissions or [])
                        )

                self.logger.info(f"Published update events for {len(updated_records)} records that changed at source")

            # Publish reindex events for non-updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.info(f"Published reindex events for {len(non_updated_records)} non-updated records")
        except Exception as e:
            self.logger.error(f"Error during Confluence reindex: {e}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch record from source and return data for reindexing.

        Args:
            org_id: Organization ID
            record: Record to check

        Returns:
            Tuple of (Record, List[Permission]) if updated, None if not updated or error
        """
        try:
            if record.record_type == RecordType.CONFLUENCE_PAGE:
                return await self._check_and_fetch_updated_page(org_id, record)
            elif record.record_type == RecordType.CONFLUENCE_BLOGPOST:
                return await self._check_and_fetch_updated_blogpost(org_id, record)
            elif record.record_type in [RecordType.COMMENT, RecordType.INLINE_COMMENT]:
                return await self._check_and_fetch_updated_comment(org_id, record)
            elif record.record_type == RecordType.FILE:
                return await self._check_and_fetch_updated_attachment(org_id, record)
            else:
                self.logger.warning(f"Unsupported record type for reindex: {record.record_type}")
                return None

        except Exception as e:
            self.logger.error(f"Error checking record {record.id} at source: {e}")
            return None

    async def _check_and_fetch_updated_page(
        self, org_id: str, record: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch page from source for reindexing."""
        try:
            page_id = record.external_record_id

            # Fetch page from source using v1 unified content API
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_content_v1(
                content_id=str(page_id),
                expand=CONTENT_V1_SINGLE_EXPAND,
            )

            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Page {page_id} not found at source, may have been deleted")
                return None

            page_data = response.json()

            # Check if version changed
            current_version = page_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Page {page_id} has no version number")
                return None

            # Compare versions
            if record.external_revision_id and str(current_version) == record.external_revision_id:
                self.logger.debug(f"Page {page_id} has not changed at source (version {current_version})")
                return None

            self.logger.info(f"Page {page_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            # Transform page to WebpageRecord with existing record context
            webpage_record = self._transform_to_webpage_record(
                page_data,
                RecordType.CONFLUENCE_PAGE,
                existing_record=record
            )
            if not webpage_record:
                return None

            # Fetch fresh permissions
            permissions = await self._fetch_page_permissions(page_id)
            if permissions is None:
                self.logger.warning(f"Restrictions for {page_id} could not be read; reindexing what is stored")
                return None
            # A READ restriction keeps inheriting and is recorded as RESTRICTED
            # instead; EDIT-only stays STRICT. Must match the
            # full-sync site above, or the two paths model the page differently.
            webpage_record.access_rule = (
                AccessRule.RESTRICTED
                if any(p.type == PermissionType.READ for p in permissions)
                else AccessRule.STRICT
            )
            webpage_record.rewrite_permissions = True

            return (webpage_record, permissions)

        except Exception as e:
            self.logger.error(f"Error fetching page {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_blogpost(
        self, org_id: str, record: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch blogpost from source for reindexing."""
        try:
            blogpost_id = record.external_record_id

            datasource = await self._get_fresh_datasource()
            response = await datasource.get_content_v1(
                content_id=str(blogpost_id),
                expand=CONTENT_V1_SINGLE_EXPAND,
            )

            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Blogpost {blogpost_id} not found at source, may have been deleted")
                return None

            blogpost_data = response.json()

            # Check if version changed
            current_version = blogpost_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Blogpost {blogpost_id} has no version number")
                return None

            # Compare versions
            if record.external_revision_id and str(current_version) == record.external_revision_id:
                self.logger.debug(f"Blogpost {blogpost_id} has not changed at source (version {current_version})")
                return None

            self.logger.info(f"Blogpost {blogpost_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            # Transform blogpost to WebpageRecord with existing record context
            webpage_record = self._transform_to_webpage_record(
                blogpost_data,
                RecordType.CONFLUENCE_BLOGPOST,
                existing_record=record
            )
            if not webpage_record:
                return None

            # Fetch fresh permissions
            permissions = await self._fetch_page_permissions(blogpost_id)
            if permissions is None:
                self.logger.warning(f"Restrictions for {blogpost_id} could not be read; reindexing what is stored")
                return None
            # A READ restriction keeps inheriting and is recorded as RESTRICTED
            # instead; EDIT-only stays STRICT. Must match the
            # full-sync site above, or the two paths model the page differently.
            webpage_record.access_rule = (
                AccessRule.RESTRICTED
                if any(p.type == PermissionType.READ for p in permissions)
                else AccessRule.STRICT
            )
            webpage_record.rewrite_permissions = True

            return (webpage_record, permissions)

        except Exception as e:
            self.logger.error(f"Error fetching blogpost {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_comment(
        self, org_id: str, record: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch comment from source for reindexing."""
        try:
            comment_id = record.external_record_id
            is_inline = record.record_type == RecordType.INLINE_COMMENT

            datasource = await self._get_fresh_datasource()
            response = await datasource.get_content_v1(
                content_id=str(comment_id),
                expand=CONTENT_V1_COMMENT_EXPAND,
            )

            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Comment {comment_id} not found at source, may have been deleted")
                return None

            response_data = response.json()
            comment_data = response_data

            response_links = response_data.get("_links", {})
            base_url = response_links.get("base")

            # Check if version changed
            current_version = comment_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Comment {comment_id} has no version number")
                return None

            # Compare versions using external_revision_id
            if record.external_revision_id and str(current_version) == record.external_revision_id:
                self.logger.debug(f"Comment {comment_id} has not changed at source (version {current_version})")
                return None

            self.logger.info(f"Comment {comment_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            comment_type = "inline" if is_inline else "footer"
            normalized = self._normalize_v1_comment_for_transform(comment_data, comment_type)

            container = comment_data.get("container") or {}
            page_id = None
            if container.get("type") in ("page", "blogpost"):
                page_id = str(container.get("id")) if container.get("id") else None
            if not page_id and record.parent_record_type == RecordType.WEBPAGE:
                page_id = record.parent_external_record_id

            parent_comment_id: Optional[str] = None
            if record.parent_record_type == RecordType.COMMENT:
                parent_comment_id = record.parent_external_record_id
            else:
                ancestors = comment_data.get("ancestors") or []
                cid_str = str(comment_data.get("id"))
                for anc in reversed(ancestors):
                    if anc.get("type") == "comment" and str(anc.get("id")) != cid_str:
                        parent_comment_id = str(anc.get("id"))
                        break

            if not page_id:
                self.logger.warning(f"Comment {comment_id}: could not resolve parent page id")
                return None

            parent_node_id = None
            parent_page_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=page_id,
            )
            if parent_page_record:
                parent_node_id = parent_page_record.id

            comment_record = self._transform_to_comment_record(
                normalized,
                page_id,
                record.external_record_group_id,
                comment_type,
                parent_comment_id,
                base_url=base_url,
                existing_record=record,
                parent_node_id=parent_node_id
            )

            if not comment_record:
                return None

            # Comments inherit permissions from parent page - fetch page permissions
            permissions = await self._fetch_page_permissions(page_id)
            if permissions is None:
                self.logger.warning(f"Restrictions for {page_id} could not be read; reindexing what is stored")
                return None
            # Comments follow the page's access through inheritance.
            comment_record.inherit_permissions = True
            comment_record.rewrite_permissions = True
            return (comment_record, [])

        except Exception as e:
            self.logger.error(f"Error fetching comment {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_attachment(
        self, org_id: str, record: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch attachment from source for reindexing."""
        try:
            attachment_id = record.external_record_id
            parent_content_id = record.parent_external_record_id

            if not parent_content_id:
                self.logger.warning(f"Attachment {attachment_id} has no parent content ID")
                return None

            # Fetch attachment metadata from source using v1 unified content API
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_content_v1(
                content_id=str(attachment_id),
                expand=CONTENT_V1_ATTACHMENT_EXPAND,
            )

            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Attachment {attachment_id} not found at source, may have been deleted")
                return None

            attachment_data = response.json()

            # Check if version changed
            current_version = attachment_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Attachment {attachment_id} has no version number")
                return None

            # Compare versions using external_revision_id
            if record.external_revision_id and str(current_version) == record.external_revision_id:
                self.logger.debug(f"Attachment {attachment_id} has not changed at source (version {current_version})")
                return None

            self.logger.info(f"Attachment {attachment_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            # Resolve parent context (handles both page and comment parents)
            parent_context = await self._resolve_attachment_parent_context(record, attachment_data)
            if not parent_context:
                return None
            
            immediate_parent_id, parent_record_type, parent_node_id, page_id_for_permissions = parent_context

            # Get space_id from existing record
            parent_space_id = record.external_record_group_id

            # Transform attachment to FileRecord with existing record context
            attachment_record = self._transform_to_attachment_file_record(
                attachment_data,
                immediate_parent_id,
                parent_space_id,
                existing_record=record,
                parent_node_id=parent_node_id,
                parent_record_type=parent_record_type
            )

            if not attachment_record:
                return None

            # Attachments inherit permissions from parent page - fetch page permissions
            permissions = await self._fetch_page_permissions(page_id_for_permissions)
            if permissions is None:
                self.logger.warning(f"Restrictions for {page_id_for_permissions} could not be read; reindexing what is stored")
                return None
            # Attachments follow the page's access through inheritance.
            attachment_record.inherit_permissions = True
            attachment_record.rewrite_permissions = True
            return (attachment_record, [])

        except Exception as e:
            self.logger.error(f"Error fetching attachment {record.external_record_id}: {e}")
            return None

    async def cleanup(self) -> None:
        """Cleanup resources."""
        self.logger.info("Cleaning up Confluence connector resources")
        # Add cleanup logic if needed

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """
        Get dynamic filter options for Confluence filters with cursor-based pagination.

        Supports:
        - space_keys: All available Confluence spaces
        - page_ids: Pages (with CQL fuzzy search when search term provided)
        - blogpost_ids: Blogposts (with CQL fuzzy search when search term provided)

        Args:
            filter_key: Filter field name
            page: Page number (for API compatibility, not used with cursor)
            limit: Items per page
            search: Search text to filter options (uses CQL fuzzy matching)
            cursor: Cursor for pagination (Confluence uses cursor-based pagination)

        Returns:
            FilterOptionsResponse with options and pagination metadata
        """
        if filter_key == "space_keys":
            return await self._get_space_options(page, limit, search, cursor)
        elif filter_key == "page_ids":
            return await self._get_page_options(page, limit, search, cursor)
        elif filter_key == "blogpost_ids":
            return await self._get_blogpost_options(page, limit, search, cursor)
        else:
            raise ValueError(f"Unsupported filter key: {filter_key}")

    async def _get_space_options(
        self,
        page: int,
        limit: int,
        search: Optional[str],
        cursor: Optional[str]
    ) -> FilterOptionsResponse:
        """Fetch available Confluence spaces with pagination.

        Uses CQL search for fuzzy matching when ``search`` is provided,
        otherwise lists all spaces via v1 REST. Both paths use
        ``_pagination_token_from_next_link`` so they work on Cloud v1 (cursor)
        and Data Center (``start`` offset) without branching.
        """
        # Get datasource backed by configured API client
        datasource = await self._get_fresh_datasource()

        spaces_list = []
        next_cursor = None

        if search:
            # Determine pagination parameters based on token type
            start_offset, cursor_token = self._split_pagination_token(cursor)
            
            # Use CQL search for fuzzy matching on space name/key
            spaces_response = await datasource.search_spaces_cql(
                search_term=search,
                limit=limit,
                start=start_offset,
                cursor=cursor_token,
            )

            if not spaces_response or spaces_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to search spaces: HTTP {spaces_response.status if spaces_response else 'No response'}",
                    status_code=spaces_response.status if spaces_response else None,
                )

            response_data = spaces_response.json()

            # CQL search returns results with nested 'space' object
            # Note: CQL response space object has key and name but NOT id
            for result in response_data.get("results", []):
                space = result.get("space", {})
                space_key = space.get("key")
                space_name = space.get("name") or space.get("title")

                # CQL response doesn't include space id, so we use key as identifier
                if space_key and space_name:
                    spaces_list.append({
                        "id": space_key,  # Use key as id since CQL doesn't return id
                        "key": space_key,
                        "name": space_name
                    })

            next_cursor_link = response_data.get("_links", {}).get("next")
            next_cursor = self._pagination_token_from_next_link(next_cursor_link)
        else:
            # v1 REST: list spaces (offset via ``start`` in ``_links.next``)
            try:
                start_offset = int(cursor) if cursor is not None else 0
            except (TypeError, ValueError):
                start_offset = 0

            spaces_response = await datasource.get_spaces_v1(
                limit=limit,
                start=start_offset,
                status="current",
                expand="",
            )

            if not spaces_response or spaces_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to fetch spaces: HTTP {spaces_response.status if spaces_response else 'No response'}",
                    status_code=spaces_response.status if spaces_response else None,
                )

            response_data = spaces_response.json()
            spaces_list = response_data.get("results", [])

            next_cursor_link = response_data.get("_links", {}).get("next")
            next_cursor = self._pagination_token_from_next_link(next_cursor_link)

        # Convert to FilterOption objects
        # Use key as id since the filter is "space_keys" and backend expects keys
        options = [
            FilterOption(
                id=space.get("key"),  # Frontend will use this value, backend expects keys
                label=space.get("name")
            )
            for space in spaces_list
            if space.get("key") and space.get("name")
        ]

        # Return success response
        return FilterOptionsResponse(
            success=True,
            options=options,
            page=page,
            limit=limit,
            has_more=next_cursor is not None,
            cursor=next_cursor
        )

    async def _get_page_options(
        self,
        page: int,
        limit: int,
        search: Optional[str],
        cursor: Optional[str]
    ) -> FilterOptionsResponse:
        """Fetch pages with offset-based pagination (v1 ``start``).

        Uses CQL search for fuzzy title matching when ``search`` is provided,
        otherwise lists all pages via v1 ``content/search``. Both Cloud v1 and
        Data Center return ``start=N`` in ``_links.next`` for these endpoints,
        so ``cursor`` here is the string form of an integer offset.
        """
        # Get datasource backed by configured API client
        datasource = await self._get_fresh_datasource()

        pages_list = []
        next_cursor = None

        if search:
            # Determine pagination parameters based on token type
            start_offset, cursor_token = self._split_pagination_token(cursor)
            
            # Use CQL search for fuzzy title matching
            pages_response = await datasource.search_pages_cql(
                search_term=search,
                limit=limit,
                start=start_offset,
                cursor=cursor_token,
            )

            if not pages_response or pages_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to search pages: HTTP {pages_response.status if pages_response else 'No response'}",
                    status_code=pages_response.status if pages_response else None,
                )

            response_data = pages_response.json()

            # CQL search returns results with nested 'content' object
            for result in response_data.get("results", []):
                content = result.get("content", {})
                if content.get("id") and content.get("title") and content.get("type") == "page":
                    pages_list.append(content)

            next_cursor_link = response_data.get("_links", {}).get("next")
            next_cursor = self._pagination_token_from_next_link(next_cursor_link)
        else:
            # v1 CQL content search — all pages (no space filter)
            # NOTE: If performance is an issue, add space key filter to scope results
            try:
                start_offset = int(cursor) if cursor is not None else None
            except (TypeError, ValueError):
                start_offset = None

            pages_response = await datasource.get_pages_v1(
                start=start_offset,
                limit=limit,
                order_by="title",
                sort_order="asc",
                expand="version",
            )

            if not pages_response or pages_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to fetch pages: HTTP {pages_response.status if pages_response else 'No response'}",
                    status_code=pages_response.status if pages_response else None,
                )

            response_data = pages_response.json()
            pages_list = response_data.get("results", [])

            next_cursor_link = response_data.get("_links", {}).get("next")
            next_cursor = self._pagination_token_from_next_link(next_cursor_link)

        # Convert to FilterOption objects
        options = [
            FilterOption(
                id=p.get("id"),
                label=p.get('title')
            )
            for p in pages_list
            if p.get("id") and p.get("title")
        ]

        return FilterOptionsResponse(
            success=True,
            options=options,
            page=page,
            limit=limit,
            has_more=next_cursor is not None,
            cursor=next_cursor
        )

    async def _get_blogpost_options(
        self,
        page: int,
        limit: int,
        search: Optional[str],
        cursor: Optional[str]
    ) -> FilterOptionsResponse:
        """Fetch blogposts with offset-based pagination (v1 ``start``).

        Uses CQL search for fuzzy title matching when ``search`` is provided,
        otherwise lists all blogposts via v1 ``content/search``. Both Cloud v1
        and Data Center return ``start=N`` in ``_links.next`` for these
        endpoints, so ``cursor`` here is the string form of an integer offset.
        """
        # Get datasource backed by configured API client
        datasource = await self._get_fresh_datasource()

        blogposts_list = []
        next_cursor = None

        if search:
            # Determine pagination parameters based on token type
            start_offset, cursor_token = self._split_pagination_token(cursor)
            
            # Use CQL search for fuzzy title matching
            blogposts_response = await datasource.search_blogposts_cql(
                search_term=search,
                limit=limit,
                start=start_offset,
                cursor=cursor_token,
            )

            if not blogposts_response or blogposts_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to search blogposts: HTTP {blogposts_response.status if blogposts_response else 'No response'}",
                    status_code=blogposts_response.status if blogposts_response else None,
                )

            response_data = blogposts_response.json()

            # CQL search returns results with nested 'content' object
            for result in response_data.get("results", []):
                content = result.get("content", {})
                if content.get("id") and content.get("title") and content.get("type") == "blogpost":
                    blogposts_list.append(content)

            next_cursor_link = response_data.get("_links", {}).get("next")
            next_cursor = self._pagination_token_from_next_link(next_cursor_link)
        else:
            try:
                start_offset = int(cursor) if cursor is not None else None
            except (TypeError, ValueError):
                start_offset = None

            blogposts_response = await datasource.get_blogposts_v1(
                start=start_offset,
                limit=limit,
                order_by="title",
                sort_order="asc",
                expand="version",
            )

            if not blogposts_response or blogposts_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to fetch blogposts: HTTP {blogposts_response.status if blogposts_response else 'No response'}",
                    status_code=blogposts_response.status if blogposts_response else None,
                )

            response_data = blogposts_response.json()
            blogposts_list = response_data.get("results", [])

            next_cursor_link = response_data.get("_links", {}).get("next")
            next_cursor = self._pagination_token_from_next_link(next_cursor_link)

        # Convert to FilterOption objects
        options = [
            FilterOption(
                id=bp.get("id"),
                label=bp.get('title')
            )
            for bp in blogposts_list
            if bp.get("id") and bp.get("title")
        ]

        return FilterOptionsResponse(
            success=True,
            options=options,
            page=page,
            limit=limit,
            has_more=next_cursor is not None,
            cursor=next_cursor
        )

    async def handle_webhook_notification(self, notification: dict) -> None:
        """Handle webhook notifications (not implemented)."""
        self.logger.warning("Webhook notifications not yet supported for Confluence")
        pass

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
    ) -> "ConfluenceDataCenterConnector":
        """Factory method to create a Confluence connector instance."""
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
