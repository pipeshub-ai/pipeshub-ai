"""
Confluence Cloud Connector

This connector syncs Confluence Cloud data including:
- Spaces with permissions
- Pages with content and metadata
- Users and their access

Authentication: OAuth 2.0 (3-legged OAuth)
"""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
)
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from logging import Logger
from typing import (
    Any,
    NamedTuple,
    Optional,
)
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
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    note_token_accepted,
    notify_reconnect,
    renew_access_token,
    switched_off_after_rejection,
)
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
)
from app.connectors.core.base.connector.stream_purpose import is_streaming_for_indexing
from app.connectors.core.base.data_processor.commenter_backfill import (
    SETTLED,
    CommenterBackfill,
    CommentersRead,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.data_store.graph_data_store import ensure_written
from app.connectors.core.base.error.stream_errors import (
    connection_failure,
    connector_not_ready,
    map_source_status,
    mark_connector_paused,
    not_downloadable,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.source_metadata import (
    ContentMetadata,
    apply_source_metadata,
    held_metadata,
    source_metadata,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.constants import (
    CONNECTOR_EMAIL_IDENTITY_INFO,
    AuthFieldKeys,
    IconPaths,
    OAuthConfigKeys,
)
from app.connectors.core.interfaces.connector.declaration import ConnectorDeclaration
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.auth_utils import include_jira_scope_enabled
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
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import log_sync_finished, note_unread_parts
from app.connectors.sources.atlassian.confluence_cloud import labels_pass
from app.connectors.sources.atlassian.confluence_cloud.block_parser import (
    ConfluenceBlockParser,
)
from app.connectors.sources.atlassian.confluence_cloud.declaration import (
    confluence_declaration,
)
from app.connectors.sources.atlassian.confluence_cloud.labels_pass import (
    DAY_MS,
    PAGE_LABELS_ROTATION_LIMIT,
    ApiTokenPacer,
    OAuthPacer,
    RotationUnit,
    needs_size,
    pass_outlook,
    rotation_order,
)
from app.connectors.sources.atlassian.confluence_cloud.page_links import page_mentions
from app.connectors.sources.atlassian.core.adf_markdown import media_reference
from app.connectors.sources.atlassian.core.apps import ConfluenceApp
from app.connectors.sources.atlassian.core.auth_fields import (
    INCLUDE_JIRA_SCOPE,
    confluence_include_jira_scope_field,
)
from app.connectors.sources.atlassian.core.commenters import (
    UNNAMED,
    confluence_commenters,
)
from app.connectors.sources.atlassian.core.confluence_access import (
    _is_folder,
    inherit_page_access,
    listing_modified_after,
    read_page,
    user_key,
)
from app.connectors.sources.atlassian.core.confluence_access import (
    content_id as listed_item_id,
)
from app.connectors.sources.atlassian.core.confluence_html import (
    HtmlImageContext,
    extract_attachment_filename_from_download_url,
    is_cloud_attachment_download_url,
    prepare_streaming_html,
)
from app.connectors.sources.atlassian.core.confluence_sync import (
    save_synced_records,
    synced,
)
from app.connectors.sources.atlassian.core.oauth import AtlassianScope
from app.connectors.sources.atlassian.core.people import confluence_people
from app.connectors.sources.atlassian.core.quota import (
    API_TOKEN_REQUESTS_PER_SECOND,
    OAUTH_REQUESTS_PER_SECOND,
    AtlassianQuotaExhausted,
    QuotaAwarePolicy,
    quota_reset_text,
)
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.core.org_context import spawn_in_request
from app.ee.permission_sync.confluence_cloud import (
    ID_SEARCH_CHUNK,
    ConfluenceCloudPermissionsMixin,
)
from app.models import content_state, page_labels
from app.models.blocks import (
    Block,
    BlockComment,
    BlockGroup,
    BlocksContainer,
    BlockSubType,
    BlockType,
    ChildRecord,
    ChildType,
    DataFormat,
    GroupSubType,
    GroupType,
)
from app.models.content_state import content_state_of
from app.models.entities import (
    AppUser,
    CommentRecord,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    User,
    WebpageRecord,
)
from app.models.permission import Permission, PermissionType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    in_connector_trash,
)
from app.services.notification.types import (
    NotificationOutcome,
    NotificationRecipientRole,
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.confluence.confluence import (
    ConfluenceClient as ExternalConfluenceClient,
)
from app.sources.client.http.http_response import HTTPResponse
from app.sources.client.http.http_retry import is_retryable_status
from app.sources.external.common.atlassian import AtlassianMultiSiteError
from app.sources.external.confluence.confluence import ConfluenceDataSource
from app.utils import clock
from app.utils.api_call import ApiCallError
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import (
    error_text,
    log_failure,
    log_skipped_failure,
    log_skipped_part,
)
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import utc_day
from app.utils.url_redaction import redact_urls_in_text

# Confluence Cloud OAuth URLs
AUTHORIZE_URL = "https://auth.atlassian.com/authorize"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"

# How far back each incremental sync re-reads before its checkpoint. CQL reads dates
# in the site's time zone, not UTC; the admin's date filters are used as set.
TIME_OFFSET_HOURS = 24

# Each listed item's read and update restrictions, so a complete one needs no read of its own per item.
LISTING_RESTRICTION_EXPAND = (
    "restrictions.read.restrictions.user,restrictions.read.restrictions.group,"
    "restrictions.update.restrictions.user,restrictions.update.restrictions.group"
)

# Expand parameters for fetching pages and blogposts with required metadata
# Includes: ancestors, history, space, attachments, and comments
CONTENT_EXPAND_PARAMS = (
    "ancestors,"
    "history.lastUpdated,"
    "space,"
    "children.attachment,"
    "children.attachment.history.lastUpdated,"
    "children.attachment.version,"
    "childTypes.comment,"
    + LISTING_RESTRICTION_EXPAND
)


def content_expand() -> str:
    """The expansions of a page or blog post listing: with the page's labels while they are written (read at call time)."""
    return f"{CONTENT_EXPAND_PARAMS},{page_labels.PAGE_LABELS_EXPAND}" if page_labels.PAGE_LABELS_WRITE else CONTENT_EXPAND_PARAMS



# Page size Confluence gives an expanded v1 collection (children.attachment) when it names
# no limit; CONTENT_EXPAND_PARAMS asks for none.
V1_EXPANSION_DEFAULT_LIMIT = 25

# Expand parameters for fetching folders with required metadata
# Folders don't need attachment or comment children
FOLDER_EXPAND_PARAMS = (
    "ancestors,"
    "history.lastUpdated,"
    "space,"
    + LISTING_RESTRICTION_EXPAND
)

# Graph page size when looking for records the source no longer has
RECORD_SCAN_PAGE_SIZE = 500

# A whole-site listing (users, spaces) returns only what the account may see, so Confluence
# refuses the listing itself only when the sign-in is rejected (401), the account has lost its
# Confluence access (403), or no Confluence answers at the site (404). What the admin is told for each.
# The group list is narrower: Atlassian documents its 403 as "may not view groups", so only its 401 is here.
SITE_LISTING_REFUSALS = {
    HttpStatusCode.UNAUTHORIZED.value: (
        "Confluence rejected this connector's sign-in (HTTP 401). It may have been revoked or expired, or its app "
        "or account may have been removed. Reconnect it, or replace its token, in the connector's settings."
    ),
    HttpStatusCode.FORBIDDEN.value: (
        "The connector's account can no longer use Confluence on this site (HTTP 403). Give it Confluence access, "
        "or reconnect the connector with an account that has it."
    ),
    HttpStatusCode.NOT_FOUND.value: (
        "No Confluence was found on this site (HTTP 404): the site, its Confluence, or the connector's access to it "
        "may have been removed. Check the site and reconnect the connector."
    ),
}



def atlassian_error(response: HTTPResponse) -> str:
    """Atlassian's own code and message from an error answer, bounded and without URLs, for the log."""
    try:
        body = response.json()
    except Exception:
        return "no readable error body"
    if not isinstance(body, dict):
        return "no readable error body"
    errors = body.get("errors")
    first = errors[0] if isinstance(errors, list) and errors else None  # v2: {"errors": [{"code", "title", "detail"}]}
    if isinstance(first, dict):
        code, message = first.get("code"), first.get("detail") or first.get("title")
    else:  # v1 and the API gateway: {"statusCode"/"code", "message"}
        code, message = body.get("code") or body.get("statusCode"), body.get("message") or body.get("reason")
    text = f"{code}: {message}" if code is not None else str(message or "no error message")
    return redact_urls_in_text(" ".join(text.split()))[:200]


# Largest page the v2 space content listings return
V2_CONTENT_LIST_LIMIT = 250

# GET /pages/{id} and GET /blogposts/{id} filter by ``status`` and state no default, and an archived page is not found
# unless ``archived`` is named. Every read by id names what it accepts; a trashed or deleted page still reads as gone.
# The blog post's status enum has no ``archived``.
PAGE_READ_STATUSES = ["current", "archived"]
BLOGPOST_READ_STATUSES = ["current"]


class GoneAtSource(Exception):
    """Confluence answered 404 for a stored record: it was deleted or the account lost access."""


# Sync point of the commenter backfill's cursor (``data_processor/commenter_backfill.py``).
COMMENTERS_BACKFILL_SYNC_KEY = "commenters_backfill"


class CommentsUnreadable(Exception):
    """A page's comments could not be read in full, so its blocks must not be indexed without them."""


class CommentsGone(CommentsUnreadable):
    """Confluence answered 404 for a page's comment listing: the page was deleted or the account lost access."""


def _held(records: Iterable[Record]) -> list[Record]:
    """The stored records a sync treats as held: all but those this connector put in the trash.

    A save of one in the connector's trash restores it. Only the content sync, which knows the filters, may bring one
    back (the recovery of what is listed but not held), so the keep lists, the reads of access again and the state
    writes work on these alone.
    """
    return [r for r in records if not in_connector_trash(r)]


class ContentListing(NamedTuple):
    """What one space's page or blog post listing read.

    ``full`` means it ran without a checkpoint, so ``seen`` holds every item the
    sync filters admit; otherwise ``seen`` holds only what changed since then.
    ``resumed``: a full listing that picked up where an earlier one stopped, so
    ``seen`` lacks what that earlier part read.
    ``checkpoint_time`` is the checkpoint the listing earned, or None when it
    must not move.
    """

    full: bool
    complete: bool
    seen: frozenset[str]
    checkpoint_key: str
    checkpoint_time: str | None
    resumed: bool = False


class PageWrites:
    """Saves one listing page while the next one is read from Confluence.

    At most one save runs at a time, and each starts only when the one before it has
    finished, so pages are written, and their checkpoints moved, in listing order.
    """

    def __init__(self, logger: Logger) -> None:
        self._task: asyncio.Task[None] | None = None
        self._failed: Exception | None = None
        self._logger = logger

    async def submit(self, save: Coroutine[Any, Any, None]) -> None:
        """Start this page's save once the previous page's has finished; its error is raised here."""
        try:
            await self.drain()
        except BaseException:
            save.close()  # it never starts
            raise
        self._task = spawn_in_request(save)

    async def drain(self) -> None:
        """Wait for the save in flight, raising its error; once a save failed, every later call raises it again,
        so a caller that catches it once cannot carry on as if the page was saved."""
        task, self._task = self._task, None
        if task is not None:
            try:
                await task
            except Exception as e:
                self._failed = e
        if self._failed is not None:
            raise self._failed

    async def settle(self, raised: Exception) -> None:
        """On ``raised``, already on its way out: let the save in flight finish, and log (not raise) an error of its own."""
        try:
            await self.drain()
        except Exception as e:
            if e is raised:
                return
            self._logger.warning(f"Saving a listing page failed too: {e}")

    async def cancel(self) -> None:
        """The sync was cancelled: cancel the save in flight too (its transaction rolls back)."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            with contextlib.suppress(BaseException):
                await task


# Whether a shown image's file record, by its indexing status, is linked instead of inlining the image.
# Linked only once the record's content is indexed (COMPLETED). A record still on its way may yet fail,
# and one waiting for multimodal models is not requeued when they are enabled, while a page re-index
# restores an inline copy; so every other status keeps the image inline, at worst a second copy until
# the page is next indexed, never a missing one. Every status is decided here.

# The most ids one v2 /pages or /blogposts read may filter on.
V2_ID_FILTER_MAX = 250
# Ends a page's stored revision when its links could not be read with it (``_set_page_links``).
LINKS_UNREAD_SUFFIX = ":l0"
# The most pages of one space and type whose links are read again by id on the next sync (``_retry_links_owed``).
# Past it the rest wait for a listing that reaches them: a full sync, or an edit of the page.
LINKS_OWED_MAX = 1_000


def _adf_value_of(data: dict[str, Any]) -> Any:  # noqa: ANN401 - the ADF value as the API returns it
    """The ``atlas_doc_format`` body value of a v2 page or blog post read with that body format."""
    body = data.get("body") if isinstance(data, dict) else None
    adf = body.get("atlas_doc_format") if isinstance(body, dict) else None
    return adf.get("value") if isinstance(adf, dict) else None


class ListedBodies:
    """The ADF bodies of one listing page's items, read in one v2 call the first time any of them is needed.

    Only items whose inline attachment list holds an image, and those in ``link_ids`` (whose links are read again),
    can need their body, so only those are read, and only from the first one asked for onwards: items already passed
    (unchanged, skipped) are not read. An item the batch read did not return is not in ``bodies``; its caller reads it
    on its own as before.
    """

    def __init__(self, items: list[dict[str, Any]], link_ids: set[str] | frozenset[str] = frozenset()) -> None:
        self._order: list[str] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            listed = ((item.get("children") or {}).get("attachment") or {}).get("results") or []
            if str(item["id"]) in link_ids or any(
                isinstance(a, dict)
                and str(a.get("mediaType") or (a.get("extensions") or {}).get("mediaType") or (a.get("metadata") or {}).get("mediaType") or "").startswith("image/")
                for a in listed
            ):
                self._order.append(str(item["id"]))
        self._read = False
        self.bodies: dict[str, Any] = {}

    async def body_of(
        self, datasource: ConfluenceDataSource, content_type: str, item_id: str, logger: Logger
    ) -> tuple[bool, Any]:
        """(found, ADF value) for one item; found is False when the item must be read on its own."""
        item_id = str(item_id)
        if not self._read and item_id in self._order:
            self._read = True
            wanted = self._order[self._order.index(item_id):]
            for start in range(0, len(wanted), V2_ID_FILTER_MAX):
                chunk = [int(i) for i in wanted[start:start + V2_ID_FILTER_MAX] if i.isdigit()]
                if not chunk:
                    continue
                try:
                    read = datasource.get_pages if content_type == "page" else datasource.get_blog_posts
                    response = await read(id=chunk, body_format="atlas_doc_format", limit=V2_ID_FILTER_MAX)
                    if not response or response.status != HttpStatusCode.SUCCESS.value:
                        continue
                    data = response.json()
                except Exception as e:
                    logger.debug(f"Could not read {len(chunk)} {content_type} bodies at once; reading them one by one: {e}")
                    continue
                for result in (data.get("results") or []) if isinstance(data, dict) else []:
                    adf = ((result or {}).get("body") or {}).get("atlas_doc_format")
                    if isinstance(adf, dict) and "value" in adf and result.get("id"):
                        self.bodies[str(result["id"])] = adf["value"]
        if item_id in self.bodies:
            return True, self.bodies[item_id]
        return False, None


LINKS_RECORD_BY_STATUS: dict[str, bool] = {
    ProgressStatus.COMPLETED.value: True,
    ProgressStatus.NOT_STARTED.value: False,
    ProgressStatus.QUEUED.value: False,
    ProgressStatus.IN_PROGRESS.value: False,
    ProgressStatus.PAUSED.value: False,
    ProgressStatus.FAILED.value: False,
    ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value: False,
    ProgressStatus.AUTO_INDEX_OFF.value: False,
    ProgressStatus.EMPTY.value: False,
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value: False,
    ProgressStatus.SKIPPED.value: False,
    ProgressStatus.PASSWORD_PROTECTED.value: False,
}

# Largest image inlined into a page's content (10 MiB, as fetch_authenticated_binary allows).
MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024
# Images inlined into one page in all; past it the rest stay attachment records.
MAX_INLINE_IMAGE_BYTES_PER_PAGE = 40 * 1024 * 1024


def images_not_inlined(attachments: list[dict[str, Any]]) -> set[str]:
    """Image attachments left out of the page body, so they stay attachment records instead.

    Decided from the attachment list alone, so sync and streaming leave out the same ones:
    an image over MAX_INLINE_IMAGE_BYTES, and any image that would take the page's images
    past MAX_INLINE_IMAGE_BYTES_PER_PAGE (in list order).
    """
    left_out: set[str] = set()
    total = 0
    for att in attachments:
        att_id = att.get("id")
        extensions = att.get("extensions") or {}
        if not att_id or not str(att.get("mediaType") or extensions.get("mediaType") or "").startswith("image/"):
            continue
        size = att.get("fileSize", extensions.get("fileSize"))
        # shortcut: an image of unknown size counts as 0; the per-download size guard still applies.
        size = size if isinstance(size, int) else 0
        if size > MAX_INLINE_IMAGE_BYTES or total + size > MAX_INLINE_IMAGE_BYTES_PER_PAGE:
            left_out.add(str(att_id))
        else:
            total += size
    return left_out

# Most users /wiki/rest/api/search/user?cql=type=user returns (Atlassian's documented cap).
USER_SEARCH_CAP = 10_000
# Rows asked of Jira's user search per lookup; a page this full may hide the match.
JIRA_USER_SEARCH_PAGE = 50


def _names_email(rows: list[dict], email: str) -> bool:
    return any((r.get("emailAddress") or "").strip().lower() == email for r in rows)

def extract_media_from_adf(adf_content: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Extract all media nodes from ADF content.

    Returns list of media info dicts with:
        - id: Media ID/token
        - alt: Alt text (usually filename)
        - type: Media type (file, image, etc.)
        - width: Image width (if available)
        - height: Image height (if available)
        - collection: Media collection (if available)
    """
    if not adf_content or not isinstance(adf_content, dict):
        return []

    media_nodes: list[dict[str, Any]] = []

    def traverse(node: dict[str, Any]) -> None:
        """Recursively traverse ADF nodes to find media."""
        if not isinstance(node, dict):
            return

        node_type = node.get("type", "")

        # Check if this is a media node
        if node_type == "media":
            attrs = node.get("attrs", {})
            # Get filename from multiple sources:
            # - __fileName: Used for PDFs and other files
            # - alt: Used for images (usually contains filename)
            alt_text = attrs.get("alt", "")
            internal_filename = attrs.get("__fileName", "")
            # Best filename: prefer __fileName (more reliable for files), fallback to alt
            filename = internal_filename or alt_text

            media_info = {
                "id": attrs.get("id", ""),
                "alt": alt_text,
                "filename": filename,  # Best filename for matching
                "type": attrs.get("type", "file"),
                "width": attrs.get("width"),
                "height": attrs.get("height"),
                "collection": attrs.get("collection", ""),
            }
            if media_info["id"]:  # Only add if we have an ID
                media_nodes.append(media_info)

        # Recurse into content
        if "content" in node:
            for child in node.get("content", []):
                traverse(child)

    # Start traversal from root
    if "content" in adf_content:
        for node in adf_content.get("content", []):
            traverse(node)
    else:
        traverse(adf_content)

    return media_nodes


def _first_connection_failure(exc: BaseException) -> HTTPException | None:
    """What Confluence's answer means for the user, from the first error in the chain that carries one.

    The client wraps Atlassian's status (an ``ApiCallError``) in a plain exception, so the top of
    the chain alone says nothing.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        failure = connection_failure(current, connector="Confluence")
        if failure is not None:
            return failure
        current = current.__cause__ or current.__context__
    return None


@ConnectorBuilder("Confluence")\
    .in_group("Atlassian")\
    .with_description("Sync pages, folders, spaces, and users from Confluence Cloud")\
    .with_categories(["Knowledge Management", "Collaboration"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_resilience_config(rate_limit=API_TOKEN_REQUESTS_PER_SECOND, max_retries=3)\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Confluence",
            authorize_url=AUTHORIZE_URL,
            token_url=TOKEN_URL,
            redirect_uri="connectors/oauth/callback/Confluence",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=AtlassianScope.get_confluence_read_access(),
                agent=AtlassianScope.get_confluence_read_access()
            ),
            fields=[
                CommonFields.client_id("Atlassian OAuth App"),
                CommonFields.client_secret("Atlassian OAuth App"),
                confluence_include_jira_scope_field(),
            ],
            icon_path=IconPaths.connector_icon(Connectors.CONFLUENCE.value),
            app_group="Atlassian",
            app_description="OAuth application for accessing Confluence Cloud API and collaboration features",
            app_categories=["Knowledge Management", "Collaboration"]
        ),
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            AuthField(
                name="baseUrl",
                display_name="Base URL",
                placeholder="https://yourcompany.atlassian.net",
                description="The base URL of your Atlassian instance",
                field_type="URL",
                required=True,
                max_length=2000,
                is_secret=False,
            ),
            AuthField(
                name="email",
                display_name="Email",
                placeholder="your-email@company.com",
                description="Your Atlassian account email",
                field_type="TEXT",
                required=True,
                max_length=500,
                is_secret=False,
            ),
            AuthField(
                name="apiToken",
                display_name="API Token",
                placeholder="your-api-token",
                description="API token from Atlassian account settings",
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
            "Confluence Cloud OAuth Setup",
            "https://developer.atlassian.com/cloud/confluence/oauth-2-3lo-apps/",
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
    )\
    .build_decorator()

class ConfluenceConnector(ConfluenceCloudPermissionsMixin, BaseConnector):
    """
    Confluence Cloud Connector

    This connector syncs Confluence Cloud data including:
    - Spaces with permissions
    - Folders (organizational structure)
    - Pages with content and metadata
    - Blogposts with content and metadata
    - Users and their access

    Authentication: OAuth 2.0 (3LO - 3-legged OAuth)
    """

    user_link_steps = ("_sync_users", "_sync_user_groups", "_reconcile_inactive_app_users")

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
        """Initialize the Confluence connector."""
        super().__init__(
            ConfluenceApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        # Client instances
        self.external_client: ExternalConfluenceClient | None = None
        self.data_source: ConfluenceDataSource | None = None
        self.connector_id: str = connector_id
        # Email from GET /wiki/rest/api/user/current (cached in init)
        self._authenticated_confluence_email: str | None = None
        self._authenticated_confluence_account_id: str | None = None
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
        self.audit_log_sync_point = _create_sync_point(SyncDataPointType.RECORDS)

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # Lazy cache: lowercased Confluence group name -> external group id (UUID)
        self._group_name_to_external_id: dict[str, str] | None = None
        # From the members' accountStatus in the last group sync that read every member list.
        self._inactive_account_ids: set[str] = set()
        # Lowercased email -> the active accounts that hold it.
        self._active_member_emails: dict[str, set[str]] = {}
        # This sync's group read, kept only once it has read every member list.
        self._pending_inactive_ids: set[str] = set()
        self._pending_active_emails: dict[str, set[str]] = {}
        # Lowercased email -> the stored links (``get_app_user_links`` items), read when the user sync starts.
        self._linked_users: dict[str, list[Any]] = defaultdict(list)
        # Lowercased email -> the accounts this run's user search listed with it, on any page.
        self._listed_accounts: dict[str, set[str]] = defaultdict(set)
        # Lowercased email -> accountId -> a listed user whose address is linked to another account, linked by
        # _link_moved_addresses once every page and the group read are in.
        self._moved_users: dict[str, dict[str, AppUser]] = defaultdict(dict)
        self._group_read_complete = False
        # This sync's user search read every page, under the search cap.
        self._user_list_complete = False
        # Until one group read completes (as after a restart) no status is known, so every user waits for it.
        self._account_statuses_known = False
        # Users _sync_users held back; saved if this sync's group read finds them active.
        self._held_back_users: list[AppUser] = []
        self._space_listing_complete = False
        # Per space and type, the ids of pages whose links this sync could not read and of those it read
        # (``_note_links_read``), for ``_retry_links_owed``.
        self._links_reads: dict[tuple[str, RecordType], tuple[set[str], set[str]]] = {}
        # Keys of the spaces whose permissions could not be read this sync.
        self._unread_spaces: set[str] = set()
        # The site's wiki URL (https://<site>/wiki) from a listing's _links.base, for web links.
        self._site_wiki_url: str | None = None
        # What this run could not do, sent once as one notification when it ends.
        self._sync_problems: list[str] = []
        # (space key, what was skipped) -> count, shown as one line per pair.
        self._skipped_items: dict[tuple[str, str], int] = defaultdict(int)
        # Part of the source went unread, so a full sync must not unlink what it did not see.
        self._sync_read_incomplete = False
        # The client's retry policy, one per request rate (see _client_resilience).
        self._client_policies: dict[float, QuotaAwarePolicy] = {}
        self._client_policy: QuotaAwarePolicy | None = None
        self._run_started_at = 0.0
        self._persistent_problems: set[str] = set()
        self._quota_hit_in_run = False
        # Syncs, re-indexes and streams running on this instance; the HTTP client closes after the last.
        self._in_use = 0
        self._sync_finished = False
        self._close_after_sync = False
        # Pages just stored as blocks, whose comment records from older versions are dropped once saved.
        self._now_blocks: dict[str, RecordType] = {}
        # Stored pages whose labels this run read and could not keep whole: their stored labels are taken off before the save.
        self._labels_unread: set[str] = set()
        # Stored pages whose labels this run's listing already stored: the labels pass does not write them again.
        self._labels_stamped: set[str] = set()
        # The status the audit log was refused with this run (401/403), if it was.
        self._audit_log_refused: int | None = None

    async def _build_confluence_client(self):
        """EE override point: swap to EE ConfluenceClient for org-scoped OAuth inheritance."""
        return await ExternalConfluenceClient.build_from_services(
            logger=self.logger,
            config_service=self.config_service,
            connector_instance_id=self.connector_id,
            resilience=await self._client_resilience(),
            public_only=public_only_for_scope(self.scope),
        )

    async def _client_resilience(self) -> QuotaAwarePolicy:
        """The rate limit and retry policy for this connector's client, by how it authenticates.

        OAuth calls are paced lower than API-token calls to stay inside Atlassian's hourly
        points quota. Kept across re-inits so a re-init does not reset a throttle or a spent quota.
        """
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        auth = config.get("auth") if isinstance(config, dict) else None
        # Unknown auth gets the lower OAuth pace.
        auth_type = str((auth.get("authType") if isinstance(auth, dict) else None) or "OAUTH").upper()
        rate = OAUTH_REQUESTS_PER_SECOND if auth_type == "OAUTH" else API_TOKEN_REQUESTS_PER_SECOND
        policy = self._client_policies.get(rate)
        if policy is None:
            declared = self.resilience
            policy = QuotaAwarePolicy(
                rate_limit=rate,
                max_retries=declared.max_retries if declared else 3,
                base_delay=declared.base_delay if declared else 1.0,
                max_delay=declared.max_delay if declared else 60.0,
                name=str(self.connector_name),
                logger=self.logger,
            )
            # Every call still spends the org's shared Atlassian budget (WP-38), not only this process's pace.
            policy.shared = declared.shared if declared else None
            self._client_policies[rate] = policy
        self._client_policy = policy
        return policy

    def _quota_spent_this_run(self) -> float | None:
        """When Atlassian's quota resets, if running out of it stopped part of this run; else None."""
        policy = self._client_policy
        reset_at = policy.quota_reset_at if policy else None
        return reset_at if reset_at and self._quota_hit_in_run else None

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return confluence_declaration()

    async def init(self) -> bool:
        """Initialize the Confluence connector with credentials and client."""
        try:
            self.logger.info("🔧 Initializing Confluence Cloud Connector...")

            # Build client from services (handles config loading, token, base URL internally)
            self.external_client = await self._build_confluence_client()
            self.pace_http_client(self.external_client.get_client())

            # Initialize data source
            self.data_source = ConfluenceDataSource(self.external_client)
            await self._cache_authenticated_confluence_email()
            await self._remember_configured_site()

            self.logger.info("✅ Confluence connector initialized successfully")
            return True

        except AtlassianMultiSiteError as e:
            # Propagate the actionable reason so the API surfaces it instead of the
            # generic "Failed to initialize connector" message.
            await self._notify_multi_site_ambiguity(e)
            raise ConnectorInitError(str(e)) from e
        except ValueError as e:
            # The client builder's own message names the missing or bad setting.
            raise ConnectorInitError(f"Confluence settings are incomplete: {e}") from e
        except Exception as e:
            # The message reaches any user who opens a record while the connector starts, so no raw
            # error text (hosts, response bodies). What Confluence answered still decides what it says:
            # an expired grant, a missing permission and an outage each need a different fix.
            failure = _first_connection_failure(e)
            if failure is not None:
                raise ConnectorInitError(str(failure.detail)) from e
            raise ConnectorInitError(
                "Couldn't connect to Confluence. Check the site URL and the credentials in "
                "Connector Settings, then try again."
            ) from e

    # Process-wide: each failed start builds a new connector instance.
    _failed_start_noticed_at: dict[str, float] = {}
    _FAILED_START_NOTICE_WINDOW_S = 600

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        """A sync could not start: tell the creator and the org admins, on every failed start."""
        if error is not None and isinstance(error.__cause__, AtlassianMultiSiteError):
            return  # init already sent its own notice for this
        # One start can be retried several times (a redelivered event builds a new instance each
        # time), so one notice per connector per window; the next scheduled run notifies again.
        now = time.time()
        last = ConfluenceConnector._failed_start_noticed_at.get(self.connector_id, 0.0)
        if now - last < self._FAILED_START_NOTICE_WINDOW_S:
            return
        ConfluenceConnector._failed_start_noticed_at[self.connector_id] = now
        # The reason is a sentence of its own (it ends with "try again."); the notice adds the period.
        reason = (str(error)[:300] if error else "the connector could not be set up").rstrip(". ")
        try:
            await self.notify_and_wait(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title=f"{self.display_name}: could not start",
                message=(
                    f"PipesHub could not start the Confluence connector: {reason}. Syncs and opening its "
                    "records fail until this is fixed."
                ),
                recipient_user_ids=[self.created_by] if self.created_by else None,
                recipient_roles=[NotificationRecipientRole.ADMIN],
                suppress_repeats=False,
            )
        except Exception as e:
            self.logger.error(f"Could not send the failed-start notification: {e}")

    async def _cache_authenticated_confluence_email(self) -> None:
        """Cache the email of the account the connector is authenticated as; never fails init."""
        try:
            response = await self.data_source.get_current_user_v1()
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                return
            data = response.json() or {}
            self._authenticated_confluence_email = (data.get("email") or "").strip() or None
            self._authenticated_confluence_account_id = data.get("accountId")
        except Exception as e:
            self.logger.debug("Could not fetch authenticated Confluence user during init: %s", e)

    async def _notify_multi_site_ambiguity(self, error: AtlassianMultiSiteError) -> None:
        """Notify admin: account-level app reaches multiple sites — needs a new
        Resource-restricted OAuth app (grants cannot be changed on an existing app)."""
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR,
            severity=NotificationSeverity.ERROR,
            title="Confluence connector: Resource-restricted OAuth required",
            message=(
                "This OAuth app has access to multiple Confluence sites. "
                "Create a single-site (resource-restricted) OAuth app in the "
                "Atlassian Developer Console, then reconnect."
            ),
        )

    async def _get_fresh_datasource(self) -> ConfluenceDataSource:
        """
        Get ConfluenceDataSource with ALWAYS-FRESH access token.

        This method:
        1. Fetches current OAuth token from config
        2. Compares with existing client's token
        3. Updates client ONLY if token changed (mutation)
        4. Returns datasource with current token

        For API_TOKEN auth, returns existing datasource (no token refresh needed).

        Returns:
            ConfluenceDataSource with current valid token
        """
        if not self.external_client:
            raise connector_not_ready(self.display_name)

        # Fetch current config from etcd (async I/O)
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")

        if not config:
            raise connector_not_ready(self.display_name)

        # Check auth type
        auth_config = config.get("auth", {}) or {}
        auth_type = auth_config.get("authType", "OAUTH")

        # For API_TOKEN auth, no token refresh needed - return existing datasource
        if auth_type == "API_TOKEN":
            return ConfluenceDataSource(self.external_client)

        # For OAuth, extract fresh access token and update if changed
        credentials_config = config.get("credentials", {}) or {}
        fresh_token = credentials_config.get("access_token", "")

        if not fresh_token:
            raise connector_not_ready(self.display_name)

        # Get current token from client
        internal_client = self.external_client.get_client()
        current_token = internal_client.get_token()

        # Update client's token if it changed (mutation)
        if current_token != fresh_token:
            self.logger.debug("🔄 Updating client with refreshed access token")
            internal_client.set_token(fresh_token)

        # Return datasource with updated client
        return ConfluenceDataSource(self.external_client)

    async def test_connection_and_access(self) -> bool:
        """Test connection and access to Confluence API.

        Raises ConnectorInitError with a message the admin can act on (bad credentials,
        missing OAuth scope, wrong site URL, no Confluence access); the API shows it as is.
        """
        if not self.external_client:
            self.logger.error("External client not initialized")
            return False
        try:
            # Test by fetching spaces with a limit of 1
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_spaces(
                limit=1
            )
        except (ConnectorInitError, HTTPException):
            # An HTTPException here already says what to do (e.g. the connector is not connected).
            raise
        except Exception as e:
            self.logger.error(f"Connection test failed: {e}", exc_info=True)
            raise ConnectorInitError(
                f"Couldn't reach Confluence at {self._site_url_for_messages()}. "
                "Check the site URL and that it can be reached from PipesHub."
            ) from e

        status = response.status if response else None
        if status == HttpStatusCode.SUCCESS.value:
            self.logger.info("✅ Confluence connector connection test passed")
            return True
        self.logger.error(f"Connection test failed with status: {status if status else 'No response'}")
        message = await self._connection_error_message(status, response)
        raise ConnectorInitError(message) from ApiCallError(message, status_code=status)

    def _site_url_for_messages(self) -> str:
        """The site this connector talks to, for error messages."""
        try:
            return self.external_client.get_client().get_base_url().split("/wiki/")[0]
        except Exception:
            return "the configured site"

    async def _connection_error_message(self, status: int | None, response: object) -> str:
        """What a failed connection test means, by HTTP status."""
        site = self._site_url_for_messages()
        try:
            body = (response.text() or "") if response is not None else ""
        except Exception:
            body = ""
        if status == HttpStatusCode.UNAUTHORIZED.value and "scope" in body.lower():
            missing = await self._missing_oauth_scopes()
            named = f" Missing: {', '.join(missing)}." if missing else ""
            return (
                "The OAuth app was not granted every Confluence scope the connector needs."
                f"{named} Add them to the app in the Atlassian Developer Console, then reconnect."
            )
        if status == HttpStatusCode.UNAUTHORIZED.value:
            return (
                f"Confluence at {site} rejected the credentials (HTTP 401). Check the email and API "
                "token, or reconnect the OAuth app."
            )
        if status == HttpStatusCode.FORBIDDEN.value:
            return (
                f"The account signed in to {site} but can't read Confluence (HTTP 403). Give it "
                "Confluence access and permission to view the spaces to sync."
            )
        if status == HttpStatusCode.NOT_FOUND.value:
            return (
                f"No Confluence site was found at {site} (HTTP 404). The site URL should look like "
                "https://yourcompany.atlassian.net."
            )
        return (
            f"Confluence at {site} did not answer the connection test (HTTP {status or 'no response'}). "
            "Try again in a few minutes."
        )

    async def _missing_oauth_scopes(self) -> list[str]:
        """The connector's OAuth scopes that the token was not granted; empty when unknown."""
        try:
            token = self.external_client.get_client().get_token()
            resources = await ExternalConfluenceClient.get_accessible_resources(token)
        except Exception as e:
            self.logger.debug(f"Could not read the granted OAuth scopes: {e}")
            return []
        granted = {scope for resource in resources for scope in (getattr(resource, "scopes", None) or [])}
        if not granted:
            return []
        return sorted(set(AtlassianScope.get_confluence_read_access()) - granted)

    async def _read_site_listing(
        self,
        listing: str,
        call: Callable[[ConfluenceDataSource], Awaitable[HTTPResponse | None]],
        refused: tuple[int, ...] = tuple(SITE_LISTING_REFUSALS),
    ) -> HTTPResponse | None:
        """One page of a whole-site listing (``listing``: "user list", "group list", "space list").

        Raises ReconnectRequiredError when Confluence refuses the listing itself with a status in
        ``refused``, before the caller reads, saves or removes anything. Any other answer is the
        caller's to handle.
        """
        response = await call(await self._get_fresh_datasource())
        renewed = response is not None and response.status == HttpStatusCode.UNAUTHORIZED.value and (
            await renew_access_token(self) is None
        )
        if renewed:
            response = await call(await self._get_fresh_datasource())
        why = SITE_LISTING_REFUSALS.get(response.status) if response is not None and response.status in refused else None
        if why is None:
            return response
        # The raised error is for the customer; Atlassian's own reason is only here.
        self.logger.warning(
            f"Confluence refused the {listing} (HTTP {response.status}, {atlassian_error(response)}): "
            "the sync stops here and removes nothing it has not read"
        )
        raise ReconnectRequiredError(
            f"Confluence refused the {listing}. {why} Syncing stopped there, and nothing it could not read was removed."
        )

    async def run_sync(self) -> None:
        """
        Run full synchronization of Confluence Cloud data.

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
        self._sync_problems = []
        self._skipped_items = defaultdict(int)
        self._sync_read_incomplete = False
        self._persistent_problems = set()
        self._quota_hit_in_run = False
        self._run_started_at = time.time()
        self._in_use += 1
        self._sync_finished = False
        self._now_blocks = {}
        self._labels_unread = set()
        self._labels_stamped = set()
        self._content_reader().new_sync()
        try:
            # Reset so a value left by an earlier run never counts as this run's listing. The removal
            # pass needs no client, so a run that cannot start still removes a link it should not keep.
            self._user_listing = None
            await self.drop_authenticator_link_if_listed()

            org_id = self.data_entities_processor.org_id
            self.logger.info(f"🚀 Starting Confluence Cloud sync for org: {org_id}")

            # Ensure client is initialized
            if not self.external_client or not self.data_source:
                raise Exception("Confluence client not initialized. Call init() first.")

            # Load sync and indexing filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "confluence", self.connector_id, self.logger
            )
            await self._open_audit_window()

            # Step 1: Sync users
            async with self.removing_listed_authenticator_link_on_failure():
                await self._sync_users()
            # The group sync can stop the run on Atlassian's quota: what the user search showed removes
            # a link first.
            await self.drop_authenticator_link_if_listed(self._user_listing)

            # Step 2: Sync groups and memberships
            await self._sync_user_groups()
            await self._reconcile_inactive_app_users()
            await self.register_authenticated_source_user(
                self._authenticated_confluence_email, self._authenticated_confluence_account_id,
                listing=self._user_listing,
            )

            await self._stamp_commenters_if_first_sync()

            # Step 3: Sync spaces
            spaces = await self._sync_spaces()

            # Step 4: Sync folders, pages and blogposts per space
            await self._sync_spaces_content(spaces)
            await self._remove_spaces_out_of_scope(spaces)

            # Step 5: Sync permission changes from audit log
            # This catches permission changes that don't update content's lastModified
            await self._sync_permission_changes_from_audit_log(spaces)

            # Step 6: Backfill placeholder ancestors that out-of-scope sync filters left
            # unreconciled (metadata + permissions only; they remain non-indexed stubs).
            await self._sweep_placeholder_records(org_id)
            await self._run_commenter_backfill()

            log_sync_finished(self.logger, "✅ Confluence", items_to_retry=sum(self._skipped_items.values()))
            self._sync_finished = True
            # A token whose rejections were counted works again: the next rejection starts a new count.
            note_token_accepted(self)

        except asyncio.CancelledError:
            # Stopped on purpose (disabled, deleted, stopped): no notice saying it finished.
            self._sync_problems = []
            self._skipped_items = defaultdict(int)
            self._sync_read_incomplete = True
            raise
        except AtlassianQuotaExhausted as e:
            # Not a failure: the next sync resumes from the checkpoints this one kept.
            self.logger.warning(f"⚠️ Confluence sync stopped: {e}")
            self._sync_read_incomplete = True
            self._quota_hit_in_run = True
            note_unread_parts()
        except Exception as e:
            if isinstance(e, ReconnectRequiredError):
                # One notice: the reconnect one replaces the list of steps it stopped.
                self._sync_problems = []
                self._skipped_items = defaultdict(int)
                self._sync_read_incomplete = True
                if not await switched_off_after_rejection(self, e):
                    await notify_reconnect(self, str(e))
            # init already sent its own notice for a multi-site OAuth app.
            elif not isinstance(e, ConnectorInitError):
                self._note_problem(f"The sync stopped: {str(e)[:200]}")
            raise
        finally:
            await self._report_sync_problems()
            await self._release()

    async def _release(self) -> None:
        """One use of this instance ended; close the client if it was evicted meanwhile."""
        self._in_use -= 1
        if self._close_after_sync and not self._in_use:
            self._close_after_sync = False
            await self.cleanup()

    # Per connector, across instances: the persistent conditions last reported, and the quota
    # reset time last reported.
    _persistent_noticed: dict[str, set[str]] = {}
    _quota_noticed_reset: dict[str, int] = {}

    # Most lines one notification lists; the rest are counted.
    _MAX_PROBLEMS_SHOWN = 10

    def _note_problem(self, problem: str, *, unread: bool = True, persistent: bool = False, count: bool = True) -> None:
        """Note a step this sync could not finish; all of them are reported once when the sync ends.

        ``unread``: part of the source was not read (or not saved), so a full sync must not
        unlink what it did not see. False for a problem that left nothing unread, such as a
        removal that is retried next sync. ``persistent``: a setting-like condition (no audit
        log access, an access class with no group) reported when it first appears, not every run.
        ``count``: False when the read that failed already counted itself (``note_unread_parts``).
        """
        if problem not in self._sync_problems:
            self._sync_problems.append(problem)
            if unread and count:
                note_unread_parts()
        if persistent:
            self._persistent_problems.add(problem)
        if unread:
            self._sync_read_incomplete = True
        self._note_quota_hit()

    def _note_skipped(self, space_key: str, what: str) -> None:
        """Count one item skipped this run, e.g. ("ENG", "pages whose restrictions could not be read")."""
        self._skipped_items[(space_key, what)] += 1
        self._sync_read_incomplete = True
        self._note_quota_hit()

    async def _stored_records_of(self, items: list[dict[str, Any]], *, with_attachments: bool) -> dict[str, Record | None]:
        """The stored record of every item of one listing page (and of the attachments it lists inline), read in one query.

        Keyed by every id asked for, None for one with no record, so ``_stored_record`` answers them without a read of
        its own. Empty when the read fails: each id is then read on its own, as before.
        """
        ids: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("id"):
                ids.append(str(item["id"]))
            if with_attachments:
                listed = ((item.get("children") or {}).get("attachment") or {}).get("results") or []
                ids.extend(str(a["id"]) for a in listed if isinstance(a, dict) and a.get("id"))
        ids = list(dict.fromkeys(ids))
        if not ids:
            return {}
        try:
            found = await self.data_entities_processor.get_records_by_external_ids(self.connector_id, ids)
        except Exception as e:
            self.logger.warning(f"Could not read the stored records of {len(ids)} listed items at once; reading them one by one: {e}")
            return {}
        if not isinstance(found, dict):
            return {}
        return {external_id: found.get(external_id) for external_id in ids}

    async def _stored_record(self, stored: dict[str, Record | None], external_id: str) -> Record | None:
        """The stored record of one listed item: from the page's batch read when it was in it, else read on its own."""
        if external_id in stored:
            return stored[external_id]
        return await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=external_id,
        )

    def _note_quota_hit(self) -> None:
        """A problem noted while the quota is spent was most likely caused by it."""
        policy = self._client_policy
        if policy and policy.quota_reset_at and policy.quota_reset_at > time.time():
            self._quota_hit_in_run = True

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that left part of Confluence unread unlinks nothing it did not see."""
        return FullSyncCoverage(complete=not self._sync_read_incomplete)

    async def _report_sync_problems(self) -> None:
        """Send one notification listing what this sync could not do, to the creator and org admins.

        Nothing is sent for a sync with no problems. Every failing run sends it, even when
        the previous run sent the same one. Never raises: it runs as the sync ends.
        """
        problems = list(self._sync_problems) + [
            f"Space {space_key}: skipped {count} {what}"
            for (space_key, what), count in self._skipped_items.items()
        ]
        # A persistent condition is shown when it first appears; it is shown again once it
        # has gone away and come back.
        noticed = ConfluenceConnector._persistent_noticed.get(self.connector_id, set())
        problems = [p for p in problems if p not in self._persistent_problems or p not in noticed]
        if self._sync_finished:
            # A run that stopped early may not have reached the step that reports a condition.
            ConfluenceConnector._persistent_noticed[self.connector_id] = set(self._persistent_problems)
        quota_reset_at = self._quota_spent_this_run()
        if quota_reset_at:
            # By the minute: a rebuilt connector computes the same reset a little differently.
            reset_minute = int(quota_reset_at // 60)
            if ConfluenceConnector._quota_noticed_reset.get(self.connector_id) == reset_minute:
                return  # This quota stop was already reported; the next notice comes after the reset.
            ConfluenceConnector._quota_noticed_reset[self.connector_id] = reset_minute
            self._sync_read_incomplete = True
            problems.insert(0, (
                f"Atlassian's hourly API quota for this connector is used up until {quota_reset_text(quota_reset_at)}, "
                "so the sync stopped early; the steps below did not finish because of it, and the next "
                "sync after that time continues where this one stopped"
            ))
        if not problems:
            return
        shown = problems[: self._MAX_PROBLEMS_SHOWN]
        lines = "\n".join(f"- {p}" for p in shown)
        if len(problems) > len(shown):
            lines += f"\n- and {len(problems) - len(shown)} more (see the connector logs)"
        stopped = bool(quota_reset_at) or any(p.startswith("The sync stopped") for p in self._sync_problems)
        try:
            outcome = await self.notify_and_wait(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.ERROR if stopped else NotificationSeverity.WARNING,
                title=(
                    f"{self.display_name}: sync paused, Atlassian API quota used up" if quota_reset_at
                    else f"{self.display_name}: sync {'failed' if stopped else 'finished with problems'}"
                ),
                message=(
                    f"{'The sync stopped before it finished' if stopped else 'The sync finished, but'} "
                    f"these steps did not complete:\n{lines}\n"
                    "What was not read is read again on the next sync."
                ),
                recipient_user_ids=[self.created_by] if self.created_by else None,
                recipient_roles=[NotificationRecipientRole.ADMIN],
                suppress_repeats=False,
            )
            if outcome != NotificationOutcome.SENT:
                self.logger.warning(f"The sync problems notification was not sent ({outcome.value})")
        except Exception as e:
            self.logger.error(f"Could not send the sync problems notification: {e}")

    # Bound the per-level source fanout; Confluence is rate-limited.
    _PLACEHOLDER_SWEEP_CONCURRENCY = 5
    # Runaway backstop only — `visited` already guarantees termination (even on cyclic
    # source data). If we ever exceed this many distinct ancestors, something is wrong.
    _PLACEHOLDER_SWEEP_SAFETY_MAX = 10000

    async def _sweep_placeholder_records(self, org_id: str) -> None:
        """Backfill the full ancestor breadcrumb for placeholder stubs left unreconciled.

        Time/created-time sync filters don't respect hierarchy: an in-scope child can be
        synced while its parent (and higher ancestors) are filtered out, leaving stubs
        keyed by the ancestors' source ids with no real name or permissions.

        This is an ancestor-closure walk over child->parent pointers, implemented as a
        frontier BFS with a ``visited`` set (dedup + cycle guard) and a boundary that stops
        at ancestors already materialized as real records or at the space root:

          - seed the frontier from the stubs this sync left behind (one DB query);
          - fetch each frontier level from source (bounded concurrency), refreshing metadata
            + permissions but keeping ``is_placeholder=True`` so out-of-scope ancestors are
            never indexed/searchable;
          - expand to each fetched record's parent, skipping ones already visited or already
            real in the graph, until the frontier drains.

        Reconciliation is keyed by external id and idempotent, so an interrupted sweep is
        completed by the next sync's sweep.
        """
        visited: set[str] = set()
        seeds = await self.data_entities_processor.get_placeholder_records(self.connector_id)
        frontier: list[Record] = []
        for stub in seeds:
            if stub.external_record_id not in visited:
                visited.add(stub.external_record_id)
                frontier.append(stub)

        total = 0
        while frontier:
            self.logger.debug(f"Placeholder sweep: backfilling {len(frontier)} ancestor stub(s)")
            results = await self._fetch_ancestor_level(org_id, frontier)

            backfills: list[tuple[Record, list[Permission]]] = []
            parent_refs: list[tuple[str, RecordType]] = []
            for stub, result in zip(frontier, results):
                if result:
                    record, permissions = result
                    # Folders carry no content, so sync them as normal (real) folder records —
                    # identical to _sync_folders output. Content records (pages/blogposts) stay
                    # metadata-only stubs so their out-of-scope content is never indexed/searchable.
                    is_folder = isinstance(record, FileRecord) and not record.is_file
                    record.is_placeholder = not is_folder
                else:
                    # Unchanged since it was filled in, or the source can't be read: keep the stub
                    # as stored. Writing it again with no permissions replaced its grants with
                    # none on a full sync, hiding the in-scope pages under it from everyone.
                    self.data_entities_processor.note_kept_records(self.connector_id, [stub.id])
                    if stub.parent_external_record_id and stub.parent_record_type:
                        parent_refs.append((stub.parent_external_record_id, stub.parent_record_type))
                    continue
                backfills.append((record, permissions))
                if record.parent_external_record_id and record.parent_record_type:
                    parent_refs.append((record.parent_external_record_id, record.parent_record_type))

            if backfills:
                # Creates/updates the stubs and, via _handle_parent_record, materializes the
                # next level's parent stubs so we can pick them up below.
                await self.data_entities_processor.on_new_records(backfills)

            next_frontier: list[Record] = []
            for parent_ext_id, _parent_type in parent_refs:
                if parent_ext_id in visited:
                    continue
                visited.add(parent_ext_id)
                parent_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, parent_ext_id
                )
                if parent_record is None:
                    continue  # stub should exist after on_new_records; skip defensively
                if not parent_record.is_placeholder:
                    continue  # boundary: parent already synced in scope — nothing to backfill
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
        """Fetch one frontier level from source with bounded concurrency.

        Returns results aligned with ``frontier``; each entry is the refreshed
        ``(record, permissions)`` or ``None`` when the ancestor is gone/inaccessible.
        Placeholders carry no external_revision_id, so ``_check_and_fetch_updated_record``
        always treats them as changed and returns fresh data.
        """
        semaphore = asyncio.Semaphore(self._PLACEHOLDER_SWEEP_CONCURRENCY)

        async def fetch_one(stub: Record) -> tuple[Record, list[Permission]] | None:
            async with semaphore:
                try:
                    # Attachments can't be parents in Confluence, so a folder stub goes to the
                    # folder API. Stubs past the first level are base Records with no is_file.
                    if _is_folder(stub):
                        return await self._fetch_folder_for_sweep(stub)
                    return await self._check_and_fetch_updated_record(org_id, stub)
                except Exception as e:
                    self.logger.warning(
                        f"Placeholder sweep: failed to fetch {stub.external_record_id} "
                        f"({stub.record_type}): {e}"
                    )
                    return None

        return await asyncio.gather(*[fetch_one(stub) for stub in frontier])

    async def _fetch_folder_for_sweep(
        self, stub: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch a folder ancestor from source and return it as a real folder record.

        Folders have no indexable content, so they are backfilled as normal folders
        (``is_placeholder`` left False by the caller) rather than kept as stubs.
        """
        folder_id = stub.external_record_id
        datasource = await self._get_fresh_datasource()
        response = await datasource.get_folder_by_id(id=int(folder_id))
        if not response or response.status != HttpStatusCode.SUCCESS.value:
            self.logger.warning(f"Folder {folder_id} not found at source during placeholder sweep")
            return None

        folder_record = self._transform_to_folder_file_record(response.json(), existing_record=stub)
        if not folder_record:
            return None

        permissions = await self._fetch_page_permissions(folder_id)
        if permissions is None:
            return None
        # A READ restriction keeps inheriting and is recorded as RESTRICTED
        # instead: the node then needs its own grant as well as the space.
        # EDIT-only restrictions stay STRICT.
        folder_record.access_rule = (
            AccessRule.RESTRICTED
            if any(p.type == PermissionType.READ for p in permissions)
            else AccessRule.STRICT
        )
        folder_record.rewrite_permissions = True
        return (folder_record, permissions)

    async def _sync_users(self) -> None:
        """
        Sync users from Confluence using offset-based pagination.

        Uses CQL search: type=user
        Filters out users without email addresses.
        """
        try:
            self.logger.info("Starting user synchronization...")
            self._held_back_users = []
            # Guests too (``get_all_app_users`` lists org members only): an external collaborator's link changes hands
            # the same way. A failed read raises: read as none, an address given to a new account would keep the old
            # one's grants.
            self._linked_users = defaultdict(list)
            for link in await self.data_entities_processor.get_app_user_links(self.connector_id):
                if link.email and link.source_user_id and link.id:
                    self._linked_users[link.email.lower()].append(link)
            self._listed_accounts = defaultdict(set)
            self._moved_users = defaultdict(dict)
            self._user_list_complete = False
            # The user search pages by offset with no snapshot, so a user that shifts between pages is
            # skipped: it can show the authenticator present, never absent.
            listing = self._user_listing = SourceUserListing(includes_inactive=False)
            listing.cut("the user search pages by offset and may skip a user")

            # Pagination variables
            batch_size = 100
            start = 0
            total_synced = 0
            total_skipped = 0
            seen_account_ids: set[str] = set()
            user_list_complete = True

            # Paginate through all users
            while True:
                response = await self._read_site_listing(
                    "user list", lambda ds, start=start: ds.search_users(cql="type=user", start=start, limit=batch_size)
                )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(f"❌ Failed to fetch users: {response.status if response else 'No response'}")
                    self._note_problem("Couldn't read the Confluence user list (HTTP %s)" % (response.status if response else "no response"))
                    user_list_complete = False
                    listing.cut("a user page could not be read")
                    break

                response_data = response.json()
                page = read_page(response_data, lambda r: user_key(r["user"] if isinstance(r.get("user"), dict) else r))
                if page is None:
                    self._note_problem("A page of the Confluence user list was not read in full")
                    user_list_complete = False
                    listing.cut("a user page was not read in full")
                    break
                users_data = page.results

                if not users_data:
                    listing.finish()
                    break
                page_ids = {r.get("user", {}).get("accountId") or r.get("accountId") for r in users_data} - {None}
                if not page_ids - seen_account_ids:
                    # The same page again: the offset is being ignored, so stop rather than loop.
                    self._note_problem("The Confluence user list repeated a page, so it may not have been read to the end")
                    user_list_complete = False
                    listing.cut("the user search repeated a page")
                    break
                seen_account_ids |= page_ids

                # Transform users (skip users without email)
                app_users = []
                for user_result in users_data:
                    # Flatten: merge nested 'user' dict with top-level fields
                    user_data = {**user_result.get("user", {}), **{k: v for k, v in user_result.items() if k != "user"}}

                    # Skip if no email
                    email = user_data.get("email", "").strip()
                    listing.add_row(email or None, user_data.get("accountId"))
                    if email and user_data.get("accountId"):
                        self._listed_accounts[email.lower()].add(user_data["accountId"])
                    if not email:
                        self.logger.warning(f"Skipping user {user_data.get('accountId')}: it has no email")
                        total_skipped += 1
                        continue

                    app_user = self._transform_to_app_user(user_data)
                    if not app_user:
                        continue
                    # search/user carries no account status: hold back what the last complete
                    # group read saw inactive until this sync's group read says otherwise.
                    if (
                        not self._account_statuses_known
                        or app_user.source_user_id in self._inactive_account_ids
                    ):
                        self._held_back_users.append(app_user)
                        continue
                    app_users.append(app_user)

                # Save batch to database
                if app_users:
                    await self._save_app_users(app_users)
                    total_synced += len(app_users)
                    self.logger.debug(f"Synced {len(app_users)} users (batch starting at {start})")

                # Cloud's /search/user has no next link and its totalSize is the page size, and a
                # page can come back short before the end, so only an empty page ends the list.
                start += len(users_data)

            if len(seen_account_ids) >= USER_SEARCH_CAP:
                listing.cut("the user search is capped")
                # Atlassian: "cql=type=user will return up to 10k users".
                self._note_problem(
                    f"Confluence's user search returns at most {USER_SEARCH_CAP:,} users, so users past that "
                    "were not added and can't be given access from Confluence"
                )
            elif user_list_complete and seen_account_ids:
                self._user_list_complete = True
                await self._withdraw_users_gone_from_source(seen_account_ids)
            self.logger.info(f"✅ User sync complete. Synced: {total_synced}, Skipped (no email): {total_skipped}")
            await self._settle_authenticator(listing)

            try:
                if user_list_complete and len(seen_account_ids) < USER_SEARCH_CAP:
                    await self._link_platform_users_via_jira(seen_account_ids)
                else:
                    # A Jira account can only be trusted as a Confluence user when Confluence's list confirms it.
                    self.logger.warning("Not matching users who hide their email through Jira: Confluence's user list is incomplete")
            except Exception as link_err:
                log_skipped_part(
                    self.logger, link_err, f"Jira user linking fallback failed (user sync still complete): {link_err}",
                )
                self._note_problem(
                    f"Couldn't match users who hide their email through Jira: {str(link_err)[:200]}", unread=False
                )

        except Exception as e:
            self.logger.debug(f"❌ User sync failed: {e}", exc_info=True)
            raise

    async def _include_jira_scope_setting(self, auth_config: dict[str, Any]) -> object:
        """The connector's own includeJiraScope, else the one saved on its OAuth app."""
        value = auth_config.get(INCLUDE_JIRA_SCOPE)
        oauth_config_id = auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
        if value not in (None, "") or not oauth_config_id:
            return value
        try:
            from app.edition_config import fetch_oauth_config_by_id
            shared = await fetch_oauth_config_by_id(
                oauth_config_id=oauth_config_id,
                connector_type="Confluence",
                config_service=self.config_service,
                logger=self.logger,
                org_id=auth_config.get("inheritedFromOrgId"),
            )
        except Exception as e:
            self.logger.warning(
                "Could not read the OAuth app for the Jira access setting: %s", type(e).__name__
            )
            return value
        return ((shared or {}).get(OAuthConfigKeys.CONFIG) or {}).get(INCLUDE_JIRA_SCOPE)

    async def _settle_authenticator(self, listing: SourceUserListing) -> None:
        """When the user search did not show the authenticator, look them up through the site's Jira user
        search, which matches hidden emails too: found, they are PRESENT. It lists active users only, so not
        finding them leaves them UNKNOWN."""
        email = (await self.authenticator_email() or "").strip().lower()
        if not email or listing.presence(email) is Presence.PRESENT:
            return
        try:
            if not await self._jira_user_search_allowed():
                return
        except Exception as e:
            self.logger.warning("Could not tell whether the connector may search Jira's users: %s", e)
            return
        rows = await self._find_jira_accounts(email)
        if rows is not None and _names_email(rows, email):
            listing.settle(email, Presence.PRESENT)

    async def _jira_user_search_allowed(self) -> bool:
        """An OAuth connector reaches Jira only when its app was given Jira's scope."""
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        auth_config = (config or {}).get("auth") or {}
        if (auth_config.get("authType") or "OAUTH").upper() != "OAUTH":
            return True
        return include_jira_scope_enabled(await self._include_jira_scope_setting(auth_config))

    async def _find_jira_accounts(self, email: str) -> list[dict] | None:
        """The Atlassian accounts the site's Jira user search returns for an email; None when it gives
        no answer, or a row that is not an account."""
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.search_jira_users(email, max_results=JIRA_USER_SEARCH_PAGE)
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                return None
            rows = response.json()
        except AtlassianQuotaExhausted as quota_error:
            self._forget_jira_quota(quota_error)
            return None
        except Exception as e:
            self.logger.warning("Could not look up the authenticator among the Jira users: %s", e)
            return None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            return None
        return [r for r in rows if r.get("accountType", "atlassian") == "atlassian"]

    def _forget_jira_quota(self, error: AtlassianQuotaExhausted) -> None:
        """A Jira call hit Jira's quota, not Confluence's: undo the pause the shared policy set for that
        call. A pause the call did not set (Confluence's own, or one another request set meanwhile) stays."""
        policy = self._client_policy
        if policy is not None and error.set_by_this_call and policy.quota_reset_at == error.reset_at:
            policy.quota_reset_at = None

    async def _link_platform_users_via_jira(self, confluence_account_ids: set[str] | None = None) -> None:
        """
        Link active platform users to Confluence via Jira user search.

        Confluence user search omits emails when users keep them private. For platform
        users without a userAppRelation on this connector, Jira user search by email
        can still resolve the Atlassian accountId.
        
        Uses batch-parallel processing with bounded concurrency to efficiently handle
        large numbers of unlinked users while respecting API rate limits.
        """
        if not await self._jira_user_search_allowed():
            return

        datasource = await self._get_fresh_datasource()
        org_id = self.data_entities_processor.org_id

        active_users = await self.data_entities_processor.get_all_active_users()
        linked_users = await self.data_entities_processor.get_all_app_users(self.connector_id)

        linked_emails = {
            (u.email or "").strip().lower()
            for u in linked_users
            if u.email
        }

        unlinked: list[User] = []
        for user in active_users:
            email = (user.email or "").strip()
            if not email or "@" not in email:
                continue
            if email.lower() in linked_emails:
                continue
            unlinked.append(user)

        if not unlinked:
            self.logger.info("No unlinked active platform users for Jira fallback linking")
            return

        self.logger.info(
            "Attempting Jira user linking for %s unlinked platform user(s)",
            len(unlinked),
        )

        # Batch-parallel processing with bounded concurrency
        linked_count = 0
        not_found_count = 0
        failed_count = 0
        unlinked_count = len(unlinked)
        semaphore = asyncio.Semaphore(10)  # Limit concurrent API calls
        batch_size = 20
        rate_limit_hit = False

        async def try_link_user(user: User) -> Optional[tuple[str, str, str]]:
            """
            Try to link a single user via Jira API.
            Returns (accountId, email, displayName) if successful, None otherwise.
            """
            nonlocal not_found_count, failed_count
            email = (user.email or "").strip()
            
            async with semaphore:
                try:
                    try:
                        account_id = await datasource.find_user_account_id_by_email(email)
                    except AtlassianQuotaExhausted as quota_error:
                        # Jira's quota, not Confluence's: stop linking.
                        self._forget_jira_quota(quota_error)
                        raise RuntimeError(f"Jira rate limit: {quota_error}") from quota_error
                    if not account_id:
                        not_found_count += 1
                        return None
                    
                    display_name = user.full_name or email
                    return (account_id, email, display_name)
                    
                except Exception as e:
                    error_msg = str(e)
                    # Check if this is a rate limit error
                    if "rate limit" in error_msg.lower() or "429" in error_msg:
                        raise
                    else:
                        self.logger.debug(f"Failed to link a platform user via Jira: {error_text(e)}")
                        failed_count += 1
                        return None

        # Process in batches with early termination
        for i in range(0, len(unlinked), batch_size):
            # Early termination if we've linked all unresolved users
            if linked_count >= unlinked_count:
                break
            
            batch = unlinked[i:i + batch_size]
            tasks = [try_link_user(user) for user in batch]
            
            try:
                results = await asyncio.gather(*tasks, return_exceptions=True)
            except Exception as batch_err:
                log_skipped_part(self.logger, batch_err, f"Batch processing failed: {batch_err}")
                break
            
            # Collect successful results and check for rate limit
            batch_app_users = []
            for result in results:
                if isinstance(result, Exception):
                    error_msg = str(result)
                    if "rate limit" in error_msg.lower() or "429" in error_msg:
                        self.logger.warning(
                            "Jira API rate limit hit. Stopping Jira fallback linking. "
                            "Consider reducing sync frequency or requesting higher rate limits from Atlassian."
                        )
                        rate_limit_hit = True
                        self._note_problem(
                            "Jira's rate limit stopped matching users who hide their email; "
                            "the rest are tried next sync",
                            unread=False,
                        )
                        break
                    # Other exceptions already logged and counted in try_link_user
                    continue
                
                if result is None:
                    continue
                
                # Successfully found a match
                account_id, email, display_name = result
                if confluence_account_ids is not None and account_id not in confluence_account_ids:
                    # A Jira account that Confluence's user list lacks has no Confluence access.
                    continue
                app_user = AppUser(
                    app_name=Connectors.CONFLUENCE,
                    connector_id=self.connector_id,
                    source_user_id=account_id,
                    org_id=org_id,
                    email=email,
                    full_name=display_name,
                    is_active=False,
                )
                batch_app_users.append((app_user, account_id, email))
            
            # Break early if rate limit was hit
            if rate_limit_hit:
                break
            
            # Batch save all AppUsers from this batch in a single DB transaction
            if batch_app_users:
                try:
                    app_users_only = [user for user, _, _ in batch_app_users]
                    await self.data_entities_processor.on_new_app_users(app_users_only)
                    
                    # Process migrations individually (can't batch these easily)
                    for app_user, account_id, email in batch_app_users:
                        try:
                            await self.data_entities_processor.migrate_group_to_user_by_external_id(
                                group_external_id=account_id,
                                user_email=email,
                                connector_id=self.connector_id,
                            )
                        except Exception as migrate_err:
                            self.logger.warning(
                                "Failed to migrate pseudo-group permissions for user %s: %s",
                                account_id,
                                migrate_err,
                            )
                        
                        linked_count += 1
                        self.logger.debug(f"Linked a platform user via Jira (accountId={account_id})")
                
                except Exception as save_err:
                    log_skipped_part(self.logger, save_err, f"Failed to save batch of linked users: {save_err}")
                    failed_count += len(batch_app_users)

        self.logger.info(
            "Jira user linking complete. Linked: %s, Not found: %s, Failed: %s (Total: %s)",
            linked_count,
            not_found_count,
            failed_count,
            unlinked_count,
        )
        
        # If ALL lookups returned None (not found), it might be a Data Center deployment
        if linked_count == 0 and not_found_count == unlinked_count and not rate_limit_hit:
            self.logger.debug(
                "Jira fallback did not find any users. If this is a Confluence Data Center/Server "
                "deployment, this is expected (Jira fallback only works with Cloud instances)."
            )

    async def _save_app_users(self, app_users: list[AppUser]) -> None:
        """Link the users. One whose address has one stored link, naming another account, waits for
        ``_link_moved_addresses``, which sees every page of the user search and the group read first."""
        moved = []
        for user in app_users:
            stored = self._linked_users.get((user.email or "").lower(), [])
            if user.source_user_id and len(stored) == 1 and stored[0].source_user_id != user.source_user_id:
                self._moved_users[user.email.lower()][user.source_user_id] = user
                moved.append(user)
        await self._link_app_users([u for u in app_users if u not in moved])

    async def _link_moved_addresses(self) -> None:
        """Link the users ``_save_app_users`` held, and the accounts a complete group read shows on a stored address.
        An address whose one stored link names another account than the one account this run lists with it (the user
        search, every page, and a complete group read's members, counted by distinct accountId) was given to a new
        account (an account can be deleted and its email reassigned, https://support.atlassian.com/user-management/
        docs/delete-a-managed-account/). That user's grants were written for the old account, and a page naming it is
        not read again when nothing on it changes, so they go first, by the user's node, and the old account leaves
        the run's snapshot. A failed removal raises before anything is linked, and the next sync finds the old link
        and tries again. The link is written by ``on_new_app_users`` as before; groups and space permissions are
        written again later in the sync, and restrictions that named the new account move to the user on linking."""
        listed = {email: set(ids) for email, ids in self._listed_accounts.items()}
        if self._group_read_complete:
            for email, ids in self._active_member_emails.items():
                listed.setdefault(email, set()).update(ids)
        # The reverse: an account whose email changed (permissions stay with the account ID, not the email,
        # https://support.atlassian.com/atlassian-cloud/kb/change-atlassian-account-email-addresses/) leaves a link at
        # its old address, which then resolves restrictions naming the account to whoever holds that address. After a
        # complete user search and group read, a user whose one link names an account shown once, with another
        # address, while its own address is shown with no account, holds nothing of this connector any more: its
        # grants and link go together, by node. A failed removal raises and keeps the link for the next sync.
        if self._user_list_complete and self._group_read_complete:
            address_of: dict[str, set[str]] = defaultdict(set)
            for email, ids in listed.items():
                for account_id in ids:
                    address_of[account_id].add(email)
            for email, stored in sorted(self._linked_users.items()):
                if email not in listed and len(stored) == 1 and len(address_of.get(stored[0].source_user_id, ())) == 1:
                    await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, stored[0].id)
                    self._linked_users[email] = []
        # shortcut: an address held by two accounts on either side is left as it was, since the email upsert cannot
        # place two accounts on one address; revisit with links keyed by account.
        replaced: dict[str, tuple[AppUser, AppUser]] = {}
        for email, stored in self._linked_users.items():
            accounts = listed.get(email, set())
            if len(stored) == 1 and len(accounts) == 1 and stored[0].source_user_id not in accounts:
                (account_id,) = accounts
                new = self._moved_users.get(email, {}).get(account_id) or AppUser(
                    app_name=Connectors.CONFLUENCE, connector_id=self.connector_id, source_user_id=account_id,
                    org_id=self.data_entities_processor.org_id, email=stored[0].email, full_name=stored[0].email,
                    is_active=False,
                )
                replaced[email] = (stored[0], new)
        for old, _ in replaced.values():
            await self.data_entities_processor.remove_user_node_access_to_connector(self.connector_id, old.id)
        for email in replaced:
            self._linked_users[email] = []
        held = [u for email, users in self._moved_users.items() if email not in replaced for u in users.values()]
        self._moved_users = defaultdict(dict)
        await self._link_app_users([new for _, new in replaced.values()] + held)

    async def _link_app_users(self, app_users: list[AppUser]) -> None:
        if not app_users:
            return
        await self.data_entities_processor.on_new_app_users(app_users)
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
                        f"Failed to migrate pseudo-group permissions for user {user.source_user_id}: {e}",
                        exc_info=True
                    )

    async def _sync_spaces(self) -> list[RecordGroup]:
        """
        Sync spaces from Confluence with permissions using cursor-based pagination.

        Steps:
        1. Fetch all spaces with cursor pagination
        2. Apply exclusion filters if NOT_IN operator is used
        3. For each space, fetch permissions
        4. Create RecordGroup with Permission objects

        Sets ``_space_listing_complete`` to whether every space the filters admit
        was read and returned.
        """
        self._space_listing_complete = False
        self._unread_spaces = set()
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

            # Pagination variables
            batch_size = 20
            cursor = None
            followed: set[str] = set()
            total_spaces_synced = 0
            total_permissions_synced = 0
            base_url = None  # Extract from first response
            record_groups = []
            listing_complete = True

            # Paginate through all spaces using cursor
            while True:
                # keys: None for NOT_IN (fetch all then filter), a list for IN
                response = await self._read_site_listing(
                    "space list", lambda ds, cursor=cursor: ds.get_spaces(limit=batch_size, cursor=cursor, keys=included_space_keys)
                )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(f"❌ Failed to fetch spaces: {response.status if response else 'No response'}")
                    self._note_problem(
                        "Couldn't read the Confluence space list (HTTP %s); no space was removed" % (response.status if response else "no response")
                    )
                    listing_complete = False
                    break

                response_data = response.json()
                space_page = read_page(response_data, listed_item_id)
                if space_page is None:
                    self.logger.warning("A page of the space listing was not read in full")
                    self._note_problem("A page of the Confluence space list was not read in full; no space was removed")
                    listing_complete = False
                    break
                spaces_data = space_page.results

                # Extract base URL from first response
                self._remember_site_wiki_url(response_data)
                if not base_url and response_data.get("_links", {}).get("base"):
                    base_url = response_data["_links"]["base"]
                    self.logger.debug(f"Base URL extracted: {base_url}")

                if not spaces_data:
                    if (response_data.get("_links") or {}).get("next"):
                        listing_complete = False
                        self._note_problem("The Confluence space list stopped early; no space was removed")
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

                        if not space_id or not space_name:
                            listing_complete = False
                            self._note_problem("A space came back without its id or name; no space was removed")
                            continue

                        self.logger.debug(f"Processing space: {space_name} ({space_id})")

                        # Fetch permissions for this space
                        permissions = await self._fetch_space_permissions(space_id, space_name)

                        # Create RecordGroup for space
                        record_group = self._transform_to_space_record_group(space_data, base_url)
                        if not record_group:
                            listing_complete = False
                            continue

                        record_groups.append(record_group)
                        total_spaces_synced += 1
                        if permissions is None:
                            # Saving the space replaces its grants; keep them and still sync its content.
                            self.logger.warning(
                                f"Keeping the stored access of space {space_name}: its permissions could not be read"
                            )
                            self._note_problem(f"Couldn't read the permissions of space {space_name}; its stored access was kept")
                            self._unread_spaces.add(str(record_group.short_name))
                            continue

                        total_permissions_synced += len(permissions)
                        record_groups_with_permissions.append((record_group, permissions))
                        self.logger.debug(f"Space {space_name}: {len(permissions)} permissions")

                    except AtlassianQuotaExhausted:
                        raise
                    except Exception as space_error:
                        log_skipped_part(self.logger, space_error, f"❌ Failed to process space {space_data.get('name')}: {space_error}")
                        self._note_problem(f"Couldn't sync space {space_data.get('name')}: {str(space_error)[:200]}")
                        listing_complete = False
                        continue

                # Save batch to database
                if record_groups_with_permissions:
                    await self.data_entities_processor.on_new_record_groups(record_groups_with_permissions)
                    self.logger.debug(f"Synced batch of {len(record_groups_with_permissions)} spaces")

                # Extract next cursor from _links.next
                next_url = response_data.get("_links", {}).get("next")
                if not next_url:
                    break

                cursor = self._extract_cursor_from_next_link(next_url)
                if not cursor:
                    listing_complete = False
                    self._note_problem("Couldn't follow the Confluence space list to its next page; no space was removed")
                    break
                if cursor in followed:
                    listing_complete = False
                    self._note_problem("The Confluence space list pointed back at a page it had read; no space was removed")
                    break
                followed.add(cursor)

            self.logger.info(f"✅ Space sync complete. Spaces: {total_spaces_synced}, Permissions: {total_permissions_synced}")

            self._space_listing_complete = listing_complete
            return record_groups

        except Exception as e:
            self.logger.debug(f"❌ Space sync failed: {e}", exc_info=True)
            raise

    async def _sync_folders(self, space_key: str) -> set[str]:
        """
        Sync folders from Confluence using v1 API.

        Uses offset- or cursor-based pagination (via ``_split_pagination_token``) with
        modification time filtering for incremental sync.
        Creates FileRecord (isFile=False) for each folder with permissions.
        Folders are synced before pages to ensure proper parent hierarchy.

        Args:
            space_key: The space key to sync folders from

        Returns:
            The ids of the folders saved.
        """
        saved: set[str] = set()
        try:
            self.logger.debug(f"Starting folder synchronization for space {space_key}...")
            
            # Get last sync checkpoint
            sync_point_key = generate_record_sync_point_key(
                RecordType.FILE.value, "confluence_folders", space_key
            )
            last_sync_data = await self.pages_sync_point.read_sync_point(sync_point_key)
            last_sync_time = last_sync_data.get("last_sync_time") if last_sync_data else None
            if last_sync_time:
                self.logger.debug(f"🔄 Incremental sync: Fetching folders modified after {last_sync_time}")

            # Build date filter parameters from sync filters
            modified_filter = self.sync_filters.get(SyncFilterKey.MODIFIED)
            modified_after = None
            modified_before = None

            if modified_filter:
                modified_after, modified_before = modified_filter.get_datetime_iso()

            created_filter = self.sync_filters.get(SyncFilterKey.CREATED)
            created_after = None
            created_before = None

            if created_filter:
                created_after, created_before = created_filter.get_datetime_iso()

            filter_modified_after = modified_after
            modified_after = listing_modified_after(filter_modified_after, last_sync_time, TIME_OFFSET_HOURS)
            if filter_modified_after and last_sync_time:
                self.logger.debug(f"🔄 Using latest modified_after: {modified_after} (filter: {filter_modified_after}, checkpoint: {last_sync_time} less {TIME_OFFSET_HOURS}h)")
            elif filter_modified_after:
                self.logger.debug(f"🔍 Using filter: Fetching folders modified after {modified_after}")
            elif last_sync_time:
                self.logger.debug(f"🔄 Incremental sync: Fetching folders modified after {modified_after}")
            else:
                self.logger.debug(f"🆕 Full sync: Fetching all folders (first time)")

            # Pagination variables — v1 content/search may use start (offset) or cursor
            batch_size = 50
            pagination_token: Optional[str] = None
            followed: set[str] = set()
            total_synced = 0
            total_permissions_synced = 0
            listing_complete = True

            # Paginate through all folders
            while True:
                datasource = await self._get_fresh_datasource()

                start_offset, cursor_token = self._split_pagination_token(pagination_token)

                response = await datasource.get_folders_v1(
                    modified_after=modified_after,
                    modified_before=modified_before,
                    created_after=created_after,
                    created_before=created_before,
                    start=start_offset,
                    cursor=cursor_token,
                    limit=batch_size,
                    space_key=space_key,
                    order_by="lastModified",
                    sort_order="asc",
                    expand=FOLDER_EXPAND_PARAMS,
                )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(f"❌ Failed to fetch folders: {response.status if response else 'No response'}")
                    self._note_problem(f"Space {space_key}: couldn't read the folder list (HTTP %s)" % (response.status if response else "no response"))
                    listing_complete = False
                    break

                response_data = response.json()
                page = read_page(response_data, listed_item_id)
                if page is None:
                    listing_complete = False
                    self._note_problem(f"Space {space_key}: a page of the folder list was not read in full")
                    break
                items_data = page.results

                if not items_data:
                    break

                # Transform folders to FileRecords with permissions
                records_with_permissions = []
                stored = await self._stored_records_of(items_data, with_attachments=False)
                for item_data in items_data:
                    try:
                        item_id = item_data.get("id")
                        item_title = item_data.get("title")

                        if not item_id or not item_title:
                            continue

                        self.logger.debug(f"Processing folder: {item_title} ({item_id})")

                        # Check if record exists in DB
                        existing_record = await self._stored_record(stored, str(item_id))

                        # Fetch folder permissions. None means the ACL could not
                        # be read — skip rather than write the folder as STRICT,
                        # which would expose a restricted one to the whole space.
                        permissions = await self._fetch_page_permissions(item_id, listed=item_data)
                        if permissions is None:
                            self.logger.warning(f"Skipping folder {item_id} this run: its restrictions could not be read")
                            self._note_skipped(space_key, "folders whose restrictions could not be read")
                            listing_complete = False
                            continue
                        total_permissions_synced += len(permissions)

                        # Transform to FileRecord
                        folder_record = self._transform_to_folder_file_record(
                            item_data, existing_record
                        )

                        if not folder_record:
                            self._note_skipped(space_key, "folders that failed to sync")
                            listing_complete = False
                            continue

                        # A READ restriction keeps inheriting and is recorded as
                        # RESTRICTED instead; EDIT-only stays STRICT.
                        folder_record.access_rule = (
                            AccessRule.RESTRICTED
                            if any(p.type == PermissionType.READ for p in permissions)
                            else AccessRule.STRICT
                        )
                        folder_record.rewrite_permissions = True

                        # Add folder to batch
                        records_with_permissions.append((folder_record, permissions))
                        total_synced += 1
                        self.logger.debug(f"Folder {item_title}: {len(permissions)} permissions")

                    except AtlassianQuotaExhausted:
                        raise
                    except Exception as item_error:
                        log_skipped_part(self.logger, item_error, f"❌ Failed to process folder {item_data.get('title')}: {item_error}")
                        self._note_skipped(space_key, "folders that failed to sync")
                        listing_complete = False
                        continue

                # Save batch to database
                if records_with_permissions:
                    await self.data_entities_processor.on_new_records(records_with_permissions)
                    saved.update(str(r.external_record_id) for r, _ in records_with_permissions)
                    self.logger.debug(f"Synced batch of {len(records_with_permissions)} folders")
                await self._save_batch_checkpoint(
                    sync_point_key, items_data, nothing_skipped=listing_complete, field="last_sync_time",
                    current=last_sync_time,
                )

                # Extract next page token from _links.next
                # May contain either start=N (offset) or cursor=<token> depending on API version
                next_url = response_data.get("_links", {}).get("next")
                if not next_url:
                    break

                pagination_token = self._extract_cursor_from_next_link(next_url)
                if not pagination_token:
                    listing_complete = False
                    self._note_problem(f"Space {space_key}: couldn't follow the folder list to its next page")
                    break
                if pagination_token in followed:
                    listing_complete = False
                    self._note_problem(f"Space {space_key}: the folder list pointed back at a page it had read")
                    break
                followed.add(pagination_token)

            # Update sync checkpoint with current time (only if we synced something)
            if not listing_complete:
                self.logger.warning(
                    f"Keeping the folders checkpoint for space {space_key}: not everything in "
                    "this window could be read, so the next sync reads it again"
                )
            elif total_synced > 0:
                current_sync_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                await self.pages_sync_point.update_sync_point(sync_point_key, {"last_sync_time": current_sync_time})
                self.logger.debug(f"Updated folders sync checkpoint to {current_sync_time}")

            self.logger.debug(f"✅ Folder sync complete. Folders: {total_synced}, Permissions: {total_permissions_synced}")
            return saved

        except Exception as e:
            self.logger.debug(f"❌ Folder sync failed: {e}", exc_info=True)
            raise

    async def _sync_content(
        self, space_key: str, record_type: RecordType, *, defer_checkpoint: bool = False,
        within_ids: list[str] | None = None,
    ) -> ContentListing:
        """
        Unified sync for pages and blogposts from Confluence using v1 API.

        Uses cursor-based pagination with modification time filtering for incremental sync.
        Creates WebpageRecord for each content item with attachments, comments, and permissions.

        Args:
            space_key: The space key to sync content from
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST

            defer_checkpoint: Leave the checkpoint to the caller, which saves it only
                once the space's removals have succeeded.
            within_ids: Sync only these items, whatever their last modified time,
                still within the sync filters; the checkpoint is neither read nor moved.

        Returns:
            What the listing read, for removing records the source no longer has.
        """
        # Derive content_type from record_type for logging and sync point
        content_type = "page" if record_type == RecordType.CONFLUENCE_PAGE else "blogpost"
        # Read once: each read goes to the config service.
        comments_indexed = await self._comments_indexed(record_type)
        page_writes = PageWrites(self.logger)

        try:
            self.logger.debug(f"Starting {content_type} synchronization for space {space_key}...")
            # Get indexing filter settings based on content type (default=True means index if not configured)
            content_ids_filter = None
            if record_type == RecordType.CONFLUENCE_PAGE:
                content_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.PAGES)
                content_attachments_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.PAGE_ATTACHMENTS)
                content_ids_filter = self.sync_filters.get(SyncFilterKey.PAGE_IDS)
            else:  # CONFLUENCE_BLOGPOST
                content_indexing_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.BLOGPOSTS)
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
                    self.logger.debug(f"🔍 Filter: {action} {content_type}s by IDs: {content_ids}")

            # Get last sync checkpoint (use content_type as suffix)
            sync_point_key = generate_record_sync_point_key(
                RecordType.WEBPAGE.value, f"confluence_{content_type}s", space_key
            )
            last_sync_data = None if within_ids else await self.pages_sync_point.read_sync_point(sync_point_key)
            last_sync_time = last_sync_data.get("last_sync_time") if last_sync_data else None
            # Where an unfinished full listing stopped; a full listing keeps no checkpoint until it ends.
            full_resume_after = None if last_sync_time else (last_sync_data or {}).get("full_resume_after")
            if full_resume_after:
                self.logger.debug(f"🔁 Resuming the full {content_type} listing after {full_resume_after}")
                # What the earlier part read is not seen by this run, so a full sync must not unlink it.
                self._sync_read_incomplete = True
            if last_sync_time:
                self.logger.debug(f"🔄 Incremental sync: Fetching {content_type}s modified after {last_sync_time}")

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
            modified_after = listing_modified_after(
                filter_modified_after, last_sync_time or full_resume_after, TIME_OFFSET_HOURS
            )
            if filter_modified_after and last_sync_time:
                self.logger.debug(f"🔄 Using latest modified_after: {modified_after} (filter: {filter_modified_after}, checkpoint: {last_sync_time} less {TIME_OFFSET_HOURS}h)")
            elif filter_modified_after:
                self.logger.debug(f"🔍 Using filter: Fetching {content_type}s modified after {modified_after}")
            elif last_sync_time:
                self.logger.debug(f"🔄 Incremental sync: Fetching {content_type}s modified after {modified_after}")
            else:
                self.logger.debug(f"🆕 Full sync: Fetching all {content_type}s (first time)")

            # Log other filters if set
            if modified_before:
                self.logger.debug(f"🔍 Filter: Fetching {content_type}s modified before {modified_before}")
            if created_after:
                self.logger.debug(f"🔍 Filter: Fetching {content_type}s created after {created_after}")
            if created_before:
                self.logger.debug(f"🔍 Filter: Fetching {content_type}s created before {created_before}")

            # Pagination variables
            # v1 content/search may use offset (start) or cursor depending on Confluence version
            batch_size = 50
            pagination_token: Optional[str] = None
            followed: set[str] = set()
            total_synced = 0
            total_attachments_synced = 0
            total_permissions_synced = 0
            listing_complete = True
            seen: set[str] = set()

            # Paginate through all content items
            while True:
                datasource = await self._get_fresh_datasource()

                # Determine pagination parameters based on token type
                start_offset, cursor_token = self._split_pagination_token(pagination_token)
                # Before the request, so a label changed while it is in flight is never taken as read after the change.
                listed_at = clock.now_ms()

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
                        include_children=True,
                        order_by="lastModified",
                        sort_order="asc",
                        expand=content_expand(),
                        within_ids=within_ids,
                        # A page read by id may be archived (recovered, owed its links, moved, or with changed files):
                        # the search holds current content only unless told otherwise.
                        content_statuses=["current", "archived"] if within_ids else None,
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
                        expand=content_expand(),
                        within_ids=within_ids,
                    )

                # Check response
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    self.logger.warning(f"❌ Failed to fetch {content_type}s: {response.status if response else 'No response'}")
                    self._note_problem(f"Space {space_key}: couldn't read the {content_type} list (HTTP %s)" % (response.status if response else "no response"))
                    listing_complete = False
                    break

                response_data = response.json()
                self._remember_site_wiki_url(response_data)
                listing_base_url = ((response_data.get("_links") or {}).get("base") if isinstance(response_data, dict) else None) or None
                content_page = read_page(response_data, listed_item_id)
                if content_page is None:
                    self.logger.warning(f"A page of the {content_type} listing of space {space_key} was not read in full")
                    self._note_problem(f"Space {space_key}: a page of the {content_type} list was not read in full")
                    listing_complete = False
                    break
                items_data = content_page.results

                if not items_data:
                    break


                # Transform items to WebpageRecords with permissions
                records_with_permissions = []
                # Ids whose links this page's save carries: no longer owed once that save succeeds.
                links_in_save: list[str] = []
                # Only the HTTP read overlaps the previous page's save: an item the listing gave on that page too must
                # find the record it saved, not be taken for new.
                await page_writes.drain()
                stored = await self._stored_records_of(items_data, with_attachments=True)
                listed_bodies = ListedBodies(items_data, link_ids={
                    str(item["id"]) for item in items_data
                    if isinstance(item, dict) and item.get("id") and self._links_may_be_unread(item, stored.get(str(item["id"])))
                })
                for item_data in items_data:
                    try:
                        item_id = item_data.get("id")
                        item_title = item_data.get("title")
                        # Before anything can skip it: an item that fails to save still exists.
                        if item_id:
                            seen.add(str(item_id))

                        if not item_id or not item_title:
                            continue

                        self.logger.debug(f"Processing {content_type}: {item_title} ({item_id})")

                        # Check if record exists in DB
                        existing_record = await self._stored_record(stored, str(item_id))
                        if space_key in self._unread_spaces and in_connector_trash(existing_record):
                            # It inherits the space, whose stored readers may be out by now. The next sync finds it
                            # listed but not held, and asks for it again (_sync_listed_but_not_stored).
                            continue

                        # Fetch page permissions. None means the ACL could not be
                        # read — skip rather than write the page as STRICT, which
                        # would expose a restricted one to the whole space.
                        permissions = await self._fetch_page_permissions(item_id, listed=item_data)
                        if permissions is None:
                            self.logger.warning(f"Skipping {content_type} {item_id} this run: its restrictions could not be read")
                            self._note_skipped(space_key, f"{content_type}s whose restrictions could not be read")
                            listing_complete = False
                            continue
                        total_permissions_synced += len(permissions)

                        # Transform to WebpageRecord with update tracking
                        webpage_record_update = await self._process_webpage_with_update(
                            item_data, record_type, existing_record, permissions, labels_read_at=listed_at
                        )

                        if not webpage_record_update.record:
                            # Not written, so not seen: the listing is not a full one.
                            self._note_skipped(space_key, f"{content_type}s that failed to sync")
                            listing_complete = False
                            continue

                        webpage_record = webpage_record_update.record
                        links_read = False
                        if self._reads_page_links(webpage_record, existing_record):
                            links = await self._page_links(datasource, content_type, str(item_id), listed_bodies)
                            self._set_page_links(webpage_record, links, existing_record)
                            links_read = links is not None
                            if not links_read:
                                self._note_links_read(space_key, record_type, str(item_id), read=False)
                        else:
                            # Its stored links are this revision's, saved before: none are owed.
                            self._note_links_read(space_key, record_type, str(item_id), read=True)
                        listed_space = (item_data.get("space") or {}).get("id")
                        fields = await self._content_reader().fields_for(
                            datasource, content_type, str(item_id),
                            str(listed_space) if listed_space else None, held_metadata(existing_record),
                        )
                        apply_source_metadata(webpage_record, existing_record, fields)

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
                        if links_read:
                            # Only once the page is in the batch: a step above that raises leaves it out of the save,
                            # and its links stay owed even when the rest of the batch saves.
                            links_in_save.append(str(item_id))
                        total_synced += 1
                        self.logger.debug(f"{content_type.capitalize()} {item_title}: {len(permissions)} permissions")

                        # Extract space_id for children
                        space_data = item_data.get("space", {})
                        space_id = str(space_data.get("id")) if space_data.get("id") else None

                        # Get parent_node_id for dependent nodes (comments and attachments)
                        parent_node_id = webpage_record.id

                        # Process attachments - skip embedded images
                        # An omitted expansion, or omitted results, is not an empty inventory: only an explicit
                        # "results" list can say the page has no attachments.
                        children = item_data.get("children")
                        attachment_data = children.get("attachment") if isinstance(children, dict) else None
                        attachments = attachment_data.get("results") if isinstance(attachment_data, dict) else None
                        if not isinstance(attachments, list) or not all(isinstance(a, dict) for a in attachments):
                            attachments = []  # unread, not empty: attachments_complete stays False below
                            attachment_data = {"size": 1}
                        # Only a list read in full can say an attachment is gone.
                        attachments_complete = not attachments and not attachment_data.get("size") and not (
                            attachment_data.get("_links") or {}
                        ).get("next")
                        # Unreadable, or empty while it says it holds some: its attachments are read on their own.
                        inline_unread = not attachments and not attachments_complete

                        if attachments or inline_unread:
                            # v2 list API puts base URL only on response _links, not per attachment
                            v2_attachments_base_url: str | None = None

                            try:
                                embedded_image_ids: set[str] = set()
                                # The v1 list is kept when v2 gives nothing, so its own truncation leaves the rest unread.
                                # A full page may say neither, so it counts as cut short too.
                                v1_limit = attachment_data.get("limit")
                                v1_size = attachment_data.get("size")
                                v1_cut_short = (
                                    bool((attachment_data.get("_links") or {}).get("next"))
                                    # A size that isn't a count can't say the list is whole.
                                    or (v1_size > len(attachments) if isinstance(v1_size, int) else v1_size is not None)
                                    or len(attachments)
                                    >= (v1_limit if isinstance(v1_limit, int) and v1_limit > 0 else V1_EXPANSION_DEFAULT_LIMIT)
                                )

                                try:
                                    # A complete inline list in the v2 shape needs no v2 read of its own.
                                    listed_v2 = None if v1_cut_short or not listing_base_url else (
                                        self._listed_attachments_as_v2(attachments, item_id, content_type)
                                    )
                                    attachments_v2, v2_base_url, attachments_cut_short, v2_read_in_full = (
                                        await self._list_current_attachments_v2(
                                            datasource, item_id, content_type, listed=listed_v2, listed_base_url=listing_base_url
                                        )
                                    )
                                    # A list read to its end is the inventory, an empty one included: it can say the
                                    # page's stored files are gone.
                                    attachments_complete = v2_read_in_full
                                    if v2_read_in_full or attachments_v2:
                                        attachments = attachments_v2
                                        v2_attachments_base_url = v2_base_url
                                    else:
                                        # v2 gave nothing, so the v1 list stands; an unreadable or cut v1 list
                                        # (inline_unread included) leaves the rest unread, not none.
                                        attachments_cut_short = attachments_cut_short or v1_cut_short
                                except AtlassianQuotaExhausted:
                                    raise
                                except Exception as v2_error:
                                    # Neither list was read in full: the window is read again.
                                    self.logger.warning(f"Could not list the attachments of {content_type} {item_id}: {v2_error}")
                                    attachments_cut_short = True
                                if attachments_cut_short:
                                    listing_complete = False
                                    self._note_skipped(
                                        space_key, f"{content_type}s whose attachment list could not be read in full"
                                    )

                                attachment_mime_types: dict[str, str] = {}
                                for att in attachments:
                                    att_id = att.get("id")
                                    if att_id:
                                        mime_type = att.get("mediaType", "")
                                        if mime_type:
                                            attachment_mime_types[att_id] = mime_type
                                # Not inlined into the page: kept as an attachment record instead, or it would be in neither.
                                oversized_image_ids = images_not_inlined(attachments)
                                image_candidates = {i for i, m in attachment_mime_types.items() if m.startswith("image/")} - oversized_image_ids
                                # The body and comments are read only to find inlined images: no candidate image, no reads.
                                if image_candidates:
                                    adf_value = await self._listed_body(datasource, content_type, item_id, listed_bodies)

                                    if adf_value:
                                        adf_content = json.loads(adf_value) if isinstance(adf_value, str) else adf_value
                                        media_nodes = extract_media_from_adf(adf_content)

                                        for media_info in media_nodes:
                                            attachment_id = self._resolve_confluence_attachment_id(media_info, attachments)
                                            if attachment_id:
                                                mime_type = attachment_mime_types.get(attachment_id, "")
                                                if mime_type.startswith("image/") and attachment_id not in oversized_image_ids:
                                                    embedded_image_ids.add(attachment_id)

                                # Comments are streamed into the page only when indexed; otherwise their images stay files.
                                if comments_indexed and image_candidates:
                                    try:
                                        if content_type == "page":
                                            footer_comments_response = await datasource.get_page_footer_comments(
                                                id=int(item_id),
                                                body_format="atlas_doc_format",
                                                limit=100
                                            )
                                        else:
                                            footer_comments_response = await datasource.get_blog_post_footer_comments(
                                                id=int(item_id),
                                                body_format="atlas_doc_format",
                                                limit=100
                                            )

                                        if footer_comments_response and footer_comments_response.status == HttpStatusCode.SUCCESS.value:
                                            footer_comments_data = footer_comments_response.json()
                                            footer_comments = footer_comments_data.get("results", [])

                                            for comment in footer_comments:
                                                comment_body = comment.get("body", {})
                                                comment_adf = comment_body.get("atlas_doc_format", {})
                                                comment_adf_value = comment_adf.get("value")

                                                if comment_adf_value:
                                                    comment_content = json.loads(comment_adf_value) if isinstance(comment_adf_value, str) else comment_adf_value
                                                    comment_media_nodes = extract_media_from_adf(comment_content)

                                                    for media_info in comment_media_nodes:
                                                        attachment_id = self._resolve_confluence_attachment_id(media_info, attachments)
                                                        if attachment_id:
                                                            mime_type = attachment_mime_types.get(attachment_id, "")
                                                            if mime_type.startswith("image/") and attachment_id not in oversized_image_ids:
                                                                embedded_image_ids.add(attachment_id)
                                    except AtlassianQuotaExhausted:
                                        raise
                                    except Exception as comment_error:
                                        self.logger.debug(f"Failed to fetch footer comments for embedded image detection: {comment_error}", exc_info=True)

                                    try:
                                        if content_type == "page":
                                            inline_comments_response = await datasource.get_page_inline_comments(
                                                id=int(item_id),
                                                body_format="atlas_doc_format",
                                                limit=100
                                            )
                                        else:
                                            inline_comments_response = await datasource.get_blog_post_inline_comments(
                                                id=int(item_id),
                                                body_format="atlas_doc_format",
                                                limit=100
                                            )

                                        if inline_comments_response and inline_comments_response.status == HttpStatusCode.SUCCESS.value:
                                            inline_comments_data = inline_comments_response.json()
                                            inline_comments = inline_comments_data.get("results", [])

                                            for comment in inline_comments:
                                                comment_body = comment.get("body", {})
                                                comment_adf = comment_body.get("atlas_doc_format", {})
                                                comment_adf_value = comment_adf.get("value")

                                                if comment_adf_value:
                                                    comment_content = json.loads(comment_adf_value) if isinstance(comment_adf_value, str) else comment_adf_value
                                                    comment_media_nodes = extract_media_from_adf(comment_content)

                                                    for media_info in comment_media_nodes:
                                                        attachment_id = self._resolve_confluence_attachment_id(media_info, attachments)
                                                        if attachment_id:
                                                            mime_type = attachment_mime_types.get(attachment_id, "")
                                                            if mime_type.startswith("image/") and attachment_id not in oversized_image_ids:
                                                                embedded_image_ids.add(attachment_id)
                                    except AtlassianQuotaExhausted:
                                        raise
                                    except Exception as comment_error:
                                        self.logger.debug(f"Failed to fetch inline comments for embedded image detection: {comment_error}", exc_info=True)

                            except AtlassianQuotaExhausted:
                                raise
                            except Exception as adf_error:
                                self.logger.warning(f"Failed to detect embedded images for {content_type} {item_id}, all attachments will be created as FileRecords: {adf_error}")
                                embedded_image_ids = set()

                            for attachment in attachments:
                                try:
                                    attachment_id = attachment.get("id")
                                    if not attachment_id:
                                        continue

                                    existing_attachment = await self._stored_record(stored, str(attachment_id))
                                    # A shown image is inlined unless it already has a record; that record is the
                                    # page's copy (linked, not inlined), so it stays current like any attachment.
                                    if attachment_id in embedded_image_ids and existing_attachment is None:
                                        continue

                                    attachment_record = self._transform_to_attachment_file_record(
                                        attachment,
                                        item_id,
                                        space_id,
                                        existing_record=existing_attachment,
                                        parent_node_id=parent_node_id,
                                        attachment_api_base_url=v2_attachments_base_url,
                                    )

                                    if attachment_record:
                                        if not content_attachments_indexing_enabled:
                                            attachment_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                                        # Attachments follow the page's access through inheritance.
                                        attachment_record.inherit_permissions = True
                                        attachment_record.rewrite_permissions = True
                                        records_with_permissions.append(
                                            synced(attachment_record, [], existing_attachment)
                                        )
                                        total_attachments_synced += 1

                                except AtlassianQuotaExhausted:
                                    raise
                                except Exception as att_error:
                                    log_skipped_part(self.logger, att_error, f"Failed to process attachment: {att_error}")
                                    self._note_skipped(space_key, "attachments that failed to sync")
                                    listing_complete = False
                                    continue

                        if attachments_complete and existing_record is not None:
                            # Deletes: not while the previous page is still being written.
                            await page_writes.drain()
                            await self._remove_attachments_gone(
                                item_id, {str(a.get("id")) for a in attachments if a.get("id")}, space_key
                            )

                    except AtlassianQuotaExhausted:
                        raise
                    except Exception as item_error:
                        log_skipped_part(self.logger, item_error, f"Failed to process {content_type} {item_data.get('title')}: {item_error}")
                        self._note_skipped(space_key, f"{content_type}s that failed to sync")
                        listing_complete = False
                        continue

                # Saved while the next page is read; pages are saved one at a time, in listing order.
                await page_writes.submit(self._save_listing_page(
                    records_with_permissions, content_type, sync_point_key, items_data,
                    move_checkpoint=not within_ids, nothing_skipped=listing_complete,
                    field="last_sync_time" if last_sync_time else "full_resume_after",
                    current=last_sync_time or full_resume_after,
                    links_saved=(space_key, record_type, links_in_save),
                ))

                # Extract next page token from _links.next
                # May contain either start=N (offset) or cursor=<token> depending on API version
                next_url = response_data.get("_links", {}).get("next")
                if not next_url:
                    break

                pagination_token = self._extract_cursor_from_next_link(next_url)
                if not pagination_token:
                    listing_complete = False
                    self._note_problem(f"Space {space_key}: couldn't follow the {content_type} list to its next page")
                    break
                if pagination_token in followed:
                    listing_complete = False
                    self._note_problem(f"Space {space_key}: the {content_type} list pointed back at a page it had read")
                    break
                followed.add(pagination_token)

            await page_writes.drain()
            # Update sync checkpoint with current time (only if we synced something)
            # Using current time instead of last item's time avoids re-fetching due to the 24-hour offset
            if not listing_complete:
                self.logger.warning(
                    f"Keeping the {content_type}s checkpoint for space {space_key}: not everything in "
                    "this window could be read, so the next sync reads it again"
                )
            current_sync_time = None
            if listing_complete and total_synced > 0 and not within_ids:
                current_sync_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                if not defer_checkpoint:
                    await self.pages_sync_point.update_sync_point(
                        sync_point_key, {"last_sync_time": current_sync_time, "full_resume_after": ""}
                    )
                    self.logger.debug(f"Updated {content_type}s sync checkpoint to {current_sync_time}")

            self.logger.debug(f"✅ {content_type.capitalize()} sync complete. {content_type.capitalize()}s: {total_synced}, Attachments: {total_attachments_synced}, Permissions: {total_permissions_synced}")
            return ContentListing(
                full=not last_sync_time, complete=listing_complete, seen=frozenset(seen),
                checkpoint_key=sync_point_key, checkpoint_time=current_sync_time,
                resumed=bool(full_resume_after),
            )

        except asyncio.CancelledError:
            await page_writes.cancel()
            raise
        except Exception as e:
            await page_writes.settle(e)
            self.logger.debug(f"❌ {content_type.capitalize()} sync failed: {e}", exc_info=True)
            raise

    # A comment changed this long before the last checkpoint is still looked at: the checkpoint
    # is taken at the end of a sync, after its comment search.
    _COMMENT_CHECK_OVERLAP = timedelta(minutes=10)
    # How long an item a filtered search left out is not searched for again.
    _UNSTORED_RECHECK_SECONDS = 24 * 3600

    async def _reindex_pages_with_changed_comments(self, space_key: str) -> None:
        """Re-index the stored pages and blog posts of a space whose comments changed since the last check.

        A comment changes neither its page's version nor its last modified time, so the listing
        never brings the page back. One search per space covers both types; its own checkpoint
        moves only after a search read to the end, so quiet spaces don't re-index the same page
        on every run. The first sync only sets the checkpoint: it indexes every page anyway.
        """
        types = {
            "page": await self._comments_indexed(RecordType.CONFLUENCE_PAGE),
            "blogpost": await self._comments_indexed(RecordType.CONFLUENCE_BLOGPOST),
        }
        if not any(types.values()):
            return
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_comments", space_key)
        stored = await self.pages_sync_point.read_sync_point(key) or {}
        checked_at = stored.get("checked_at")
        searched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if not checked_at:
            await self.pages_sync_point.update_sync_point(key, {"checked_at": searched_at})
            return
        containers = await self._containers_changed_since(space_key, "comment", checked_at)
        if containers is None:
            return
        page_ids = {item_id for item_id, kind in containers.items() if types.get(kind)}

        records = []
        for page_id in sorted(page_ids):
            # Typed: re-indexing needs the WebpageRecord, not the base record the external-id lookup gives.
            record = await self.data_entities_processor.get_typed_record_by_external_id(self.connector_id, page_id)
            # A page left out of indexing on purpose stays out: a comment is not a request to index it.
            if (
                record is not None and not record.is_placeholder
                and record.indexing_status != ProgressStatus.AUTO_INDEX_OFF.value
            ):
                records.append(record)
        if records:
            self.logger.debug(f"Re-indexing {len(records)} pages and blog posts in space {space_key} whose comments changed")
            fixed, unchanged = await self._fix_legacy_mime_types(records)
            records = fixed + unchanged
            await self.data_entities_processor.reindex_existing_records(records)
            await self._drop_legacy_comment_records(self._saved_as_blocks(records, every_page=True))
        await self.pages_sync_point.update_sync_point(key, {"checked_at": searched_at})

    async def _containers_changed_since(
        self, space_key: str, content_type: str, checked_at: str
    ) -> dict[str, str] | None:
        """Pages and blog posts (id to type) whose comments or attachments changed since ``checked_at``.

        None, with the problem noted, when the search could not be read to the end.
        """
        since = datetime.fromisoformat(checked_at.replace("Z", "+00:00")) - self._COMMENT_CHECK_OVERLAP
        search_after = listing_modified_after(None, checked_at, TIME_OFFSET_HOURS)
        problem = f"Space {space_key}: couldn't check for changed {content_type}s; the next sync tries again"
        containers: dict[str, str] = {}
        token: str | None = None
        followed: set[str] = set()
        while True:
            offset, cursor = self._split_pagination_token(token)
            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_comments_v1(
                    space_key=space_key, modified_after=search_after, start=offset, cursor=cursor, limit=100,
                    content_type=content_type,
                )
                data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
            except AtlassianQuotaExhausted:
                raise
            except Exception as e:
                self.logger.warning(f"Could not search the {content_type}s of space {space_key}: {e}")
                data = None
            found_page = read_page(data, listed_item_id)
            if found_page is None:
                self._note_problem(problem, unread=False)
                note_unread_parts()
                return None
            results = found_page.results
            for item in results:
                container = item.get("container") or {}
                # An attachment on a comment names the comment; only pages and blog posts are synced.
                if container.get("type") not in ("page", "blogpost") or not container.get("id"):
                    continue
                if self._changed_since(item, since):
                    containers[str(container["id"])] = container["type"]
            next_url = (data.get("_links") or {}).get("next")
            if not next_url:
                return containers
            token = self._extract_cursor_from_next_link(next_url)
            if not results or not token or token in followed:
                self._note_problem(problem, unread=False)
                note_unread_parts()
                return None
            followed.add(token)

    def _note_links_read(self, space_key: str, record_type: RecordType, item_id: str, *, read: bool) -> None:
        """Note whether a page's body was read for its links in this sync (``_retry_links_owed``)."""
        owed, done = self._links_reads.setdefault((space_key, record_type), (set(), set()))
        (done if read else owed).add(item_id)
        (owed if read else done).discard(item_id)

    async def _retry_links_owed(self, space_key: str) -> None:
        """Read again, by id, the pages and blog posts of a space whose links an earlier sync could not read.

        An id leaves the list only when the save carrying its links succeeded, or a complete listing by id did not
        return it (gone, or left out by the filters). Anything else keeps it.

        A listing by last change reaches such a page again only when it is edited: a failed body read does not move
        its source time, and the checkpoint moves past it. So their ids are kept, and each sync reads them again
        until their links are read, they are gone, or the filters leave them out. Kept per space and type, at most
        ``LINKS_OWED_MAX``; a read that fails again keeps its id.
        """
        for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
            key = self._links_owed_key(space_key, record_type)
            before = json.loads((await self.pages_sync_point.read_sync_point(key) or {}).get("ids") or "[]")
            owed, done = self._links_reads.setdefault((space_key, record_type), (set(), set()))
            retry = sorted(set(before) - done - owed)
            unresolved: set[str] = set()
            for start in range(0, len(retry), ID_SEARCH_CHUNK):
                chunk = retry[start:start + ID_SEARCH_CHUNK]
                result = await self._sync_content(space_key, record_type, defer_checkpoint=True, within_ids=chunk)
                # A complete listing that did not return an id says the page is gone or left out by the filters;
                # a listed id whose links were not saved stays. An incomplete one says nothing of what it missed.
                missing = set(chunk) - done - owed
                unresolved |= (missing & set(result.seen)) if result.complete else missing
            await self._write_links_owed(key, space_key, record_type, before, owed | unresolved)
            if retry:
                self.logger.debug(
                    "confluence.links_owed.retried",
                    extra={"space_key": space_key, "record_type": record_type.value, "retried": len(retry),
                           "still_owed": min(len(owed), LINKS_OWED_MAX)},
                )

    async def _store_links_owed(self, space_key: str) -> None:
        """Store, without reading them again, the ids owed before and those this sync could not read, less those it
        read: for a space whose sync ended before ``_retry_links_owed``."""
        for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
            owed, done = self._links_reads.get((space_key, record_type), (set(), set()))
            key = self._links_owed_key(space_key, record_type)
            before = json.loads((await self.pages_sync_point.read_sync_point(key) or {}).get("ids") or "[]")
            await self._write_links_owed(key, space_key, record_type, before, (set(before) | owed) - done)

    @staticmethod
    def _links_owed_key(space_key: str, record_type: RecordType) -> str:
        return generate_record_sync_point_key(RecordType.WEBPAGE.value, "links_owed", f"{record_type.value}/{space_key}")

    async def _write_links_owed(
        self, key: str, space_key: str, record_type: RecordType, before: list[str], owed: set[str],
    ) -> None:
        kept = sorted(owed)
        if len(kept) > LINKS_OWED_MAX:
            self._note_problem(
                f"Space {space_key}: the links of {len(kept) - LINKS_OWED_MAX} {record_type.value} records could "
                "not be read; a full sync reads them again",
                unread=False,
            )
            kept = kept[:LINKS_OWED_MAX]
        if kept != before:
            await self.pages_sync_point.update_sync_point(key, {"ids": json.dumps(kept)})

    async def _resync_pages_with_changed_attachments(self, space_key: str) -> None:
        """Sync again the pages and blog posts of a space whose attachments changed since the last check.

        Uploading a file, or a new version of one, adds no page version, so the listing by
        last change never brings the page back and the new file would not be synced. Its
        own checkpoint moves only after every such page was synced again; the first sync
        only sets it.
        """
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_attachments", space_key)
        stored = await self.pages_sync_point.read_sync_point(key) or {}
        checked_at = stored.get("checked_at")
        searched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if not checked_at:
            await self.pages_sync_point.update_sync_point(key, {"checked_at": searched_at})
            return
        containers = await self._containers_changed_since(space_key, "attachment", checked_at)
        if containers is None:
            return
        complete = True
        for record_type, kind in ((RecordType.CONFLUENCE_PAGE, "page"), (RecordType.CONFLUENCE_BLOGPOST, "blogpost")):
            ids = sorted(item_id for item_id, item_kind in containers.items() if item_kind == kind)
            for start in range(0, len(ids), ID_SEARCH_CHUNK):
                result = await self._sync_content(
                    space_key, record_type, defer_checkpoint=True, within_ids=ids[start:start + ID_SEARCH_CHUNK],
                )
                complete = complete and result.complete
            if ids:
                self.logger.debug(f"Synced {len(ids)} {kind}s in space {space_key} again: their attachments changed")
        if complete:
            await self.pages_sync_point.update_sync_point(key, {"checked_at": searched_at})
        else:
            self._note_problem(
                f"Space {space_key}: couldn't sync every page whose attachments changed; the next sync tries again",
                unread=False,
            )

    @staticmethod
    def _changed_since(item: dict[str, Any], since: datetime) -> bool:
        """Whether a search result changed after ``since``; true when its time can't be read."""
        changed = ((item.get("version") or {}).get("when") or "").replace("Z", "+00:00")
        if not changed:
            return True
        try:
            when = datetime.fromisoformat(changed)
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when > since

    async def _save_listing_page(
        self, records_with_permissions: list[Any], content_type: str, sync_point_key: str,
        items: list[dict[str, Any]], *, move_checkpoint: bool, nothing_skipped: bool, field: str, current: str | None,
        links_saved: tuple[str, RecordType, list[str]] | None = None,
    ) -> None:
        """Save one listing page's records, then move the listing's checkpoint past them. ``links_saved``: the space,
        type and ids whose links the save carries, which are no longer owed once it succeeded."""
        if records_with_permissions:
            await self._forget_unread_labels(r.id for r, *_ in records_with_permissions)
            await save_synced_records(self.data_entities_processor, records_with_permissions)
            if links_saved is not None:
                space_key, record_type, ids = links_saved
                for item_id in ids:
                    self._note_links_read(space_key, record_type, item_id, read=True)
            self.logger.debug(f"Synced batch of {len(records_with_permissions)} items ({content_type}s + attachments)")
            await self._drop_legacy_comment_records(self._saved_as_blocks(r for r, *_ in records_with_permissions))
        if move_checkpoint:
            await self._save_batch_checkpoint(
                sync_point_key, items, nothing_skipped=nothing_skipped, field=field, current=current,
            )

    async def _forget_unread_labels(self, record_ids: Iterable[str]) -> None:
        """Before a save, take off the stored labels of the pages among ``record_ids`` whose labels were read and could not
        be kept whole. First, so a save that fails after it leaves them unknown, never the list of an earlier read."""
        unread = [i for i in record_ids if i in self._labels_unread]
        if not unread:
            return
        async with self.data_store_provider.transaction() as tx_store:
            await tx_store.forget_page_labels(self.data_entities_processor.org_id, unread)
        self._labels_unread.difference_update(unread)

    async def _rotate_page_labels(self, space_keys: list[str]) -> None:
        """Read the labels of every stored page and blog post again, in a pass that never ends, paced by one pacer a sync.

        A label change moves no page version or modification time, so a listing by last change never sees one: a stored
        list is only as fresh as this pass, and the reader takes one older than ``PAGE_LABELS_FRESH_MS`` as not known.
        Over OAuth the pass keeps to its share of the app's hourly points (``labels_pass.OAuthPacer``, the ledger every
        install of the app shares); over an API token it reads until Atlassian answers 429 or its time in the sync
        (``labels_pass.PAGE_LABELS_API_TOKEN_BUDGET_S``) is spent. The unit whose last whole pass began longest ago goes
        first (one with none before any), since its lists are the oldest; each reads on from its
        cursor at most once a sync, and one whose pass ends starts the next at the next sync. Ends with one
        ``labels_pass.end`` line, and a sync problem when a list will be older than ``PAGE_LABELS_FRESH_MS`` before it is read again.
        """
        if not page_labels.PAGE_LABELS_WRITE:
            return
        units: list[RotationUnit] = []
        for space_key in space_keys:
            for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
                key = generate_record_sync_point_key(
                    RecordType.WEBPAGE.value, "labels_rotation", f"{record_type.value}/{space_key}")
                point = await self.pages_sync_point.read_sync_point(key) or {}
                units.append(RotationUnit(space_key, record_type.value, point, key))
        pacer = await self._labels_pacer()
        if pacer is None:
            return
        read = written = 0
        try:
            # Before the read: a large site's read spends the pass, and its units are the ones to size.
            await self._size_label_units(units, pacer)
            for unit in rotation_order(units):
                if pacer.stopped:
                    break
                space_key = unit.space_key
                try:
                    # Read again: the read writes its progress back whole, so it starts from the one holding the count.
                    point = await self.pages_sync_point.read_sync_point(unit.key) or {}
                    pages, stored = await self._rotate_page_labels_of(
                        space_key, RecordType(unit.record_type), unit.key, point, pacer)
                    read, written = read + pages, written + stored
                except AtlassianQuotaExhausted:
                    raise
                except Exception as e:
                    # The cursor stays, so the next sync reads on from where this one stopped.
                    log_skipped_part(self.logger, e, f"Could not read the labels of space {space_key}: {e}")
                    self._note_problem(f"Space {space_key}: couldn't read some page labels; the next sync goes on",
                                       unread=False)
        finally:
            await pacer.close()
        await self._end_labels_pass(units, pacer, read, written)

    async def _size_label_units(self, units: list[RotationUnit], pacer: OAuthPacer | ApiTokenPacer) -> None:
        """Count the units ``needs_size`` names, in the rotation's order, so the outlook can project the units behind them:
        at most ``labels_pass.PAGE_LABELS_SIZINGS_PER_SYNC`` a sync, each count one request charged to ``pacer`` and
        asked only while it allows. The count is kept in the unit's progress (``sizedPages``, ``sizings``) until its
        pass ends. A count that fails or is refused leaves the unit uncounted, never counted as empty."""
        asked = 0
        datasource = None
        for unit in rotation_order(units):
            if asked >= labels_pass.PAGE_LABELS_SIZINGS_PER_SYNC:
                break
            point = await self.pages_sync_point.read_sync_point(unit.key) or {}
            if not needs_size(point):
                continue
            if not await pacer.allow():
                break
            asked += 1
            datasource = datasource or await self._get_fresh_datasource()
            is_page = unit.record_type == RecordType.CONFLUENCE_PAGE.value
            response = None
            try:
                # The pass lists archived pages too, so they are counted as it lists them.
                response = await datasource.count_content_v1(
                    unit.space_key, "page" if is_page else "blogpost",
                    content_statuses=["current", "archived"] if is_page else None)
                # Charged before the body is read: an answer that cannot be read still took its points.
                pacer.charge(response.status if response else None, response.headers if response else None, [])
                data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
            except Exception as e:
                if response is None:
                    # Charged as asked: the request may have been answered and counted against the quota.
                    pacer.charge(None, None, [])
                # A count that cannot be read is no count: the unit stays unsized and the pass reads on.
                log_skipped_part(self.logger, e, f"Could not count the pages of space {unit.space_key}")
                continue
            total = data.get("totalSize") if isinstance(data, dict) else None
            if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
                await self.pages_sync_point.update_sync_point(unit.key, {
                    **point, "sizedPages": total, "sizings": (point.get("sizings") or 0) + 1})
        self.logger.debug("confluence.labels_rotation.sized", extra={"units_counted": asked})

    async def _labels_pacer(self) -> OAuthPacer | ApiTokenPacer | None:
        """The pacer for this connection's auth. Over OAuth it needs the app's client id to find the shared ledger; with
        none it is None, and the pass does not run rather than spend a quota it cannot count."""
        config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
        auth = (config.get("auth") if isinstance(config, dict) else None) or {}
        if str(auth.get("authType") or "OAUTH").upper() == "API_TOKEN":
            return ApiTokenPacer()
        client_id = auth.get(AuthFieldKeys.CLIENT_ID) or auth.get(AuthFieldKeys.CLIENT_ID_ALT)
        oauth_config_id = auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
        if not client_id and oauth_config_id:
            from app.edition_config import fetch_oauth_config_by_id
            shared = await fetch_oauth_config_by_id(
                oauth_config_id=oauth_config_id, connector_type="Confluence", config_service=self.config_service,
                logger=self.logger, org_id=auth.get("inheritedFromOrgId"),
            )
            app_config = (shared or {}).get(OAuthConfigKeys.CONFIG) or {}
            client_id = app_config.get(AuthFieldKeys.CLIENT_ID) or app_config.get(AuthFieldKeys.CLIENT_ID_ALT)
        if not isinstance(client_id, str) or not client_id.strip():
            self._note_problem("Couldn't find the OAuth app's client id, so page labels were not read again this sync",
                               unread=False)
            return None
        site = self.external_client.get_client().get_base_url() if self.external_client else None
        return OAuthPacer(self.config_service, client_id.strip(), site)

    async def _end_labels_pass(
        self, units: list[RotationUnit], pacer: OAuthPacer | ApiTokenPacer, read: int, written: int,
    ) -> None:
        outlook = pass_outlook([replace(unit, point=await self.pages_sync_point.read_sync_point(unit.key) or {})
                                for unit in units], clock.now_ms())
        share = outlook.fresh_share
        days = outlook.projected_days
        self.logger.info("labels_pass.end", extra={
            "units": len(units), "requests": pacer.counts.requests, "points": pacer.counts.points,
            "pages_read": read, "pages_written": written, "stopped": pacer.stopped,
            "projected_days": round(days, 1) if days is not None else None,
            "projection_floor": outlook.projection_floor,
            "fresh_percent": round(share * 100) if share is not None else None,
        })
        if days is None or days * DAY_MS <= page_labels.PAGE_LABELS_FRESH_MS:
            return
        oldest = "some were never read" if outlook.never_read or outlook.oldest_read_at is None else (
            f"the oldest was read on {utc_day(outlook.oldest_read_at)}")
        fresh = f"{round(share * 100)}%" if share is not None else "an unknown share"
        self._note_problem(
            f"Page labels: some page label lists will be {'at least' if outlook.projection_floor else 'about'} "
            f"{round(days)} days old before they are read again, "
            f"longer than the 30 days a label list counts as current; {oldest}, and {fresh} of pages were read in the "
            f"last 30 days",
            unread=False,
        )

    async def _rotate_page_labels_of(
        self, space_key: str, record_type: RecordType, key: str, point: dict[str, Any],
        pacer: OAuthPacer | ApiTokenPacer,
    ) -> tuple[int, int]:
        """One unit's part of ``_rotate_page_labels``: from its cursor, by creation, ``PAGE_LABELS_ROTATION_LIMIT`` items
        a request, metadata only, while ``pacer`` allows, each answer charged to it. Stores each stored page's labels with
        the time the request was sent, but for one this run's listing already stored. A page of the listing that is not
        read in full, or a failed write, keeps the cursor; a page whose labels cannot be kept whole has its stored labels
        taken off. Returns the pages listed and the pages whose labels it stored."""
        cursor: str | None = point.get("cursor") or None
        started = point.get("passStartedAt")
        if cursor is None or not isinstance(started, int) or isinstance(started, bool):
            cursor, started = None, clock.now_ms()
        datasource = await self._get_fresh_datasource()
        list_content = datasource.get_pages_v1 if record_type == RecordType.CONFLUENCE_PAGE else datasource.get_blogposts_v1
        # The sync keeps the archived pages the account can see; the search holds current content only unless told.
        statuses = {"content_statuses": ["current", "archived"]} if record_type == RecordType.CONFLUENCE_PAGE else {}
        pass_pages = point.get("passPages") if isinstance(point.get("passPages"), int) and cursor else 0
        read = written = 0
        while await pacer.allow():
            # A next link names an offset or a cursor, and the listing sends a cursor in preference to an offset.
            start, cursor_token = self._split_pagination_token(cursor)
            # Before the request: a label changed while it is in flight is never taken as read after the change.
            read_at = clock.now_ms()
            response = await list_content(space_key=space_key, start=start, cursor=cursor_token,
                                          limit=PAGE_LABELS_ROTATION_LIMIT, order_by="created", sort_order="asc",
                                          expand=page_labels.PAGE_LABELS_EXPAND, **statuses)
            data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
            listed = read_page(data, listed_item_id) if data is not None else None
            pacer.charge(response.status if response else None, response.headers if response else None,
                         listed.results if listed is not None else [])
            if listed is None:
                self._note_problem(f"Space {space_key}: couldn't read a page of the labels pass; the next sync goes on",
                                   unread=False)
                break
            stored = await self._stored_records_of(listed.results, with_attachments=False)
            if not stored and any(isinstance(item, dict) and item.get("id") for item in listed.results):
                # The batch read answers every id it was asked for (None for one not stored); nothing back is an outage,
                # not "none of these pages are stored", so the cursor stays.
                self._note_problem(f"Space {space_key}: couldn't read which pages are stored for the labels pass; "
                                   "the next sync goes on", unread=False)
                break
            nodes, unread = [], []
            for item in listed.results:
                record = stored.get(str(item.get("id"))) if isinstance(item, dict) else None
                if record is None or record.record_type != record_type or record.id in self._labels_stamped:
                    continue
                labels = page_labels.read_page_labels(item)
                if labels.labels is not None:
                    nodes.append({"id": record.id, "orgId": self.data_entities_processor.org_id,
                                  page_labels.PAGE_LABELS_PROPERTY: labels.labels,
                                  page_labels.PAGE_LABELS_READ_AT_PROPERTY: read_at})
                elif labels.asked:
                    unread.append(record.id)
            if nodes or unread:
                async with self.data_store_provider.transaction() as tx_store:
                    if nodes:
                        # A store answers a refused write with False: raised, so the cursor does not move past it.
                        ensure_written(await tx_store.batch_upsert_nodes(nodes, CollectionNames.WEBPAGES.value),
                                       "the labels of a space's pages")
                    await tx_store.forget_page_labels(self.data_entities_processor.org_id, unread)
            written += len(nodes)
            read += len(listed.results)
            pass_pages += len(listed.results)
            next_url = (data.get("_links") or {}).get("next")
            next_cursor = self._extract_cursor_from_next_link(next_url) if next_url else None
            if next_url and (not next_cursor or next_cursor == cursor or not listed.results):
                self._note_problem(f"Space {space_key}: couldn't follow the labels pass; the next sync goes on",
                                   unread=False)
                break
            if not next_url:
                # The pass ended: the next one starts at the next sync, from the first page created.
                # A count sized this pass only: the next one is sized by this pass's pages. The write merges into the
                # stored point, so the count is written empty, as the cursor is.
                await self.pages_sync_point.update_sync_point(key, {
                    **point, "cursor": "", "passStartedAt": "", "passPages": 0, "lastPassStartedAt": started,
                    "lastPassEndedAt": clock.now_ms(), "lastPassPages": pass_pages, "sizedPages": "", "sizings": ""})
                break
            await self.pages_sync_point.update_sync_point(
                key, {**point, "cursor": next_cursor, "passStartedAt": started, "passPages": pass_pages})
            cursor = next_cursor
        self.logger.debug("confluence.labels_rotation.read", extra={
            "space_key": space_key, "record_type": record_type.value, "pages_read": read, "pages_written": written})
        return read, written

    async def _save_batch_checkpoint(
        self, sync_point_key: str, items: list[dict[str, Any]], *, nothing_skipped: bool,
        field: str, current: str | None,
    ) -> None:
        """Move a listing's checkpoint to the latest change in a batch that was just saved.

        The listing runs oldest change first, so a sync stopped later resumes after this
        batch instead of from the start. Only while nothing so far in the listing was
        skipped: the checkpoint never moves past an item that was not saved. ``field``
        is ``last_sync_time``, or ``full_resume_after`` for a full listing, which keeps
        no checkpoint until it ends. Never moves back: the listing looks back a day.
        """
        if not nothing_skipped or not items:
            return
        latest: datetime | None = None
        for item in items:
            when = ((item.get("history") or {}).get("lastUpdated") or {}).get("when")
            try:
                changed = datetime.fromisoformat(when.replace("Z", "+00:00")) if when else None
            except ValueError:
                changed = None
            if changed is None or changed.tzinfo is None:
                # Without every item's time the batch can't say how far it got.
                return
            latest = changed if latest is None or changed > latest else latest
        if current:
            try:
                if latest <= datetime.fromisoformat(current.replace("Z", "+00:00")):
                    return
            except ValueError:
                pass
        checkpoint = latest.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        await self.pages_sync_point.update_sync_point(sync_point_key, {field: checkpoint})

    async def _sync_spaces_content(self, spaces: list[RecordGroup]) -> None:
        """Sync each space's folders, pages and blog posts, then remove what left the source.

        A space's page or blog post checkpoint moves only once that space's removals
        for that type have succeeded, so a failed read or delete is repeated by the
        next sync. A space that fails is reported and the rest still sync.
        """
        self.progress.set_units("space", 0, len(spaces))
        for space in spaces:
            try:
                await self._sync_space_content(space)
            except AtlassianQuotaExhausted:
                raise
            except Exception as e:
                log_skipped_part(self.logger, e, f"Could not sync space {space.short_name}: {e}")
                self._note_problem(f"Space {space.short_name}: sync failed ({str(e)[:200]}); the next sync tries again")
            self.progress.advance_units("space")
        try:
            await self._rotate_page_labels([space.short_name for space in spaces])
        except AtlassianQuotaExhausted:
            raise
        except Exception as e:
            # Every cursor stays, so the next sync reads on from where this one stopped.
            log_skipped_part(self.logger, e, f"Could not read the page labels: {e}")
            self._note_problem("Couldn't read some page labels; the next sync goes on", unread=False)

    async def _sync_space_content(self, space: RecordGroup) -> None:
        """One space's folders, pages and blog posts, then what left it.

        The ids of pages whose links could not be read are stored however the space's sync ends, a failure part way
        included: their source time does not move, so a sync that lost them would never read their links again.
        """
        space_key = space.short_name
        self.logger.info(f"Syncing space: {space.name} ({space_key})")
        for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
            self._links_reads.pop((space_key, record_type), None)
        retried = False
        try:
            await self._sync_space_parts(space)
            retried = await self._retry_links_owed_or_note(space_key)
        finally:
            if not retried:
                try:
                    await self._store_links_owed(space_key)
                except AtlassianQuotaExhausted:
                    raise
                except Exception as e:
                    # Not raised over the error that ended the space's sync; the ids stored before stay.
                    log_skipped_part(self.logger, e, f"Could not store the links owed in space {space_key}: {e}")
            for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
                self._links_reads.pop((space_key, record_type), None)

    async def _sync_space_parts(self, space: RecordGroup) -> None:
        space_key = space.short_name
        await self._remove_folders_gone(space, await self._sync_folders(space_key))

        try:
            await self._reindex_pages_with_changed_comments(space_key)
        except AtlassianQuotaExhausted:
            raise
        except Exception as e:
            # The comment check keeps its clock, so the next sync looks at these comments again.
            self.logger.warning(f"Could not check the comments of space {space_key}: {e}", exc_info=True)
            self._note_problem(
                f"Space {space_key}: couldn't check for new comments; the next sync tries again", unread=False
            )

        for record_type in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST):
            self.logger.debug(f"Syncing {record_type.value} records for space: {space.name} ({space_key})")
            listing = await self._sync_content(space_key, record_type, defer_checkpoint=True)
            settled = await self._remove_content_gone_from_source(space, record_type, listing)
            if settled:
                if listing.checkpoint_time:
                    await self.pages_sync_point.update_sync_point(
                        listing.checkpoint_key, {"last_sync_time": listing.checkpoint_time, "full_resume_after": ""}
                    )
            else:
                self.logger.warning(
                    f"Keeping the {record_type.value} checkpoint for space {space_key}: some removals "
                    "could not be checked or made, so the next sync repeats them"
                )
                self._note_problem(
                    f"Space {space_key}: couldn't check or remove some deleted items; the next sync tries again",
                    # After a full listing an unsettled check may hide items it missed: no unlink then.
                    unread=listing.full, count=False,
                )

        try:
            await self._resync_pages_with_changed_attachments(space_key)
        except AtlassianQuotaExhausted:
            raise
        except Exception as e:
            # The attachment check keeps its clock, so the next sync looks at these files again.
            self.logger.warning(f"Could not check the attachments of space {space_key}: {e}", exc_info=True)
            self._note_problem(
                f"Space {space_key}: couldn't check for changed attachments; the next sync tries again",
                unread=False,
            )

    async def _retry_links_owed_or_note(self, space_key: str) -> bool:
        """``_retry_links_owed``; False when it failed, so the caller stores what is owed without the retry."""
        try:
            await self._retry_links_owed(space_key)
            return True
        except AtlassianQuotaExhausted:
            raise
        except Exception as e:
            self.logger.warning(f"Could not read again the links owed in space {space_key}: {e}", exc_info=True)
            self._note_problem(
                f"Space {space_key}: couldn't read again the links of some pages; the next sync tries again",
                unread=False,
            )
            return False

    async def _remove_content_gone_from_source(
        self, space: RecordGroup, record_type: RecordType, listing: ContentListing
    ) -> bool:
        """Delete this space's stored pages or blog posts that are gone from it or that the filters leave out.

        Gone means missing from the space's v2 listing, which holds every current
        and archived page (current blog post) the connector's account can see: an
        item trashed, purged, moved away, or no longer visible to the account is
        removed, and comes back on a later sync if it reappears. After a full
        listing, a current item the listing missed is removed only when a search of
        the space finds it without the sync filters and not with them. Returns
        False when a read or delete failed, or a missed item could not be
        explained, so the caller holds the checkpoint.
        """
        parents: dict[str, str] = {}
        existing = await self._list_space_content(space.external_group_id, record_type, parents)
        if existing is None:
            note_unread_parts()
            return False
        try:
            stored = await self._stored_content(space.external_group_id, record_type, with_trash=True)
        except Exception as e:
            self.logger.warning(f"Could not read the stored records of space {space.short_name}; nothing removed: {e}")
            return False
        # The trash is read only so that an item gone from the space leaves it too; every other step works on these.
        held = _held(stored)

        recovered: set[str] = set()
        settled = True
        if not listing.full:
            settled, recovered = await self._sync_listed_but_not_stored(space, record_type, existing, held, listing)
        # The search never returns an archived page, so a full listing (the first sync's too) stores none by itself.
        archived_ok, archived_synced = await self._sync_listed_but_not_stored(
            space, record_type, existing, held, listing, archived=True,
        )
        settled, recovered = settled and archived_ok, recovered | archived_synced
        # After the recovery, so a page brought back in this sync is stated in it too.
        settled = await self._store_content_states(space, held, existing, recovered) and settled
        archived_left_out: list[Record] = []
        if listing.full:
            # The content search leaves archived pages out; Confluence still shows them to those
            # allowed, so a full sync keeps them, unless the sync filters leave them out, and reads their access
            # again: no other step does.
            archived = [r for r in held if existing.get(r.external_record_id) == "archived"]
            if archived and listing.complete:
                verdict = await self._archived_the_filters_admit(space.short_name, record_type, archived)
                if verdict is None:
                    settled = False
                else:
                    admitted, unfound = verdict
                    if unfound:
                        self.logger.warning(
                            f"{unfound} archived {record_type.value} records in space {space.short_name} were not found "
                            "by the search; keeping them and the full sync owed"
                        )
                        settled = False
                    kept_ids = {r.id for r in admitted}
                    archived_left_out = [r for r in archived if r.id not in kept_ids]
                    archived = admitted
            if archived:
                self.data_entities_processor.note_kept_records(self.connector_id, [r.id for r in archived])
                if self.data_entities_processor.full_sync_running(self.connector_id):
                    await self._refresh_archived_access(archived)
            if self.data_entities_processor.full_sync_running(self.connector_id):
                try:
                    kept = await self._dependents_kept_as_stored(space, held, existing)
                except Exception as e:
                    self.logger.warning(
                        f"Could not read the stored comments and files of space {space.short_name}; "
                        f"nothing removed: {e}"
                    )
                    return False
                if kept:
                    self.data_entities_processor.note_kept_records(self.connector_id, kept)
        doomed = [r for r in stored if r.external_record_id not in existing]
        if doomed:
            self.logger.debug(
                f"Removing {len(doomed)} {record_type.value} records the account can no longer find "
                f"in space {space.short_name}"
            )
        filters = self._content_filter_kwargs(record_type)
        if listing.full and listing.complete and not filters and not listing.resumed:
            # Without filters a full listing should have seen every current item; one it missed
            # (a search index behind the database) is read again, or the full sync would unlink it.
            missed = [
                r.external_record_id for r in held
                if existing.get(r.external_record_id) == "current" and r.external_record_id not in listing.seen
            ]
            if missed and not await self._read_missed_again(space, record_type, missed):
                settled = False
        if listing.full and listing.complete and filters:
            missed = [
                r.external_record_id for r in held
                if existing.get(r.external_record_id) == "current" and r.external_record_id not in listing.seen
            ]
            if missed:
                verdict = await self._filter_verdict(
                    space.short_name, record_type, missed, filters, resumed=listing.resumed
                )
                if verdict is None:
                    settled = False
                else:
                    excluded, unexplained = verdict
                    if unexplained and not await self._read_missed_again(space, record_type, sorted(unexplained)):
                        self.logger.warning(
                            f"{len(unexplained)} {record_type.value} records in space {space.short_name} were missed by "
                            "the listing but the search can't say why; keeping them and the full sync owed"
                        )
                        settled = False
                    left_out = [r for r in held if r.external_record_id in excluded]
                    if left_out:
                        self.logger.debug(
                            f"Removing {len(left_out)} {record_type.value} records the sync filters now leave out "
                            f"in space {space.short_name}"
                        )
                    doomed.extend(left_out)
        if listing.full and archived_left_out:
            # Removed here as a current page the filters leave out is, so no later step of the sync (the restriction
            # re-check among them) reads it again and keeps it.
            self.logger.debug(
                f"Removing {len(archived_left_out)} archived {record_type.value} records the sync filters leave out "
                f"in space {space.short_name}"
            )
            doomed.extend(archived_left_out)
        if doomed:
            settled = await self._delete_content_records(doomed) and settled
        if record_type == RecordType.CONFLUENCE_PAGE:
            gone = {r.external_record_id for r in doomed}
            settled = await self._resync_moved_pages(
                space, [r for r in held if r.external_record_id not in gone], parents,
                just_listed=listing.full and not listing.resumed,
            ) and settled
        return settled

    async def _store_content_states(
        self, space: RecordGroup, stored: list[Record], existing: dict[str, str], recovered: set[str],
    ) -> bool:
        """Store whether each stored page or blog post is current or archived, from the listing just read to the end.

        The content search never returns an archived page, so the page sync cannot say so; the listing reads every
        stored item at no extra source call. ``recovered``: external ids this sync stored after ``stored`` was read,
        looked up in the store. Batched writes per space and type, of only the states that changed.
        False when it failed, so the caller holds the checkpoint and the next sync writes them.
        """
        # Checked before the lookup of recovered records too: a step that writes nothing must not fail the sync.
        if not content_state.CONTENT_STATE_WRITE:
            return True
        try:
            if recovered - {r.external_record_id for r in stored}:
                found = await self.data_entities_processor.get_records_by_external_ids(
                    self.connector_id, sorted(recovered),
                )
                stored = [*stored, *found.values()]
            states = {
                r.id: state for r in stored
                if (state := content_state_of(existing.get(r.external_record_id))) is not None
            }
            await self.data_entities_processor.set_content_states(self.connector_id, states)
        except Exception as e:
            log_skipped_failure(
                self.logger, "content_state.write_failed", e, include_error_text=False,
                connector_id=self.connector_id, record_group_id=space.id,
            )
            return False
        return True

    async def _resync_moved_pages(
        self, space: RecordGroup, stored: list[Record], parents: dict[str, str], *, just_listed: bool
    ) -> bool:
        """Sync again stored pages whose parent in the space listing differs from the stored one.

        Moving a page need not change its version, so the listing by last change may never
        bring it back, and its stored parent (and the access inherited through it) stays.
        A difference still there after a page was synced again comes from how the two APIs
        name the parent, not from a move: it is remembered and not synced again until the
        listed parent changes. ``just_listed``: this run listed every page, so the stored
        parents are fresh and differences are only remembered. False if a sync failed.
        """
        listed_differs = {
            r.external_record_id: parents[r.external_record_id] for r in stored
            if r.external_record_id in parents and parents[r.external_record_id] != r.parent_external_record_id
        }
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "parents", space.short_name)
        seen = await self.pages_sync_point.read_sync_point(key)
        before: dict[str, str] = json.loads(seen.get("differs") or "{}") if seen else {}
        moved = [] if just_listed else sorted(i for i, parent in listed_differs.items() if before.get(i) != parent)
        failed: set[str] = set()
        for start in range(0, len(moved), ID_SEARCH_CHUNK):
            chunk = moved[start:start + ID_SEARCH_CHUNK]
            result = await self._sync_content(
                space.short_name, RecordType.CONFLUENCE_PAGE, defer_checkpoint=True, within_ids=chunk,
            )
            if not result.complete:
                failed.update(chunk)
        if moved:
            self.logger.debug(f"Synced {len(moved)} pages in space {space.short_name} again: their parent changed")
        # A failed page is left out, so the next sync tries it again.
        remembered = {i: parent for i, parent in listed_differs.items() if i not in failed}
        await self.pages_sync_point.update_sync_point(key, {"differs": json.dumps(remembered, sort_keys=True)})
        return not failed

    async def _read_missed_again(self, space: RecordGroup, record_type: RecordType, ids: list[str]) -> bool:
        """Read again, by id, stored items a full listing missed; True if every one was read.

        One that still can't be read is kept as stored, and the sync reports a partial read so
        the full sync does not unlink it.
        """
        seen: set[str] = set()
        complete = True
        for start in range(0, len(ids), ID_SEARCH_CHUNK):
            result = await self._sync_content(
                space.short_name, record_type, defer_checkpoint=True, within_ids=ids[start:start + ID_SEARCH_CHUNK],
            )
            seen |= result.seen
            complete = complete and result.complete
        still_missed = set(ids) - seen
        if still_missed or not complete:
            self._note_problem(
                f"Space {space.short_name}: {len(still_missed) or 'some'} stored {record_type.value} records could not be "
                "read in this sync; they are kept as they were",
            )
            return False
        return True

    async def _sync_listed_but_not_stored(
        self,
        space: RecordGroup,
        record_type: RecordType,
        existing: dict[str, str],
        stored: list[Record],
        listing: ContentListing,
        *,
        archived: bool = False,
    ) -> tuple[bool, set[str]]:
        """Sync current items (``archived``: archived ones) the space lists that are not stored, whatever their last
        modified time.

        An item removed because the account lost sight of it comes back here once
        the account can see it again: regaining access does not change its last
        modified time, so the incremental search would never return it. The sync
        filters still apply, so an item they leave out stays out. Returns False
        when a read failed, so the caller holds the checkpoint, with the external ids it stored.

        Items the search did not return (left out by the filters, or placeholder
        ancestors) are searched again once a day or when the filters change, not every run.
        Archived pages are read by id in the same chunks (a read by id holds archived pages too): the listing is the
        only place they show, and a full sync keeps them once stored.
        """
        wanted = "archived" if archived else "current"
        # One this connector put in the trash is not held: the write here is what takes it out again.
        stored_ids = {r.external_record_id for r in _held(stored)}
        unstored = {
            item_id for item_id, status in existing.items()
            if status == wanted and item_id not in stored_ids and item_id not in listing.seen
        }
        if not unstored:
            return True, set()
        # Each kind remembers what the search did not return apart, so one run never drops the other's ids.
        kind = "unstored-archived" if archived else "unstored"
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, kind, f"{record_type.value}/{space.short_name}")
        filters_tag = hashlib.sha256(
            json.dumps(self._content_filter_kwargs(record_type), sort_keys=True, default=str).encode()
        ).hexdigest()
        before = await self.pages_sync_point.read_sync_point(key) or {}
        recent = (
            before.get("filters") == filters_tag
            and time.time() - float(before.get("at") or 0) < self._UNSTORED_RECHECK_SECONDS
        )
        not_returned = set(json.loads(before.get("ids") or "[]")) & unstored if recent else set()
        unseen = sorted(unstored - not_returned)
        if not unseen:
            return True, set()
        self.logger.debug(
            f"Syncing {len(unseen)} {record_type.value} items space {space.short_name} lists but PipesHub does not hold"
        )
        complete = True
        synced: set[str] = set()
        for start in range(0, len(unseen), ID_SEARCH_CHUNK):
            chunk = unseen[start:start + ID_SEARCH_CHUNK]
            result = await self._sync_content(space.short_name, record_type, defer_checkpoint=True, within_ids=chunk)
            complete = complete and result.complete
            synced |= set(result.seen) & set(chunk)
            if result.complete:
                not_returned |= set(chunk) - set(result.seen)
        await self.pages_sync_point.update_sync_point(key, {
            "filters": filters_tag,
            "at": before.get("at") if recent else time.time(),
            "ids": json.dumps(sorted(not_returned)),
        })
        return complete, synced

    async def _list_space_content(
        self, space_id: str, record_type: RecordType, parents: dict[str, str] | None = None
    ) -> dict[str, str] | None:
        """Status by id of every page or blog post in a space the account can see; None unless read to the end.

        The v2 listing defaults to current and archived pages and current blog
        posts, and it comes from Confluence's database, not the search index. Only
        a response without a next link ends it; an empty page that still points
        further is a failed read.
        """
        datasource = await self._get_fresh_datasource()
        list_content = (
            datasource.get_pages_in_space if record_type == RecordType.CONFLUENCE_PAGE
            else datasource.get_blog_posts_in_space
        )
        statuses: dict[str, str] = {}
        cursor: str | None = None
        visited: set[str] = set()
        while True:
            kwargs: dict[str, Any] = {"id": int(space_id), "limit": V2_CONTENT_LIST_LIMIT}
            if cursor:
                kwargs["cursor"] = cursor
            try:
                response = await list_content(**kwargs)
                data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
            except Exception as e:
                self.logger.warning(f"Could not list the content of space {space_id}; nothing removed: {e}")
                return None
            listed_page = read_page(data, listed_item_id)
            if listed_page is None:
                self.logger.warning(
                    f"Could not list the content of space {space_id} "
                    f"(HTTP {response.status if response else 'no response'}, or a page not read in full); nothing removed"
                )
                return None
            results = listed_page.results
            for item in results:
                if isinstance(item, dict) and item.get("id"):
                    statuses[str(item["id"])] = str(item.get("status") or "current")
                    if parents is not None and item.get("parentId"):
                        parents[str(item["id"])] = str(item["parentId"])
            next_url = (data.get("_links") or {}).get("next")
            if not next_url:
                return statuses
            next_cursor = self._extract_cursor_from_next_link(next_url)
            if not results or not next_cursor or next_cursor in visited:
                self.logger.warning(f"Can't follow the content listing of space {space_id}; nothing removed")
                return None
            visited.add(next_cursor)
            cursor = next_cursor

    async def _dependents_kept_as_stored(
        self, space: RecordGroup, stored: list[Record], existing: dict[str, str]
    ) -> list[str]:
        """Ids of stored records under still-listed content that the sync keeps without re-reading.

        Comment records from older versions stay until their page is stored as blocks, and an
        archived page's attachments are not re-read, so a full sync would otherwise unlink them.
        Those comments are given their page's access through inheritance; one that can't be
        is kept as stored.
        """
        listed = {r.external_record_id for r in stored if r.external_record_id in existing}
        archived = {r.external_record_id for r in stored if existing.get(r.external_record_id) == "archived"}
        dependents = await self._stored_content(
            space.external_group_id, (RecordType.COMMENT, RecordType.INLINE_COMMENT, RecordType.FILE)
        )
        comments = [r for r in dependents if r.record_type != RecordType.FILE]
        parent_of = {c.external_record_id: c.parent_external_record_id for c in comments}
        kept: list[str] = []
        for comment in comments:
            node, visited = comment.external_record_id, set()
            while node in parent_of and node not in visited:
                visited.add(node)
                node = parent_of[node]
            if node in listed:
                try:
                    await inherit_page_access(self.data_entities_processor, comment)
                except Exception as e:
                    self.logger.warning(f"Could not give comment {comment.external_record_id} its page's access: {e}")
                kept.append(comment.id)
        kept.extend(
            r.id for r in dependents
            if r.record_type == RecordType.FILE and not _is_folder(r) and r.parent_external_record_id in archived
        )
        return kept

    async def _stored_content(
        self,
        space_id: str,
        record_type: RecordType | tuple[RecordType, ...],
        *,
        with_placeholders: bool = False,
        with_trash: bool = False,
    ) -> list[Record]:
        """Stored records of this type (or these types) in the space, without placeholder ancestors unless asked.

        Placeholders hold the breadcrumb of in-scope pages and are never listed themselves. Records this connector put
        in the trash are left out unless asked (``with_trash``, for a removal scan, which splits them off with
        ``_held``): a save of one restores it, so only the content sync, which knows the filters, may write it.
        """
        types = record_type if isinstance(record_type, tuple) else (record_type,)
        stored: list[Record] = []
        after_key: str | None = None
        while True:
            # The trash too: a removal scan must reach a trashed page the space no longer lists.
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, space_id, RECORD_SCAN_PAGE_SIZE, after_key,
                visibility=RecordVisibility.ALL,
            )
            stored.extend(
                r for r in page if r.record_type in types and (with_placeholders or not r.is_placeholder)
                and (with_trash or not in_connector_trash(r))
            )
            if len(page) < RECORD_SCAN_PAGE_SIZE:
                return stored
            after_key = page[-1].id

    def _content_filter_kwargs(self, record_type: RecordType) -> dict[str, Any]:
        """The content sync filters as search arguments, as the listing applies them; empty when none is set."""
        kwargs: dict[str, Any] = {}
        is_page = record_type == RecordType.CONFLUENCE_PAGE
        ids_filter = self.sync_filters.get(SyncFilterKey.PAGE_IDS if is_page else SyncFilterKey.BLOGPOST_IDS)
        if ids_filter is not None and ids_filter.get_value():
            operator = ids_filter.get_operator()
            operator_str = operator.value if hasattr(operator, "value") else str(operator)
            if is_page:
                kwargs.update(page_ids=list(ids_filter.get_value()), page_ids_operator=operator_str, include_children=True)
            else:
                kwargs.update(blogpost_ids=list(ids_filter.get_value()), blogpost_ids_operator=operator_str)
        for key, after_arg, before_arg in (
            (SyncFilterKey.MODIFIED, "modified_after", "modified_before"),
            (SyncFilterKey.CREATED, "created_after", "created_before"),
        ):
            date_filter = self.sync_filters.get(key)
            if date_filter:
                after, before = date_filter.get_datetime_iso()
                if after:
                    kwargs[after_arg] = after
                if before:
                    kwargs[before_arg] = before
        return kwargs

    async def _filter_verdict(
        self, space_key: str, record_type: RecordType, ids: list[str], filters: dict[str, Any],
        *, resumed: bool = False, content_statuses: list[str] | None = None,
    ) -> tuple[set[str], set[str]] | None:
        """Split ids the full listing missed into (left out by the filters, unexplained); None if a search failed.

        Left out: a search of the space finds the id without the filters and not
        with them. Unexplained: the search doesn't find it at all (a lagging index)
        or finds it with the filters too (the listing skipped it). After a resumed
        listing, one the filters still admit was read before it stopped, so only
        an id the search doesn't find is unexplained.
        """
        statuses = {"content_statuses": content_statuses} if content_statuses else {}
        anywhere = await self._search_ids_in_space(space_key, record_type, ids, {}, **statuses)
        if anywhere is None:
            return None
        in_scope = (await self._search_ids_in_space(space_key, record_type, sorted(anywhere), filters, **statuses)
                    if anywhere else set())
        if in_scope is None:
            return None
        excluded = anywhere - in_scope
        if resumed:
            return excluded, set(ids) - anywhere
        return excluded, set(ids) - excluded

    async def _archived_the_filters_admit(
        self, space_key: str, record_type: RecordType, archived: list[Record],
    ) -> tuple[list[Record], int] | None:
        """The stored archived pages a full sync keeps, and how many of them the search could not find at all.

        Kept: all but those the sync filters are shown to leave out, which it removes as it does a current page the
        filters leave out. Asked with the archived status, which the content search otherwise leaves out, and split as
        ``_filter_verdict`` splits current pages: left out only when the search finds the page without the filters and
        not with them. One the search cannot find (a lagging index) is kept, and the caller leaves the space unsettled
        so the full sync stays owed. None when a search failed: the caller keeps every one, unsettled too."""
        filters = self._content_filter_kwargs(record_type)
        if not filters:
            return archived, 0
        # As after a resumed listing: every archived page is missing from the content listing by design, so only one
        # the unfiltered search cannot find is unexplained, not one the filters admit.
        verdict = await self._filter_verdict(
            space_key, record_type, sorted(r.external_record_id for r in archived), filters,
            resumed=True, content_statuses=["current", "archived"],
        )
        if verdict is None:
            return None
        excluded, unfound = verdict
        return [r for r in archived if r.external_record_id not in excluded], len(unfound)

    async def _search_ids_in_space(
        self, space_key: str, record_type: RecordType, ids: list[str], filters: dict[str, Any],
        *, content_statuses: list[str] | None = None,
    ) -> set[str] | None:
        """Which of ``ids`` a search of the space finds under ``filters`` (current content only unless
        ``content_statuses`` names others); None if a search failed."""
        datasource = await self._get_fresh_datasource()
        search = datasource.get_pages_v1 if record_type == RecordType.CONFLUENCE_PAGE else datasource.get_blogposts_v1
        found: set[str] = set()
        for start in range(0, len(ids), ID_SEARCH_CHUNK):
            chunk = ids[start:start + ID_SEARCH_CHUNK]
            token: str | None = None
            followed: set[str] = set()
            while True:
                offset, cursor = self._split_pagination_token(token)
                try:
                    response = await search(
                        space_key=space_key, within_ids=chunk, start=offset, cursor=cursor,
                        limit=ID_SEARCH_CHUNK, **filters,
                        **({"content_statuses": content_statuses} if content_statuses else {}),
                    )
                    data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
                except Exception as e:
                    self.logger.warning(f"Could not search space {space_key} for filtered-out content: {e}")
                    note_unread_parts()
                    return None
                found_page = read_page(data, listed_item_id)
                if found_page is None:
                    self.logger.warning(f"Could not search space {space_key} for filtered-out content; nothing removed")
                    note_unread_parts()
                    return None
                results = found_page.results
                found.update(str(item["id"]) for item in results if isinstance(item, dict) and item.get("id"))
                next_url = (data.get("_links") or {}).get("next")
                if not next_url:
                    break
                next_token = self._extract_cursor_from_next_link(next_url)
                if not results or not next_token or next_token in followed:
                    self.logger.warning(f"Can't follow the search of space {space_key}; nothing removed")
                    note_unread_parts()
                    return None
                followed.add(next_token)
                token = next_token
        return found

    async def _list_folder_ids(self, space_key: str) -> set[str] | None:
        """Ids of every folder a search of the space finds; None unless read to the end."""
        ids: set[str] = set()
        token: str | None = None
        followed: set[str] = set()
        while True:
            offset, cursor = self._split_pagination_token(token)
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_folders_v1(space_key=space_key, start=offset, cursor=cursor, limit=250)
            data = response.json() if response and response.status == HttpStatusCode.SUCCESS.value else None
            folder_page = read_page(data, listed_item_id)
            if folder_page is None:
                return None
            results = folder_page.results
            ids.update(str(item["id"]) for item in results if isinstance(item, dict) and item.get("id"))
            next_url = (data.get("_links") or {}).get("next")
            if not next_url:
                return ids
            token = self._extract_cursor_from_next_link(next_url)
            if not results or not token or token in followed:
                return None
            followed.add(token)

    async def _remove_folders_gone(self, space: RecordGroup, synced: Collection[str] = ()) -> None:
        """Delete the space's stored folders Confluence no longer has there (trashed, purged or moved away).

        Only a folder the search no longer finds is looked up, one by one; a lookup that
        fails keeps it. Its pages are detached to the space root, as Confluence does.
        A full sync keeps a folder the filters leave out while pages hang under it, and reads
        its access again unless it is in ``synced`` (the folders this sync just saved).
        """
        try:
            stored = [
                r for r in await self._stored_content(space.external_group_id, RecordType.FILE, with_trash=True)
                if _is_folder(r)
            ]
        except Exception as e:
            self.logger.warning(f"Could not read the stored folders of space {space.short_name}: {e}")
            return
        if not stored:
            return
        listed = await self._list_folder_ids(space.short_name)
        if listed is None:
            note_unread_parts()
        if self.data_entities_processor.full_sync_running(self.connector_id):
            # A failed listing keeps every stored folder. A folder filled in above an in-scope page is
            # not listed when the filters leave it out; unseen, the full sync would unlink it and hide its pages.
            unsynced: dict[str, Record] = {}
            for folder in _held(stored):
                if listed is None or (
                    str(folder.external_record_id) in listed
                    and await self.data_entities_processor.get_records_by_parent(
                        self.connector_id, folder.external_record_id
                    )
                ):
                    self.data_entities_processor.note_kept_records(self.connector_id, [folder.id])
                    if listed is not None and str(folder.external_record_id) not in synced:
                        unsynced[str(folder.external_record_id)] = folder
            # Its pages inherit its access, and no other step of a full sync reads a restriction changed on it.
            if unsynced and not await self._copies_no_source_access() and await self._refresh_access_by_ids(
                space.short_name, RecordType.FILE, list(unsynced), unsynced
            ):
                self._note_problem(
                    f"Space {space.short_name}: couldn't read again the access of some folders kept for their pages"
                )
        if listed is None:
            self._note_problem(
                f"Space {space.short_name}: couldn't check for deleted folders; the next sync tries again", unread=False
            )
            return
        gone: list[Record] = []
        for folder in (f for f in stored if str(f.external_record_id) not in listed):
            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_folder_by_id(id=int(folder.external_record_id))
            except Exception as e:
                self.logger.warning(f"Could not look up folder {folder.external_record_id}: {e}")
                continue
            if response and response.status == HttpStatusCode.NOT_FOUND.value:
                gone.append(folder)
            elif response and response.status == HttpStatusCode.SUCCESS.value:
                data = response.json() or {}
                moved = data.get("spaceId") and str(data["spaceId"]) != str(space.external_group_id)
                if data.get("status") in ("trashed", "deleted") or moved:
                    gone.append(folder)
        if gone:
            self.logger.debug(f"Removing {len(gone)} folders space {space.short_name} no longer has")
            if not await self._delete_content_records(gone):
                self._note_problem(
                    f"Space {space.short_name}: couldn't remove some deleted folders; the next sync tries again",
                    unread=False,
                )

    async def _remove_attachments_gone(self, page_id: str, current_ids: set[str], space_key: str) -> None:
        """Delete a page's stored attachments that its complete attachment list no longer has.

        Removing an attachment leaves the page in place, so nothing else ever removed its record.
        """
        try:
            children = await self.data_entities_processor.get_records_by_parent(
                connector_id=self.connector_id, parent_external_record_id=page_id
            )
        except Exception as e:
            self.logger.warning(f"Could not read the stored attachments of {page_id}: {e}")
            self._note_problem(
                f"Space {space_key}: couldn't check a page for deleted attachments; the next sync tries again",
                unread=False,
            )
            return
        gone = [
            c for c in children
            if c.record_type == RecordType.FILE and not _is_folder(c) and str(c.external_record_id) not in current_ids
        ]
        if not gone:
            return
        self.logger.debug(f"Removing {len(gone)} attachments page {page_id} no longer has")
        if not await self._delete_content_records(gone):
            self._note_problem(
                f"Space {space_key}: couldn't remove some deleted attachments; the next sync tries again", unread=False
            )

    def _saved_as_blocks(self, records: Iterable[Record], *, every_page: bool = False) -> dict[str, RecordType]:
        """The saved ``records`` just stored as blocks (or, with ``every_page``, all their pages and blog posts)."""
        pages: dict[str, RecordType] = {}
        for record in records:
            record_type = self._now_blocks.pop(record.external_record_id, None)
            if record_type is None and every_page and record.record_type in (
                RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST
            ) and record.mime_type == MimeTypes.BLOCKS.value:
                record_type = record.record_type
            if record_type is not None:
                pages[record.external_record_id] = record_type
        return pages

    async def _drop_legacy_comment_records(self, pages: dict[str, RecordType]) -> None:
        """Delete the comment records older versions stored under these pages, now stored as blocks.

        The blocks carry the page's comments, so the separate records would answer twice.
        An HTML page keeps them until it is converted (when it next changes or is re-indexed).
        With comment indexing off the blocks carry no comments, so the records stay.
        """
        comment_types = (RecordType.COMMENT, RecordType.INLINE_COMMENT)
        indexed: dict[RecordType, bool] = {}
        for page_id, record_type in sorted(pages.items()):
            if record_type not in indexed:
                indexed[record_type] = await self._comments_indexed(record_type)
            if not indexed[record_type]:
                continue
            try:
                queue, owned = [page_id], []
                while queue:
                    for child in await self.data_entities_processor.get_records_by_parent(
                        self.connector_id, queue.pop(), visibility=RecordVisibility.ALL
                    ):
                        if child.record_type in comment_types:
                            owned.append(child)
                            queue.append(child.external_record_id)
                for child in owned:
                    await self.data_entities_processor.on_record_deleted(child.id)
                if owned:
                    self.logger.debug(f"Removed {len(owned)} comment records of page {page_id}: its blocks hold them")
            except Exception as e:
                # shortcut: not retried; the page is blocks now, so these stay until the page is deleted.
                self.logger.warning(f"Could not remove the old comment records of page {page_id}: {e}")

    async def _delete_content_records(self, records: list[Record]) -> bool:
        """Delete pages or blog posts with their file attachments and comments; True if every delete succeeded.

        Comments and their replies are records under the page, so they go with it.
        Folders and child pages stay: Confluence moves them up when their parent
        goes, so they are detached to the space root, where browse lists them.
        """
        comment_types = (RecordType.COMMENT, RecordType.INLINE_COMMENT)
        failed = 0
        for record in records:
            try:
                owned: list[Record] = []
                kept: list[Record] = []
                queue = [record]
                while queue:
                    parent = queue.pop()
                    for child in await self.data_entities_processor.get_records_by_parent(
                        self.connector_id, parent.external_record_id, visibility=RecordVisibility.ALL
                    ):
                        if child.record_type in comment_types:
                            owned.append(child)
                            queue.append(child)
                        elif parent is not record:
                            continue
                        elif child.record_type == RecordType.FILE and child.mime_type != MimeTypes.FOLDER.value:
                            owned.append(child)
                        else:
                            kept.append(child)
                # Detach first: a retry after a failed delete finds the page again, not its orphans.
                if kept:
                    await self.data_entities_processor.on_records_detached_from_parent([c.id for c in kept])
                for child in owned:
                    await self.data_entities_processor.on_record_deleted(child.id)
                await self.data_entities_processor.on_record_deleted(record.id)
            except Exception as e:
                failed += 1
                self.logger.warning(f"Could not delete {record.record_type} {record.external_record_id}: {e}")
        if failed:
            self.logger.warning(f"{failed} of {len(records)} records could not be deleted; retrying next sync")
        return not failed

    async def _remove_spaces_out_of_scope(self, spaces: list[RecordGroup]) -> None:
        """Delete the stored spaces this sync no longer lists, with their records and checkpoints.

        A space drops out when the space filter leaves it out, it is deleted or
        archived, or the account lost access; it comes back on a later sync if it
        is listed again, and clearing its checkpoints makes that a full re-read.
        Runs only after a space listing read to the end, and only when the listed
        set differs from the one last cleaned up or a removal is still unfinished.
        A listing with no spaces at all removes nothing: that is the account
        itself failing, not every space leaving. A space whose removal failed part
        way stays pending, so its space and checkpoints go once its records have.
        """
        if not self._space_listing_complete:
            return
        in_scope = sorted({str(s.external_group_id) for s in spaces})
        if not in_scope:
            self.logger.warning("The space listing came back empty; no space is removed")
            return
        key = generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_space_scope", "all")
        cleaned = await self.pages_sync_point.read_sync_point(key) or {}
        pending = {str(p) for p in (cleaned.get("pending") or []) if str(p) not in in_scope}
        if cleaned.get("space_ids") == in_scope and not pending:
            return

        wanted = set(in_scope)
        by_space: dict[str, list[Record]] = defaultdict(list)
        after_key: str | None = None
        try:
            while True:
                page = await self.data_entities_processor.get_records_by_status(
                    self.connector_id, None, limit=RECORD_SCAN_PAGE_SIZE, after_key=after_key,
                    visibility=RecordVisibility.ALL,
                )
                for r in page:
                    if r.external_record_group_id and r.external_record_group_id not in wanted:
                        by_space[r.external_record_group_id].append(r)
                if len(page) < RECORD_SCAN_PAGE_SIZE:
                    break
                after_key = page[-1].id
        except Exception as e:
            self.logger.warning(f"Could not read the stored spaces; no space removed: {e}")
            self._note_problem("Couldn't check for deleted spaces; the next sync tries again", unread=False)
            return

        # A space last seen in scope that has no records is in no record, so it comes from the last scope.
        left_scope = {str(p) for p in (cleaned.get("space_ids") or [])} - wanted
        unfinished: list[str] = []
        for space_id in sorted(set(by_space) | pending | left_scope):
            try:
                removed = await self._remove_space(space_id, by_space.get(space_id, []))
            except Exception as e:
                removed = False
                self.logger.warning(f"Could not finish removing space {space_id}; retrying next sync: {e}")
            if not removed:
                unfinished.append(space_id)
                self._note_problem(
                    f"Couldn't finish removing space {space_id}, which Confluence no longer lists; "
                    "the next sync tries again",
                    unread=False,
                )
        # The store merges fields, so an empty list clears what an earlier run left pending.
        await self.pages_sync_point.update_sync_point(
            key, {"pending": unfinished} if unfinished else {"space_ids": in_scope, "pending": []}
        )

    async def _remove_space(self, space_id: str, records: list[Record]) -> bool:
        """Delete one space's records, clear its checkpoints, then drop the space; True if all of it worked."""
        self.logger.debug(f"Removing space {space_id} and its {len(records)} records: this sync no longer lists it")
        try:
            group = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, space_id)
        except Exception as e:
            self.logger.warning(f"Could not read space {space_id}; not removed: {e}")
            return False
        failed = 0
        for record in records:
            try:
                await self.data_entities_processor.on_record_deleted(record.id)
            except Exception as e:
                failed += 1
                self.logger.warning(f"Could not delete {record.external_record_id}: {e}")
        if failed:
            self.logger.warning(f"{failed} records of space {space_id} could not be deleted; retrying next sync")
            return False
        if group is not None and group.short_name:
            # An empty checkpoint reads as none, so the space is read in full if it is listed again.
            for checkpoint_key in (
                generate_record_sync_point_key(RecordType.FILE.value, "confluence_folders", group.short_name),
                generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_pages", group.short_name),
                generate_record_sync_point_key(RecordType.WEBPAGE.value, "confluence_blogposts", group.short_name),
            ):
                await self.pages_sync_point.update_sync_point(
                    checkpoint_key, {"last_sync_time": "", "full_resume_after": ""}
                )
            for kind in ("confluence_comments", "confluence_attachments"):
                await self.pages_sync_point.update_sync_point(
                    generate_record_sync_point_key(RecordType.WEBPAGE.value, kind, group.short_name), {"checked_at": ""}
                )
            await self.pages_sync_point.update_sync_point(
                generate_record_sync_point_key(RecordType.WEBPAGE.value, "parents", group.short_name), {"differs": ""}
            )
        if group is not None and not await self.data_entities_processor.on_record_group_deleted(
            space_id, self.connector_id
        ):
            self.logger.warning(f"Could not delete space {space_id}; retrying next sync")
            return False
        return True

    def _audit_sync_key(self) -> str:
        return generate_record_sync_point_key(RecordType.WEBPAGE.value, "permissions", "audit_log")

    async def _open_audit_window(self) -> None:
        """Start the audit log window when the sync starts, if none is open yet.

        Without it the first sync opened the window only when it ended, so a restriction
        changed while it ran (after its page was read) was never read again.
        """
        try:
            if not await self.audit_log_sync_point.read_sync_point(self._audit_sync_key()):
                await self.audit_log_sync_point.update_sync_point(
                    self._audit_sync_key(), {"last_sync_time_ms": int(datetime.now(timezone.utc).timestamp() * 1000)}
                )
        except Exception as e:
            # The window then opens when the sync ends, as before.
            self.logger.warning(f"Could not open the audit log window: {e}")

    # Overlap of each audit log read with the last one.
    _AUDIT_OVERLAP_MS = 15 * 60 * 1000

    # Users and groups per operation in one restriction response (Cloud's default and our page size).
    _RESTRICTION_PAGE = 100
    # Runaway backstop: 100 pages is 10,000 users and 10,000 groups on one restriction.
    _RESTRICTION_MAX_PAGES = 100

    def _construct_web_url(self, links: dict[str, Any], base_url: str | None = None) -> str | None:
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
        extracted_base_url = self._wiki_base_from_self_link(links.get("self"))
        if extracted_base_url and extracted_base_url.startswith("https://"):
            return f"{extracted_base_url}{web_path}"

        return None

    def _wiki_base_from_self_link(self, self_link: str | None) -> str | None:
        """The site's wiki URL for a v1 item's self link.

        Through OAuth the self link is the API gateway (api.atlassian.com/ex/confluence/...),
        not the site, so the site URL a listing reported (``_links.base``) is used instead.
        """
        if not self_link or "/wiki/" not in self_link:
            return None
        if urlparse(self_link).hostname == "api.atlassian.com":
            return self._site_wiki_url
        return self_link.split("/wiki/")[0] + "/wiki"

    async def _remember_configured_site(self) -> None:
        """Start from the site URL in the settings until a listing reports it in ``_links.base``."""
        try:
            config = await self.config_service.get_config(f"/services/connectors/{self.connector_id}/config")
            auth = config.get("auth") if isinstance(config, dict) else None
            site = (auth.get("baseUrl") if isinstance(auth, dict) else None) or ""
        except SecretUnavailable:
            raise
        except Exception:
            return
        site = str(site).strip().rstrip("/")
        if site.startswith("http") and not self._site_wiki_url:
            self._site_wiki_url = site if site.endswith("/wiki") else f"{site}/wiki"

    def _remember_site_wiki_url(self, response_data: object) -> None:
        """Keep the site's wiki URL a response reports in ``_links.base``, for links built later."""
        base = ((response_data or {}).get("_links") or {}).get("base") if isinstance(response_data, dict) else None
        if isinstance(base, str) and base.startswith("http") and urlparse(base).hostname != "api.atlassian.com":
            self._site_wiki_url = base.rstrip("/")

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

    def _extract_cursor_from_next_link(self, next_url: str) -> Optional[str]:
        """
        Extract pagination token from _links.next URL query string.

        v2 APIs use ``cursor``; v1 ``/rest/api/content/search`` uses ``start`` (offset).
        Prefer ``cursor`` when present so v2 callers behave unchanged.
        """
        try:
            if not next_url:
                return None

            parsed = urlparse(next_url)
            query_params = parse_qs(parsed.query)

            cursor_values = query_params.get("cursor", [])
            if cursor_values:
                return cursor_values[0]

            start_values = query_params.get("start", [])
            if start_values:
                return start_values[0]

            return None

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to extract cursor from URL '{next_url}': {e}")
            return None

    def _transform_to_space_record_group(
        self,
        space_data: dict[str, Any],
        base_url: str | None = None
    ) -> RecordGroup | None:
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

            # Parse timestamps
            source_created_at = None
            created_at_str = space_data.get("createdAt")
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
                external_group_id=space_id,
                connector_name=Connectors.CONFLUENCE,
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
            log_skipped_part(self.logger, e, f"❌ Failed to transform space: {e}")
            return None

    @staticmethod
    def _page_revision(version_number: object, *, comments_indexed: bool) -> str | None:
        """A page's revision: its Confluence version plus whether its comments are indexed, so turning that setting
        on or off reads as a content change and the page is indexed again."""
        return f"{version_number}:c{int(comments_indexed)}" if version_number else None

    @staticmethod
    def _same_revision(stored: str | None, version_number: object, revision: str | None) -> bool:
        """Whether the stored revision is this one. A revision stored before the comment setting was part of it
        (the bare version) counts as the same while comments are indexed, the setting's default, so an upgrade does
        not index every page again."""
        return bool(stored) and (
            stored == revision or (bool(version_number) and stored == str(version_number) and revision == f"{version_number}:c1")
        )

    def _comments_setting(self, record_type: RecordType) -> bool:
        key = (
            IndexingFilterKey.PAGE_COMMENTS if record_type == RecordType.CONFLUENCE_PAGE
            else IndexingFilterKey.BLOGPOST_COMMENTS
        )
        return self.indexing_filters.is_enabled(key)

    def _transform_to_webpage_record(
        self,
        data: dict[str, Any],
        record_type: RecordType,
        existing_record: Record | None = None,
        *,
        comments_indexed: bool | None = None,
        labels_read_at: int | None = None,
    ) -> WebpageRecord | None:
        """
        Unified transform for page/blogpost data to WebpageRecord.

        Args:
            data: Raw data from Confluence API
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST
            existing_record: Optional existing record to check for updates
            comments_indexed: The comment setting for the revision; None reads the loaded indexing filters
            labels_read_at: When the request that listed ``data`` with its labels was sent (epoch ms); None: its labels
                are not taken, whatever it holds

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

            # Extract parent ID and type - v2 has parentId at top level, v1 uses ancestors
            parent_external_record_id = None
            parent_type_str = None
            parent_id_v2 = data.get("parentId")  # v2 format
            parent_type_v2 = data.get("parentType")  # v2 format includes parentType
            if parent_id_v2:
                parent_external_record_id = str(parent_id_v2)
                parent_type_str = parent_type_v2  # May be None if not provided
            else:
                # v1 format - last ancestor is direct parent
                ancestors = data.get("ancestors", [])
                if ancestors and len(ancestors) > 0:
                    direct_parent = ancestors[-1]
                    parent_external_record_id = direct_parent.get("id")
                    parent_type_str = direct_parent.get("type")  # May be None if not expanded

            # Construct web URL - v1 vs v2 have different link structures
            web_url = None
            links = data.get("_links", {})
            webui = links.get("webui")

            if webui:
                # Try v2 format first (_links.base)
                base_url = links.get("base")
                if base_url:
                    web_url = f"{base_url}{webui}"
                else:
                    # Fall back to v1 format (extract from _links.self)
                    base_url = self._wiki_base_from_self_link(links.get("self"))
                    if base_url:
                        web_url = f"{base_url}{webui}"

            # Set parent_record_type from parent's actual type when available
            # Maps Confluence type string to RecordType enum
            parent_record_type = None
            if parent_external_record_id:
                if parent_type_str == "folder":
                    parent_record_type = RecordType.FILE  # Folders are FILE type
                elif parent_type_str == "page":
                    parent_record_type = RecordType.CONFLUENCE_PAGE
                elif parent_type_str == "blogpost":
                    parent_record_type = RecordType.CONFLUENCE_BLOGPOST
                else:
                    # Fallback: assume parent is same type as current record for backwards compatibility
                    # This handles cases where type is not provided in ancestor data
                    parent_record_type = record_type

            # Determine record ID and version
            is_new = existing_record is None
            record_id = str(uuid.uuid4()) if is_new else existing_record.id
            revision = self._page_revision(
                version_number,
                comments_indexed=self._comments_setting(record_type) if comments_indexed is None else comments_indexed,
            )
            if not is_new and self._same_revision(existing_record.external_revision_id, version_number, revision):
                # Kept as stored: the record processor indexes again on any change of it.
                revision = existing_record.external_revision_id

            # Calculate version based on changes
            record_version = 0
            if not is_new:
                # Check if content changed (version number changed)
                if revision != existing_record.external_revision_id:
                    record_version = existing_record.version + 1
                else:
                    record_version = existing_record.version

            mime_type = (
                existing_record.mime_type
                if not is_new and isinstance(existing_record.mime_type, str) and existing_record.mime_type
                and revision == existing_record.external_revision_id
                else MimeTypes.BLOCKS.value
            )
            if (
                not is_new and isinstance(existing_record.mime_type, str)
                and existing_record.mime_type != MimeTypes.BLOCKS.value and mime_type == MimeTypes.BLOCKS.value
            ):
                self._now_blocks[item_id] = record_type

            labels = None
            if page_labels.PAGE_LABELS_WRITE and labels_read_at is not None:
                read = page_labels.read_page_labels(data)
                labels = read.labels
                if read.asked and labels is None and not is_new:
                    self._labels_unread.add(record_id)
                if labels is not None:
                    self._labels_stamped.add(record_id)

            return WebpageRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=item_title,
                record_type=record_type,
                external_record_id=item_id,
                external_revision_id=revision,
                version=record_version,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.CONFLUENCE,
                connector_id=self.connector_id,
                record_group_type=RecordGroupType.CONFLUENCE_SPACES,
                external_record_group_id=external_record_group_id,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=parent_record_type,
                weburl=web_url,
                # Blocks carry the page's comments. A stored HTML page keeps HTML until its content
                # changes (or it is re-indexed), so what is stored matches what was indexed.
                mime_type=mime_type,
                # The preview has no renderer for blocks; as for Jira, the page opens at its link.
                preview_renderable=False,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                is_dependent_node=False,  # Pages are root nodes
                parent_node_id=None,  # Pages have no parent node
                labels=labels,
                labels_read_at=labels_read_at if labels is not None else None,
                **confluence_people(data),
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to transform {content_type}: {e}")
            return None


    def _transform_to_folder_file_record(
        self,
        data: dict[str, Any],
        existing_record: Optional[Record] = None
    ) -> Optional[FileRecord]:
        """
        Transform Confluence folder to FileRecord entity (isFile=False).
        
        Args:
            data: Raw folder data from Confluence API
            existing_record: Optional existing record to check for updates
        
        Returns:
            FileRecord object (folder) or None if transformation fails
        """
        try:
            folder_id = data.get("id")
            folder_title = data.get("title")

            if not folder_id or not folder_title:
                return None

            # Parse timestamps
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

            # Try v2 format for updated date and version
            version_data = data.get("version", {})
            if isinstance(version_data, dict):
                version_created_at = version_data.get("createdAt")
                if version_created_at:
                    source_updated_at = self._parse_confluence_datetime(version_created_at)
                version_number = version_data.get("number", 0)

            # Fall back to v1 format
            if not source_updated_at:
                history = data.get("history", {})
                last_updated = history.get("lastUpdated", {})
                if isinstance(last_updated, dict):
                    updated_when = last_updated.get("when")
                    if updated_when:
                        source_updated_at = self._parse_confluence_datetime(updated_when)
                    if not version_number:
                        version_number = last_updated.get("number", 0)

            # Extract space ID
            external_record_group_id = None
            space_id_v2 = data.get("spaceId")
            if space_id_v2:
                external_record_group_id = str(space_id_v2)
            else:
                space_data = data.get("space", {})
                space_id = space_data.get("id")
                external_record_group_id = str(space_id) if space_id else None

            if not external_record_group_id:
                self.logger.warning(f"Folder {folder_id} has no space - skipping")
                return None

            # Extract parent ID and type
            parent_external_record_id = None
            parent_type_str = None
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

            # Construct web URL
            web_url = None
            links = data.get("_links", {})
            webui = links.get("webui")

            if webui:
                base_url = links.get("base")
                if base_url:
                    web_url = f"{base_url}{webui}"
                else:
                    base_url = self._wiki_base_from_self_link(links.get("self"))
                    if base_url:
                        web_url = f"{base_url}{webui}"

            # Set parent_record_type from parent's actual type
            parent_record_type = None
            if parent_external_record_id:
                if parent_type_str == "folder":
                    parent_record_type = RecordType.FILE  # Folders are FILE type
                elif parent_type_str == "page":
                    parent_record_type = RecordType.CONFLUENCE_PAGE
                elif parent_type_str == "blogpost":
                    parent_record_type = RecordType.CONFLUENCE_BLOGPOST
                else:
                    # Fallback: assume parent is also a folder
                    parent_record_type = RecordType.FILE

            # Determine record ID and version
            is_new = existing_record is None
            record_id = str(uuid.uuid4()) if is_new else existing_record.id

            # Calculate version based on changes
            record_version = 0
            if not is_new:
                if str(version_number) != existing_record.external_revision_id:
                    record_version = existing_record.version + 1
                else:
                    record_version = existing_record.version

            folder_record = FileRecord(
                id=record_id,
                org_id=self.data_entities_processor.org_id,
                record_name=folder_title,
                record_type=RecordType.FILE,
                external_record_id=folder_id,
                external_revision_id=str(version_number) if version_number else None,
                version=record_version,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.CONFLUENCE,
                connector_id=self.connector_id,
                record_group_type=RecordGroupType.CONFLUENCE_SPACES,
                external_record_group_id=external_record_group_id,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=parent_record_type,
                is_file=False,  # This is a folder, not a file
                extension=None,
                mime_type=MimeTypes.FOLDER.value,
                size_in_bytes=0,
                weburl=web_url,
                path=None,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
            )
            # Manual indexing turns every key off; a folder has no key of its own.
            if not self.indexing_filters.is_enabled(IndexingFilterKey.FOLDERS):
                folder_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            return folder_record

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to transform folder: {e}")
            return None

    def _transform_to_attachment_file_record(
        self,
        attachment_data: dict[str, Any],
        parent_external_record_id: str,
        parent_external_record_group_id: str | None,
        existing_record: Record | None = None,
        parent_node_id: str | None = None,
        attachment_api_base_url: str | None = None,
    ) -> FileRecord | None:
        """
        Transform Confluence attachment to FileRecord entity.
        Supports both v1 and v2 API response formats.

        Args:
            attachment_data: Raw attachment data from v1 (children.attachment.results) or v2 API
            parent_external_record_id: Parent page external_record_id
            parent_external_record_group_id: Space ID from parent page
            existing_record: Optional existing record to check for updates
            parent_node_id: Internal record ID of parent page
            attachment_api_base_url: Root _links.base from v2 paginated attachment responses (not on each item)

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

            # Construct web URL: v2 list responses put base only on the parent _links; per-item has webui + webuiLink
            links = dict(attachment_data.get("_links") or {})
            if not links.get("webui"):
                webui_link = attachment_data.get("webuiLink")
                if webui_link:
                    links["webui"] = webui_link
            effective_base = attachment_api_base_url or links.get("base")
            web_url = self._construct_web_url(links, effective_base)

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
                connector_name=Connectors.CONFLUENCE,
                connector_id=self.connector_id,
                mime_type=mime_type,
                parent_external_record_id=parent_external_record_id,
                parent_record_type=RecordType.WEBPAGE,
                external_record_group_id=parent_external_record_group_id,
                record_group_type=RecordGroupType.CONFLUENCE_SPACES,
                weburl=web_url,
                is_file=True,
                size_in_bytes=file_size,
                extension=extension,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                is_dependent_node=True,  # Attachments are dependent nodes
                parent_node_id=parent_node_id,  # Internal record ID of parent page
                **confluence_people(attachment_data),
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to transform attachment: {e}")
            return None

    def _content_reader(self) -> ContentMetadata:
        """The sync's source metadata reads, made on first use."""
        reader = getattr(self, "_content_metadata", None)
        if reader is None:
            reader = source_metadata().confluence_metadata(self.logger)
            self._content_metadata = reader
        return reader

    @staticmethod
    def _links_may_be_unread(item: dict[str, Any], existing: Record | None) -> bool:
        """Whether a listed item's links may be read on this sync, from the listing alone: it decides only which bodies
        a listing page reads together. ``_reads_page_links`` decides, on the transformed record."""
        if existing is None or existing.link_refs_digest is None:
            return True
        version = item.get("version")
        number = version.get("number") if isinstance(version, dict) else None
        number = number or ((item.get("history") or {}).get("lastUpdated") or {}).get("number")
        stored = existing.external_revision_id
        return (
            not number or not stored or stored.endswith(LINKS_UNREAD_SUFFIX) or stored.split(":", 1)[0] != str(number)
        )

    @staticmethod
    def _reads_page_links(record: Record, existing: Record | None) -> bool:
        """A page's links are read when its body may name something it did not before: a new page, a new revision, or
        one whose links were never read (synced before pages held links). Otherwise they stay as stored. A revision
        saved while its links could not be read is marked (``_set_page_links``), so it never equals the revision a
        later read gives, and that read reads the links again."""
        return (
            existing is None
            or existing.link_refs_digest is None
            or record.external_revision_id != existing.external_revision_id
        )

    @staticmethod
    def _links_stored(record: Record) -> bool:
        """Whether a stored page's links were read and saved, so an unchanged revision needs no re-read. A placeholder
        holds no links and never gets a reference digest (``prepare_record_links`` writes it none): without this, every
        re-index of an unchanged placeholder would read it in full and write it again."""
        return record.link_refs_digest is not None or record.is_placeholder

    @staticmethod
    def _set_page_links(record: Record, links: list[RelatedExternalRecord] | None, existing: Record | None) -> None:
        """Set the links read from a page's body; None (unread) keeps the stored ones.

        Unread links on a new revision of a page that holds links are marked as owed: the stored links are the old
        revision's, and without the mark the next read would find its revision stored and take them as read. The
        marked revision differs from the page's own, so that read, by a sync listing it or a re-index, reads it in
        full again. A new page or one whose links were never read is not marked: it holds no links
        (``link_refs_digest`` stays None), so its next read reads them anyway, and a mark would make an unchanged page
        read as changed and be indexed again."""
        record.related_external_records = links
        revision = record.external_revision_id
        if (
            links is None and revision and not revision.endswith(LINKS_UNREAD_SUFFIX)
            and existing is not None and existing.link_refs_digest is not None
            and revision != existing.external_revision_id
        ):
            record.external_revision_id = revision + LINKS_UNREAD_SUFFIX

    async def _listed_body(
        self, datasource: ConfluenceDataSource, content_type: str, item_id: str, listed_bodies: ListedBodies,
    ) -> Any:  # noqa: ANN401 - the ADF value as the API returns it
        """The ADF body of a listed page or blog post: from the listing page's batch read, else read on its own.
        Raises when it cannot be read."""
        found, adf_value = await listed_bodies.body_of(datasource, content_type, item_id, self.logger)
        if found:
            return adf_value
        if content_type == "page":
            response = await datasource.get_page_content_v2(
                page_id=item_id, body_format="atlas_doc_format", status=PAGE_READ_STATUSES,
            )
        else:
            response = await datasource.get_blogpost_content_v2(
                blogpost_id=item_id, body_format="atlas_doc_format", status=BLOGPOST_READ_STATUSES,
            )
        if not response or response.status != HttpStatusCode.SUCCESS.value:
            raise Exception(f"Failed to fetch ADF content: status={response.status if response else 'None'}")
        adf_value = _adf_value_of(response.json())
        # Kept for the page's other reads in this listing (its links and its inline images); a failed read is not.
        if adf_value is not None:
            listed_bodies.bodies[str(item_id)] = adf_value
        return adf_value

    async def _page_links(
        self, datasource: ConfluenceDataSource, content_type: str, item_id: str, listed_bodies: ListedBodies,
    ) -> list[RelatedExternalRecord] | None:
        """The records a page's body names, or None when they were not read: a failed read, an answer without the
        document-format value, or one that cannot be parsed. None keeps the stored links rather than replacing them
        with none, and the page's links stay owed. A valid document naming nothing gives an empty list."""
        try:
            adf_value = await self._listed_body(datasource, content_type, item_id, listed_bodies)
        except Exception as e:
            self.logger.warning(
                "confluence.page_links.unread", extra={"content_type": content_type, "external_record_id": item_id, "error_class": type(e).__name__},
            )
            return None
        if adf_value is None:
            self.logger.warning(
                "confluence.page_links.unread", extra={"content_type": content_type, "external_record_id": item_id, "error_class": "NoDocumentValue"},
            )
            return None
        return page_mentions(adf_value)

    async def _process_webpage_with_update(
        self,
        data: dict[str, Any],
        record_type: RecordType,
        existing_record: Record | None,
        permissions: list[Permission],
        *,
        labels_read_at: int | None = None,
    ) -> RecordUpdate:
        """Process webpage with change detection.

        Args:
            data: Raw data from Confluence API
            record_type: RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST, or RecordType.CONFLUENCE_FOLDER
            existing_record: Existing record from database (if any)
            permissions: Permissions for the record

        Returns:
            RecordUpdate object with change tracking
        """
        # Transform with existing record context
        webpage_record = self._transform_to_webpage_record(
            data, record_type, existing_record, labels_read_at=labels_read_at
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
            # Handle both dict and direct number access
            version_data = data.get("version", {})
            if isinstance(version_data, dict):
                current_version = version_data.get("number")
            else:
                current_version = version_data
            
            if str(current_version) != existing_record.external_revision_id:
                content_changed = True

            # Check if parent changed (moved between pages/folders)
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

    async def _reconcile_inactive_app_users(self) -> None:
        """After the group sync: withdraw the stored users now inactive, from a full group read only."""
        if not self._group_read_complete:
            self.logger.warning(
                "Not every group member list was read: account statuses stay as last read in full"
            )
            return
        await self._withdraw_inactive_app_users()

    async def _withdraw_users_gone_from_source(self, listed_account_ids: set[str]) -> None:
        """Take the connector away from stored users a complete user list no longer has.

        A user removed from the site, or without Confluence access any more, is not
        deactivated, so the inactive check never sees them; their grants would stay.
        When more than half the stored users are missing the list is not trusted.
        """
        try:
            stored = await self.data_entities_processor.get_all_app_users(self.connector_id)
        except Exception as e:
            self.logger.warning(f"Could not read the stored users; none withdrawn: {e}")
            return
        gone = [u for u in stored if u.source_user_id and u.source_user_id not in listed_account_ids]
        if not gone:
            return
        if len(gone) * 2 > len(stored):
            self._note_problem(
                f"{len(gone)} of {len(stored)} stored users were missing from Confluence's user list; "
                "none was removed, because that many looks like a misread",
                unread=False,
                persistent=True,
            )
            return
        self.logger.info(f"Withdrawing {len(gone)} users Confluence no longer lists")
        await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone)

    async def _withdraw_inactive_app_users(self) -> None:
        """Take the connector away from stored users whose account a group listing reported
        inactive, unless another account with their email is an active member."""
        if not self._inactive_account_ids:
            return
        gone = [
            u for u in await self.data_entities_processor.get_all_app_users(self.connector_id)
            if u.source_user_id in self._inactive_account_ids
            and (u.email or "").lower() not in self._active_member_emails
        ]
        if gone:
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone)

    def _transform_to_app_user(self, user_data: dict[str, Any]) -> AppUser | None:
        """
        Transform Confluence user data to AppUser entity.

        Args:
            user_data: Raw user data from Confluence API

        Returns:
            AppUser object or None if transformation fails
        """
        try:
            account_id = user_data.get("accountId")
            email = user_data.get("email", "").strip()

            if not account_id or not email:
                return None

            # Parse lastModified timestamp
            source_updated_at = None
            last_modified = user_data.get("lastModified")
            if last_modified:
                source_updated_at = self._parse_confluence_datetime(last_modified)

            return AppUser(
                app_name=Connectors.CONFLUENCE,
                connector_id=self.connector_id,
                source_user_id=account_id,
                org_id=self.data_entities_processor.org_id,
                email=email,
                full_name=user_data.get("displayName"),
                is_active=False,
                source_updated_at=source_updated_at,
                # Guests and external collaborators see only what they are given; not org members.
                is_guest=bool(user_data.get("isGuest") or user_data.get("isExternalCollaborator")),
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to transform user: {e}")
            return None

    def _parse_confluence_datetime(self, datetime_str: str) -> int | None:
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
        # Confluence uses OAuth, signed URLs are not applicable
        return ""

    async def stream_record(self, record: Record) -> StreamingResponse:
        """Stream a record; see ``_stream_record``."""
        # shortcut: covers building the response; a file still downloading after it is returned is not covered.
        self._in_use += 1
        try:
            return await self._stream_record(record)
        finally:
            await self._release()

    async def _stream_record(self, record: Record) -> StreamingResponse:
        """
        Stream record content (page BlocksContainer or attachment file) from Confluence.

        For pages/blogposts (WebpageRecord): Fetches ADF content and converts to BlocksContainer with embedded comments
        For attachments (FileRecord): Downloads file from attachment download URL

        Args:
            record: The record to stream (page, blogpost, or attachment)

        Returns:
            StreamingResponse: Streaming response with BlocksContainer JSON or file content
        """
        if record.is_placeholder:
            raise not_downloadable(
                f"Cannot stream placeholder record {record.external_record_id}: "
                "it is a stub for an out-of-scope ancestor and has no content",
                connector=self.display_name,
            )
        try:
            self.logger.debug(f"📥 Streaming record: {record.record_name} ({record.external_record_id})")

            if record.record_type in [RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST]:
                # Check if this is a legacy record with HTML mime type
                if record.mime_type == MimeTypes.HTML.value:
                    # Fetch styled_view HTML with inlined images and title
                    html_content = await self._fetch_page_content(record.external_record_id, record.record_type)
                    
                    return StreamingResponse(
                        iter([html_content.encode('utf-8')]),
                        media_type=MimeTypes.HTML.value,
                        headers={"Content-Disposition": f'inline; filename="{record.external_record_id}.html"'}
                    )
                
                # Page or blogpost - fetch ADF content and convert to BlocksContainer
                page_data = await self._fetch_page_data_with_adf(record.external_record_id, record.record_type)

                # Process attachments for children_records
                # Fetch attachments directly from v2 API (since page content API doesn't include them)
                attachments_data = []
                attachments_api_base_url: str | None = None
                try:
                    datasource = await self._get_fresh_datasource()
                    attachments_data, attachments_api_base_url, _, _ = await self._list_current_attachments_v2(
                        datasource,
                        record.external_record_id,
                        "page" if record.record_type == RecordType.CONFLUENCE_PAGE else "blogpost",
                    )
                    self.logger.debug(f"Fetched {len(attachments_data)} attachment(s) for streaming")
                except AtlassianQuotaExhausted:
                    raise
                except Exception as e:
                    self.logger.warning(f"Failed to fetch attachments for streaming: {e}", exc_info=True)
                    attachments_data = []

                indexed_attachment_ids: set[str] = set()
                attachment_children_map = await self._process_page_attachments_for_children(
                    attachments_data,
                    record.external_record_id,
                    record.id,
                    record.external_record_group_id,
                    record.weburl,
                    attachment_api_base_url=attachments_api_base_url,
                    indexed_out=indexed_attachment_ids,
                )

                # Build MIME types map from attachments_data
                attachment_mime_types: dict[str, str] = {}
                for attachment in attachments_data:
                    attachment_id = attachment.get("id")
                    if attachment_id:
                        # Try different locations for mediaType (v2 API structure)
                        media_type = attachment.get("mediaType") or attachment.get("metadata", {}).get("mediaType")
                        if media_type:
                            attachment_mime_types[str(attachment_id)] = media_type

                # Parse to BlocksContainer
                commenters: list[CommentersRead] = []
                blocks_container = await self._parse_confluence_page_to_blocks(
                    page_data=page_data,
                    page_id=record.external_record_id,
                    page_title=record.record_name,
                    weburl=record.weburl,
                    attachment_children_map=attachment_children_map,
                    attachment_mime_types=attachment_mime_types,
                    attachments_data=attachments_data,
                    record_type=record.record_type,
                    linked_ids=frozenset(indexed_attachment_ids),
                    commenters_out=commenters,
                )
                await self._store_streamed_commenters(record, commenters)

                # Serialize and stream
                blocks_json = blocks_container.model_dump_json(indent=2)

                return StreamingResponse(
                    iter([blocks_json.encode('utf-8')]),
                    media_type=MimeTypes.BLOCKS.value,
                    headers={"Content-Disposition": f'inline; filename="{record.external_record_id}.json"'}
                )

            elif record.record_type == RecordType.FILE:
                filename = record.record_name or f"{record.external_record_id}"
                return create_stream_record_response(
                    self._fetch_attachment_content(record),
                    filename=filename,
                    mime_type=record.mime_type,
                    fallback_filename=f"record_{record.id}"
                )

            elif record.record_type in [RecordType.COMMENT, RecordType.INLINE_COMMENT]:
                # Comment record - fetch comment content
                comment_data = await self._fetch_comment_data(record)
                if not comment_data:
                    raise not_found_at_source(self.display_name)

                # Extract comment content
                body = comment_data.get("body", {})
                storage_content = body.get("storage", {})
                comment_html = storage_content.get("value", "")
                
                # Return as HTML streaming response
                return StreamingResponse(
                    iter([comment_html.encode('utf-8')]),
                    media_type=MimeTypes.HTML.value,
                    headers={"Content-Disposition": f'inline; filename="{record.external_record_id}.html"'}
                )

            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported record type for streaming: {record.record_type}"
                )

        except HTTPException:
            raise  # Re-raise HTTP exceptions as-is
        except AtlassianQuotaExhausted as e:
            raise self._quota_http_error(e) from e
        except Exception as e:
            self.logger.error(f"❌ Failed to stream record: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    @staticmethod
    def _quota_http_error(error: AtlassianQuotaExhausted) -> HTTPException:
        """A 429 with Retry-After, so indexing defers the record instead of failing it.

        The quota is the connector's own, so the wait holds for all its records.
        """
        return mark_connector_paused(HTTPException(
            status_code=HttpStatusCode.TOO_MANY_REQUESTS.value,
            detail=f"Confluence can't be read right now: {error}. Try again after that.",
            headers={"Retry-After": str(max(1, int(error.reset_at - time.time())))},
        ))

    async def _fetch_page_content(self, page_id: str, record_type: RecordType) -> str:
        """
        Fetch page or blogpost styled_view HTML from Confluence using v2 API.

        Resolves URLs, inlines same-origin images as base64, and injects the title as H1.

        Args:
            page_id: The page or blogpost ID
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST

        Returns:
            str: Processed HTML content of the page/blogpost

        Raises:
            HTTPException: If content not found or fetch fails
        """
        try:
            self.logger.debug(f"Fetching content for {page_id} (type: {record_type})")

            datasource = await self._get_fresh_datasource()

            if record_type == RecordType.CONFLUENCE_PAGE:
                response = await datasource.get_page_content_v2(
                    status=PAGE_READ_STATUSES,
                    page_id=page_id,
                    body_format="styled_view"
                )
            elif record_type == RecordType.CONFLUENCE_BLOGPOST:
                response = await datasource.get_blogpost_content_v2(
                    status=BLOGPOST_READ_STATUSES,
                    blogpost_id=page_id,
                    body_format="styled_view"
                )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported record type: {record_type}"
                )

            if not response:
                raise not_found_at_source(self.display_name)

            if response.status != HttpStatusCode.SUCCESS.value:
                raise map_source_status(response.status, connector=self.display_name)

            response_data = response.json()

            body = response_data.get("body", {})
            styled_view = body.get("styled_view", {})
            html_content = str(styled_view.get("value") or "")

            if not html_content:
                self.logger.warning(f"Content {page_id} has no body")
                html_content = "<p>No content available</p>"

            _download = self._create_cloud_html_image_downloader(
                datasource, page_id, record_type
            )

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
        except AtlassianQuotaExhausted as e:
            # Not a failure: the quota resets, and every record of the connector waits for it.
            raise self._quota_http_error(e) from e
        except Exception as e:
            self.logger.error(f"Failed to fetch content: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    @staticmethod
    def _rest_attachment_id_from_linked_resource(linked_resource_id: str) -> str:
        """Convert styled_view data-linked-resource-id to v1/v2 attachment id."""
        value = str(linked_resource_id).strip()
        if not value:
            return ""
        if value.lower().startswith("att"):
            return value
        return f"att{value}"

    @staticmethod
    def _one_page_of(results: list[dict[str, Any]], base_url: str | None) -> Callable[..., Awaitable[Any]]:
        """A list already read in full, answered as the only page of a v2 list, so the v2 reader parses it like any page."""

        class _Page:
            status = HttpStatusCode.SUCCESS.value

            @staticmethod
            def json() -> dict[str, Any]:
                return {"results": results, "_links": {"base": base_url}}

        async def list_page(**_: object) -> _Page:
            return _Page()

        return list_page

    @staticmethod
    def _listed_attachments_as_v2(
        listed: list[dict[str, Any]], content_id: str, content_type: str,
    ) -> list[dict[str, Any]] | None:
        """A listing's inline (v1) attachments in the shape the v2 attachment list gives the same ones, so the records
        built from them are the same; None when one lacks a field that shape needs (the v2 list is read instead).

        Only for a list read in full: the caller checks that.
        """
        parent_key = "pageId" if content_type == "page" else "blogPostId"
        out: list[dict[str, Any]] = []
        for att in listed:
            if not isinstance(att, dict) or not att.get("id") or not att.get("title"):
                return None
            if att.get("status", "current") != "current":
                return None
            extensions = att.get("extensions") if isinstance(att.get("extensions"), dict) else {}
            version = att.get("version") if isinstance(att.get("version"), dict) else {}
            history = att.get("history") if isinstance(att.get("history"), dict) else {}
            links = att.get("_links") if isinstance(att.get("_links"), dict) else {}
            media_type = extensions.get("mediaType") or (att.get("metadata") or {}).get("mediaType")
            by = version.get("by") if isinstance(version.get("by"), dict) else {}
            # An image is matched to the body by its file id; without one, or without what the record is built from, read v2.
            if (
                not media_type or not isinstance(version.get("number"), int) or not version.get("when")
                or not history.get("createdDate") or not links.get("webui") or not isinstance(extensions.get("fileSize"), int)
                or (str(media_type).startswith("image/") and not extensions.get("fileId"))
            ):
                return None
            converted: dict[str, Any] = {
                "id": att["id"],
                "status": "current",
                "title": att["title"],
                "createdAt": history["createdDate"],
                parent_key: str(content_id),
                "mediaType": media_type,
                "mediaTypeDescription": extensions.get("mediaTypeDescription"),
                "comment": extensions.get("comment", ""),
                "fileId": extensions.get("fileId"),
                "fileSize": extensions.get("fileSize"),
                "webuiLink": links["webui"],
                "downloadLink": links.get("download"),
                "version": {
                    "number": version["number"],
                    "message": version.get("message", ""),
                    "minorEdit": bool(version.get("minorEdit", False)),
                    "authorId": by.get("accountId"),
                    "createdAt": version["when"],
                },
                "_links": {k: links[k] for k in ("download", "webui") if links.get(k)},
            }
            out.append({k: v for k, v in converted.items() if v is not None})
        return out

    async def _list_current_attachments_v2(
        self,
        datasource: ConfluenceDataSource,
        content_id: str,
        content_type: str,
        limit: int = 100,
        listed: list[dict[str, Any]] | None = None,
        listed_base_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None, bool, bool]:
        """Every current attachment of a page or blog post, following the v2 cursor. ``listed``, a list already read
        in full in the v2 shape, is read as the list's only page (``listed_base_url`` its base URL): nothing is fetched.

        Returns the attachments, the listing's base URL, whether the list was cut short (so the caller keeps its
        checkpoint), and whether it was read to its end. It is cut short when a later page fails, when the first page
        fails for a temporary reason (the caller's fallback may then be partial), or when a next link can't be
        followed. Only a list read to its end is the page's inventory, an empty one included.
        """
        list_attachments = self._one_page_of(listed, listed_base_url) if listed is not None else (
            datasource.get_page_attachments if content_type == "page" else datasource.get_blogpost_attachments
        )
        attachments: list[dict[str, Any]] = []
        base_url: str | None = None
        cursor: str | None = None
        visited_cursors: set[str] = set()
        while True:
            kwargs: dict[str, Any] = {"id": int(content_id), "status": ["current"], "limit": limit}
            if cursor:
                kwargs["cursor"] = cursor
            try:
                response = await list_attachments(**kwargs)
            except AtlassianQuotaExhausted:
                raise
            except Exception as e:
                self.logger.warning(f"Could not list attachments of {content_type} {content_id}: {e}")
                response = None
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                temporary = not response or is_retryable_status(response.status)
                if attachments or temporary:
                    self.logger.warning(
                        f"Listed only {len(attachments)} attachments of {content_type} {content_id} before the "
                        "listing failed; the rest are read again next sync"
                    )
                return attachments, base_url, bool(attachments) or temporary, False
            attachment_page = read_page(response.json(), listed_item_id)
            if attachment_page is None:
                self.logger.warning(
                    f"A page of the attachments of {content_type} {content_id} was not read in full; "
                    "the rest are read again next sync"
                )
                return attachments, base_url, True, False
            attachments.extend(attachment_page.results)
            links = attachment_page.links
            base_url = base_url or links.get("base")
            if not links.get("next"):
                return attachments, base_url, False, True
            next_cursor = self._extract_cursor_from_next_link(links["next"])
            if not next_cursor or next_cursor == cursor or next_cursor in visited_cursors:
                self.logger.warning(
                    f"Can't follow the next link of the attachment list of {content_type} {content_id} "
                    f"after {len(attachments)} attachments; the rest are read again next sync"
                )
                return attachments, base_url, True, False
            visited_cursors.add(next_cursor)
            cursor = next_cursor

    async def _fetch_page_attachments_list(
        self,
        page_id: str,
        record_type: RecordType,
        *,
        datasource: ConfluenceDataSource | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch every current attachment of one page/blogpost (``limit`` is the page size)."""
        try:
            ds = datasource or await self._get_fresh_datasource()
            content_type = "blogpost" if record_type == RecordType.CONFLUENCE_BLOGPOST else "page"
            attachments, _, _, _ = await self._list_current_attachments_v2(ds, str(page_id), content_type, limit=limit)
            return attachments
        except Exception as e:
            self.logger.debug(f"Failed to list attachments for page {page_id}: {e}")
        return []

    def _find_attachment_in_list(
        self,
        attachments: list[dict[str, Any]],
        *,
        file_id: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any] | None:
        if file_id:
            for attachment in attachments:
                if attachment.get("fileId") == file_id:
                    return attachment

        if filename:
            name = str(filename).strip()
            if not name:
                return None
            name_lower = name.lower()
            for attachment in attachments:
                title = attachment.get("title")
                if title and str(title).strip() == name:
                    return attachment
            for attachment in attachments:
                title = attachment.get("title")
                if title and str(title).lower().strip() == name_lower:
                    return attachment
        return None

    async def _get_attachment_metadata_by_id(
        self,
        datasource: ConfluenceDataSource,
        attachment_id: str,
        meta_cache: dict[str, dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        if attachment_id in meta_cache:
            return meta_cache[attachment_id]

        try:
            response = await datasource.get_attachment_by_id(id=attachment_id)
            if response and response.status == HttpStatusCode.SUCCESS.value:
                meta = response.json()
                meta_cache[attachment_id] = meta
                return meta
            meta_cache[attachment_id] = None
        except AtlassianQuotaExhausted:
            raise
        except Exception as e:
            self.logger.debug(f"Attachment metadata lookup failed for {attachment_id}: {e}")
            meta_cache[attachment_id] = None
        return None

    def _create_cloud_html_image_downloader(
        self,
        datasource: ConfluenceDataSource,
        page_id: str,
        record_type: RecordType,
    ) -> Callable[[str, HtmlImageContext], Awaitable[tuple[bytes, str] | None]]:
        """Build per-image download callback scoped to the current page only."""
        captured_record_type = record_type
        page_meta_cache: dict[str, dict[str, Any] | None] = {}
        page_attachments: list[dict[str, Any]] | None = None

        async def _ensure_page_attachments() -> list[dict[str, Any]]:
            nonlocal page_attachments
            if page_attachments is None:
                page_attachments = await self._fetch_page_attachments_list(
                    page_id,
                    captured_record_type,
                    datasource=datasource,
                )
            return page_attachments

        async def _resolve_attachment_for_html_image(
            image_context: HtmlImageContext,
            url_filename: str | None,
        ) -> dict[str, Any] | None:
            linked_type = (image_context.linked_resource_type or "").lower()
            if linked_type == "attachment" and image_context.linked_resource_id:
                att_id = self._rest_attachment_id_from_linked_resource(
                    image_context.linked_resource_id
                )
                if att_id:
                    meta = await self._get_attachment_metadata_by_id(
                        datasource, att_id, page_meta_cache
                    )
                    if meta:
                        return meta

            if image_context.media_id:
                attachments = await _ensure_page_attachments()
                match = self._find_attachment_in_list(
                    attachments, file_id=image_context.media_id
                )
                if match:
                    att_id = match.get("id")
                    if att_id:
                        page_meta_cache[str(att_id)] = match
                    return match

            seen: set[str] = set()
            for candidate in (
                image_context.default_alias,
                image_context.alt_text,
                url_filename,
            ):
                if not candidate or not str(candidate).strip():
                    continue
                key = str(candidate).lower().strip()
                if key in seen:
                    continue
                seen.add(key)

                attachments = await _ensure_page_attachments()
                match = self._find_attachment_in_list(
                    attachments, filename=str(candidate).strip()
                )
                if match:
                    att_id = match.get("id")
                    if att_id:
                        page_meta_cache[str(att_id)] = match
                    return match
            return None

        async def _download(
            url: str,
            image_context: HtmlImageContext,
        ) -> tuple[bytes, str] | None:
            if not is_cloud_attachment_download_url(url):
                return None

            url_filename = extract_attachment_filename_from_download_url(url)
            attachment = await _resolve_attachment_for_html_image(
                image_context,
                url_filename,
            )
            if not attachment:
                return None

            mime_type = attachment.get("mediaType") or ""
            if not mime_type.startswith("image/"):
                return None

            attachment_id = attachment.get("id")
            if not attachment_id:
                return None
            if str(attachment_id) in images_not_inlined(await _ensure_page_attachments()):
                return None

            try:
                content = bytearray()
                async for chunk in datasource.download_attachment(
                    parent_page_id=page_id,
                    attachment_id=str(attachment_id),
                ):
                    content.extend(chunk)
                    if len(content) > MAX_INLINE_IMAGE_BYTES:
                        # Inlined as base64 in the page: a huge image would sit in memory several times over.
                        self.logger.debug(f"Image {attachment_id} is over {MAX_INLINE_IMAGE_BYTES} bytes; left out of the page body")
                        return None
                content_bytes = bytes(content)
                if not content_bytes:
                    return None
                return content_bytes, mime_type
            except AtlassianQuotaExhausted:
                raise
            except Exception as e:
                self.logger.debug(
                    f"REST attachment download failed for {attachment_id} on page {page_id}: {e}"
                )
                return None

        return _download

    def _resolve_confluence_attachment_id(
        self,
        media_info: dict[str, Any],
        attachments: list[dict[str, Any]] | None = None
    ) -> str | None:
        """
        Resolve Confluence attachment ID from ADF media node.

        ADF media nodes have attrs.id which is a Media Platform UUID.
        Attachment objects have:
        - id: Confluence attachment ID (e.g., "att195952659")
        - fileId: Media Platform UUID that matches attrs.id from ADF

        Args:
            media_info: Media node info from extract_media_from_adf
            attachments: Optional list of attachment objects to match against

        Returns:
            Confluence attachment ID (e.g., "att195952659") or None
        """
        media_id = media_info.get("id")  # Media Platform UUID from ADF
        filename = media_info.get("filename") or media_info.get("alt")

        if media_id and attachments:
            for att in attachments:
                att_file_id = att.get("fileId")
                if att_file_id == media_id:
                    return att.get("id")

        if filename and attachments:
            for att in attachments:
                if att.get("title", "") == filename:
                    return att.get("id")

            filename_lower = filename.lower().strip()
            for att in attachments:
                if att.get("title", "").lower().strip() == filename_lower:
                    return att.get("id")

        return None

    @staticmethod
    def _name_linked_media(adf: object, attachments: list[dict[str, Any]], kept_as_records: frozenset[str]) -> None:
        """Give a linked (not inlined) image that the body shows without a name its attachment's title.

        It is left out of the blocks, so its text reference is all the body keeps of it; a media node
        with neither ``alt`` nor ``__fileName`` would otherwise leave nothing where it is shown.
        """
        if not kept_as_records or not isinstance(adf, dict):
            return
        titles = {
            att.get("fileId"): att.get("title") for att in attachments
            if att.get("fileId") and str(att.get("id")) in kept_as_records and att.get("title")
        }
        stack: list[Any] = [adf]
        while stack:
            node = stack.pop()
            if not isinstance(node, dict):
                continue
            attrs = node.get("attrs")
            # The same name test the parser's text reference uses, so a blank alt counts as none.
            if (
                node.get("type") == "media" and isinstance(attrs, dict)
                and not media_reference(attrs) and attrs.get("id") in titles
            ):
                attrs["alt"] = titles[attrs["id"]]
            stack.extend(node.get("content") or [])

    def _create_confluence_media_fetcher(
        self,
        page_id: str,
        content_type: str = "page",
        attachments_data: list[dict[str, Any]] | None = None,
        kept_as_records: frozenset[str] = frozenset(),
    ) -> Callable[[str, str], Awaitable[str | None]]:
        """
        Create a media fetcher callback bound to a specific Confluence page.

        Attachment metadata is loaded at most once per page and discarded when
        streaming for that page completes. An image whose attachment is in
        ``kept_as_records`` already has its own file record, which is indexed on its
        own and linked to the page, so it is not inlined again (the parser keeps a
        text reference where it is shown).
        """
        captured_page_id = page_id
        captured_content_type = content_type
        page_attachments: list[dict[str, Any]] | None = (
            list(attachments_data) if attachments_data else None
        )

        async def fetcher(media_id: str, alt_text: str) -> str | None:
            nonlocal page_attachments
            record_type = (
                RecordType.CONFLUENCE_BLOGPOST
                if captured_content_type == "blogpost"
                else RecordType.CONFLUENCE_PAGE
            )
            if page_attachments is None:
                page_attachments = await self._fetch_page_attachments_list(
                    captured_page_id,
                    record_type,
                )
            if kept_as_records:
                attachment_id = self._resolve_confluence_attachment_id(
                    {"id": media_id, "filename": alt_text, "alt": alt_text}, page_attachments
                )
                if attachment_id and str(attachment_id) in kept_as_records:
                    return None
            return await self._fetch_confluence_media_as_base64(
                captured_page_id,
                media_id,
                alt_text,
                captured_content_type,
                attachments=page_attachments,
            )

        return fetcher

    async def _fetch_confluence_media_as_base64(
        self,
        page_id: str,
        media_id: str,
        media_alt: str,
        content_type: str = "page",
        attachments: list[dict[str, Any]] | None = None,
    ) -> str | None:
        """
        Fetch Confluence attachment content and return as base64 data URI.

        Args:
            page_id: The page ID containing the attachment
            media_id: The media ID from ADF (UUID token)
            media_alt: The alt text/filename for matching
            content_type: "page" or "blogpost" to determine which API to use
            attachments: Current-page attachment metadata (loaded once per page)

        Returns:
            Base64 data URI string or None
        """
        try:
            datasource = await self._get_fresh_datasource()
            record_type = (
                RecordType.CONFLUENCE_BLOGPOST
                if content_type == "blogpost"
                else RecordType.CONFLUENCE_PAGE
            )
            page_attachments = attachments
            if page_attachments is None:
                page_attachments = await self._fetch_page_attachments_list(
                    page_id, record_type, datasource=datasource
                )

            attachment_id = self._resolve_confluence_attachment_id(
                {
                    "id": media_id,
                    "filename": media_alt,
                    "alt": media_alt,
                },
                page_attachments,
            )
            if not attachment_id:
                self.logger.debug(
                    f"No attachment found matching media id '{media_id}' / '{media_alt}' on page {page_id}"
                )
                return None

            target_attachment = next(
                (att for att in page_attachments if att.get("id") == attachment_id),
                None,
            )
            if not target_attachment:
                self.logger.debug(
                    f"Attachment metadata missing for {attachment_id} on page {page_id}"
                )
                return None

            mime_type = target_attachment.get("mediaType") or "image/png"

            if not mime_type.startswith("image/"):
                self.logger.debug(f"Skipping non-image media type: {mime_type} for {media_alt}")
                return None
            if str(attachment_id) in images_not_inlined(page_attachments):
                self.logger.debug(f"Image {attachment_id} is left out of the page body; it stays an attachment")
                return None

            content = bytearray()
            async for chunk in datasource.download_attachment(
                parent_page_id=page_id,
                attachment_id=str(attachment_id),
            ):
                content.extend(chunk)
                if len(content) > MAX_INLINE_IMAGE_BYTES:
                    # Inlined as base64 in the page: a huge image would sit in memory several times over.
                    self.logger.debug(f"Image {attachment_id} is over {MAX_INLINE_IMAGE_BYTES} bytes; left out of the page body")
                    return None
            content_bytes = bytes(content)

            if not content_bytes:
                return None

            base64_data = base64.b64encode(content_bytes).decode("utf-8")
            return f"data:{mime_type};base64,{base64_data}"

        except AtlassianQuotaExhausted:
            raise
        except Exception as e:
            self.logger.warning(
                f"Error fetching media (id='{media_id}', alt='{media_alt}') for page {page_id}: {e}"
            )
            return None

    async def _comments_indexed(self, record_type: RecordType) -> bool:
        """Whether the "Index page comments" / "Index blog post comments" setting is on (default on).

        Read from the settings at stream time: indexing streams through an instance whose
        sync never ran, so its loaded filters may be empty.
        """
        try:
            _, indexing_filters = await load_connector_filters(
                self.config_service, "confluence", self.connector_id, self.logger
            )
        except Exception:
            indexing_filters = self.indexing_filters
        key = (
            IndexingFilterKey.PAGE_COMMENTS if record_type == RecordType.CONFLUENCE_PAGE
            else IndexingFilterKey.BLOGPOST_COMMENTS
        )
        return indexing_filters.is_enabled(key)

    async def _commenter_backfill(self) -> CommenterBackfill | None:
        """The commenter backfill over the record types whose comments the text shows; None when it shows none, so
        nothing is read and the connector is not stamped."""
        types = [t.value for t in (RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST)
                 if await self._comments_indexed(t)]
        if not types:
            return None
        return CommenterBackfill(
            self.data_entities_processor, self.connector_id, self.connector_name, types,
            self._read_backfill_commenters,
            lambda: self.pages_sync_point.read_sync_point(COMMENTERS_BACKFILL_SYNC_KEY),
            lambda point: self.pages_sync_point.update_sync_point(COMMENTERS_BACKFILL_SYNC_KEY, point),
            self.logger,
            # Each page's comments and names are separate calls, so one page per chunk costs no extra call.
            read_chunk=1,
        )

    async def _stamp_commenters_if_first_sync(self) -> None:
        """A connector with nothing stored yet owes no commenter backfill: indexing streams every page it stores and
        writes its commenters. A failed check never fails the sync."""
        try:
            backfill = await self._commenter_backfill()
            if backfill is not None:
                await backfill.stamp_if_nothing_stored()
        except Exception as e:
            log_failure(self.logger, "commenter_backfill.first_sync_check_failed", e, level=logging.INFO,
                        include_error_text=False, connector_id=self.connector_id)

    async def _run_commenter_backfill(self) -> None:
        try:
            backfill = await self._commenter_backfill()
        except Exception as e:
            log_failure(self.logger, "commenter_backfill.run_failed", e, level=logging.WARNING,
                        include_error_text=False, connector_id=self.connector_id)
            return
        if backfill is not None:
            await backfill.run()

    async def _read_backfill_commenters(self, records: list[Record]) -> dict[str, CommentersRead | str]:
        """The commenters of stored pages and blog posts, for the commenter backfill, read as the indexing stream reads
        them: the same comment listings (footer and inline, with replies), the same shown comments and the same name
        lookup. A page Confluence answers 404 for is gone and owes nothing; one whose comments cannot be read is left
        unread."""
        answers: dict[str, CommentersRead | str] = {}
        for record in records:
            record_type = record.record_type if isinstance(record.record_type, RecordType) else RecordType(record.record_type)
            try:
                shown = self._comments_the_text_shows([
                    *await self._fetch_page_comments_recursive(str(record.external_record_id), record_type, "footer"),
                    *await self._fetch_page_comments_recursive(str(record.external_record_id), record_type, "inline"),
                ])
                ids = {(c.get("version") or {}).get("authorId") for c in shown} - {None, UNNAMED}
                apps: set[str] = set()
                names = await self._batch_fetch_user_display_names(ids, apps_out=apps)
            except AtlassianQuotaExhausted:
                raise
            except CommentsGone:
                answers[record.id] = SETTLED
                continue
            except Exception as e:
                log_failure(self.logger, "commenter_backfill.comments_unread", e, level=logging.INFO,
                            include_error_text=False, connector_id=self.connector_id, record_id=record.id)
                continue
            answers[record.id] = CommentersRead(*confluence_commenters(shown, names, self._comment_time, apps=apps))
        return answers

    async def _store_streamed_commenters(self, record: Record, read: list[CommentersRead]) -> None:
        """Store the commenters the stream read with the page's text, when the stream is indexing's. A person opening
        the page reads the same comments, and the read-only workers that serve them refuse writes. A failed write
        leaves the stored ones and is logged; the text is still served."""
        if not read or not is_streaming_for_indexing():
            return
        try:
            await self.data_entities_processor.link_record_commenters(
                record, read[0].commenters, unlinked=read[0].unlinked,
            )
        except Exception as e:
            log_failure(self.logger, "confluence.commenters_not_written", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id, record_id=record.id)

    @staticmethod
    def _comment_adf(comment: dict[str, Any]) -> dict[str, Any] | None:
        """A v2 comment's body as ADF, or None when it has none that parses."""
        value = ((comment.get("body") or {}).get("atlas_doc_format") or {}).get("value")
        if isinstance(value, str):
            try:
                value = json.loads(value) if value else None
            except json.JSONDecodeError:
                return None
        return value if isinstance(value, dict) and value else None

    @classmethod
    def _comments_the_text_shows(cls, comments: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """The comments a page's text shows, each under a header naming its author: those with an id and a body. A
        Confluence comment has no audience of its own (it follows its page), so every one read counts. The text
        builder and the commenters both take this list and nothing else."""
        return [c for c in comments or [] if isinstance(c, dict) and c.get("id") and cls._comment_adf(c) is not None]

    def _comment_time(self, value: str | None) -> int | None:
        when = self._parse_confluence_datetime(value or "")
        return int(when) if when else None

    async def _fetch_page_comments_recursive(
        self,
        page_id: str,
        record_type: RecordType,
        comment_type: str  # "footer" or "inline"
    ) -> list[dict[str, Any]]:
        """
        Recursively fetch all comments (footer or inline) for a page or blogpost using v2 API.
        Returns a flat list of all comments including nested replies.

        Args:
            page_id: The page/blogpost ID
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST
            comment_type: "footer" or "inline"

        Returns:
            List of comment dictionaries with ADF body
        """
        all_comments: list[dict[str, Any]] = []
        batch_size = 100
        cursor = None
        followed: set[str] = set()

        # Early return for unsupported record types
        if record_type not in [RecordType.CONFLUENCE_PAGE, RecordType.CONFLUENCE_BLOGPOST]:
            self.logger.debug(f"Unsupported record type for comments: {record_type}")
            return []

        datasource = await self._get_fresh_datasource()
        page_id_int = int(page_id) if isinstance(page_id, str) else page_id

        # Fetch top-level comments
        while True:
            try:
                if record_type == RecordType.CONFLUENCE_PAGE:
                    if comment_type == "footer":
                        response = await datasource.get_page_footer_comments(
                            id=page_id_int,
                            body_format="atlas_doc_format",  # Pass as string
                            cursor=cursor,
                            limit=batch_size
                        )
                    else:  # inline
                        response = await datasource.get_page_inline_comments(
                            id=page_id_int,
                            body_format="atlas_doc_format",  # Pass as string
                            cursor=cursor,
                            limit=batch_size
                        )
                elif record_type == RecordType.CONFLUENCE_BLOGPOST:
                    if comment_type == "footer":
                        response = await datasource.get_blog_post_footer_comments(
                            id=page_id_int,
                            body_format="atlas_doc_format",  # Pass as string
                            cursor=cursor,
                            limit=batch_size
                        )
                    else:  # inline
                        response = await datasource.get_blog_post_inline_comments(
                            id=page_id_int,
                            body_format="atlas_doc_format",  # Pass as string
                            cursor=cursor,
                            limit=batch_size
                        )
                else:
                    self.logger.warning(f"Unsupported record type for comments: {record_type}")
                    break

                if response and response.status == HttpStatusCode.NOT_FOUND.value:
                    raise CommentsGone(f"{comment_type} comments of {page_id}: the page is gone")
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    raise CommentsUnreadable(
                        f"{comment_type} comments of {page_id} could not be read "
                        f"(HTTP {response.status if response else 'no response'})"
                    )

                response_data = response.json()
                comments_page = read_page(response_data, listed_item_id)
                if comments_page is None:
                    raise CommentsUnreadable(f"{comment_type} comments of {page_id}: a page was not read in full")
                comments_data = comments_page.results

                if not comments_data:
                    break

                # Process each comment and recursively fetch children
                for comment in comments_data:
                    all_comments.append(comment)
                    # Recursively fetch children
                    children = await self._fetch_comment_children_recursive(
                        comment_id=comment.get("id"),
                        comment_type=comment_type,
                        record_type=record_type
                    )
                    all_comments.extend(children)

                # Extract next cursor
                next_url = response_data.get("_links", {}).get("next")
                if not next_url:
                    break

                cursor = self._extract_cursor_from_next_link(next_url)
                if not cursor or cursor in followed:
                    raise CommentsUnreadable(f"{comment_type} comments of {page_id} could not be followed to the end")
                followed.add(cursor)

            except (CommentsUnreadable, AtlassianQuotaExhausted):
                raise
            except Exception as e:
                # Indexed without its comments the page would stay that way until it changes.
                raise CommentsUnreadable(f"{comment_type} comments of {page_id} could not be read: {e}") from e

        return all_comments

    async def _fetch_comment_children_recursive(
        self,
        comment_id: str,
        comment_type: str,  # "footer" or "inline"
        record_type: RecordType
    ) -> list[dict[str, Any]]:
        """
        Recursively fetch all child comments (replies) for a given comment.

        Args:
            comment_id: The parent comment ID
            comment_type: "footer" or "inline"
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST

        Returns:
            List of child comment dictionaries
        """
        all_children: list[dict[str, Any]] = []
        batch_size = 100
        cursor = None
        followed: set[str] = set()

        datasource = await self._get_fresh_datasource()
        comment_id_int = int(comment_id) if isinstance(comment_id, str) else comment_id

        while True:
            try:
                if comment_type == "footer":
                    response = await datasource.get_footer_comment_children(
                        id=comment_id_int,
                        body_format="atlas_doc_format",  # Pass as string
                        cursor=cursor,
                        limit=batch_size
                    )
                else:  # inline
                    response = await datasource.get_inline_comment_children(
                        id=comment_id_int,
                        body_format="atlas_doc_format",  # Pass as string
                        cursor=cursor,
                        limit=batch_size
                    )

                if response is not None and response.status == HttpStatusCode.NOT_FOUND.value:
                    if followed:
                        # It existed when its first replies came back: a 404 now says nothing about the rest.
                        raise CommentsUnreadable(f"replies to comment {comment_id} were not found part way")
                    # Deleted between the list and this read: its replies went with it.
                    self.logger.warning(f"Replies to comment {comment_id} are gone; indexing the page without them")
                    break
                if not response or response.status != HttpStatusCode.SUCCESS.value:
                    raise CommentsUnreadable(
                        f"replies to comment {comment_id} could not be read "
                        f"(HTTP {response.status if response else 'no response'})"
                    )

                response_data = response.json()
                children_page = read_page(response_data, listed_item_id)
                if children_page is None:
                    raise CommentsUnreadable(f"replies to comment {comment_id}: a page was not read in full")
                children_data = children_page.results

                if not children_data:
                    break

                # Process each child and recursively fetch their children
                for child in children_data:
                    all_children.append(child)
                    # Recursively fetch grandchildren
                    grandchildren = await self._fetch_comment_children_recursive(
                        comment_id=child.get("id"),
                        comment_type=comment_type,
                        record_type=record_type
                    )
                    all_children.extend(grandchildren)

                # Extract next cursor
                next_url = response_data.get("_links", {}).get("next")
                if not next_url:
                    break

                cursor = self._extract_cursor_from_next_link(next_url)
                if not cursor or cursor in followed:
                    raise CommentsUnreadable(f"replies to comment {comment_id} could not be followed to the end")
                followed.add(cursor)

            except (CommentsUnreadable, AtlassianQuotaExhausted):
                raise
            except Exception as e:
                raise CommentsUnreadable(f"replies to comment {comment_id} could not be read: {e}") from e

        return all_children

    def _organize_confluence_comments_to_threads(
        self,
        comments_data: list[dict[str, Any]]
    ) -> list[list[dict[str, Any]]]:
        """
        Group Confluence comments by thread (parent comment) and sort by created timestamp.
        Returns list of threads, each thread is a list of comments sorted by created.

        Confluence comments can have parentCommentId for replies.
        - Top-level comments (no parentCommentId) start their own thread
        - Replies grouped under their parent's thread_id
        - Each thread sorted by created timestamp (oldest first)
        - Threads sorted by first comment's created timestamp
        """
        if not comments_data:
            return []

        threads: dict[str, list[dict[str, Any]]] = {}
        parent_of = {
            str(c.get("id", "")): str(c["parentCommentId"]) for c in comments_data if c.get("parentCommentId")
        }

        def root_of(comment_id: str) -> str:
            # A reply to a reply belongs to the thread of the comment that started it.
            seen: set[str] = set()
            while comment_id in parent_of and comment_id not in seen:
                seen.add(comment_id)
                comment_id = parent_of[comment_id]
            return comment_id

        for comment in comments_data:
            comment_id = str(comment.get("id", ""))
            thread_id = root_of(comment_id) if comment_id else ""
            if not thread_id:
                continue

            if thread_id not in threads:
                threads[thread_id] = []
            threads[thread_id].append(comment)

        # Sort each thread: the comment that started it first, then replies oldest first
        for thread_id in threads:
            threads[thread_id].sort(
                key=lambda c, root=thread_id: (
                    str(c.get("id", "")) != root,
                    self._parse_confluence_datetime(c.get("version", {}).get("createdAt", "")) or 0,
                )
            )

        # Sort threads by first comment's created timestamp (oldest thread first)
        return sorted(
            threads.values(),
            key=lambda t: self._parse_confluence_datetime(
                t[0].get("version", {}).get("createdAt", "")
            ) or 0 if t else 0
        )


    async def _parse_confluence_page_to_blocks(
        self,
        page_data: dict[str, Any],
        page_id: str,
        page_title: str,
        weburl: str | None = None,
        attachment_children_map: dict[str, ChildRecord] | None = None,
        attachment_mime_types: dict[str, str] | None = None,
        attachments_data: list[dict[str, Any]] | None = None,
        record_type: RecordType | None = None,
        linked_ids: frozenset[str] | None = None,
        commenters_out: list[CommentersRead] | None = None,
    ) -> BlocksContainer:
        """
        Parse Confluence page ADF content into BlocksContainer with comments.

        Structure:
        - Individual Block objects for each ADF node (paragraphs, headings, images, etc.)
        - BlockGroups for structural containers (tables, panels, toggles, etc.)
        - Footer comments as COMMENT_THREAD/COMMENT BlockGroups
        - Inline comments attached to Block.comments
        - Attachments as ChildRecords

        Args:
            page_data: Page data from API (with body.atlas_doc_format.value)
            page_id: Page external ID
            page_title: Page title
            weburl: Page web URL
            attachment_children_map: Map of attachment_id -> ChildRecord
            attachment_mime_types: Map of attachment_id -> mime_type
            attachments_data: List of attachment objects from API (for fileId matching)
            record_type: RecordType.CONFLUENCE_PAGE or RecordType.CONFLUENCE_BLOGPOST
            linked_ids: Attachments whose indexed record is linked instead of inlining the image
                (default: every attachment in ``attachment_children_map``)
            commenters_out: Given, receives the page's commenters when its comments were read, taken from the
                comments the text shows and named as its headers name them

        Returns:
            BlocksContainer with BlockGroups and Blocks
        """
        # Initialize parser
        parser = ConfluenceBlockParser(self.logger)

        # Extract ADF content
        body = page_data.get("body", {})
        atlas_doc = body.get("atlas_doc_format", {})
        adf_content = atlas_doc.get("value")

        # Parse ADF if it's a string
        if isinstance(adf_content, str):
            try:
                adf_dict = json.loads(adf_content)
            except json.JSONDecodeError:
                adf_dict = None
        else:
            adf_dict = adf_content

        # Determine content_type for API calls
        content_type = "page" if record_type == RecordType.CONFLUENCE_PAGE else "blogpost"

        # One fetcher for the page and its comments, so the page's image budget covers both.
        # An image is linked as a child instead of inlined when its file record's status links it
        # (``LINKS_RECORD_BY_STATUS``): one indexed copy each. Any other status keeps the image inline.
        kept_as_records = frozenset(attachment_children_map or {}) if linked_ids is None else linked_ids
        media_fetcher = self._create_confluence_media_fetcher(
            page_id, content_type, attachments_data=attachments_data, kept_as_records=kept_as_records,
        )

        # 1. Parse ADF content to blocks (title prepended inside parse_adf as block 0)
        page_title_str = str(page_title).strip() if page_title and str(page_title).strip() else None
        self._name_linked_media(adf_dict, attachments_data or [], kept_as_records)
        blocks, block_groups = await parser.parse_adf(
            adf_content=adf_dict if adf_dict else {},
            media_fetcher=media_fetcher if adf_dict else None,
            parent_page_url=weburl,
            page_id=page_id,
            page_title=page_title_str,
        )

        # Helper function to resolve media from ADF to attachment IDs
        def resolve_attachment_id(media_info: dict[str, Any]) -> str | None:
            """Resolve ADF media node to attachment ID."""
            media_id = media_info.get("id")

            # Method 1: Match by fileId (most reliable)
            if media_id and attachments_data:
                for att in attachments_data:
                    if att.get("fileId") == media_id:
                        attachment_id = att.get("id")
                        if attachment_id and str(attachment_id) in (attachment_children_map or {}):
                            return str(attachment_id)

            # Method 2: Match by filename
            media_filename = media_info.get("filename", "") or media_info.get("alt", "")
            if media_filename and attachment_children_map:
                for att_id, child_record in attachment_children_map.items():
                    child_name = child_record.child_name
                    if child_name:
                        if child_name == media_filename or child_name.lower().strip() == media_filename.lower().strip():
                            return att_id

            return None

        # 2. Fetch and process comments
        footer_comments: list[dict[str, Any]] = []
        inline_comments: list[dict[str, Any]] = []

        comments_read = record_type is not None and await self._comments_indexed(record_type)
        if comments_read:
            # Fetch footer comments
            footer_comments = await self._fetch_page_comments_recursive(
                page_id=page_id,
                record_type=record_type,
                comment_type="footer"
            )

            # Fetch inline comments
            inline_comments = await self._fetch_page_comments_recursive(
                page_id=page_id,
                record_type=record_type,
                comment_type="inline"
            )

        footer_comments = self._comments_the_text_shows(footer_comments)
        inline_comments = self._comments_the_text_shows(inline_comments)

        # 3. Collect all unique author IDs from both inline and footer comments for batch fetching
        author_ids_to_fetch = {
            comment.get("version", {}).get("authorId")
            for comment in (inline_comments or []) + (footer_comments or [])
        }
        author_ids_to_fetch.discard(None)
        author_ids_to_fetch.discard("Unknown")

        # Batch fetch user display names
        app_authors: set[str] = set()
        user_display_names: dict[str, str] = await self._batch_fetch_user_display_names(
            author_ids_to_fetch, apps_out=app_authors,
        )
        if commenters_out is not None and comments_read:
            commenters_out.append(CommentersRead(*confluence_commenters(
                [*footer_comments, *inline_comments], user_display_names, self._comment_time, apps=app_authors,
            )))

        # Attach inline comments to blocks with user display names
        if inline_comments:
            await parser.attach_inline_comments_to_blocks(
                blocks=blocks,
                inline_comments=inline_comments,
                media_fetcher=media_fetcher,
                parent_page_url=weburl,
                user_display_names=user_display_names,
            )

        # 4. Process footer comments as COMMENT_THREAD/COMMENT BlockGroups
        comment_attachment_ids: set[str] = set()

        # Inline threads are also anchored to their blocks above, but only block text is embedded,
        # so they get comment groups too, as footer threads do, to be searchable.
        comment_threads = [
            (kind, thread)
            for kind, comments in (("footer", footer_comments), ("inline", inline_comments))
            for thread in self._organize_confluence_comments_to_threads(comments or [])
        ]
        if comment_threads:
            for thread_comment_type, thread_comments in comment_threads:
                if not thread_comments:
                    continue

                # Get thread ID
                first_comment = thread_comments[0]
                parent_comment_id = first_comment.get("parentCommentId")
                first_comment_id = str(first_comment.get("id", ""))
                thread_id = str(parent_comment_id) if parent_comment_id else first_comment_id

                # Create COMMENT_THREAD BlockGroup
                thread_group_index = len(block_groups)
                thread_group = parser.create_comment_thread_group(
                    thread_id=thread_id,
                    group_index=thread_group_index,
                    comment_type=thread_comment_type,
                    page_title=page_title,
                    weburl=weburl,
                )
                block_groups.append(thread_group)

                # Create COMMENT BlockGroups for each comment in thread
                for comment in thread_comments:
                    comment_id = str(comment.get("id", ""))
                    comment_body_adf = self._comment_adf(comment)

                    # Parse comment ADF directly to Blocks
                    self._name_linked_media(comment_body_adf, attachments_data or [], kept_as_records)
                    comment_blocks, comment_block_groups = await parser.parse_adf(
                        adf_content=comment_body_adf,
                        media_fetcher=media_fetcher,
                        parent_page_url=weburl,
                        page_id=page_id,
                        page_title=None  # Don't add title for comments
                    )

                    # Who wrote it, and when (and what it is on, for an inline comment): without it
                    # the model reads a comment as part of the page.
                    header_index = len(blocks)
                    author_id = (comment.get("version") or {}).get("authorId")
                    blocks.append(Block(
                        id=str(uuid.uuid4()),
                        index=header_index,
                        parent_index=None,
                        type=BlockType.TEXT,
                        sub_type=BlockSubType.PARAGRAPH,
                        format=DataFormat.MARKDOWN,
                        data=ConfluenceBlockParser.comment_header_text(
                            user_display_names.get(author_id, "Unknown"),
                            parser.comment_created_at(comment),
                            (comment.get("properties") or {}).get("inlineOriginalSelection")
                            if thread_comment_type == "inline" else None,
                        ),
                        weburl=weburl,
                    ))

                    # Add comment blocks to main container (adjusting indices)
                    block_start_index = len(blocks)
                    block_group_index_offset = len(block_groups)
                    
                    for i, comment_block in enumerate(comment_blocks):
                        comment_block.index = block_start_index + i  # Update block index
                        
                        # Shift parent_index if it points to a BlockGroup
                        if comment_block.parent_index is not None:
                            comment_block.parent_index += block_group_index_offset
                        # else: Will be set to COMMENT group later
                        
                        blocks.append(comment_block)
                    block_end_index = len(blocks) - 1

                    # Add any block groups from comment (tables, etc.)
                    for comment_bg in comment_block_groups:
                        # Shift parent_index to account for existing block groups
                        if comment_bg.parent_index is not None:
                            comment_bg.parent_index += block_group_index_offset
                        
                        # Shift all indices in children
                        if comment_bg.children:
                            # Shift block indices in children
                            for block_range in comment_bg.children.block_ranges:
                                block_range.start += block_start_index
                                block_range.end += block_start_index
                            # Shift block group indices in children
                            for bg_range in comment_bg.children.block_group_ranges:
                                bg_range.start += block_group_index_offset
                                bg_range.end += block_group_index_offset
                        
                        # Update the block group's own index
                        comment_bg.index = len(block_groups)
                        block_groups.append(comment_bg)

                    # Build comment weburl
                    links = comment.get("_links", {})
                    comment_weburl_raw = links.get("webui", weburl)
                    comment_weburl = comment_weburl_raw
                    if (
                        comment_weburl
                        and not comment_weburl.startswith("http")
                        and weburl
                        and weburl.startswith("http")
                    ):
                        parsed = urlparse(weburl)
                        base_url = f"{parsed.scheme}://{parsed.netloc}/wiki"
                        comment_weburl = f"{base_url}{comment_weburl}"

                    # Get author info
                    version = comment.get("version", {})
                    author_id = version.get("authorId", "Unknown")

                    # Attachment records used in this comment (an image with a record is linked, not inlined)
                    comment_children: list[ChildRecord] = []
                    for media_info in extract_media_from_adf(comment_body_adf):
                        attachment_id = resolve_attachment_id(media_info)
                        if attachment_id and attachment_id in (attachment_children_map or {}):
                            comment_attachment_ids.add(attachment_id)
                            comment_children.append(attachment_children_map[attachment_id])

                    # Create BlockComment for metadata only
                    block_comment = BlockComment(
                        text="",
                        format=DataFormat.MARKDOWN,
                        author_id=author_id,
                        author_name=user_display_names.get(author_id, "Unknown"),
                        thread_id=thread_id,
                        weburl=parser._normalize_url(comment_weburl),
                        created_at=parser._parse_confluence_timestamp(parser.comment_created_at(comment)),
                    )

                    # Create COMMENT BlockGroup
                    comment_group_index = len(block_groups)
                    comment_group = parser.create_comment_group(
                        block_comment=block_comment,
                        group_index=comment_group_index,
                        parent_group_index=thread_group_index,
                        source_id=comment_id,
                        children_records=comment_children if comment_children else None,
                        block_indices=(header_index, block_end_index),
                    )
                    block_groups.append(comment_group)

                    # Set parent_index on top-level comment blocks (those without a parent yet)
                    # Blocks belonging to nested BlockGroups already have their parent set
                    for i in range(header_index, block_end_index + 1):
                        if blocks[i].parent_index is None:
                            blocks[i].parent_index = comment_group_index

                    # Set parent_index on top-level comment BlockGroups (tables, panels, etc.)
                    # that don't already have a parent (nested structures already have parent set)
                    for i in range(block_group_index_offset, comment_group_index):
                        if block_groups[i].parent_index is None:
                            block_groups[i].parent_index = comment_group_index

        # 5. Track attachments used in inline comments
        for block in blocks:
            if block.comments:
                for thread in block.comments:
                    for comment in thread:
                        if comment.attachments:
                            for att in comment.attachments:
                                comment_attachment_ids.add(att.id)

        # 6. Build non-comment attachments; an image shown in the body that has a record is one of them
        remaining_attachments: list[ChildRecord] = []
        if attachment_children_map:
            for attachment_id, child_record in attachment_children_map.items():
                if attachment_id in comment_attachment_ids:
                    continue  # Used in comment
                remaining_attachments.append(child_record)

        # 7. Post-process blocks (fix indices, list numbering, grouping)
        parser.post_process_blocks(blocks, block_groups)

        # 8. Assign remaining attachments to appropriate parent
        # For now, assign to first block group (content wrapper) if it exists
        # Otherwise create a wrapper group
        if remaining_attachments:
            if block_groups:
                # Find or create content wrapper group
                content_group = None
                for bg in block_groups:
                    if bg.sub_type == GroupSubType.CONTENT:
                        content_group = bg
                        break

                if not content_group:
                    # Create content wrapper group
                    content_group = BlockGroup(
                        id=str(uuid.uuid4()),
                        index=0,
                        name=page_title,
                        type=GroupType.TEXT_SECTION,
                        sub_type=GroupSubType.CONTENT,
                        source_group_id=f"{page_id}_content",
                        weburl=parser._normalize_url(weburl),
                    )
                    block_groups.insert(0, content_group)

                    # Update indices after insertion
                    for i, bg in enumerate(block_groups):
                        bg.index = i

                    ConfluenceBlockParser.shift_parent_indices_after_group_insert(
                        blocks, block_groups, insert_at=0
                    )

                # Assign attachments
                content_group.children_records = remaining_attachments
            else:
                # No block groups - create a content wrapper
                content_group = BlockGroup(
                    id=str(uuid.uuid4()),
                    index=0,
                    name=page_title,
                    type=GroupType.TEXT_SECTION,
                    sub_type=GroupSubType.CONTENT,
                    source_group_id=f"{page_id}_content",
                    weburl=parser._normalize_url(weburl),
                    children_records=remaining_attachments,
                )
                block_groups.append(content_group)

        # 9. Update parent relationships after post-processing
        ConfluenceBlockParser.sync_table_row_links(blocks, block_groups)
        ConfluenceBlockParser.sync_nested_table_group_links(block_groups)

        ConfluenceBlockParser.rebuild_group_children(blocks, block_groups)

        return BlocksContainer(blocks=blocks, block_groups=block_groups)

    async def _fetch_page_data_with_adf(self, page_id: str, record_type: RecordType) -> dict[str, Any]:
        """Fetch page/blogpost with ADF format instead of HTML."""
        datasource = await self._get_fresh_datasource()

        if record_type == RecordType.CONFLUENCE_PAGE:
            response = await datasource.get_page_content_v2(
                status=PAGE_READ_STATUSES,
                page_id=page_id,
                body_format="atlas_doc_format"  # ADF format
            )
        elif record_type == RecordType.CONFLUENCE_BLOGPOST:
            response = await datasource.get_blogpost_content_v2(
                status=BLOGPOST_READ_STATUSES,
                blogpost_id=page_id,
                body_format="atlas_doc_format"  # ADF format
            )
        else:
            raise ValueError(f"Unsupported record type: {record_type}")

        if not response:
            raise not_found_at_source(self.display_name)

        if response.status != HttpStatusCode.SUCCESS.value:
            raise map_source_status(response.status, connector=self.display_name)

        return response.json()

    async def _process_page_attachments_for_children(
        self,
        attachments_data: list[dict[str, Any]],
        page_id: str,
        page_node_id: str,
        space_id: str,
        page_weburl: str | None,
        attachment_api_base_url: str | None = None,
        indexed_out: set[str] | None = None,
    ) -> dict[str, ChildRecord]:
        """Link a page's stored attachment records as children of its blocks.

        Read only: the sync owns attachment records (it applies the attachment indexing
        filters and leaves images shown in the page out), so streaming never creates one.
        An attachment added since the last sync is linked once the sync has stored it.
        ``indexed_out`` collects the ids whose record's status links it (``LINKS_RECORD_BY_STATUS``).
        """
        attachment_children_map: dict[str, ChildRecord] = {}
        for attachment in attachments_data:
            attachment_id = attachment.get("id")
            if not attachment_id:
                continue
            existing_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=str(attachment_id),
            )
            if existing_record:
                attachment_children_map[str(attachment_id)] = ChildRecord(
                    child_type=ChildType.RECORD,
                    child_id=existing_record.id,
                    child_name=existing_record.record_name,
                )
                if indexed_out is not None and LINKS_RECORD_BY_STATUS.get(existing_record.indexing_status, False):
                    indexed_out.add(str(attachment_id))
        return attachment_children_map

    async def _fetch_attachment_content(self, record: Record) -> AsyncGenerator[bytes, None]:
        """
        Stream attachment file content from Confluence Cloud.

        Args:
            record: Record with external_record_id and parent_external_record_id

        Yields:
            bytes: File content in 8KB chunks

        Raises:
            HTTPException: If attachment not found or download fails
        """
        try:
            attachment_id = record.external_record_id
            parent_page_id = record.parent_external_record_id

            if not attachment_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"No attachment ID available for record {record.id}"
                )

            if not parent_page_id:
                raise HTTPException(
                    status_code=400,
                    detail=f"No parent page ID available for attachment {attachment_id}"
                )

            # Use datasource to stream attachment content
            datasource = await self._get_fresh_datasource()
            async for chunk in datasource.download_attachment(
                parent_page_id=parent_page_id,
                attachment_id=attachment_id
            ):
                yield chunk

        except HTTPException:
            raise
        except AtlassianQuotaExhausted as e:
            raise self._quota_http_error(e) from e
        except Exception as e:
            mapped = to_stream_error(e, connector=self.display_name)
            if mapped.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value:
                self.logger.error(f"Failed to download attachment {record.external_record_id}: {e}", exc_info=True)
            else:
                # Confluence answered (deleted, no access, busy): the caller is told so, and nothing here is broken.
                self.logger.warning(
                    "Could not download attachment %s: %s", record.external_record_id, mapped.detail
                )
            raise mapped from e

    async def run_incremental_sync(self) -> None:
        """Run incremental sync (delegates to full sync)."""
        await self.run_sync()

    async def reindex_records(self, records: list[Record]) -> None:
        """Reindex records; see ``_reindex_records``."""
        self._in_use += 1
        try:
            await self._reindex_records(records)
        finally:
            await self._release()

    async def _reindex_records(self, records: list[Record]) -> None:
        """Reindex a list of Confluence records.

        This method:
        1. For each record, checks if it has been updated at the source
        2. If updated, upserts the record in DB
        3. Publishes reindex events for all records via data_entities_processor

        Args:
            records: List of properly typed Record instances (WebpageRecord, FileRecord, etc.)
        """
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Confluence records")

            # Ensure external clients are initialized
            if not self.external_client or not self.data_source:
                self.logger.error("External API clients not initialized. Call init() first.")
                raise Exception("External API clients not initialized. Call init() first.")

            # Check records at source for updates
            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []
            changed_records = []
            gone = 0
            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(org_id, record)
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                        changed_records.append(record)
                    else:
                        non_updated_records.append(record)
                except GoneAtSource:
                    # Re-indexing it would only fail; a later sync's removal scan deletes it (an attachment's, when its page is read).
                    self.logger.debug(f"Not re-indexing {record.external_record_id}: it is gone from Confluence")
                    gone += 1
                    continue
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue
            if gone:
                self.logger.debug(
                    "Not re-indexing records Confluence no longer has; a later sync removes them",
                    extra={"records_gone": gone},
                )

            # Before the saves below, any of which a sync's run can have refused: the refused batch is announced from
            # the stored rows, which must then say blocks.
            fixed_records, ok_records = await self._fix_legacy_mime_types(non_updated_records)
            # A changed page too: its save below is one of those, and it streams blocks either way.
            await self._fix_legacy_mime_types(changed_records)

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

                self.logger.debug(f"Published update events for {len(updated_records)} records that changed at source")

            # Reindex non-updated records (preserving existing mime types)
            # A re-index is asked for, so a stored HTML page is indexed as blocks, with its comments.
            all_reindex_records = fixed_records + ok_records
            if all_reindex_records:
                await self.data_entities_processor.reindex_existing_records(all_reindex_records)
                self.logger.debug(f"Published reindex events for {len(all_reindex_records)} non-updated records")
            # Every re-indexed page: comment indexing may have just been turned on for pages already stored as blocks.
            await self._drop_legacy_comment_records(
                self._saved_as_blocks([r for r, _ in updated_records] + all_reindex_records, every_page=True)
            )
        except Exception as e:
            self.logger.error(f"Error during Confluence reindex: {e}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:  # raises GoneAtSource for a 404
        """Fetch record from source and return data for reindexing.

        Supports: pages, blogposts, attachments, and comments.

        Args:
            org_id: Organization ID
            record: Record to check

        Returns:
            Tuple of (Record, List[Permission]) if updated, None if not updated or error
        """
        try:
            if record.record_type == RecordType.CONFLUENCE_PAGE:
                result = await self._check_and_fetch_updated_page(org_id, record)
            elif record.record_type == RecordType.CONFLUENCE_BLOGPOST:
                result = await self._check_and_fetch_updated_blogpost(org_id, record)
            elif record.record_type == RecordType.FILE:
                result = await self._check_and_fetch_updated_attachment(org_id, record)
            elif record.record_type in [RecordType.COMMENT, RecordType.INLINE_COMMENT]:
                result = await self._check_and_fetch_updated_comment(org_id, record)
            else:
                self.logger.warning(f"Unsupported record type for reindex: {record.record_type}")
                return None
            if result is not None and await self._copies_no_source_access():
                # Its access was not read (no licence key): the stored revision stays, so the next licensed read of
                # this record, a placeholder sweep's included, does not take it as unchanged and reads its access.
                result[0].external_revision_id = record.external_revision_id
            return result

        except GoneAtSource:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
            return None

    async def _check_and_fetch_updated_page(
        self, org_id: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch page from source for reindexing."""
        try:
            page_id = record.external_record_id

            # Fetch page from source using v2 API
            datasource = await self._get_fresh_datasource()
            # The document format, which the page's links are read from (``page_mentions``).
            response = await datasource.get_page_content_v2(
                status=PAGE_READ_STATUSES,
                page_id=page_id,
                body_format="atlas_doc_format"
            )

            if response is not None and response.status == HttpStatusCode.NOT_FOUND.value:
                raise GoneAtSource(page_id)
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Page {page_id} could not be read at source")
                return None

            page_data = response.json()

            # Check if version changed
            current_version = page_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Page {page_id} has no version number")
                return None

            # Compare versions
            comments_indexed = await self._comments_indexed(RecordType.CONFLUENCE_PAGE)
            # A page stored before its links were read (``_links_stored``) is read in full even when unchanged: a
            # re-index of an unchanged record writes no links.
            if self._links_stored(record) and self._same_revision(record.external_revision_id, current_version, self._page_revision(current_version, comments_indexed=comments_indexed)):
                self.logger.debug(f"Page {page_id} has not changed at source (version {current_version})")
                return None

            self.logger.debug(f"Page {page_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            # Transform page to WebpageRecord with existing record context
            webpage_record = self._transform_to_webpage_record(
                page_data,
                RecordType.CONFLUENCE_PAGE,
                existing_record=record,
                comments_indexed=comments_indexed,
            )
            if not webpage_record:
                return None
            self._set_page_links(webpage_record, page_mentions(_adf_value_of(page_data)), record)

            # Fetch fresh permissions
            permissions = await self._fetch_page_permissions(page_id)
            if permissions is None:
                self.logger.warning(f"Restrictions for {page_id} could not be read; reindexing what is stored")
                return None
            # A READ restriction keeps inheriting and is recorded as RESTRICTED
            # instead; EDIT-only stays STRICT.
            webpage_record.access_rule = (
                AccessRule.RESTRICTED
                if any(p.type == PermissionType.READ for p in permissions)
                else AccessRule.STRICT
            )
            webpage_record.rewrite_permissions = True

            return (webpage_record, permissions)

        except GoneAtSource:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching page {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_blogpost(
        self, org_id: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch blogpost from source for reindexing."""
        try:
            blogpost_id = record.external_record_id

            datasource = await self._get_fresh_datasource()
            response = await datasource.get_blog_post_by_id(
                id=int(blogpost_id),
                status=BLOGPOST_READ_STATUSES,
                body_format="atlas_doc_format"
            )

            if response is not None and response.status == HttpStatusCode.NOT_FOUND.value:
                raise GoneAtSource(blogpost_id)
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Blogpost {blogpost_id} could not be read at source")
                return None

            blogpost_data = response.json()

            # Check if version changed
            current_version = blogpost_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Blogpost {blogpost_id} has no version number")
                return None

            # Compare versions
            comments_indexed = await self._comments_indexed(RecordType.CONFLUENCE_BLOGPOST)
            # As for a page: one stored before its links were read is read in full even when unchanged.
            if self._links_stored(record) and self._same_revision(record.external_revision_id, current_version, self._page_revision(current_version, comments_indexed=comments_indexed)):
                self.logger.debug(f"Blogpost {blogpost_id} has not changed at source (version {current_version})")
                return None

            self.logger.debug(f"Blogpost {blogpost_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            # Transform blogpost to WebpageRecord with existing record context
            webpage_record = self._transform_to_webpage_record(
                blogpost_data,
                RecordType.CONFLUENCE_BLOGPOST,
                existing_record=record,
                comments_indexed=comments_indexed,
            )
            if not webpage_record:
                return None
            self._set_page_links(webpage_record, page_mentions(_adf_value_of(blogpost_data)), record)

            # Fetch fresh permissions
            permissions = await self._fetch_page_permissions(blogpost_id)
            if permissions is None:
                self.logger.warning(f"Restrictions for {blogpost_id} could not be read; reindexing what is stored")
                return None
            # A READ restriction keeps inheriting and is recorded as RESTRICTED
            # instead; EDIT-only stays STRICT.
            webpage_record.access_rule = (
                AccessRule.RESTRICTED
                if any(p.type == PermissionType.READ for p in permissions)
                else AccessRule.STRICT
            )
            webpage_record.rewrite_permissions = True

            return (webpage_record, permissions)

        except GoneAtSource:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching blogpost {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_attachment(
        self, org_id: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch attachment from source for reindexing."""
        try:
            attachment_id = record.external_record_id
            parent_page_id = record.parent_external_record_id

            if not parent_page_id:
                self.logger.warning(f"Attachment {attachment_id} has no parent page ID")
                return None

            # Get parent page's internal record ID
            parent_node_id = None
            parent_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=parent_page_id
            )
            if parent_record:
                parent_node_id = parent_record.id

            # Fetch attachment metadata from source using v2 API
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_attachment_by_id(
                id=attachment_id,
                include_version=True
            )

            if response is not None and response.status == HttpStatusCode.NOT_FOUND.value:
                raise GoneAtSource(attachment_id)
            if not response or response.status != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Attachment {attachment_id} could not be read at source")
                return None

            attachment_data = response.json()
            single_attachment_base = attachment_data.get("_links", {}).get("base")

            # Check if version changed
            current_version = attachment_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Attachment {attachment_id} has no version number")
                return None

            # Compare versions using external_revision_id
            if record.external_revision_id and str(current_version) == record.external_revision_id:
                self.logger.debug(f"Attachment {attachment_id} has not changed at source (version {current_version})")
                return None

            self.logger.debug(f"Attachment {attachment_id} has changed at source (version {record.external_revision_id} -> {current_version})")

            # Get space_id from parent page or use existing
            parent_space_id = record.external_record_group_id

            # Transform attachment to FileRecord with existing record context
            attachment_record = self._transform_to_attachment_file_record(
                attachment_data,
                parent_page_id,
                parent_space_id,
                existing_record=record,
                parent_node_id=parent_node_id,
                attachment_api_base_url=single_attachment_base,
            )

            if not attachment_record:
                return None

            # Attachments inherit permissions from parent page - fetch page permissions
            permissions = await self._fetch_page_permissions(parent_page_id)
            if permissions is None:
                self.logger.warning(f"Restrictions for {parent_page_id} could not be read; reindexing what is stored")
                return None
            # Attachments follow the page's access through inheritance.
            attachment_record.inherit_permissions = True
            attachment_record.rewrite_permissions = True
            return (attachment_record, [])

        except GoneAtSource:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching attachment {record.external_record_id}: {e}")
            return None

    async def cleanup(self) -> None:
        """Close the HTTP client, so its pooled connections go when the connector does."""
        self.logger.info("Cleaning up Confluence connector resources")
        if self._in_use:
            # The router evicts a cached instance on a settings change; work on it still needs the client.
            self.logger.info("Work is running on this connector; its HTTP client closes when it ends")
            self._close_after_sync = True
            return
        client = self.external_client.get_client() if self.external_client else None
        if client is not None and hasattr(client, "close"):
            try:
                await client.close()
            except Exception as e:
                self.logger.debug(f"Closing the Confluence HTTP client failed: {e}")

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None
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
        search: str | None,
        cursor: str | None
    ) -> FilterOptionsResponse:
        """Fetch available Confluence spaces with cursor-based pagination.

        Uses CQL search for fuzzy matching when search term is provided,
        otherwise uses v2 API for listing all spaces.
        """
        # Get fresh datasource with refreshed OAuth token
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
                cursor=cursor_token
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

            # Extract cursor from next link
            next_cursor_link = response_data.get("_links", {}).get("next")
            if next_cursor_link:
                try:
                    parsed = urlparse(next_cursor_link)
                    query_params = parse_qs(parsed.query)
                    next_cursor = query_params.get("cursor", [None])[0]
                except Exception as e:
                    self.logger.warning(f"Failed to extract cursor from next link: {e}")
        else:
            # Use v2 API to list all spaces (no search term)
            spaces_response = await datasource.get_spaces(
                cursor=cursor,
                limit=limit,
                status="current"
            )

            if not spaces_response or spaces_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to fetch spaces: HTTP {spaces_response.status if spaces_response else 'No response'}",
                    status_code=spaces_response.status if spaces_response else None,
                )

            response_data = spaces_response.json()
            spaces_list = response_data.get("results", [])

            # Extract cursor from next link
            next_cursor_link = response_data.get("_links", {}).get("next")
            if next_cursor_link:
                try:
                    parsed = urlparse(next_cursor_link)
                    query_params = parse_qs(parsed.query)
                    next_cursor = query_params.get("cursor", [None])[0]
                except Exception as e:
                    self.logger.warning(f"Failed to extract cursor from next link: {e}")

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
        search: str | None,
        cursor: str | None
    ) -> FilterOptionsResponse:
        """Fetch pages with cursor-based pagination.

        Uses CQL search for fuzzy title matching when search term is provided,
        otherwise uses v2 API for listing all pages.
        """
        # Get fresh datasource with refreshed OAuth token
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
                cursor=cursor_token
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

            # Extract cursor from next link
            next_cursor_link = response_data.get("_links", {}).get("next")
            if next_cursor_link:
                try:
                    parsed = urlparse(next_cursor_link)
                    query_params = parse_qs(parsed.query)
                    next_cursor = query_params.get("cursor", [None])[0]
                except Exception as e:
                    self.logger.warning(f"Failed to extract cursor from next link: {e}")
        else:
            # Use v2 API to list all pages (no search term)
            pages_response = await datasource.get_pages(
                cursor=cursor,
                limit=limit,
                status=["current"]
            )

            if not pages_response or pages_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to fetch pages: HTTP {pages_response.status if pages_response else 'No response'}",
                    status_code=pages_response.status if pages_response else None,
                )

            response_data = pages_response.json()
            pages_list = response_data.get("results", [])

            # Extract cursor from next link
            next_cursor_link = response_data.get("_links", {}).get("next")
            if next_cursor_link:
                try:
                    parsed = urlparse(next_cursor_link)
                    query_params = parse_qs(parsed.query)
                    next_cursor = query_params.get("cursor", [None])[0]
                except Exception as e:
                    self.logger.warning(f"Failed to extract cursor from next link: {e}")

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
        search: str | None,
        cursor: str | None
    ) -> FilterOptionsResponse:
        """Fetch blogposts with cursor-based pagination.

        Uses CQL search for fuzzy title matching when search term is provided,
        otherwise uses v2 API for listing all blogposts.
        """
        # Get fresh datasource with refreshed OAuth token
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
                cursor=cursor_token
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

            # Extract cursor from next link
            next_cursor_link = response_data.get("_links", {}).get("next")
            if next_cursor_link:
                try:
                    parsed = urlparse(next_cursor_link)
                    query_params = parse_qs(parsed.query)
                    next_cursor = query_params.get("cursor", [None])[0]
                except Exception as e:
                    self.logger.warning(f"Failed to extract cursor from next link: {e}")
        else:
            # Use v2 API to list all blogposts (no search term)
            blogposts_response = await datasource.get_blog_posts(
                cursor=cursor,
                limit=limit,
                status=["current"]
            )

            if not blogposts_response or blogposts_response.status != HttpStatusCode.SUCCESS.value:
                raise ApiCallError(
                    f"Failed to fetch blogposts: HTTP {blogposts_response.status if blogposts_response else 'No response'}",
                    status_code=blogposts_response.status if blogposts_response else None,
                )

            response_data = blogposts_response.json()
            blogposts_list = response_data.get("results", [])

            # Extract cursor from next link
            next_cursor_link = response_data.get("_links", {}).get("next")
            if next_cursor_link:
                try:
                    parsed = urlparse(next_cursor_link)
                    query_params = parse_qs(parsed.query)
                    next_cursor = query_params.get("cursor", [None])[0]
                except Exception as e:
                    self.logger.warning(f"Failed to extract cursor from next link: {e}")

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

    async def _fetch_comment_data(self, record: Record) -> dict[str, Any] | None:
        """Fetch comment data from Confluence API.
        
        Args:
            record: CommentRecord to fetch
            
        Returns:
            Comment data dict or None if not found
        """
        try:
            comment_id = record.external_record_id
            comment_type = record.record_type
            
            datasource = await self._get_fresh_datasource()
            
            # Determine which API to call based on comment type
            if comment_type == RecordType.COMMENT:
                # Footer comment
                response = await datasource.get_footer_comment_by_id(
                    comment_id=int(comment_id),
                    body_format="storage"
                )
            elif comment_type == RecordType.INLINE_COMMENT:
                # Inline comment
                response = await datasource.get_inline_comment_by_id(
                    comment_id=int(comment_id),
                    body_format="storage"
                )
            else:
                self.logger.warning(f"Unsupported comment type: {comment_type}")
                return None
            
            if not response:
                self.logger.warning(f"Comment {comment_id} not found at source")
                return None

            # Only a real 404 means "gone"; anything else (expired token,
            # revoked permission, rate limit) must keep its own status.
            if response.status == HttpStatusCode.NOT_FOUND.value:
                self.logger.warning(f"Comment {comment_id} not found at source")
                return None

            if response.status != HttpStatusCode.SUCCESS.value:
                raise map_source_status(response.status, connector=self.display_name)

            return response.json()

        except HTTPException:
            raise
        except AtlassianQuotaExhausted as e:
            # Not a failure: the quota resets, and every record of the connector waits for it.
            raise self._quota_http_error(e) from e
        except Exception as e:
            self.logger.debug(f"Failed to fetch comment {record.external_record_id}: {e}")
            raise to_stream_error(e, connector=self.display_name) from e

    async def _batch_fetch_user_display_names(
        self, 
        author_ids: set[str],
        *,
        apps_out: set[str] | None = None,
    ) -> dict[str, str]:
        """
        Batch fetch user display names for a set of author IDs.
        
        Args:
            author_ids: Set of Confluence account IDs (authorId values)
            apps_out: Given, receives the ids the lookup names as app accounts (``accountType: app``), which the
                commenters count as nobody, as Jira's do
            
        Returns:
            Dictionary mapping author_id -> display_name
        """
        user_map: dict[str, str] = {}
        
        if not author_ids:
            return user_map
        
        # Get fresh datasource instance
        datasource = await self._get_fresh_datasource()
        
        # Fetch users in parallel
        tasks = []
        for author_id in author_ids:
            task = datasource.get_user_v1(account_id=author_id)
            tasks.append((author_id, task))
        
        results = await asyncio.gather(
            *[task for _, task in tasks], 
            return_exceptions=True
        )
        
        for (author_id, _), result in zip(tasks, results):
            if isinstance(result, Exception):
                self.logger.warning(f"Failed to fetch user {author_id}: {result}")
                user_map[author_id] = "Unknown"
                continue
            
            try:
                if result.status == HttpStatusCode.SUCCESS.value:
                    user_data = result.json()
                    display_name = user_data.get("displayName", "Unknown")
                    user_map[author_id] = display_name
                    if apps_out is not None and user_data.get("accountType") == "app":
                        apps_out.add(author_id)
                else:
                    self.logger.warning(f"Failed to fetch user {author_id}: HTTP {result.status}")
                    user_map[author_id] = "Unknown"
            except Exception as e:
                self.logger.warning(f"Failed to parse user data for {author_id}: {e}")
                user_map[author_id] = "Unknown"
        
        return user_map
    
    async def _check_and_fetch_updated_comment(
        self, org_id: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Fetch comment from source for reindexing.
        
        Args:
            org_id: Organization ID
            record: Comment record to check
            
        Returns:
            Tuple of (CommentRecord, permissions) if updated, None otherwise
        """
        try:
            comment_data = await self._fetch_comment_data(record)
            if not comment_data:
                self.logger.warning(f"Comment {record.external_record_id} not found at source, may have been deleted")
                return None
            
            # Check if version changed
            current_version = comment_data.get("version", {}).get("number")
            if current_version is None:
                self.logger.warning(f"Comment {record.external_record_id} has no version number")
                return None
            
            # Compare versions
            if record.external_revision_id and str(current_version) == record.external_revision_id:
                self.logger.debug(f"Comment {record.external_record_id} has not changed at source (version {current_version})")
                return None
            
            self.logger.debug(f"Comment {record.external_record_id} has changed at source (version {record.external_revision_id} -> {current_version})")
            
            # A reply's parent is its parent comment, so the page comes from the payload.
            page_id = comment_data.get("pageId") or comment_data.get("blogPostId")
            parent_comment_id = comment_data.get("parentCommentId")
            if record.parent_record_type == RecordType.COMMENT:
                parent_comment_id = parent_comment_id or record.parent_external_record_id
            elif not page_id:
                page_id = record.parent_external_record_id
            if not page_id:
                # Without the page its restrictions can't be read; saving would open the comment to the space.
                self.logger.warning(f"Comment {record.external_record_id}: page not known; reindexing what is stored")
                return None

            # Transform comment to CommentRecord with existing record context
            comment_record = self._transform_to_comment_record(
                comment_data,
                str(page_id),
                record.external_record_group_id,
                "footer" if record.record_type == RecordType.COMMENT else "inline",
                str(parent_comment_id) if parent_comment_id else None,
                existing_record=record,
                parent_node_id=record.parent_node_id
            )

            if not comment_record:
                return None

            # Comments get their page's access
            permissions = await self._fetch_page_permissions(str(page_id))
            if permissions is None:
                self.logger.warning(f"Restrictions for {page_id} could not be read; reindexing what is stored")
                return None
            # Comments follow the page's access through inheritance.
            comment_record.inherit_permissions = True
            comment_record.rewrite_permissions = True
            return (comment_record, [])
            
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching comment {record.external_record_id}: {e}")
            return None
    
    async def _fix_legacy_mime_types(self, records: list[Record]) -> tuple[list[Record], list[Record]]:
        """
        Fix legacy records with text/html mime type by updating to application/blocks.
        
        Pages and blogposts created before the ADF-to-blocks migration have text/html
        stored in the DB. When stream_record is called, it returns blocks JSON, but the
        Kafka payload uses the stored mime type, causing indexing to treat blocks as HTML.
        
        Args:
            records: List of records to check and fix
            
        Returns:
            Tuple of (records_needing_fix, records_not_needing_fix)
        """
        records_to_fix = []
        records_ok = []
        
        for record in records:
            # Check if this is a page/blogpost with legacy HTML mime type
            is_page_or_blogpost = record.record_type in [
                RecordType.CONFLUENCE_PAGE,
                RecordType.CONFLUENCE_BLOGPOST
            ]
            has_html_mime = record.mime_type == MimeTypes.HTML.value
            
            if is_page_or_blogpost and has_html_mime:
                records_to_fix.append(record)
            else:
                records_ok.append(record)
        
        # Persist the mime type updates to database
        if records_to_fix:
            self.logger.debug(f"Updating {len(records_to_fix)} legacy records to application/blocks mime type")
            written = await self.data_entities_processor.mark_records_as_blocks(records_to_fix)
            # A record not written was deleted or trashed since it was read: it is left alone, its comments with it.
            records_to_fix = [r for r in records_to_fix if r.id in written]
            for record in records_to_fix:
                self._now_blocks[record.external_record_id] = record.record_type
                # Update the mime type to match what stream_record returns
                record.mime_type = MimeTypes.BLOCKS.value
                # The preview has no renderer for blocks; the page opens at its link instead.
                record.preview_renderable = False
            self.logger.debug(f"Successfully updated mime types for {len(records_to_fix)} records")
        
        return records_to_fix, records_ok
    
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
        """Transform Confluence comment data to CommentRecord entity.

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
                connector_name=Connectors.CONFLUENCE,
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
                is_dependent_node=True,
                parent_node_id=parent_node_id,
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Failed to transform comment: {e}")
            return None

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
    ) -> "ConfluenceConnector":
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
