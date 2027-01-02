"""
Notion Connector

Authentication: OAuth 2.0
"""

import base64
import bisect
import contextlib
import hashlib
import json
import logging
import math
import mimetypes
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from logging import Logger
from typing import Any, AsyncGenerator, AsyncIterator, Awaitable, Callable, Collection, Dict, List, Mapping, NoReturn, Optional, Sequence, Tuple, Union
from http import HTTPStatus
from urllib.parse import quote, unquote, urlparse
from uuid import uuid4

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    PermissionModel,
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.attributes.kit import (
    AttributeKit,
    DefinitionsPass,
    DefinitionsUnreadable,
    read_definitions,
)
from app.connectors.core.attributes.type_gen_floor import type_gen_floor
from app.connectors.core.constants import IconPaths
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    ReindexSuperseded,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider, TransactionStore
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.core.interfaces.connector.declaration import ConnectorDeclaration
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import (
    log_sync_finished,
    note_unread_parts,
    reset_unread_parts,
    unread_parts,
)
from app.connectors.core.sync_routing import (
    carry_stored_version,
    save_synced_records,
    synced,
)
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    in_connector_trash,
    is_live_record,
)
from app.services.notification.types import NotificationSeverity, NotificationType
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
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
from app.connectors.core.constants import CONNECTOR_NOTION_TEAM_ACCESS_INFO
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterType,
    IndexingFilterKey,
    load_connector_filters,
)
from app.connectors.sources.notion.block_parser import NotionBlockParser, property_items_fetcher
from app.connectors.sources.notion import property_attributes
from app.connectors.sources.notion.common.apps import NotionApp
from app.connectors.sources.notion.declaration import NOTION_DECLARATION
from app.models import entities
from app.connectors.utils.record_ids import new_record_id
from app.models.blocks import (
    Block,
    BlockComment,
    BlockContainerIndex,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockSubType,
    BlockType,
    ChildRecord,
    ChildType,
    CommentAttachment,
    DataFormat,
    GroupSubType,
    GroupType,
    TableRowMetadata,
)
from app.models.entities import (
    AppUser,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    SourcePerson,
    User,
    WebpageRecord,
)
from app.models.permission import Permission
from app.modules.attributes import keys as attribute_keys
from app.modules.attributes.catalog_store import CatalogRolledBack, GenerationalCatalogStore
from app.modules.attributes.values_pass import ChunkRead
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.sources.client.notion.notion import (
    NotionClient,
    NotionRESTClientViaOAuth,
    NotionRESTClientViaToken,
    notion_api_base_url,
)
from app.connectors.core.base.user_access import (
    ACCESS_MODE_FIELD,
    ACCESS_MODE_PER_USER,
    ACCESS_MODE_WORKSPACE,
    METHOD_CONNECTOR,
    METHOD_OAUTH,
    STATUS_REVOKED,
    UserConnection,
    is_per_user,
    get_connection,
    get_workspace_name,
    list_connections,
    delete_connection,
    delete_invite,
    delete_user_links,
    get_invite,
    get_members,
    list_invites,
    save_connection,
    save_invite,
    save_members,
    save_workspace_name,
    was_removed,
)
from app.connectors.core.base.user_access_invites import ConnectRequest, send_connect_request
from app.connectors.core.registry.types import CustomField
from app.connectors.sources.notion.per_user import (
    GRANTED_TYPES,
    NotionAccessError,
    acting_as,
    active_connection,
    check_token_workspace,
    other_workspace_message,
    parse_identity,
    refresh_connection,
    refresh_lock,
)
from app.connectors.sources.notion.row_properties import (
    PAGE_FORMAT,
    ROW_FORMAT,
    TABLE_NOTE,
    hide_page_references,
    is_row,
    render_row_properties,
    row_mark_of,
    shown_columns,
    with_row_mark,
)
from app.ee.permission_sync.notion_per_user import NotionPerUserPermissionsMixin, user_grant
from app.sources.external.notion.notion import NotionDataSource
from app.utils import error_class
from app.utils.api_call import ApiCallError
from app.utils.concurrency import gather_with_concurrency
from app.utils.credential_refresh_log import EVENT_CHECK_FAILED, log_refresh_failure
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import log_skipped_part
from app.utils.logging_fields import log_event
from app.utils.image_utils import get_extension_from_mimetype
from app.utils.public_http import (
    PublicFetchError,
    PublicFetchLimits,
    PublicFetchResponse,
    PublicUrlFetcher,
    ResponseTooLargeError,
    UnsafeUrlError,
)
from app.utils.streaming import create_stream_record_response, start_streaming_response, stream_content
from app.utils.url_redaction import redact_url
from app.utils.time_conversion import get_epoch_timestamp_in_ms, parse_timestamp
from app.connectors.core.base.error.stream_errors import (
    SOURCE_REFUSAL_HEADER,
    connector_not_ready,
    extract_source_status,
    is_source_outage,
    map_source_status,
    not_downloadable,
    not_found_at_source,
    raise_for_stream_fetch,
    to_stream_error,
)

# Notion OAuth URLs
# Note: Notion OAuth doesn't use traditional scopes. Permissions are configured
# when creating the integration in Notion's developer portal. The scope parameter
# below is a placeholder to satisfy the OAuth validator.
AUTHORIZE_URL = f"{notion_api_base_url()}/oauth/authorize"
TOKEN_URL = f"{notion_api_base_url()}/oauth/token"

# HTTP statuses on an image fetch that no amount of retrying will fix.
# 401/403 are deliberately absent: Notion serves images as S3 pre-signed URLs
# (X-Amz-Expires=3600), and an expired one answers 403. Treating that as
# permanent would drop the image for good; it needs a retry so the block is
# re-read with a fresh URL.
_PERMANENT_IMAGE_STATUSES = frozenset({404, 410, 415})

# A file or image a page points at by URL is fetched by this server on the user's say-so,
# so those fetches go through the SSRF-guarded fetcher with a size cap. Only files Notion
# itself hosts (type "file") are streamed directly.
_EXTERNAL_FILE_MAX_BYTES = 100 * 1024 * 1024
_IMAGE_MAX_BYTES = 20 * 1024 * 1024
_IMAGE_FETCH_CONCURRENCY = 4
# Bounds the per-block fan-out of comment and row lookups at stream time.
_STREAM_FETCH_CONCURRENCY = 5

# Notion answers 404 object_not_found both for "deleted" and for "not shared with this
# integration". Either way the integration can no longer read it, so with a token Notion just
# accepted it is out of scope and its record is deleted. Any other failure keeps the record.
_NOT_FOUND_STATUS = 404
_FORBIDDEN_STATUS = 403
_UNAUTHORIZED_STATUS = 401
# The incremental walk re-reads this much before its checkpoint: search indexes an edit late,
# so a page edited just before the last sync may only now sort above the watermark.
_WATERMARK_OVERLAP_MS = 10 * 60 * 1000
# A revision whose minute is this recent may still receive edits within the same minute
# (Notion truncates last_edited_time to the minute); it is marked open so the next sync,
# which sees the closed minute, re-indexes the page once more.
_OPEN_MINUTE_MS = 2 * 60 * 1000
_COMMENT_FETCH_CONCURRENCY = 3
_OAUTH_REQUIRED_SCOPES = (
    ("read_content", "Read content"),
    ("read_comment", "Read comments"),
)


# Waiting for indexing, which a filter turned off since must stop. Not a record indexing has
# reached: a save would erase its parsing state and failure reason, or race a live run.
_WAITING_FOR_INDEXING = frozenset((ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value))


# In per-person mode, why a page is not read. Stored as the record's reason; _reconcile_user_view queues it again by it.
_NOBODY_CONNECTED = "Nobody who can open this in Notion has connected their account yet."
_READERS_DISCONNECTED = "Someone who can open this in Notion needs to reconnect their Notion account."
_READ_REFUSALS = (_NOBODY_CONNECTED, _READERS_DISCONNECTED)


def _waits_for_a_reader(record: Record) -> bool:
    """Not queued yet, its event lost, or refused when nobody could read it."""
    return record.indexing_status == ProgressStatus.NOT_STARTED.value or (
        record.indexing_status == ProgressStatus.FAILED.value and any(r in (record.reason or "") for r in _READ_REFUSALS))


_INDEXING_FILTER_OF = {
    RecordType.WEBPAGE: IndexingFilterKey.PAGES,
    RecordType.DATASOURCE: IndexingFilterKey.DATABASES,
    RecordType.FILE: IndexingFilterKey.FILES,
}


def _indexing_status_outdated(record: Record, *, enabled: bool) -> bool:
    """Stored with indexing off while its filter now allows it, or waiting to be indexed while its
    filter now turns indexing off: only a save brings the status in line."""
    status = getattr(record, "indexing_status", None)
    status = getattr(status, "value", status)
    if enabled:
        return status == ProgressStatus.AUTO_INDEX_OFF.value
    return status in _WAITING_FOR_INDEXING


def notion_person(
    user: dict[str, Any] | None, bot_ids: Collection[str] = (), *, bots_known: bool = True,
) -> SourcePerson | None:
    """A Notion partial user ({object, id}, ``type`` only sometimes) as a SourcePerson. A partial user
    without its type is a bot when the user sync listed its id as one; while that list is incomplete
    (``bots_known`` False) such a user is left out, as it may be a bot read as a person."""
    if not isinstance(user, dict) or not user.get("id"):
        return None
    is_bot = user.get("type") == "bot" or user["id"] in bot_ids
    if not is_bot and user.get("type") is None and not bots_known:
        return None
    return SourcePerson(source_id=user["id"], is_service_account=is_bot)


# Notion rounds last_edited_time down to the minute
# (https://developers.notion.com/docs/historical-changelog, June 28, 2021).
_EDIT_MINUTE_MS = 60_000


def _row_read_version(edited_ms: int | None, read_ms: int) -> int | None:
    """The version a row read is stamped with: its edit minute plus how far into that minute it was read, capped at the
    minute's last millisecond. Two reads inside one minute get different versions, so a failed claim write after the
    second leaves the first one's values stale. Two capped reads share a version only when no edit came between them,
    since any later edit lands in a later minute and sorts above the cap."""
    if edited_ms is None:
        return None
    minute = edited_ms - edited_ms % _EDIT_MINUTE_MS
    # A clock behind Notion's, or an answer that predates an edit in that minute, can still give two reads one version.
    return max(edited_ms, minute + min(max(read_ms - minute, 0), _EDIT_MINUTE_MS - 1))


def _edit_part(revision: str | None) -> str | None:
    """A revision without the comment digest or row marker: the part last_edited_time sets."""
    return revision.split("|", 1)[0] if revision else revision


_UNREAD_MARK = "unread"
_COMMENT_DIGEST_PREFIX = "comments:"
# What a read of every comment of a page that found none writes in place of a digest (which is hex).
_COMMENTS_NONE = f"{_COMMENT_DIGEST_PREFIX}none"
# Notion answered 403 on some of the page's comments (the integration lacks Read comments, or the reader cannot see
# them): unknown, not none, and the run says how many. A 404 (a block gone meanwhile) leaves no part at all.
_COMMENTS_REFUSED = f"{_COMMENT_DIGEST_PREFIX}refused"
# The reason a run shows when a parent page that was not synced yet could not be checked with Notion.
_PLACEHOLDER_UNCHECKED = "Some pages whose parent page was not synced yet could not be checked with Notion."
# A run whose database row values were not stored: they read as unknown until the rows are read again.
_ROW_VALUES_UNSTORED = "Some database row values could not be stored; they read as unknown until read again."
# A page moved out of a database whose old values could not be cleared, nor the page marked to be read again.
_CLEARS_UNSAVED = "Some pages moved out of a database could not be cleared of their old values."


def _as_unread(revision: str | None) -> str:
    """The revision of a page saved before its blocks and comments could be read: the next sync walks it again.

    Without the open-minute mark, which would make the page look edited once the minute closes."""
    return f"{(_edit_part(revision) or '').removesuffix('#open')}|{_UNREAD_MARK}"


def _is_unread(revision: str | None) -> bool:
    return _UNREAD_MARK in (revision or "").split("|")[1:]


def _comments_read_as_none(revision: str | None) -> bool:
    """True only for a revision a read of every comment it covers wrote when it found none. A revision without a
    comment part says nothing: a placeholder promoted, or a page saved before this part was written, had none read.
    With the page's block comments owed, that read covered its own comments, as its stream does."""
    return _COMMENTS_NONE in (revision or "").split("|")[1:]


def _reads_own_comments_only(revision: str | None) -> bool:
    """True for a page whose stored read covered its own comments, in full, and not its blocks': its stream, its next
    read and a prune all leave the blocks' comments to the owed pass. An owed page whose comments a refusal left
    unknown is not one: the re-check that kept its mark read some blocks' comments, which only a read of them all
    may drop."""
    return _owes_block_comments(revision) and _comments_read(revision)


def _without_comments_read(revision: str | None) -> str | None:
    """``revision`` without the comment part its stream would skip a read for: ``comments:none``, and on a page that
    owes its block comments any comment part (it covers the page's own comments only). The owed mark stays."""
    if not revision:
        return revision
    own_only = _reads_own_comments_only(revision)
    head, *parts = revision.split("|")
    return "|".join([head, *(p for p in parts if not (p == _COMMENTS_NONE or (own_only and _is_comments_read_part(p))))])


# A page first saved with its own comments read, but not its blocks': Notion has no way to find which
# blocks carry comments, so reading them costs a request per block, most of a first sync. The comment
# re-check reads them later; until then the page's text holds its body and its own comments.
_BLOCK_COMMENTS_OWED = "bc:owed"


def _owes_block_comments(revision: str | None) -> bool:
    return _BLOCK_COMMENTS_OWED in (revision or "").split("|")[1:]


def _with_block_comments_owed(revision: str | None) -> str | None:
    return f"{revision}|{_BLOCK_COMMENTS_OWED}" if revision else revision


def _is_comments_read_part(part: str) -> bool:
    """A digest or ``comments:none``; ``comments:refused`` says they are unknown."""
    return part.startswith(_COMMENT_DIGEST_PREFIX) and part != _COMMENTS_REFUSED


def _comments_read(revision: str | None) -> bool:
    """True for a revision whose read saw every comment it covers (a digest, or none). Without one, a read was refused
    somewhere: a re-check of an owed page may have read some blocks' comments, so its stream asks for them all."""
    return any(_is_comments_read_part(p) for p in (revision or "").split("|")[1:])


def _holds_comments(revision: str | None) -> bool:
    """True for a revision whose page is indexed with comments: a digest, not ``comments:none``."""
    return _comments_read(revision) and not _comments_read_as_none(revision)


def _with_comments_refused(revision: str) -> str:
    """``revision`` of a page indexed while Notion refused its comments: ``comments:refused`` in place of its comment
    part, and its blocks' comments owed, so the owed pass reads it again within its budget, before the rotation would."""
    head, *parts = revision.split("|")
    kept = [p for p in parts if p != _BLOCK_COMMENTS_OWED and not p.startswith(_COMMENT_DIGEST_PREFIX)]
    return "|".join([head, *kept, _COMMENTS_REFUSED, _BLOCK_COMMENTS_OWED])  # the order a read writes them in


def _is_comment_attachment_id(external_id: str | None) -> bool:
    return (external_id or "").startswith(("ca_", "comment_attachment_"))


def _as_indexed(revision: str | None) -> str | None:
    """``revision`` without the parts that say what is still to read, not what was indexed."""
    if not revision:
        return revision
    return "|".join(p for p in revision.split("|") if p not in (_BLOCK_COMMENTS_OWED, _COMMENTS_NONE))


def _read_in_full(records: list[tuple[Record, list[Permission]]] | None) -> bool:
    """False when ``_records_for_search_object`` could not read the object, saved or not."""
    return records is None or (bool(records) and not _is_unread(records[0][0].external_revision_id))


def _with_comment_digest(
    revision: str | None, comments_by_block: dict[str, list[tuple[dict[str, Any], str]]]
) -> str | None:
    """``revision`` with a digest of the page's comments (ids and edit times) appended, or the mark that it has none."""
    stamps = sorted(
        f"{comment.get('id')}@{comment.get('last_edited_time')}"
        for items in comments_by_block.values() for comment, _ in items
    )
    if not revision:
        return revision
    if not stamps:
        return f"{revision}|{_COMMENTS_NONE}"
    digest = hashlib.sha256("\n".join(stamps).encode()).hexdigest()[:16]
    return f"{revision}|{_COMMENT_DIGEST_PREFIX}{digest}"


def _user_email(user: object) -> str:
    """A Notion user object's email, or "" when it shows none."""
    if not isinstance(user, dict):
        return ""
    email = (user.get("person") or {}).get("email")
    return email.strip() if isinstance(email, str) else ""


def _origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of a URL, the port defaulted by scheme; None when it has none."""
    try:
        parsed = urlparse(url)
        port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    except ValueError:
        return None
    if not parsed.hostname or port is None:
        return None
    return parsed.scheme, parsed.hostname, port


def _failure_summary(error: BaseException) -> str:
    """A sync error for a notification: the HTTP status and Notion's error ``code``, not the raw
    body, whose ``request_id`` differs every time and would defeat the notification de-dup."""
    text = str(error)
    status = re.search(r"HTTP (\d{3})", text)
    if not status:
        return text[:200]
    code = re.search(r'"code"\s*:\s*"(\w+)"', text)
    return f"Notion answered HTTP {status.group(1)}" + (f" ({code.group(1)})" if code else "")


class _BlockListingFailed(ApiCallError):
    """Notion did not list the children of ``block_id`` (a page's own id for its top level)."""

    def __init__(self, block_id: str, message: str, status_code: int | None) -> None:
        super().__init__(message, status_code)
        self.block_id = block_id


def _is_lasting_refusal(error: BaseException, page_id: str) -> bool:
    """Notion refused one part of the page, and will refuse it again.

    Anything else may be an outage that hits every page alike: a rate limit, a 5xx, a timeout, a 401 or an
    error without a status. So may a 403 for the page itself, and a 404 for it says that it is gone."""
    status = extract_source_status(error)
    if status in (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
        return getattr(error, "block_id", page_id) != page_id
    return status in (HTTPStatus.BAD_REQUEST, HTTPStatus.UNPROCESSABLE_ENTITY)


class _RecordGone:
    """Sentinel: the source object is definitively unreachable (404).

    Distinct from ``None``, which every caller already reads as "unchanged, reindex it".
    Conflating the two is what re-published a reindex event for a 404 page on every pass.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<RECORD_GONE>"


RECORD_GONE = _RecordGone()


@dataclass(frozen=True)
class _PropertyRead:
    """The property definitions one run reads row values with, taken before its page reads and used for both a row's
    values and their stamp. A reindex runs beside a sync on the same instance: values parsed from a page fetched under
    one catalog must not be stamped with the type generation of a catalog a sync saved after the fetch, or a value read
    under the old type would read as current.

    ``read``: the definitions were read, so row values can be parsed. ``gen_read``: ``defs.read_gen`` is the scope's,
    taken before the page reads. A clear (a page that is no longer a row) needs only that number, so it is written
    while the definitions are unread; without the number it is not written, and the pages are read again."""

    defs: DefinitionsPass = field(default_factory=lambda: DefinitionsPass(()))
    read: bool = False
    gen_read: bool = False


@dataclass
class _CommentRecheck:
    """One run's comment re-check: the pages it reads, once, whoever they are read as."""

    plan: list[str]
    after: str
    at: int
    carried: frozenset[str]  # the plan's pages that an earlier run left to be read
    written: dict[str, Any] | None = None


class ReindexIncomplete(RuntimeError):
    """A reindex queued every record, but could not mark some pages' comments for a fresh read: it reports a failure."""


class _DatabaseGone(Exception):
    """Notion returned a definitive 404/trash for a database container."""


class _DatabaseArchived(_DatabaseGone):
    """The database reads, and Notion says it is archived or in the trash."""


class ClaimClearsLost(RuntimeError):
    """A claim clear failed, and saving its pages as unread so a later sync clears them failed too."""


class _DatabaseUnavailable(RuntimeError):
    """Notion could not answer for a database right now (429, 5xx, unusable payload)."""


class _WorkspaceNotCleared(Exception):
    """Back in workspace mode, a page only one person may open may still be stored: the workspace stays closed."""


class UnconvertibleImageError(Exception):
    """An image that will never convert: the SVG converter is unavailable, or the
    object is permanently gone or of an unsupported type.

    Retrying the record cannot fix it, so the page is streamed without the image
    rather than failing forever — a single bad image used to make the whole page
    permanently unstreamable, and the indexing pipeline retried it in a loop.

    Kept deliberately narrow. Anything that might merely be a bad moment — an
    expired signed URL, a truncated body, a proxy error page — must stay a plain
    exception so the record is retried, because a misclassification here loses
    the image silently and forever.
    """

@ConnectorBuilder("Notion")\
    .in_group("Notion")\
    .with_description("Sync pages, databases, and users from Notion")\
    .with_categories(["Knowledge Management", "Collaboration"])\
    .with_resilience_config(
        rate_limit=3,        # Notion allows ~3 requests/second average per integration
        max_retries=3,       # 4 attempts total
        base_delay=1.0,
        max_delay=60.0,
    )\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Notion",
            authorize_url=AUTHORIZE_URL,
            token_url=TOKEN_URL,
            redirect_uri="connectors/oauth/callback/Notion",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=["read_content"],  # Placeholder: Notion uses capabilities, not URL scopes
                agent=[]
            ),
            fields=[
                CommonFields.client_id("Notion OAuth App"),
                CommonFields.client_secret("Notion OAuth App")
            ],
            icon_path=IconPaths.connector_icon(Connectors.NOTION.value),
            app_group="Notion",
            app_description="OAuth application for accessing Notion API",
            app_categories=["Knowledge Management", "Collaboration"],
            additional_params={}
        ),
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            AuthField(
                name="apiToken",
                display_name="Internal Integration Secret",
                placeholder="ntn_...",
                description=(
                    "Internal integration secret from notion.so/my-integrations. "
                    "Personal access tokens are not supported — the workspace is identified "
                    "from the integration's bot user."
                ),
                field_type="PASSWORD",
                required=True,
                max_length=2000,
                is_secret=True,
            )
        ])
    ])\
    .with_info(CONNECTOR_NOTION_TEAM_ACCESS_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.NOTION.value))
        # Names the personal alternative the info text points at. required=False:
        # Notion team setup needs no admin access, so this only supplies the link.
        .with_admin_access_required(False, personal_connector_type="Notion Personal")
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Notion OAuth Setup",
            "https://developers.notion.com/docs/authorization",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/notion/notion',
            'pipeshub'
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
        .with_sync_field_group("access", "Access")
        .add_sync_custom_field(CustomField(
            name=ACCESS_MODE_FIELD,
            group="access",
            hide_optional_marker=True,
            display_name="Who can see synced pages",
            description=(
                "Only people who connect their Notion account: each person finds only the pages they share "
                "from that account, and people who have not connected find nothing.\n"
                "Notion workspace members in your organization: matched by email, Notion guests not "
                "included.\n"
                "After a change, search results update at the next sync. Switching to connected people only "
                "can stop pages opening right away."
            ),
            field_type="SELECT",
            # New connectors only. One saved without a value stays in workspace mode (``access_mode``).
            default_value=ACCESS_MODE_PER_USER,
            options=[ACCESS_MODE_PER_USER, ACCESS_MODE_WORKSPACE],
            option_labels={
                ACCESS_MODE_PER_USER: "Only people who connect their Notion account",
                ACCESS_MODE_WORKSPACE: "Notion workspace members in your organization",
            },
        ))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        # Indexing filters
        .add_filter_field(FilterField(
            name="pages",
            display_name="Index Pages",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of Notion pages",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="databases",
            display_name="Index Databases",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of Notion databases",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="files",
            display_name="Index Files",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of files (attachments and comment attachments)",
            default_value=True
        ))
    )\
    .build_decorator()
class NotionConnector(NotionPerUserPermissionsMixin, BaseConnector):
    """Notion connector for syncing pages, databases, and users."""

    # Constants for external_record_id parsing
    MIN_PARTS_NEW_FORMAT = 2  # Minimum parts for ID format: {id}_{hash}
    # Notion API page size for users/search pagination (the API max). One search page is
    # one on_new_records batch, so this also bounds a batch.
    _SYNC_PAGE_SIZE = 100
    # The workspace record group's name when Notion gives none (a user-owned OAuth bot).
    _DEFAULT_WORKSPACE_NAME = "Notion workspace"
    # Times a sync may restart a search whose cursor Notion invalidated mid-walk.
    _SEARCH_CURSOR_RESTART_LIMIT = 3
    # Above the connector's own rate_limit=3 the limiter just serializes them anyway.
    _PLACEHOLDER_SWEEP_CONCURRENCY = 3
    _UNCLEAR_ANSWERS_LIMIT = 10
    # Runaway backstop only — `visited` already guarantees termination.
    _PLACEHOLDER_SWEEP_SAFETY_MAX = 10000
    # Pages whose comments are re-read per run, in rotation (see _recheck_page_comments): every page
    # about once a day, sized by the time since the last run's re-check, within these bounds.
    # shortcut: a run reads at most the max, so above that a cycle takes (pages / max) runs and a
    # comment change waits for the rotation; upgrade to comment webhooks.
    _COMMENT_RECHECK_PAGES_PER_SYNC = 15
    _COMMENT_RECHECK_MAX_PAGES_PER_SYNC = 500
    _COMMENT_RECHECK_CYCLE_MS = 24 * 60 * 60 * 1000
    # Assumed when the sync point does not say when the last re-check ran.
    _COMMENT_RECHECK_UNTIMED_MS = 60 * 60 * 1000
    # Times a run tries one page, so a page one person cannot read may still be read as another.
    _COMMENT_RECHECK_TRIES_PER_RUN = 2
    # Pages the owed pass reads between two saves: what a restart loses, and what it holds in memory.
    _OWED_SAVE_PAGES = 25
    # The owed pages an owed read tried and that still owe them, kept in the re-check's point to read after the others.
    _OWED_FAILED_MAX = 1000
    # Notion's average limit per connection (https://developers.notion.com/reference/request-limits), as the
    # connector declares it. The owed block comments a run reads cost at most half of what the time since the
    # last run allows, so the walk and the rest of the next run keep the other half.
    _REQUESTS_PER_S = 3
    _OWED_SHARE_OF_INTERVAL = 0.5
    # Pages with comments whose sync-time comments are kept for the stream that indexes them. A page
    # with none needs no slot: its revision says so, and its stream reads no comments at all.
    _SYNC_COMMENTS_CACHE_MAX = 20000
    # A page is read whole before it is sent, slowly when Notion throttles: indexing downloads may be padded.
    pads_slow_streams = True
    # Row values the sync keeps for the streams to come, as JSON text; in memory they take a few times this.
    _ROW_CACHE_MAX_BYTES = 32 * 1024 * 1024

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
        """Initialize the Notion connector."""
        super().__init__(
            NotionApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        # Client instances
        self.notion_client: Optional[NotionClient] = None
        self.data_source: Optional[NotionDataSource] = None
        self.connector_id: str = connector_id

        # Initialize sync points for incremental sync
        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider,
            )

        self.pages_sync_point = _create_sync_point(SyncDataPointType.RECORDS)

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # Tracking state for deduplication
        # Workspace information from bot owner
        self.workspace_id: Optional[str] = None
        self._bot_user_ids: set[str] = set()  # from the user sync; marks a page's untyped partial users
        self._bot_ids_complete = False  # every page of the user listing was read
        # This run's user listing, for the authenticator's link; None until the user sync builds one.
        self._user_listing: SourceUserListing | None = None
        self.workspace_name: Optional[str] = None
        # Set during a sync when part of the source was not read (a walk cut short, a page
        # whose attachments or comments failed, a user read that stopped early). Read by
        # full_sync_coverage() and the end-of-sync warning; reset at the start of each sync.
        self._sync_incomplete: bool = False
        # Set when a walk starts from a checkpoint: it reads only recent edits by design, so a full sync that
        # did so must not unlink the rest, but nothing failed and the run is not shown as incomplete.
        self._walked_from_checkpoint: bool = False
        # Why this run is incomplete, in words a person can act on, and how often; logged and shown on the card.
        self._incomplete_reasons: dict[str, int] = {}
        # A read that failed where what is stored of it was noted kept, so a full sync still unlinks the rest: the
        # run is complete for unlinking but not shown as a success.
        self._read_failed: bool = False
        self._failed_pages: set[str] = set()
        # Pages whose claim clear and unread mark both failed: their new parent and revision are stored, so the reconcile
        # pass does not select them again and the walk may not. Reported apart from ``_failed_pages``, which are retried.
        self._clears_unsaved: set[str] = set()
        # This run's data source properties as catalog attributes (`_load_property_definitions`); none until read.
        # Only a sync sets it: a reindex reads with its own copy (`_PropertyRead`).
        self._property_read = _PropertyRead()
        # Data sources whose rows changed (their table record is re-indexed after the walks), and
        # the ones the data source walk saved anew this sync, which need no second save.
        self._touched_data_sources: set[str] = set()
        # Pages one pass (of one user, in per-user mode) failed to read: the reconcile step does not try them again.
        self._failed_this_pass: set[str] = set()
        self._persisted_touched: list[str] = []
        self._fresh_data_sources: set[str] = set()
        # Pages whose blocks and comments this sync already read: the comment recheck skips them.
        self._walked_pages: set[str] = set()
        # The same across the whole run, once saved; with the re-check's plan and its tries per page.
        self._comments_saved: set[str] = set()
        # Ids whose comments the reader of the last walk was not allowed to see: not read, not "none".
        self._comments_refused: set[str] = set()
        # Pages this run saved with their block comments owed: the run's status says how many.
        self._block_comments_deferred: set[str] = set()
        # Pages whose comments Notion refused this run with a 403, and nobody else's pass read: the run says how many.
        self._comments_forbidden: set[str] = set()
        # Whether each page this run read still owes its block comments, over what a listing snapshot says.
        self._owed_read: dict[str, bool] = {}
        # Requests the owed block comments may still cost this run (None: not planned yet), and every
        # block-listing and comments request the connector made, which that budget is spent from.
        self._owed_budget: int | None = None
        # The re-check's point as this run first read it (None: not read yet).
        self._recheck_point_read: dict[str, Any] | None = None
        # Owed pages an owed read tried and that still owe them (it failed or was refused), oldest attempt first, as
        # the re-check's point keeps them: read after the others, in that order. An ordered set (a dict's keys): a
        # page tried again moves to the end; a read in full takes it off.
        self._owed_failed: dict[str, None] | None = None
        # The queue as this run last stored it, or read it when it stored none.
        self._owed_failed_stored: tuple[str, ...] = ()
        # Stored file ids by page, read once a run when an owed page the pass did not read must be kept.
        self._stored_files_by_page: dict[str, list[str]] | None = None
        self._requests = 0
        self._recheck: _CommentRecheck | None = None
        self._recheck_tries: Counter[str] = Counter()
        # Counts and ids of the person's pass now running, for its log line.
        self._pass_stats: dict[str, Any] = {}
        # page id -> (revision, comments_by_block) the sync read; the stream indexing that
        # revision uses them instead of one comments call per block again.
        self._sync_comments: dict[str, tuple[str | None, dict[str, list[tuple[dict[str, Any], str]]]]] = {}
        # Per-user mode, database rows: page id -> (revision, shown properties) the sync listed, so the
        # stream needs no page read.
        self._row_properties: dict[str, tuple[str | None, dict[str, Any] | None, int]] = {}
        self._row_properties_bytes = 0
        # Per-user mode (a team connector only): each user's own credential decides what they see.
        self._per_user = False
        # One client per user credential, so concurrent calls never share a mutable token.
        self._user_clients: dict[str, NotionClient] = {}

    def _oauth_config_type(self) -> str:
        """Key this connector's shared OAuth apps are stored under.

        Must match ``_get_oauth_config_path`` in the connectors router, which
        normalizes the connector type the same way — otherwise a variant such as
        Notion Personal looks up its ``oauthConfigId`` in the wrong list and
        silently falls back to empty credentials.
        """
        name = self.connector_name
        return (name.value if isinstance(name, Connectors) else str(name)).lower().replace(" ", "")

    async def init(self) -> bool:
        """Initialize the Notion connector with credentials and client."""
        try:
            self.logger.info("🔧 Initializing Notion Connector...")

            # Re-initialising a live connector would otherwise strand the previous
            # keep-alive pool. self.resilience is cached on the instance, so the
            # rate limiter and any armed backoff survive the client swap.
            await self._close_client()

            # Build client from services
            self.notion_client = await NotionClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
                resilience=self.resilience,
                connector_type=self._oauth_config_type(),
            )

            # Initialize data source
            self.data_source = NotionDataSource(self.notion_client)

            self.logger.info("✅ Notion connector initialized successfully")
            return True

        except Exception as e:
            self.logger.error(f"❌ Failed to initialize Notion connector: {e}", exc_info=True)
            return False

    async def _assert_required_capabilities(self, datasource: NotionDataSource) -> None:
        """Require the capabilities a sync cannot do without.

        OAuth: ``read_content`` and ``read_comment`` from introspect. Internal API tokens
        have no scope list, so the same capabilities are probed with a call each.
        """
        client = self.notion_client.get_client() if self.notion_client else None
        if not isinstance(client, NotionRESTClientViaOAuth):
            await self._assert_api_token_capabilities(datasource)
            return
        if not client.access_token:
            return

        try:
            payload = await client.introspect_access_token(client.access_token)
            # An expired access token reads as inactive: refresh it once before asking for a
            # re-authorization, as a 401 would.
            if payload.get("active") is False and await self._refresh_after_unauthorized():
                await self._get_fresh_datasource()
                payload = await client.introspect_access_token(client.access_token)
        except Exception as e:
            self.logger.warning("Notion OAuth introspect failed: %s", e)
            raise ConnectorInitError(
                "Could not validate Notion OAuth token capabilities. "
                "Re-authorize this connector."
            ) from e

        if payload.get("active") is False:
            raise ConnectorInitError(
                "Notion OAuth token is no longer active. Re-authorize this connector."
            )
        scopes = str(payload.get("scope") or "").split()
        missing = [
            label
            for scope, label in _OAUTH_REQUIRED_SCOPES
            if scope not in scopes
        ]
        if missing:
            names = " and ".join(missing)
            noun = "capability" if len(missing) == 1 else "capabilities"
            raise ConnectorInitError(
                f"Notion token is missing the {names} {noun}. "
                f"Enable {names} on the integration and re-authorize this connector."
            )

    async def _assert_api_token_capabilities(self, datasource: NotionDataSource) -> None:
        """Probe an internal integration's capabilities; raise ConnectorInitError naming a missing one.

        Without "Read user information including email addresses" every member is skipped, so
        nobody in the workspace gets access; without "Read comments" every page is indexed with
        its comments missing. Both fail silently in a sync, so they are refused here. A probe that
        fails for another reason (a rate limit, an empty workspace) proves nothing and passes.
        """
        missing: list[str] = []
        unauthorized = False
        try:
            users = await datasource.list_users(page_size=10)
            unauthorized = getattr(users, "status_code", None) == _UNAUTHORIZED_STATUS
            if getattr(users, "status_code", None) == _FORBIDDEN_STATUS:
                missing.append("Read user information including email addresses")
            elif users and users.success and users.data:
                people = [
                    u for u in (users.data.json() or {}).get("results", [])
                    if isinstance(u, dict) and u.get("type") == "person" and u.get("id")
                ]
                # A member may hide their email: missing only when nobody listed shows one, and the
                # first one's own record (which _sync_users also falls back to) shows none either.
                if people and not any(_user_email(p) for p in people):
                    detail = await datasource.retrieve_user(people[0]["id"])
                    payload = detail.data.json() if detail and detail.success and detail.data else None
                    if isinstance(payload, dict) and not _user_email(payload):
                        missing.append("Read user information including email addresses")
            pages = await datasource.search(request_body={
                "filter": {"property": "object", "value": "page"}, "page_size": 1,
            })
            if getattr(pages, "status_code", None) == _FORBIDDEN_STATUS:
                missing.append("Read content")
            results = (pages.data.json() or {}).get("results", []) if pages and pages.success and pages.data else []
            if results and isinstance(results[0], dict) and results[0].get("id"):
                comments = await datasource.retrieve_comments(block_id=results[0]["id"], page_size=1)
                if getattr(comments, "status_code", None) == _FORBIDDEN_STATUS:
                    missing.append("Read comments")
        except Exception as e:
            self.logger.warning("Notion capability probe could not finish: %s", e)
        if unauthorized:
            raise ConnectorInitError(
                "Notion rejected the API token: it is invalid or was revoked. Paste a current "
                "integration secret from notion.so/my-integrations, then sync again."
            )
        if missing:
            names = " and ".join(missing)
            raise ConnectorInitError(
                f"The Notion integration is missing the {names} capability. Enable it on the "
                "integration at notion.so/my-integrations, then sync again."
            )

    async def test_connection_and_access(self) -> bool:
        """Test connection and access to Notion API."""
        try:
            if not self.notion_client:
                self.logger.error("Notion client not initialized")
                return False

            datasource = await self._get_fresh_datasource()
            await self._assert_required_capabilities(datasource)

            # API tokens have no introspect payload — only confirm Notion accepts them.
            client = self.notion_client.get_client() if self.notion_client else None
            if not isinstance(client, NotionRESTClientViaOAuth):
                response = await datasource.retrieve_bot_user()
                if not response or not response.success:
                    self.logger.error(
                        "Connection test failed: %s",
                        response.error if response else "No response",
                    )
                    return False

            self.logger.info("✅ Notion connector connection test passed")
            return True

        except ConnectorInitError:
            raise
        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error(f"Connection test failed: {e}", exc_info=True)
            return False

    async def _register_authenticated_identity(self, datasource: NotionDataSource) -> None:
        """Record which source account this connector is authenticated as, so a creator whose
        PipesHub email differs still resolves that account's permissions for this connector.
        Only an OAuth bot is owned by a person; an integration secret's bot belongs to the
        workspace, so there is no account to link."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(self._user_listing)
        client = self.notion_client.get_client() if self.notion_client else None
        if not isinstance(client, NotionRESTClientViaOAuth):
            return
        owner: dict[str, Any] = {}
        try:
            response = await datasource.retrieve_bot_user()
            if response and response.success and response.data:
                bot_user = response.data.json()
                if isinstance(bot_user, dict):
                    owner = ((bot_user.get("bot") or {}).get("owner") or {}).get("user") or {}
        except Exception as e:
            self.logger.debug("Could not read the Notion user who authorized this connector: %s", e)
            return
        email = (owner.get("person") or {}).get("email")
        await self.register_authenticated_source_user(
            email.strip() if isinstance(email, str) else None, owner.get("id"),
            listing=self._user_listing,
        )

    async def run_sync(self) -> None:
        """Run one sync; after a 401 on an OAuth token, refresh it once and run again.

        Notion's token response carries no ``expires_in``, so the refresh service never
        refreshes on a schedule: a 401 is the only signal that the access token expired.
        A failed sync is reported as a notification and re-raised.
        """
        unread_before = unread_parts()
        try:
            await self._run_sync_once()
        except Exception as first:
            error = first
            if self._is_unauthorized(first) and await self._refresh_after_unauthorized():
                self.logger.info("Notion: retrying the sync once with the refreshed access token")
                reset_unread_parts(unread_before)
                try:
                    await self._run_sync_once()
                    return
                except Exception as retry_error:
                    error = retry_error
            await self._notify_sync_failure(error)
            raise error from None

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A sync that skipped part of the source (a walk cut short, a page whose attachments or
        comments failed, a user read that stopped early) did not see it, and what it did not see
        cannot be told apart from what Notion removed, so nothing is unlinked after it (Jira
        Cloud does the same)."""
        return FullSyncCoverage(
            complete=not (self._sync_incomplete or self._walked_from_checkpoint),
            read_failed=self._sync_incomplete or self._read_failed,
        )

    def _mark_incomplete(self, reason: str) -> None:
        """Part of Notion was left unread this run, for ``reason``: a sentence the connector's card shows."""
        self._sync_incomplete = True
        self._incomplete_reasons[reason] = self._incomplete_reasons.get(reason, 0) + 1

    def _mark_read_failed(self, reason: str) -> None:
        """A read failed but what is stored of it was kept, so a full sync may still unlink the rest; shown like
        :meth:`_mark_incomplete`."""
        self._read_failed = True
        self._incomplete_reasons[reason] = self._incomplete_reasons.get(reason, 0) + 1

    def _report_incomplete_reasons(self) -> None:
        """Log each reason this run left part of Notion unread, once, and hand them to the connector's card."""
        for reason, count in self._incomplete_reasons.items():
            log_event(self.logger, "notion.sync.part_unread", level=logging.WARNING, reason=reason, count=count)
        if self._incomplete_reasons:
            self.last_sync_summary = {"skipped": " ".join(
                reason if count == 1 else f"{reason} ({count} times)" for reason, count in self._incomplete_reasons.items()
            )}
        if self._block_comments_deferred:
            # Not a part left unread: the page is indexed, and the comment re-check reads its blocks' comments.
            pages = len(self._block_comments_deferred)
            log_event(self.logger, "notion.block_comments.owed", connector_id=self.connector_id, pages=pages)
            self.last_sync_summary = {**(self.last_sync_summary or {}), "blockCommentsPending": pages}
        if self._comments_forbidden:
            # Indexed without those comments, and never as "none": a stream, and a later read, ask for them again.
            pages = len(self._comments_forbidden)
            log_event(self.logger, "notion.comments.refused", level=logging.WARNING, connector_id=self.connector_id,
                      pages=pages)
            self.last_sync_summary = {**(self.last_sync_summary or {}), "commentsUnread": pages}

    async def _notify_comments_refused(self) -> None:
        """Once per run, tell the admins that Notion refuses comments, and what to do about it."""
        if not self._comments_forbidden:
            return
        # No page count: the platform holds back a repeat of the same text, and a count changes from run to run.
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title=f"{self.display_name}: couldn't read some comments",
            message=(
                "Notion refused to show the comments of some pages, so those comments may be missing from search "
                "or out of date. "
                + ('A connected person\'s Notion access may lack "Read comments": enable it on the integration or '
                   "token they connected with, or ask them to reconnect their Notion account."
                   if self._per_user else
                   'Enable "Read comments" on the integration in Notion, or reconnect this connector.')
            ),
        )

    @staticmethod
    def _is_unauthorized(error: BaseException) -> bool:
        return f"HTTP {_UNAUTHORIZED_STATUS}" in str(error)

    async def _refresh_after_unauthorized(self) -> bool:
        """After a 401: refresh an OAuth access token once (Zendesk does the same); False for an
        API token, or when there is nothing to refresh with."""
        connection = active_connection()
        if connection is not None:
            # Reading as a connected user: refresh their sign-in, never the connector's own.
            return await self._refresh_user_token(connection) is True
        return await self._refresh_connector_token()

    async def _refresh_connector_token(self) -> bool:
        """Refresh the connector's own OAuth token once; False for an API token or nothing to refresh with."""
        client = self.notion_client.get_client() if self.notion_client else None
        if not isinstance(client, NotionRESTClientViaOAuth):
            return False
        try:
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config", use_cache=False
            )
            credentials = (config or {}).get("credentials") or {}
            stored = credentials.get("access_token")
            if stored and stored != client.access_token:
                return True  # another process already refreshed it; _get_fresh_datasource picks it up
            refresh_token = credentials.get("refresh_token")
            refresh_service = startup_service.get_token_refresh_service()
            if not refresh_token or not refresh_service:
                self.logger.error("Notion: 401 and no refresh token or refresh service to recover with")
                return False
            name = self.connector_name
            token = await refresh_service.refresh_now(
                self.connector_id, name.value if isinstance(name, Connectors) else str(name), refresh_token
            )
        except SecretUnavailable:
            raise
        except Exception as e:
            log_refresh_failure(self.logger, EVENT_CHECK_FAILED, e)
            return False
        return bool(token and getattr(token, "access_token", None))

    async def _notify_sync_failure(self, error: BaseException) -> None:
        unauthorized = self._is_unauthorized(error) or isinstance(error, ConnectorInitError)
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR if unauthorized else NotificationType.CONNECTOR_SYNC_ERROR,
            severity=NotificationSeverity.ERROR,
            title=f"{self.display_name}: sync failed",
            message=(
                f"The Notion sync stopped: {_failure_summary(error)}. "
                + ("Reconnect the connector or check the integration's capabilities."
                   if unauthorized else "Recent Notion changes may not be reflected yet; run the sync again.")
            ),
        )

    async def _run_sync_once(self) -> None:
        """
        Run full synchronization of Notion data.

        Sync order:
        1. Users
        2. All Data Sources (via Search API)
        3. All Pages (via Search API)
        - a. All Page Attachments
        - b. All Page Comments (with their attachments)
        4. Reconcile with the source: delete what Notion no longer shows, sync what it shows
           but PipesHub does not hold

        Note: Search API returns ALL pages/data_sources regardless of hierarchy.
        Parent relationships are preserved in the response data.
        """
        org_id = self.data_entities_processor.org_id
        self.logger.info(f"🚀 Starting Notion sync for org: {org_id}")
        self._forget_last_run()
        self._user_listing = None
        await self.drop_authenticator_link_if_listed()

        if await self._load_access_mode():
            await self._run_per_user_sync()
            await self._notify_comments_refused()
            self._report_incomplete_reasons()
            return

        datasource = await self._get_fresh_datasource()
        await self._assert_required_capabilities(datasource)
        # The token's own workspace, every run: a token swapped for one from another
        # workspace must not keep writing under the old workspace group.
        await self._ensure_workspace_from_bot(refresh=True)
        try:
            if self.workspace_id:
                await self._create_workspace_record_group()

            # Load filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "notion", self.connector_id, self.logger
            )

            # Step 1: Sync users
            async with self.removing_listed_authenticator_link_on_failure():
                await self._sync_users()
        except _WorkspaceNotCleared as e:
            # The user step would open the workspace, and the walks would save pages that inherit from it.
            self._mark_incomplete(f"The workspace cannot see its pages yet: {e} The next sync tries again.")
            note_unread_parts()
            self._report_incomplete_reasons()
            return
        await self._register_authenticated_identity(datasource)

        await self._walk_records()

        await self._finish_sync()
        log_sync_finished(self.logger, "✅ Notion", items_to_retry=len(self._failed_pages))

    async def _walk_records(self) -> None:
        """The data source and page walks (Search returns every object, whatever its place in the hierarchy), with the
        property steps around them: definitions before the walks, so each row saved stores its values; the owed re-reads
        and coverage after them. One sequence for every connector built on this one, so none walks rows without values."""
        await self._load_property_definitions()
        await self._sync_objects_by_type("data_source")
        await self._sync_objects_by_type("page")
        await self._reread_owed_data_sources()
        await self._record_property_coverage()

    async def _finish_sync(self) -> None:
        """The passes after the record walks. Deliberately outside the raising path: a failure
        here must not fail a sync whose records all landed, but it does mark the run incomplete."""
        try:
            await self._reconcile_with_source()
        except Exception as e:
            self._mark_incomplete("Checking which pages were removed from Notion failed.")
            note_unread_parts()
            log_skipped_part(self.logger, e, f"Reconciliation with Notion failed: {e}")

        try:
            await self._refresh_touched_data_sources()
        except Exception as e:
            self._mark_incomplete("Saving the Notion databases whose rows changed failed.")
            log_skipped_part(self.logger, e, f"Re-saving data sources whose rows changed failed: {e}")

        # Reconcile parent stubs the passes above left behind.
        try:
            await self._sweep_placeholder_records()
        except Exception as e:
            self._mark_incomplete("Checking pages whose parent page was not synced yet failed.")
            error_class.log_skipped_part(self.logger, e, f"Placeholder sweep failed: {e}")

        try:
            await self._retire_leftover_database_records()
        except Exception as e:
            self._mark_incomplete("Removing Notion databases that no longer exist failed.")
            error_class.log_skipped_part(self.logger, e, f"Leftover database pass failed: {e}")

        if self._failed_pages:
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name}: couldn't sync some pages",
                message=(
                    f"{len(self._failed_pages)} Notion page(s) could not be read in full, so they may be "
                    "missing or out of date. They are retried on the next sync."
                ),
            )
        if self._clears_unsaved:
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name}: some pages may show old database values",
                message=(
                    f"{len(self._clears_unsaved)} Notion page(s) moved out of a database could not be cleared of that "
                    "database's values, nor marked to be read again, so they may still show them. Editing such a page in Notion, "
                    "or reindexing it, reads it again."
                ),
            )
        await self._notify_comments_refused()
        self._report_incomplete_reasons()

    # ==================== Per-user access ====================
    #
    # A team connector whose sync config says ``accessMode: per_user``. Each user connects their
    # own Notion account (app.connectors.core.base.user_access); a page or data source reaches a
    # user only when their own credential lists it, as a direct grant with no inheritance. The
    # admin's credential only names the workspace. Nothing here widens access: a failed or partial
    # read keeps what was there or takes access away, never adds it for someone else.

    async def _load_access_mode(self) -> bool:
        """Whether this connector runs in per-user mode, read from its config every time it matters."""
        if self.scope != ConnectorScope.TEAM.value or self.connector_name != Connectors.NOTION:
            self._per_user = False
            return False
        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config", raise_on_error=True
        )
        self._per_user = is_per_user(config if isinstance(config, dict) else None)
        return self._per_user

    def _client_for(self, token: str) -> NotionClient:
        # shortcut: a refreshed token's old client stays open until the connector closes (one per refresh); close it on refresh if refreshes get frequent.
        client = self._user_clients.get(token)
        if client is None:
            client = NotionClient(NotionRESTClientViaToken(token, resilience=self.resilience))
            self._user_clients[token] = client
        return client

    async def _close_user_clients(self) -> None:
        clients, self._user_clients = list(self._user_clients.values()), {}
        for client in clients:
            try:
                await client.get_client().close()
            except Exception as e:
                self.logger.warning("Failed to close a per-user Notion client: %s", e)

    @contextlib.asynccontextmanager
    async def _as_a_reader_of(self, record: Record) -> AsyncIterator[None]:
        """In per-user mode, read with the credential of a connected user who holds a grant on the record
        (its page, for a file); 403 when there is none. The connector's own credential is used only in workspace
        mode and without a licence (no grant is ever written)."""
        connection = await self._reader_connection(record) if await self._load_access_mode() else None
        if connection is None:
            yield
            return
        with acting_as(connection):
            yield

    async def _reader_connection(self, record: Record) -> UserConnection | None:
        readers, connected = await self._connected_readers(record)
        if connected:
            return connected[0]
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return None
        # The connector's credential sees what a reader may not. Final for indexing, and a copy already served stays:
        # the next pass of someone who can open the page queues it again (_reconcile_user_view).
        raise HTTPException(status_code=403, detail=_READERS_DISCONNECTED if readers else _NOBODY_CONNECTED,
                            headers={SOURCE_REFUSAL_HEADER: "1"})

    async def _connected_readers(self, record: Record) -> tuple[list[User], list[UserConnection]]:
        """Who holds a grant on the record (its page, for a file), and the live connections among them."""
        target = record
        if record.record_type not in GRANTED_TYPES and record.parent_external_record_id:
            parent = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, record.parent_external_record_id, raise_on_error=True
            )
            target = parent or record
        # A failed lookup raises: read as "nobody", it would refuse a page people can open.
        readers = await self.data_entities_processor.get_users_with_permission_to_node(
            target.id, CollectionNames.RECORDS.value, raise_on_error=True
        ) if target.id else []
        connections = {c.user_id: c for c in await list_connections(self.config_service, self.connector_id)}
        held = [connections.get(reader.user_id or "") for reader in readers]
        return readers, [c for c in held if c is not None and c.active]

    async def _prepare_per_user_workspace(self) -> None:
        """Make the workspace reach nobody by itself, and, after a switch from workspace mode, cut the
        inheritance every page and data source had: a page another user cannot open must not reach them
        through its parent or the workspace.

        The workspace group's model is the marker: workspace mode keeps it RECORD_GROUP_LEVEL, and it is
        set to RECORD_LEVEL only after every record stopped inheriting, so a run cut short strips again.
        """
        record_group = await self.data_entities_processor.get_record_group_by_external_id(
            connector_id=self.connector_id, external_id=self.workspace_id
        )
        if record_group is None:
            record_group = RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=self.workspace_name or self._DEFAULT_WORKSPACE_NAME,
                external_group_id=self.workspace_id,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.NOTION_WORKSPACE,
                created_at=get_epoch_timestamp_in_ms(),
                updated_at=get_epoch_timestamp_in_ms(),
            )
        elif record_group.permission_model != PermissionModel.RECORD_LEVEL:
            # Never waits for indexing: an event that was lost would keep the workspace open. A run that already read a page
            # in workspace mode cannot finish on it after the drop below (run_copy).
            # Close the way in through the workspace first, then the one through each parent.
            record_group.inherit_permissions = False
            await self.data_entities_processor.on_new_record_groups([(record_group, [])])
            stored = [await self.data_entities_processor.get_records_by_record_type(self.connector_id, t) for t in GRANTED_TYPES]
            for records in stored:
                for record in records:
                    if record.id:
                        await self.data_entities_processor.stop_inheriting_permissions(record.id, self.connector_id)
            # Only now: filters that cannot be read must not keep the workspace open.
            await self._load_filters()
            for records in stored:
                # What workspace mode indexed holds content a member may not open: a database's rows, the text
                # of a synced block. Out of search before anyone is granted the record; its first reader queues it
                # (_index_again_for_first_reader), since nobody's credential could read it now.
                await self._drop_copies(records)
        record_group.permission_model = PermissionModel.RECORD_LEVEL
        record_group.inherit_permissions = False
        await self.data_entities_processor.on_new_record_groups([(record_group, [])])
        # A stub may be named with a title one reader saw and inherit from the page that links to it.
        for stub in await self.data_entities_processor.get_placeholder_records(self.connector_id):
            await self.data_entities_processor.hide_placeholder(stub, f"Page {stub.external_record_id[:8]}")

    async def _load_filters(self) -> None:
        """Strict: read as no filters, unreadable ones would index what the admin switched off."""
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, "notion", self.connector_id, self.logger, strict=True
        )

    def _indexing_wanted(self, record_type: RecordType) -> bool:
        """Whether the indexing filters, as this run loaded them, let records of this type be indexed."""
        return self.indexing_filters.is_enabled(_INDEXING_FILTER_OF[record_type])

    async def _drop_copies(self, records: list[Record]) -> list[Record]:
        """Take the records' copies out of search. Returns those to index again: a type whose filter was turned off
        since is left switched off instead, as a forced reindex and the stranded-record sweep ask no filter."""
        wanted = [r for r in records if self._indexing_wanted(r.record_type)]
        off = [r for r in records if not self._indexing_wanted(r.record_type)]
        if off:
            await self.data_entities_processor.drop_indexed_copies(off, self.connector_id, indexing_off=True)
        if wanted:
            await self.data_entities_processor.drop_indexed_copies(wanted, self.connector_id)
        return wanted

    async def _index_again_for_first_reader(
        self, records: list[Record], grant: Permission, *, saved_as_changed: Collection[str] = (),
    ) -> set[str]:
        """Grant the user those of these stored pages and data sources that nobody holds a grant on, and index them again.

        Without a reader a record is read with the connector's own credential (_as_a_reader_of), so a copy made
        then may show what this user cannot open. It leaves search before the grant and is queued after it, so
        the new copy is read as someone who can open the record. ``saved_as_changed``: ids the caller saves next with
        a new revision, whose save sends their event, so none is sent here. Returns the ids granted here.
        """
        if not records or await self.data_entities_processor.skips_permission_writes(self.connector_id):
            return set()
        readers = await gather_with_concurrency(
            self._PLACEHOLDER_SWEEP_CONCURRENCY,
            *[self.data_entities_processor.get_users_with_permission_to_node(
                record.id, CollectionNames.RECORDS.value, raise_on_error=True) for record in records],
        )
        unread = [record for record, users in zip(records, readers, strict=True) if not users]
        if not unread:
            return set()
        wanted = [record for record in await self._drop_copies(unread) if record.id not in saved_as_changed]
        for record in unread:
            await self.data_entities_processor.add_permission_to_record(record, [grant])
        if wanted:
            await self.data_entities_processor.queue_waiting_records(wanted, self.connector_id)
        return {record.id for record in unread}

    async def _run_per_user_sync(self) -> None:
        """One pass per connected user, in turn, each with that user's own credential."""
        now = get_epoch_timestamp_in_ms()
        # Once per run, not per user's pass: indexing may not have reached the earlier passes' rows yet.
        self._row_properties, self._row_properties_bytes = {}, 0
        try:
            # Workspace mode lets whoever signed the connector in read as the Notion account they signed in with. Here that
            # account's grants are one person's own pages, so the link goes before any pass writes one.
            await self.data_entities_processor.unlink_authenticator(self.connector_id)
            datasource = await self._get_fresh_datasource()
            await self._assert_required_capabilities(datasource)
            await self._ensure_workspace_from_bot(refresh=True)
            if not self.workspace_id:
                raise ConnectorInitError("Could not read the Notion workspace of this connector's integration.")
            await self._prepare_per_user_workspace()
            await self._load_filters()
            await self._load_bot_user_ids()
            await self._save_member_list()
            # Unverified: whom the connector's token acts as is unknown, so no pass reads with it for anyone.
            sign_in_verified = await self._connect_through_connector_sign_in(now)
        except Exception:
            # No pass runs this time (a refused connector token, say): stale views still lose access.
            await self._withdraw_stale_connections()
            raise
        connected: list[tuple[UserConnection, User]] = []
        connections = await list_connections(self.config_service, self.connector_id)
        for connection in connections:
            user = await self.data_entities_processor.get_user_by_user_id(
                connection.user_id, raise_on_error=True, org_id=self.data_entities_processor.org_id
            )
            if user is None or not user.id:
                # The user no longer exists in PipesHub: their credential has nobody to act for.
                await self._forget_user(connection.user_id)
                self._log_user_pass(connection.user_id, complete=False, skipped="user_removed")
                continue
            try:
                if user.is_active is False:
                    # Deactivated: no access while away; the connection stays for when they come back.
                    await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
                elif connection.active and connection.workspace_id and connection.workspace_id != self.workspace_id:
                    await self._revoke_connection(connection, user, "The connector now syncs another Notion workspace.")
                elif not connection.active:
                    await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
                else:
                    connected.append((connection, user))
                    continue
                self._log_user_pass(connection.user_id, complete=False, skipped="not_connected")
            except Exception as e:
                # One user's failure must not stop everyone else's sync; this run is not complete.
                log_skipped_part(self.logger, e, "Notion per-user sync: could not update user %s: %s", connection.user_id, e)
                self._mark_incomplete("Updating a connected person's Notion access failed.")
                self._log_user_pass(connection.user_id, complete=False, skipped="update_failed")

        try:
            others = await self._link_members_without_an_account({c.source_user_id for c in connections})
        except Exception:
            await self._withdraw_stale_connections()  # as above: no pass runs this time
            raise
        await self._link_connected_users(connected, also_keep=others)
        await self._send_due_reminders({connection.user_id for connection, _ in connected})
        if not connected:
            self.logger.info("Notion per-user sync: nobody has connected a Notion account yet")
            return

        # Per-user clients stay open between runs: a stream may be reading with one right now.
        # They are closed with the connector (_close_client).
        all_complete = True
        for connection, user in connected:
            started = get_epoch_timestamp_in_ms()
            skipped: str | None = None
            self._pass_stats = {}
            complete = finished = False
            try:
                if connection.method == METHOD_CONNECTOR and not sign_in_verified:
                    complete = False
                    skipped = "sign_in_unverified"
                    note_unread_parts()
                    self._mark_incomplete(
                        "PipesHub could not confirm whose Notion sign-in the connector uses, so that person's pages were not read."
                    )
                else:
                    complete = await self._run_user_pass(connection, user)
                if complete:
                    connection.last_complete_listing_at = now
                    connection.last_error = None
                    if not await self._update_connection(connection):
                        # Disconnected while the pass ran: what it granted must not outlive the connection.
                        await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
                        complete = False
                        self._mark_incomplete("A person disconnected Notion while their pages were being read.")
                elif not await self._still_connected(connection):
                    # Disconnected while an unfinished pass ran: no later sync sees them to take back its grants.
                    await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
                elif connection.active and connection.stale(now):
                    # Its last complete view is too old to trust: no access until one completes.
                    self.logger.warning("Notion per-user sync: user %s has no recent complete listing", connection.user_id)
                    await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
                finished = True
            finally:
                # Also when the run is cancelled or an access update raises.
                self._log_user_pass(
                    connection.user_id, complete=complete and finished, skipped=skipped,
                    duration_ms=get_epoch_timestamp_in_ms() - started, **self._pass_stats,
                )
            all_complete = all_complete and complete
        await self._finish_comment_recheck(every_view_listed=all_complete)
        if all_complete:
            await self._delete_records_nobody_sees([user for _, user in connected])
        else:
            self._sync_incomplete = True

    def _log_user_pass(
        self, user_id: str, *, complete: bool, skipped: str | None = None, duration_ms: int | None = None,
        removed_ids: Sequence[str] = (), failed_ids: Sequence[str] = (), **counts: int,
    ) -> None:
        """One line per person per run: counts, then at most 10 Notion ids of each kind. No names or content."""
        log_event(
            self.logger, "notion.user_pass.end", connector_id=self.connector_id, target_user_id=user_id,
            complete=complete, skipped=skipped, **counts, duration_ms=duration_ms,
            removed_ids=",".join(removed_ids[:10]) or None, failed_ids=",".join(failed_ids[:10]) or None,
        )

    async def _withdraw_stale_connections(self) -> None:
        """A connection with no complete listing for ``STALE_AFTER_MS`` loses access, also when the sync
        stops before any pass. Best effort: the sync is failing already."""
        now = get_epoch_timestamp_in_ms()
        try:
            connections = await list_connections(self.config_service, self.connector_id)
        except Exception as e:
            error_class.log_skipped_part(self.logger, e, "Notion per-user sync: could not list connections to withdraw stale ones: %s", e)
            return
        for connection in connections:
            if not (connection.active and connection.stale(now)):
                continue
            try:
                user = await self.data_entities_processor.get_user_by_user_id(
                    connection.user_id, raise_on_error=True, org_id=self.data_entities_processor.org_id
                )
                if user is not None and user.id:
                    await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
            except Exception as e:
                error_class.log_skipped_part(self.logger, e, "Notion per-user sync: could not withdraw user %s: %s", connection.user_id, e)

    async def _connect_through_connector_sign_in(self, now: int) -> bool:
        """Whoever signed the connector in to Notion (OAuth) is connected through that sign-in, so they need
        not sign in again: the token is theirs, for the pages they picked. Dropped once it no longer names them
        (another sign-in, an API token, another workspace); not made again for someone who disconnected.
        Only a clear answer changes anything: a failed read keeps what is there, and returns False.
        True when every remaining connection through it names whom the connector's token acts as."""
        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config", use_cache=False, raise_on_error=True
        )
        owner = None
        if (((config or {}).get("auth") or {}).get("authType")) == "OAUTH":
            me = await (await self._get_fresh_datasource()).retrieve_bot_user()
            if not me.success or not me.data:
                self.logger.warning("Notion per-user sync: could not read who signed the connector in: %s", me.error)
                return False
            body = me.data.json()
            try:
                owner = parse_identity(body)
            except NotionAccessError:
                if (((body or {}).get("bot") or {}).get("owner") or {}).get("type") != "workspace":
                    self.logger.warning("Notion per-user sync: Notion did not say who signed the connector in")
                    return False
                owner = None  # a workspace-owned integration: nobody's own sign-in
            if owner is not None and owner.workspace_id and owner.workspace_id != self.workspace_id:
                self.logger.warning("Notion per-user sync: the connector's sign-in reports another workspace")
                return False
        authenticator = (
            await self.data_entities_processor.get_app_authenticator_user(self.connector_id, self.created_by)
            if owner else {}
        )
        user_id, email = str(authenticator.get("userId") or ""), str(authenticator.get("email") or "")
        if owner is not None and not owner.email:
            # As when connecting: an account whose email Notion does not share cannot be checked
            # against other users, so it names nobody here.
            user_id = ""
        elif owner is not None and email and owner.email.casefold() != email.casefold():
            # As when connecting: an account under another PipesHub user's email is that user's, so it
            # names nobody here; a connection already made through it is dropped below.
            other = await self.data_entities_processor.get_user_by_email(owner.email, raise_on_error=True)
            if other is not None and other.id and other.is_active is not False:
                user_id = ""

        def names_them(c: UserConnection) -> bool:
            return bool(owner) and (c.user_id, c.source_user_id, c.workspace_id) == (
                user_id, owner.user_id if owner else "", self.workspace_id
            )

        for connection in await list_connections(self.config_service, self.connector_id):
            if connection.method != METHOD_CONNECTOR or names_them(connection):
                continue
            async with refresh_lock(self.connector_id, connection.user_id):
                # Re-read under the lock: a connection of their own made meanwhile stays.
                current = await get_connection(self.config_service, self.connector_id, connection.user_id)
                if current is None or current.method != METHOD_CONNECTOR or current.connected_at != connection.connected_at:
                    continue
                if not await delete_connection(self.config_service, self.connector_id, connection.user_id):
                    # Still stored: no pass may read with the connector's token for them.
                    self.logger.warning("Notion per-user sync: could not drop the sign-in connection of %s", connection.user_id)
                    return False
            user = await self.data_entities_processor.get_user_by_user_id(
                connection.user_id, raise_on_error=True, org_id=self.data_entities_processor.org_id
            )
            if user is not None and user.id:
                await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)

        if owner is None or not user_id or not email:
            return True
        async with refresh_lock(self.connector_id, user_id):
            if await get_connection(self.config_service, self.connector_id, user_id) is not None:
                return True  # connected already, through it or with their own
            if await was_removed(self.config_service, self.connector_id, user_id):
                return True  # they or an admin disconnected it; Connect is theirs to press
            if any(c.source_user_id == owner.user_id for c in await list_connections(self.config_service, self.connector_id)):
                return True  # someone else holds this Notion account
            await save_connection(self.config_service, self.connector_id, UserConnection(
                user_id=user_id, email=email, token="", source_user_id=owner.user_id, source_email=owner.email or "",
                workspace_id=self.workspace_id, method=METHOD_CONNECTOR, connected_at=now,
            ))
        self.logger.debug("Notion per-user sync: user %s is connected through the connector's sign-in", user_id)
        return True

    async def _still_connected(self, connection: UserConnection) -> bool:
        """The stored connection is still this one: the user did not disconnect or connect again."""
        current = await get_connection(self.config_service, self.connector_id, connection.user_id)
        return current is not None and current.connected_at == connection.connected_at

    async def _update_connection(self, connection: UserConnection) -> bool:
        """Store a sync's update to a connection, unless the user disconnected or connected again
        meanwhile: writing it back would undo that. False when the stored connection is not this one."""
        # Under the refresh lock: a refresh or a disconnect between the read and the write would be undone.
        async with refresh_lock(self.connector_id, connection.user_id):
            current = await get_connection(self.config_service, self.connector_id, connection.user_id)
            if current is None or current.connected_at != connection.connected_at:
                return False
            # The stored credential wins: a stream may have refreshed it while the pass ran.
            current.status = connection.status
            current.last_error = connection.last_error
            current.last_complete_listing_at = connection.last_complete_listing_at
            return await save_connection(self.config_service, self.connector_id, current)

    async def _refresh_user_token(self, connection: UserConnection) -> bool | None:
        """After Notion refused a user's token: see refresh_connection (True, False or None)."""
        if connection.method == METHOD_CONNECTOR:
            # The connector's token: refreshed as the connector's, and never revoked here (it is the
            # connector's to fix). Failing, the pass is incomplete and access ends once it goes stale.
            return True if await self._refresh_connector_token() else None
        return await refresh_connection(
            connection, connector_id=self.connector_id, config_service=self.config_service,
            org_id=self.data_entities_processor.org_id, logger=self.logger,
        )

    async def _link_members_without_an_account(self, connected_accounts: Collection[str]) -> set[str]:
        """Store the workspace members nobody can sign in to PipesHub as, as workspace mode does, with no grant. A member
        with a PipesHub account in use is left out: the link is the connector's gate, and theirs only once they connect.
        Returns the addresses whose link stays. A failed read raises: taken for "no members", it would unlink them all."""
        # The last list read whole, so one cut short unlinks nobody.
        members, _ = await get_members(self.config_service, self.connector_id)
        if not members:
            return set()
        can_sign_in = {
            u.email.lower() for u in await self.data_entities_processor.get_all_active_users(raise_on_error=True) if u.email
        }
        others = [
            m for m in members
            if m["email"].lower() not in can_sign_in and m["sourceUserId"] not in connected_accounts
        ]
        try:
            if others:
                await self.data_entities_processor.on_new_app_users([
                    AppUser(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_user_id=m["sourceUserId"],
                        org_id=self.data_entities_processor.org_id,
                        email=m["email"],
                        full_name=m.get("name") or m["email"],
                    )
                    for m in others
                ])
        except Exception as e:
            # They hold no access: the people who connected must still sync.
            self.logger.warning("Notion per-user sync: could not store the members without an account: %s", e)
        return {m["email"].lower() for m in others}

    async def _link_connected_users(
        self, connected: list[tuple[UserConnection, User]], *, also_keep: Collection[str] = (),
    ) -> None:
        """Link connected users to the connector and unlink everyone else (the connector gate), but for the
        addresses in ``also_keep`` (``_link_members_without_an_account``)."""
        if connected:
            await self.data_entities_processor.on_new_app_users([
                AppUser(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_user_id=connection.source_user_id,
                    org_id=self.data_entities_processor.org_id,
                    email=user.email,
                    full_name=user.full_name or user.email,
                    is_active=True,
                )
                for connection, user in connected
            ])
        keep = {user.id for _, user in connected}
        leavers = [
            u for u in await self.data_entities_processor.get_all_app_users(self.connector_id)
            if u.id not in keep and not (also_keep and u.email.lower() in also_keep)
        ]
        if leavers:
            # Their grants too: a connected user's next listing writes them again, a removed one has none coming.
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, leavers, drop_grants=True)

    async def _revoke_connection(self, connection: UserConnection, user: User, reason: str) -> None:
        """A credential Notion refused, or one for another workspace: the user loses access now, and
        is asked once (when it stops working) to connect again."""
        was_active = connection.active
        connection.status = STATUS_REVOKED
        connection.last_error = reason
        await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, user.id)
        stored = await self._update_connection(connection)
        # Not the reason: it can name a workspace, and a workspace is often named after a person.
        self.logger.warning("Notion per-user access revoked for user %s", connection.user_id)
        if was_active and stored:
            await self._ask_to_connect(connection.user_id, connection.email, reconnect=True)

    # ==================== Asking people to connect ====================

    async def _read_member_list(self) -> list[dict[str, Any]] | None:
        """Every person the workspace lists with an email (``sourceUserId``, ``name``, ``email``), read
        with the connector's own credential; None when the list could not be read to its end."""
        members: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            response = await (await self._get_fresh_datasource()).list_users(
                start_cursor=cursor, page_size=self._SYNC_PAGE_SIZE
            )
            if not response or not response.success:
                return None
            data = response.data.json() if response.data else {}
            for person in data.get("results") or []:
                email = ((person.get("person") or {}).get("email") or "").strip()
                if person.get("type") == "person" and person.get("id") and email:
                    members.append({"sourceUserId": person["id"], "name": person.get("name"), "email": email})
            next_cursor = data.get("next_cursor")
            if not data.get("has_more"):
                return members
            if not next_cursor or next_cursor == cursor:
                return None
            cursor = next_cursor

    async def _save_member_list(self) -> None:
        """Keep the member list for the admin's roster. Best effort: a list read short is not saved,
        so the roster keeps the last whole one."""
        try:
            members = await self._read_member_list()
            if members is not None:
                await save_members(self.config_service, self.connector_id, members, get_epoch_timestamp_in_ms())
        except Exception as e:
            self.logger.warning("Notion per-user sync: could not read the member list: %s", e)

    async def _send_due_reminders(self, connected_user_ids: set[str]) -> None:
        """Remind people who were asked to connect and have not, 3 and 10 days after the first ask."""
        try:
            now = get_epoch_timestamp_in_ms()
            for invite in (await list_invites(self.config_service, self.connector_id)).values():
                if invite.user_id in connected_user_ids or not invite.reminder_due(now):
                    continue
                if await get_connection(self.config_service, self.connector_id, invite.user_id) is not None:
                    continue  # connected (or waiting to reconnect, which has its own notice)
                user = await self.data_entities_processor.get_user_by_user_id(
                    invite.user_id, org_id=self.data_entities_processor.org_id
                )
                if user is None or not user.email or user.is_active is False:
                    continue
                if await self._ask_to_connect(invite.user_id, user.email, reconnect=False):
                    # Read again: the user may have opted out while the email went.
                    current = await get_invite(self.config_service, self.connector_id, invite.user_id) or invite
                    current.sent(now)
                    await save_invite(self.config_service, self.connector_id, current)
        except Exception as e:
            self.logger.warning("Notion per-user sync: could not send reminders: %s", e)

    async def _forget_user(self, user_id: str) -> None:
        """A user deleted from PipesHub: drop their credential, invite and links."""
        try:
            await delete_connection(self.config_service, self.connector_id, user_id)
            await delete_invite(self.config_service, self.connector_id, user_id)
            await delete_user_links(self.config_service, self.connector_id, user_id)
        except Exception as e:
            self.logger.warning("Notion per-user sync: could not drop a deleted user's connection: %s", e)

    async def _ask_to_connect(self, user_id: str, email: str, *, reconnect: bool) -> bool:
        """An in-app notification and an email asking the user to connect. True when either went."""
        try:
            notified, emailed = await send_connect_request(
                ConnectRequest(
                    org_id=str(self.data_entities_processor.org_id), connector_id=self.connector_id,
                    connector_name=self.display_name, source_name="Notion", user_id=user_id, email=email,
                    reconnect=reconnect,
                ),
                config_service=self.config_service, notification_service=self._notification_service,
                logger=self.logger, now_ms=get_epoch_timestamp_in_ms(),
            )
            return notified or emailed
        except Exception as e:
            self.logger.warning("Notion per-user sync: could not ask a user to connect: %s", e)
            return False

    async def _run_user_pass(self, connection: UserConnection, user: User) -> bool:
        """Walk, reconcile and sweep with one user's credential. True when their listing was complete.

        When Notion refuses the token, a sign-in is refreshed and the pass runs once more; a token
        that cannot be refreshed is revoked. A refresh that could not be tried leaves the pass
        incomplete, and the user keeps access until their listing goes stale."""
        outer_incomplete, outer_unread = self._sync_incomplete, unread_parts()
        outer_reasons, outer_read_failed = dict(self._incomplete_reasons), self._read_failed
        outer_tries = Counter(self._recheck_tries)
        for attempt in (1, 2):
            self._recheck_tries = Counter(outer_tries)
            self._sync_incomplete = outer_incomplete  # a refused first attempt says nothing about the second
            self._incomplete_reasons, self._read_failed = dict(outer_reasons), outer_read_failed
            reset_unread_parts(outer_unread)
            complete = await self._run_user_pass_once(connection, user)
            if complete is not None:
                return complete
            refreshed = await self._refresh_user_token(connection) if attempt == 1 else False
            if refreshed is None or (not refreshed and connection.method == METHOD_CONNECTOR):
                # The connector's own token is the connector's to fix: never revoked here; access
                # ends only once the last complete listing goes stale.
                self._mark_incomplete(
                    "Notion refused a connected person's sign-in and it could not be renewed, so their pages were not read."
                )
                note_unread_parts()
                return False
            if not refreshed:
                reason = (
                    "Your Notion sign-in has expired or was removed; sign in again."
                    if connection.refresh_token else "Notion refused the token; connect again."
                )
                await self._revoke_connection(connection, user, reason)
                note_unread_parts()
                self._mark_incomplete("A person's Notion sign-in expired or was removed; they need to connect Notion again.")
                return False
        return False

    async def _run_user_pass_once(self, connection: UserConnection, user: User) -> bool | None:
        """One pass; None when Notion refused the token."""
        outer_incomplete = self._sync_incomplete
        self._sync_incomplete = False
        self._failed_this_pass = set()  # what one user cannot read, another may
        self._pass_stats = {}
        complete: bool | None = False
        with acting_as(connection):
            try:
                me = await (await self._get_fresh_datasource()).retrieve_bot_user()
                if getattr(me, "status_code", None) == _UNAUTHORIZED_STATUS:
                    complete = None
                    return None
                # The connector's own sign-in is checked where it is read (_connect_through_connector_sign_in).
                if connection.method != METHOD_CONNECTOR and me.success and getattr(me, "data", None):
                    try:
                        check_token_workspace(
                            me.data.json(), connector_workspace_id=self.workspace_id,
                            connector_id=self.connector_id, logger=self.logger,
                        )
                    except NotionAccessError:
                        reason = other_workspace_message(
                            await get_workspace_name(
                                self.config_service, self.connector_id, workspace_id=self.workspace_id
                            ),
                            self.display_name, signed_in=connection.method == METHOD_OAUTH,
                        )
                        self._mark_incomplete(
                            "A connected person's Notion account is in another workspace; they need to connect Notion again."
                        )
                        await self._revoke_connection(connection, user, reason)
                        note_unread_parts()
                        return False
                walked = True
                try:
                    await self._sync_objects_by_type("data_source", for_user=True)
                    await self._sync_objects_by_type("page", for_user=True)
                except Exception as e:
                    if self._is_unauthorized(e):
                        raise
                    # What changed is read by the next pass. What the user lost is still taken back by this one.
                    walked = False
                    note_unread_parts()
                    self._mark_incomplete("Reading a connected person's changed Notion pages stopped early.")
                    log_skipped_part(self.logger, e, "Notion per-user walk for user %s stopped: %s", connection.user_id, e)
                # shortcut: every sync lists each user's whole view (users x pages / 100 calls under one
                # workspace rate limit); upgrade to a reconcile interval setting once workspaces outgrow the hour.
                complete = await self._reconcile_user_view(connection, user) and walked
                try:
                    await self._refresh_touched_data_sources()
                except Exception as e:
                    self._mark_incomplete("Saving the Notion databases whose rows changed failed.")
                    log_skipped_part(self.logger, e, "Re-saving data sources whose rows changed failed: %s", e)
                try:
                    await self._sweep_placeholder_records(for_user=True)
                except Exception as e:
                    self._mark_incomplete("Checking pages whose parent page was not synced yet failed.")
                    log_skipped_part(self.logger, e, "Placeholder sweep failed: %s", e)
            except Exception as e:
                if self._is_unauthorized(e):
                    complete = None
                else:
                    log_skipped_part(self.logger, e, "Notion per-user pass for user %s failed: %s", connection.user_id, e)
                    complete = False
                    note_unread_parts()
                    self._mark_incomplete("Reading a connected person's Notion pages failed.")
            finally:
                self._pass_stats["failed"] = len(self._failed_this_pass)
                self._pass_stats["failed_ids"] = sorted(self._failed_this_pass)
                self._sync_incomplete = outer_incomplete or self._sync_incomplete or not complete
        return complete

    async def _reconcile_user_view(self, connection: UserConnection, user: User) -> bool:
        """Make the user's grants match what their credential lists now.

        Listed and stored but not granted: granted (a page shared with them later, or access given
        back after a stale or revoked spell). Granted but not listed: confirmed by id with their
        credential, since search is not a complete inventory; only a 404 or a trashed page takes
        the grant away, and only theirs. Returns True when every listing ran to its end and every
        candidate was decided.
        """
        complete = True
        granted = {
            row["externalRecordId"]: row["id"]
            for row in await self.data_entities_processor.get_user_granted_records(self.connector_id, user.id)
            if row.get("externalRecordId") and row.get("id")
        }
        self._pass_stats["granted_before"] = len(granted)
        grant = user_grant(connection)
        readable: set[str] = set()
        data_source_ids: set[str] = set()
        # What the user lost goes first, for both types: a failure while giving access must not keep access they lost.
        views: list[tuple[str, RecordType, dict[str, dict[str, Any]], dict[str, Record], list[str]]] = []
        for object_type, record_type in (("data_source", RecordType.DATASOURCE), ("page", RecordType.WEBPAGE)):
            listed = await self._list_visible_objects(object_type)
            if listed is None:
                complete = False
                note_unread_parts()
                self._mark_incomplete("Notion's list of what a connected person can see stopped before the end.")
                continue
            live = {i: obj for i, obj in listed.items() if not (obj.get("archived") or obj.get("in_trash"))}
            self._pass_stats[f"listed_{object_type}s"] = len(live)
            self._pass_stats["listed_new"] = self._pass_stats.get("listed_new", 0) + len(live.keys() - granted.keys())
            stored = {
                r.external_record_id: r
                for r in await self.data_entities_processor.get_records_by_record_type(self.connector_id, record_type)
                if r.external_record_id and not r.is_placeholder and not in_connector_trash(r)
            }
            confirmed, decided = await self._take_back_lost_grants(connection, user, granted, live, stored)
            complete = complete and decided
            views.append((object_type, record_type, live, stored, confirmed))

        for object_type, record_type, live, stored, confirmed in views:
            if object_type == "data_source":
                data_source_ids = set(stored)

            # Also read again: a stored copy made before it was read as it is now, listed or confirmed by id.
            missing = [
                obj for i, obj in {**confirmed, **live}.items()
                if i not in stored or self._is_read_again(stored[i], obj, object_type)
            ]
            batch: list[tuple[Record, list[Permission]]] = []
            again = self._stored_pages_to_save_again(live, stored, data_source_ids)
            for obj in {o["id"]: o for o in missing + again}.values():
                records = await self._records_for_search_object(obj, object_type)
                if records:
                    batch.extend(records)
                if not _read_in_full(records):
                    self._mark_incomplete("Some pages or databases a connected person can see could not be read in full.")
                    # A stored page is granted below all the same: only one that is not leaves the view undecided.
                    complete = complete and (bool(records) or obj["id"] in stored)
            if batch:
                await self._persist_touched_data_sources()
                if not await self._save_content_records(batch):
                    self._mark_read_failed(_ROW_VALUES_UNSTORED)
            if object_type == "page":
                await self._read_owed_block_comments(live, stored)
                await self._recheck_page_comments(live, self._read_page_ids(stored))

            # One a person deleted here is left as it is: brought back, it is granted and indexed by the next sync.
            ungranted = [stored[e] for e in live if e in stored and e not in granted and is_live_record(stored[e])]
            first_read = await self._index_again_for_first_reader(ungranted, grant)
            for record in ungranted:
                if record.id not in first_read:
                    await self.data_entities_processor.add_permission_to_record(record, [grant])
            readable.update(live)
            readable.update(confirmed)
            # The walk no longer reaches an unchanged page.
            await self._queue_waiting(record_type, [
                stored[e] for e in (*live, *confirmed)
                if e in stored and stored[e].id not in first_read and _waits_for_a_reader(stored[e])])
        # A file is read through its page: it waits for the page's reader too, and no listing names it.
        files = await self.data_entities_processor.get_records_by_record_type(self.connector_id, RecordType.FILE)
        await self._queue_waiting(RecordType.FILE, [
            f for f in files or [] if f.parent_external_record_id in readable and _waits_for_a_reader(f)])
        return complete

    async def _take_back_lost_grants(
        self, connection: UserConnection, user: User, granted: Mapping[str, str],
        live: Collection[str], stored: Mapping[str, Record],
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Remove the user's grants on the stored records their listing leaves out and Notion says are gone for them.
        Returns the objects it confirmed they can still open, by external id, and whether every one was decided."""
        candidates = [stored[e] for e in granted if e in stored and e not in live]
        verdicts = await gather_with_concurrency(
            self._PLACEHOLDER_SWEEP_CONCURRENCY,
            *[self._fetch_placeholder_object(r) for r in candidates],
            return_exceptions=True,
        )
        lost: list[str] = []
        confirmed: dict[str, dict[str, Any]] = {}
        decided = True
        for record, verdict in zip(candidates, verdicts):
            if isinstance(verdict, BaseException) or verdict[0] == "unknown":
                decided = False  # not confirmed either way: the grant stays
                self._mark_incomplete("Notion could not confirm whether a person can still open some pages, so their access was kept.")
            elif verdict[0] == "gone":
                lost.append(granted[record.external_record_id])
            else:
                confirmed[record.external_record_id] = verdict[1]
        if lost:
            self.logger.debug("Notion per-user sync: user %s can no longer open %d record(s)", connection.user_id, len(lost))
            await self.data_entities_processor.remove_user_grants(self.connector_id, user.id, lost)
            gone = set(lost)
            self._pass_stats.setdefault("removed_ids", []).extend(e for e, i in granted.items() if i in gone)
            self._pass_stats["removed"] = len(self._pass_stats["removed_ids"])
        return confirmed, decided

    async def _queue_waiting(self, record_type: RecordType, records: list[Record]) -> None:
        records = [r for r in records if is_live_record(r)]
        if records:
            await self.data_entities_processor.queue_waiting_records(
                records, self.connector_id, indexing_off=not self._indexing_wanted(record_type), refusals=_READ_REFUSALS)

    async def _delete_records_nobody_sees(self, users: list[User]) -> None:
        """After every connected user's listing completed: delete pages and data sources none of them
        holds a grant on. Their content is no longer anyone's to read; whoever connects later and
        can open one has it synced again. Not while unlicensed: no grant is written then, so a page first synced
        without a licence would look unheld and be deleted, and a lapse never deletes anything."""
        if await self.data_entities_processor.skips_permission_writes(self.connector_id):
            self.logger.info("Notion per-user sync: unlicensed, so no record is deleted for lacking a grant")
            return
        held: set[str] = set()
        for user in users:
            held.update(
                row["id"] for row in await self.data_entities_processor.get_user_granted_records(self.connector_id, user.id)
            )
        for record_type in GRANTED_TYPES:
            stored = await self.data_entities_processor.get_records_by_record_type(self.connector_id, record_type)
            # Every connected user's pass gave and took back their own grants, and nobody else reaches the connector.
            self.data_entities_processor.note_records_grants_read(self.connector_id, [r.id for r in stored if r.id])
            doomed = [r for r in stored if r.id and r.id not in held and not r.is_placeholder]
            if doomed:
                self.logger.debug("Notion per-user sync: deleting %d %s record(s) no connected user can open",
                                 len(doomed), record_type.value)
                if not await self._delete_records(doomed):
                    self._mark_incomplete("Removing pages that no connected person can open anymore failed.")

    # ==================== Reconciliation with the source ====================

    async def _list_visible_objects(self, object_type: str) -> dict[str, dict[str, Any]] | None:
        """Every page or data source search returns now, by id (trashed ones too), or None when
        the walk did not reach its end: a failed call, a cursor that did not advance, an empty page
        that still has more, or Notion reporting the result incomplete."""
        found: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        restarts = 0
        while True:
            datasource = await self._get_fresh_datasource()
            body: dict[str, Any] = {
                "filter": {"property": "object", "value": object_type},
                "page_size": self._SYNC_PAGE_SIZE,
            }
            if cursor:
                body["start_cursor"] = cursor
            response = await datasource.search(request_body=body)
            if not response or not response.success:
                if (
                    cursor and response and response.status_code == 400
                    and "start_cursor provided is invalid" in (response.error or "")
                    and restarts < self._SEARCH_CURSOR_RESTART_LIMIT
                ):
                    restarts += 1
                    cursor = None
                    continue
                self.logger.warning(
                    "Notion %s listing failed: %s", object_type, response.error if response else "No response"
                )
                return None
            data = response.data.json() if response.data else {}
            if not isinstance(data, dict) or (data.get("request_status") or {}).get("type") == "incomplete":
                return None
            results = data.get("results") or []
            for obj in results:
                if isinstance(obj, dict) and obj.get("id"):
                    found[obj["id"]] = obj
            has_more, next_cursor = data.get("has_more"), data.get("next_cursor")
            if not results and has_more:
                return None
            if not has_more:
                return found
            if not next_cursor or next_cursor == cursor:
                return None  # more is listed but cannot be reached: the listing is cut short
            cursor = next_cursor

    async def _reconcile_with_source(self) -> None:
        """Make the stored pages and data sources match what the integration can see now.

        1. Sync what search lists but PipesHub does not hold, whatever its last_edited_time: a
           page shared with the integration later is not edited, so the watermark never returns it.
        2. Delete what PipesHub holds but Notion no longer shows (trashed, deleted, unshared, moved
           under an unshared page), each confirmed by id: only a 404 or a trashed object counts.
           Anything else (429, 5xx, 401, a transport error) keeps the record.

        A listing that does not reach its end removes nothing. Confluence Cloud does the same per space
        (``_remove_content_gone_from_source``, ``_sync_listed_but_not_stored``).
        """
        data_source_ids: set[str] = set()
        for object_type, record_type in (("data_source", RecordType.DATASOURCE), ("page", RecordType.WEBPAGE)):
            listed = await self._list_visible_objects(object_type)
            if listed is None:
                self._mark_incomplete("Notion's list of pages stopped before the end, so removed pages were not checked.")
                note_unread_parts()
                self.logger.warning("Notion %s listing did not finish; nothing reconciled this run", object_type)
                continue
            stored = {
                r.external_record_id: r for r in await self.data_entities_processor.get_records_by_record_type(
                    self.connector_id, record_type
                )
                if r.external_record_id and not r.is_placeholder and not in_connector_trash(r)
            }
            if object_type == "data_source":
                data_source_ids = set(stored)
            live = {
                obj_id: obj for obj_id, obj in listed.items()
                if not (obj.get("archived") or obj.get("in_trash"))
            }

            missing = [obj for obj_id, obj in live.items() if obj_id not in stored]
            again = self._stored_pages_to_save_again(live, stored, data_source_ids)
            if missing or again:
                self.logger.debug(
                    "Syncing %d Notion %s(s) the integration sees but PipesHub does not hold, and %d moved or unread",
                    len(missing), object_type, len(again),
                )
                batch: list[tuple[Record, list[Permission]]] = []
                for obj in {o["id"]: o for o in missing + again}.values():
                    records = await self._records_for_search_object(obj, object_type)
                    if records:
                        batch.extend(records)
                    if not _read_in_full(records):
                        self._mark_incomplete("Some pages or databases missing from PipesHub could not be read in full.")
                if batch:
                    await self._persist_touched_data_sources()
                    if not await self._save_content_records(batch):
                        self._mark_read_failed(_ROW_VALUES_UNSTORED)

            if object_type == "page":
                await self._read_owed_block_comments(live, stored)
                await self._recheck_page_comments(live, self._read_page_ids(stored))

            # No guard for an empty listing: each candidate is confirmed by id, so a search that
            # came back empty by mistake only costs the confirming calls (they answer 200: kept).
            candidates = [r for obj_id, r in stored.items() if obj_id not in live]
            if not candidates:
                continue
            verdicts = await gather_with_concurrency(
                self._PLACEHOLDER_SWEEP_CONCURRENCY,
                *[self._fetch_placeholder_object(r) for r in candidates],
                return_exceptions=True,
            )
            doomed: list[Record] = []
            for record, verdict in zip(candidates, verdicts):
                if isinstance(verdict, BaseException) or verdict[0] == "unknown":
                    self._mark_incomplete("Some pages whose parent page was not synced yet could not be checked with Notion.")
                elif verdict[0] == "gone":
                    doomed.append(record)
                else:
                    # "in_scope": readable but not listed yet (search lags), so the walk did not
                    # write it either: keep it, and keep it linked through a full sync.
                    self._note_kept([record.id])
                    await self._note_stored_files_kept(record.external_record_id)
            if doomed:
                self.logger.debug(
                    "Removing %d Notion %s record(s) the integration can no longer read",
                    len(doomed), object_type,
                )
                self._touched_data_sources.update(
                    r.parent_external_record_id for r in doomed
                    if getattr(r, "parent_record_type", None) == RecordType.DATASOURCE
                    and getattr(r, "parent_external_record_id", None)
                )
                if not await self._delete_records(doomed):
                    self._mark_incomplete("Removing parent pages that no longer exist in Notion failed.")
        await self._finish_comment_recheck(every_view_listed=True)

    @staticmethod
    def _read_page_ids(stored: dict[str, Record]) -> set[str]:
        """The stored pages a comment recheck covers: an unread one is read by the reconcile itself, and one owing its
        blocks' comments by the owed pass, within its budget."""
        return {i for i, record in stored.items()
                if not _is_unread(record.external_revision_id) and not _owes_block_comments(record.external_revision_id)}

    def _stored_pages_to_save_again(
        self, live: dict[str, dict[str, Any]], stored: dict[str, Record], data_source_ids: set[str],
    ) -> list[dict[str, Any]]:
        """The listed pages that were saved unread, or that sit under another parent now.

        Neither needs a new edit time, so the walk from the checkpoint may not return them. Notion does not
        document whether a move changes last_edited_time.
        """
        again: list[dict[str, Any]] = []
        for obj_id, obj in live.items():
            record = stored.get(obj_id)
            if record is None or obj.get("object") != "page":
                continue
            if _is_unread(record.external_revision_id):
                if obj_id in self._failed_this_pass:
                    self._mark_incomplete("Some pages that failed earlier in this sync are still unread.")
                else:
                    again.append(obj)
                continue
            parent = obj.get("parent") or {}
            kind = parent.get("type")
            if kind in ("page_id", "data_source_id"):
                parent_id = parent.get(kind)
                # A page whose parent cannot be read is kept elsewhere on purpose (_detach_placeholder_children):
                # saving it again would only undo that, every sync.
                if parent_id not in stored and parent_id not in data_source_ids:
                    continue
            elif kind == "workspace" and active_connection() is None:
                # In a per-user pass, one reader's "no parent" must not undo the parent another reader sees.
                parent_id = None
            else:
                continue  # a database or block id is not the id stored as the parent: resolving it takes a call
            if parent_id != record.parent_external_record_id:
                again.append(obj)
        return again

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return NOTION_DECLARATION

    def _property_kit(self) -> AttributeKit:
        return property_attributes.attribute_kit_for(self.connector_id, self.connector_name.value)

    async def _all_data_sources(self) -> list[dict[str, Any]] | None:
        """Every data source the token reads, by a search walk of its own; None when the walk stopped short, since a
        cut list saved as the catalog would drop every property past the cut."""
        out: list[Any] = []
        cursor: str | None = None
        while True:
            datasource = await self._get_fresh_datasource()
            body: dict[str, Any] = {"filter": {"property": "object", "value": "data_source"},
                                    "page_size": self._SYNC_PAGE_SIZE}
            if cursor:
                body["start_cursor"] = cursor
            response = await datasource.search(request_body=body)
            if not response or not response.success:
                if response is not None and getattr(response, "status_code", None) == _UNAUTHORIZED_STATUS:
                    raise ApiCallError(f"HTTP {_UNAUTHORIZED_STATUS}", _UNAUTHORIZED_STATUS)
                return None
            data = response.data.json() if response.data else {}
            if not isinstance(data, dict) or (data.get("request_status") or {}).get("type") == "incomplete":
                return None
            results = data.get("results")
            if not isinstance(results, list):
                return None
            out.append(results)
            next_cursor = data.get("next_cursor")
            if not data.get("has_more"):
                break
            if not next_cursor or next_cursor == cursor or not results:
                return None
            cursor = next_cursor
        # Search "results can change as you paginate": one data source can come back on two pages.
        by_id = {str(ds.get("id")): ds for ds in read_definitions(out) if ds.get("object") == "data_source"}
        return list(by_id.values())

    async def _confirm_missing_data_sources(self, walked: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """``walked`` with every data source the stored catalog holds but the walk did not return, read by id. Search
        "can't provide a complete inventory", lags behind newly shared content and "can change as you paginate"
        (https://developers.notion.com/reference/search-optimizations-and-limitations), so a data source missing from
        one walk is dropped only on the documented sign that it is gone: Retrieve a data source "returns a 404 HTTP
        response if the data source doesn't exist or if the connection doesn't have access to it"
        (https://developers.notion.com/reference/retrieve-a-data-source). None when one could not be confirmed either
        way: the catalog then stays as stored."""
        try:
            stored = await GenerationalCatalogStore(self.config_service).load_scope(
                self.data_entities_processor.org_id, self.connector_id)
        except CatalogRolledBack:
            # An older build rewrote the scope: what it holds is not this adapter's, and this save heals it.
            stored = ()
        seen = {str(ds.get("id")) for ds in walked}
        missing = sorted({attribute_keys.parse_key(d.key).parts[0] for d in stored} - seen)
        out = list(walked)
        for ds_id in missing:
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_data_source_by_id(ds_id)
            obj = response.data.json() if response and response.success and response.data else None
            if isinstance(obj, dict) and isinstance(obj.get("properties"), dict):
                out.append(obj)
            elif not self._is_definitive_not_found(response):
                if response is not None and getattr(response.data, "status", None) == _UNAUTHORIZED_STATUS:
                    raise ApiCallError(f"HTTP {_UNAUTHORIZED_STATUS}", _UNAUTHORIZED_STATUS)
                log_event(self.logger, "notion.properties.unconfirmed", level=logging.WARNING,
                          connector_id=self.connector_id, missing=len(missing))
                return None
        if missing:
            log_event(self.logger, "notion.properties.confirmed", connector_id=self.connector_id,
                      missing=len(missing), kept=len(out) - len(walked))
        return out

    async def _load_property_definitions(self) -> None:
        """Register every data source's properties in the attribute catalog: one complete paged walk per run, and a
        read by id of each stored data source the walk missed (``_confirm_missing_data_sources``). A walk that stops
        short, a data source that could not be confirmed, a malformed answer or a failed save leaves the catalog as
        stored and the run without values, never failed."""
        self._property_read = _PropertyRead()
        if not entities.writes_values(self.connector_name):
            return
        try:
            data_sources = await self._all_data_sources()
            if data_sources is None:
                log_event(self.logger, "notion.properties.incomplete", level=logging.WARNING,
                          connector_id=self.connector_id)
                self._property_read = await self._type_gen_only()
                return
            data_sources = await self._confirm_missing_data_sources(data_sources)
            if data_sources is None:
                self._property_read = await self._type_gen_only()
                return
            found = await self._property_kit().register(
                self.config_service, self.data_entities_processor.org_id,
                property_attributes.property_definitions(data_sources),
                floor=type_gen_floor(self.data_entities_processor.data_store_provider, self.connector_id, self.data_entities_processor.org_id),
                before_retype=self._owe_rereads if entities.writes_claims(self.connector_name) else None,
                before_join=self._owe_rereads if entities.writes_claims(self.connector_name) else None,
            )
        except Exception as e:
            if self._is_unauthorized(e):
                raise
            error_class.log_failure(
                self.logger, "notion.properties.not_registered", e, level=logging.WARNING,
                include_error_text=False, connector_id=self.connector_id,
                malformed=isinstance(e, DefinitionsUnreadable),
            )
            self._property_read = await self._type_gen_only()
            return
        self._property_read = _PropertyRead(found, read=True, gen_read=True)
        log_event(self.logger, "notion.properties.registered", connector_id=self.connector_id,
                  data_sources=len(data_sources), definitions=len(found.definitions), fetched=len(found.fetched),
                  restricted=found.restricted, left_out=found.left_out, refused=found.refused)

    def _reread_sync_point_key(self) -> str:
        return generate_record_sync_point_key(RecordType.DATASOURCE.value, "notion_attribute_reread", "global")

    async def _owed_rereads(self) -> list[str]:
        """The data sources a retype owes a read of every row. A read the store did not serve raises."""
        point = await self.pages_sync_point.read_sync_point(self._reread_sync_point_key()) or {}
        try:
            ids = json.loads(point.get("dataSources") or "[]")
        except (TypeError, ValueError):
            ids = []
        return sorted({str(i) for i in ids if i}) if isinstance(ids, list) else []

    async def _write_owed_rereads(self, ids: list[str]) -> None:
        # Kept by a full sync: its search walk is no complete inventory of rows either.
        await self.pages_sync_point.update_sync_point(
            self._reread_sync_point_key(), {"dataSources": json.dumps(sorted(ids)), "keepOnFullSync": True})

    async def _owe_rereads(self, keys: frozenset[str]) -> None:
        """Before a save retypes properties, or adds ones the stored catalog did not hold: every row of each data source
        that holds one is read again. A row's values read under the old type, or before the key existed, then read as
        unknown, and the watermark walk reads only rows whose last_edited_time moved; Notion's documentation does not
        say that a property type change or a new property moves it (https://developers.notion.com/reference/update-a-data-source).
        Stored before the save, so a run cut off after it still owes the read; a write that fails fails the save."""
        owed = set(await self._owed_rereads()) | {attribute_keys.parse_key(k).parts[0] for k in keys}
        await self._write_owed_rereads(sorted(owed))
        log_event(self.logger, "notion.properties.reread_owed", connector_id=self.connector_id,
                  keys=len(keys), data_sources=len(owed))

    async def _reread_owed_data_sources(self) -> None:
        """Every row of each owed data source, listed through Query a data source (the documented way to find every
        row; search is not), and its values written as claims at the version stored. A data source is no longer owed
        only once all its rows were listed and written. Never raises: what is still owed is read by the next sync."""
        props = self._property_read
        if self._per_user or not (entities.writes_claims(self.connector_name) and props.read):
            return
        try:
            owed = await self._owed_rereads()
            if not owed:
                return
            done = [ds_id for ds_id in owed if await self._reread_data_source_rows(ds_id, props)]
            if done:
                await self._write_owed_rereads([i for i in owed if i not in done])
        except Exception as e:
            if self._is_unauthorized(e):
                raise
            error_class.log_failure(self.logger, "notion.properties.reread_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)
            return
        log_event(self.logger, "notion.properties.reread_done", connector_id=self.connector_id,
                  data_sources=len(done), left=len(owed) - len(done))

    async def _reread_data_source_rows(self, ds_id: str, props: _PropertyRead) -> bool:
        """True once every row of ``ds_id`` was listed and its values written, or Notion says it is gone. A stored row
        whose parent is another data source is left: its membership is the walk's to save."""
        kit = self._property_kit()
        cursor: str | None = None
        capped = unstamped = False
        while True:
            body: dict[str, Any] = {"page_size": self._SYNC_PAGE_SIZE}
            if cursor:
                body["start_cursor"] = cursor
            datasource = await self._get_fresh_datasource()
            # Before the call: a version stamped later could pass a reindex that read the row after this answer.
            read_ms = get_epoch_timestamp_in_ms()
            response = await datasource.query_data_source_by_id(data_source_id=ds_id, request_body=body)
            if self._is_definitive_not_found(response):
                return True
            if response is not None and not response.success and response.status_code == _UNAUTHORIZED_STATUS:
                # Raised, so the sync refreshes the token and runs again; read as a False, the owe would only wait.
                raise ApiCallError(f"HTTP {_UNAUTHORIZED_STATUS}", _UNAUTHORIZED_STATUS)
            if not response or not response.success or not response.data:
                return False
            data = response.data.json()
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                return False
            # A query stops at 10,000 results with has_more false and every page marked incomplete
            # (https://developers.notion.com/reference/query-a-data-source, "Pagination limit"): the rows it reached are
            # written, the ones past it are unread, so the data source stays owed.
            capped = capped or (data.get("request_status") or {}).get("type") == "incomplete"
            reads: list[ChunkRead] = []
            for page in data["results"]:
                if not isinstance(page, dict) or not page.get("id") or property_attributes.row_data_source(page) != ds_id:
                    continue
                # Stamped with this answer's version, never the stored row's: a reindex that stored a newer read
                # between the query and the lookup below would otherwise take these older values as current.
                edited = page.get("last_edited_time")
                version = _row_read_version(self._parse_iso_timestamp(edited) if isinstance(edited, str) else None,
                                            read_ms)
                if version is None:
                    unstamped = True  # no version to write it at: the data source stays owed
                    continue
                record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, page["id"])
                if record is None or not record.id or record.parent_external_record_id != ds_id:
                    continue  # not stored yet: the walk saves it with its values
                reads.append(ChunkRead(record.id, kit.values(page, props.defs.fetched), version, props.defs.read_gen))
            if reads and not await kit.write_first_chunk(
                self.data_entities_processor.data_store_provider, props.defs.fetched.values(), reads, self.logger,
            ):
                return False
            if not data.get("has_more"):
                return not (capped or unstamped)
            next_cursor = data.get("next_cursor")
            if not next_cursor or next_cursor == cursor:
                return False  # more is listed but cannot be reached
            cursor = next_cursor

    async def _type_gen_only(self) -> _PropertyRead:
        """For a run whose definitions are unread: the scope's type generation alone, which a clear is stamped with.
        Without it a clear stamped 0 would lose to the claims it must remove, read at the same version under a later
        number, and report success."""
        try:
            gen = await GenerationalCatalogStore(self.config_service).type_gen(
                self.data_entities_processor.org_id, self.connector_id)
        except Exception as e:
            error_class.log_failure(
                self.logger, "notion.properties.type_gen_unread", e, level=logging.WARNING,
                include_error_text=False, connector_id=self.connector_id,
            )
            return _PropertyRead()
        return _PropertyRead(DefinitionsPass((), read_gen=gen), gen_read=True)

    async def _stored_property_read(self) -> _PropertyRead:
        """The catalog as the last sync saved it, read and never written. A reindex reads selected records: a
        connector-wide definitions read here could save an older schema over a newer one a sync saved meanwhile. A
        store failure, an unreadable scope or a scope no sync saved yet leaves the definitions unread, so rows store
        only their version and their values read as unknown. Returned, not kept: a sync on this instance keeps its own."""
        if not entities.writes_values(self.connector_name):
            return _PropertyRead()
        gen_only = await self._type_gen_only()
        if not gen_only.gen_read:
            return gen_only
        try:
            stored = await GenerationalCatalogStore(self.config_service).load_scope(
                self.data_entities_processor.org_id, self.connector_id)
        except Exception as e:
            error_class.log_failure(
                self.logger, "notion.properties.stored_unread", e, level=logging.WARNING,
                include_error_text=False, connector_id=self.connector_id,
            )
            return gen_only
        if not stored:
            return gen_only
        return _PropertyRead(DefinitionsPass(tuple(stored), fetched=self._property_kit().fetched(stored),
                                             read_gen=gen_only.defs.read_gen), read=True, gen_read=True)

    def _set_row_values(self, record: Record, page: dict[str, Any], props: _PropertyRead | None = None) -> None:
        """A row's property values from the page object just read, on every path that saves a page. A run that could
        not read the properties stores, when values go through claims, only the version read, so the row's values read
        as unknown, never as cleared; otherwise it leaves what is stored. A page that is not a row holds no values: a
        row moved out of its data source must not keep the values it had there as current. ``props``: a reindex's
        own; a sync reads with the instance's."""
        if self._per_user or not entities.writes_values(self.connector_name):
            return
        props = props or self._property_read
        record.source_version = _row_read_version(record.source_updated_at, get_epoch_timestamp_in_ms())
        if not property_attributes.row_data_source(page):
            record.source_attributes = {}
        elif props.read:
            record.source_attributes = self._property_kit().values(page, props.defs.fetched)
        elif entities.writes_claims(self.connector_name):
            record.source_attributes = {}

    async def _write_row_values(self, records: list[Record], props: _PropertyRead | None = None, *,
                                raise_lost_clears: bool = False) -> bool:
        """Values chunk 1 of rows just saved, as claims, and the claims of pages that are no longer rows cleared. A
        failed write is logged by the kit and answers False; until a later read writes them the rows' values read as
        unknown. A clear is not written while the scope's type generation is unread: stamped without it, it would lose
        to the claims it must remove. A page whose clear failed or was not written is saved as unread
        (``_read_again_after_failed_clears``): its revision may not move again, so without it nothing reads it again and
        its old values stay current. When that save fails too, the run is reported incomplete; with ``raise_lost_clears``
        (a reindex) ``ClaimClearsLost`` is raised. ``props``: the ones the values were set with (``_set_row_values``)."""
        if self._per_user or not entities.writes_claims(self.connector_name):
            return True
        props = props or self._property_read
        pages = [r for r in records if r.record_type == RecordType.WEBPAGE and r.source_attributes is not None]
        # A row moved out of its data source may keep its last_edited_time, so its upsert's version can equal the
        # stamp of the claims it holds from there: they are cleared, not left current. A clear needs no definitions,
        # so it is not skipped while they are unread. A page that never held claims is not written.
        reads = [(r, ChunkRead(r.id, r.source_attributes or {}, int(r.source_version or r.source_updated_at or 0),
                               props.defs.read_gen, clears=r.parent_record_type != RecordType.DATASOURCE))
                 for r in pages]
        if not props.read:
            # A row's empty map here means "not read", not "no values": written, it would read as absent.
            reads = [(r, read) for r, read in reads if read.clears]
        if not reads:
            return True
        # Unread definitions always leave the type generation unread too, so only clears get here then.
        if props.gen_read and await self._property_kit().write_first_chunk(
            self.data_entities_processor.data_store_provider, props.defs.fetched.values(),
            [read for _, read in reads], self.logger,
        ):
            return True
        # Only the clears: a row whose value write failed already reads unknown through its version stamp.
        saved = await self._read_again_after_failed_clears([r for r, read in reads if read.clears])
        if not saved and raise_lost_clears:
            raise ClaimClearsLost("claim clears of reindexed Notion pages were not written nor marked to retry")
        return False

    async def _read_again_after_failed_clears(self, pages: list[Record]) -> bool:
        """Save only the revision of each page as unread, so the reconcile pass (``_stored_pages_to_save_again``) and the
        walk read it again and its clear is written then. False when that save failed: the pages are reported as not retried
        and the run is not reported clean. Written through the processor, so inside a reindex the write is bound to its
        sync stamp: a sync that started since saved a newer revision, which this older one must not replace; the
        reindex then ends with ``ReindexSuperseded``, and that sync reads and clears the page itself."""
        pages = [p for p in pages if p.id]
        if not pages:
            return True
        nodes = [{"_key": p.id, "externalRevisionId": _as_unread(p.external_revision_id)} for p in pages]
        try:
            updated = await self.data_entities_processor.batch_update_nodes(nodes, CollectionNames.RECORDS.value)
            if updated is not True:
                raise RuntimeError(f"batch_update_nodes returned {updated!r}")
        except ReindexSuperseded:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "notion.claims.clear_retry_unsaved", e, include_error_text=False,
                                    connector_id=self.connector_id, pages=len(pages))
            self._clears_unsaved.update(p.external_record_id for p in pages)
            self._mark_read_failed(_CLEARS_UNSAVED)
            return False
        for page in pages:
            page.external_revision_id = _as_unread(page.external_revision_id)
        log_event(self.logger, "notion.claims.clear_retry_saved", level=logging.WARNING,
                  connector_id=self.connector_id, pages=len(pages))
        return True

    async def _write_unchanged_row_values(self, rows: list[tuple[Record, dict[str, Any]]], props: _PropertyRead) -> None:
        """For a reindex: the values of rows whose last_edited_time did not move, read from the page just fetched and
        stamped at the version the stored record holds. Their record is not saved again, so without this a row saved
        while its values could not be written (definitions unread, a failed claim write) would keep them unknown, and
        a property changed within the minute of the last read (Notion rounds last_edited_time down to it) would keep
        the old value current. A row whose stored parent is not the data source it now belongs to is left: its
        membership is the sync's to save, and values written against the old one could read as current."""
        if self._per_user or not (entities.writes_claims(self.connector_name) and props.read):
            return
        kit = self._property_kit()
        reads = [ChunkRead(record.id, kit.values(page, props.defs.fetched),
                           int(record.source_version or record.source_updated_at or 0), props.defs.read_gen)
                 for record, page in rows
                 if record.id and (ds_id := property_attributes.row_data_source(page))
                 and record.parent_external_record_id == ds_id]
        if reads:
            await kit.write_first_chunk(
                self.data_entities_processor.data_store_provider, props.defs.fetched.values(), reads, self.logger,
            )

    async def _record_property_coverage(self) -> None:
        """Every key is recorded, and stays ``building``: rows are read by the search walk of pages, and Notion says
        search "can't provide a complete inventory" and directs "To find rows in a specific data source, use Query a
        data source with the data source ID" (https://developers.notion.com/reference/search-optimizations-and-limitations).
        A walk that ended cleanly may still have missed rows, so it never proves a key's values complete. ``indexed``
        waits for a pass that reads each data source's rows through Query a data source."""
        props = self._property_read
        if not (entities.writes_claims(self.connector_name) and props.read):
            return
        await self._property_kit().record_coverage(
            self.config_service, self.data_entities_processor.org_id, props.defs.definitions,
            props.defs.fetched.values(), complete=False, log=self.logger,
        )

    def _forget_last_run(self) -> None:
        """What a run notes about its own failures starts empty: a page left in ``_failed_this_pass`` is not tried again."""
        self._sync_incomplete = False
        self._walked_from_checkpoint = False
        self._incomplete_reasons = {}
        self._read_failed = False
        self._failed_pages = set()
        self._clears_unsaved = set()
        self._failed_this_pass = set()
        self._comments_saved = set()
        self._comments_refused = set()
        self._block_comments_deferred = set()
        self._comments_forbidden = set()
        self._owed_read = {}
        self._owed_budget = None
        self._recheck_point_read = None
        self._owed_failed = None
        self._owed_failed_stored = ()
        self._stored_files_by_page = None
        self._requests = 0
        self._recheck = None
        self._recheck_tries = Counter()
        self._property_read = _PropertyRead()

    def _touch_tables_of(self, page: Record, stored: Record | None) -> None:
        """Have the tables this page is, or was, a row of indexed again: each renders its rows."""
        for record in (page, stored):
            if record is not None and record.parent_external_record_id and record.parent_record_type == RecordType.DATASOURCE:
                self._touched_data_sources.add(record.parent_external_record_id)

    async def _recheck_page_comments(self, live: dict[str, dict[str, Any]], stored_ids: set) -> None:
        """Re-read the comments of a rotating slice of stored pages, each once per run.

        Notion does not move a page's last_edited_time for a comment, so the watermark walk never
        sees one added or deleted. A run re-walks the next pages by id after where the last one
        stopped; the comment digest in the revision leaves an unchanged page as it is, and a
        changed one is indexed again with its comment attachments added or pruned.

        The first call of a run plans the slice over every stored page; each call reads those of
        them the caller lists (in per-user mode, one call per person's pass).
        """
        run = self._recheck or await self._plan_comment_recheck(stored_ids)
        if run is None:
            return
        # Besides the plan, the pages an earlier person's pass of this run was not shown the comments of: this one may see them.
        # Not those owing their blocks' comments: the owed pass reads them, within its budget.
        refused = sorted((self._comments_forbidden | self._comments_refused) & stored_ids) if active_connection() is not None else []
        todo = [
            i for i in dict.fromkeys([*run.plan, *refused])
            if i in live and i not in self._comments_saved and self._recheck_tries[i] < self._COMMENT_RECHECK_TRIES_PER_RUN
        ]
        # A person's token may lack "Read comments": it would read every page as having none.
        if todo and active_connection() is not None and not await self._token_reads_comments(todo[0]):
            self._comments_forbidden.update(todo)
            todo = []
        read: list[str] = []
        batch: list[tuple[Record, list[Permission]]] = []
        for obj_id in todo:
            self._recheck_tries[obj_id] += 1
            records = await self._records_for_search_object(live[obj_id], "page", recheck_comments=True)
            if records:
                batch.extend(records)
                read.append(obj_id)
            elif records is None:
                read.append(obj_id)
            else:
                self._mark_incomplete("The comments of some pages could not be checked again.")
        if batch and not await self._save_content_records(batch):
            self._mark_read_failed(_ROW_VALUES_UNSTORED)
        self._comments_saved.update(i for i in read if i not in self._comments_refused)
        # The whole rest of the plan: if the run stops here, the next one reads it.
        await self._write_recheck_point(run, [i for i in run.plan if i not in self._comments_saved])

    async def _read_owed_block_comments(self, live: dict[str, dict[str, Any]], stored: dict[str, Record]) -> None:
        """Read every comment of the stored pages that still owe their blocks' comments, the most recently edited
        first, within this run's request budget. Their mark is the checkpoint: one left unread is read by a later
        run, one whose blocks carry none keeps its indexed text and loses only the mark (``_records_for_search_object``).
        In per-user mode each person's pass reads the owed pages they list, from the same budget."""
        # ``stored`` is the listing's snapshot: a page this run read already says whether it still owes them.
        owed = {i: r.external_revision_id for i, r in stored.items()
                if self._owed_read.get(i, _owes_block_comments(r.external_revision_id))}
        self._block_comments_deferred |= owed.keys()
        todo = [i for i in owed if i in live and self._recheck_tries[i] < self._COMMENT_RECHECK_TRIES_PER_RUN]
        if not todo:
            return
        if self._owed_budget is None:
            self._owed_budget = await self._owed_request_budget()
        # Pages no owed read has tried first, newest first; then every page one tried that still owes them (it failed,
        # or Notion refused some of its comments), oldest attempt first. Newest first alone, one page that fails or is
        # refused every run would spend every run's budget, and the pages behind it would never get a turn. The queue
        # keeps the key it had when it held failed reads only, so a list stored before reads as the queue.
        queue = list(dict.fromkeys((await self._recheck_point_before()).get("owed_failed") or ()))
        if self._owed_failed is None:
            self._owed_failed = dict.fromkeys(queue)
            self._owed_failed_stored = tuple(queue)
        for i in queue:
            if i in stored and i not in owed:
                self._owed_failed.pop(i, None)  # no longer owed: read in full by another pass, or edited in full
        tried = set(queue)
        todo_ids = set(todo)
        # Among the untried, an unknown comment state means a read before the queue existed was refused.
        todo = sorted((i for i in todo if i not in tried), key=lambda i: (
            _reads_own_comments_only(owed[i]), _edit_part(owed[i]) or "", i), reverse=True)
        todo += [i for i in queue if i in todo_ids]
        # A person's token may lack "Read comments": it would read every block as having none.
        if active_connection() is not None and not await self._token_reads_comments(todo[0]):
            await self._keep_unread_owed_pages([stored[i] for i in todo])
            self._comments_forbidden.update(i for i in todo if _COMMENTS_REFUSED in owed[i].split("|"))
            return
        batch: list[tuple[Record, list[Permission]]] = []
        pages_in_batch = 0
        read = 0
        unread: list[Record] = []
        for n, obj_id in enumerate(todo):
            if self._owed_budget <= 0:
                unread.extend(stored[i] for i in todo[n:])
                break
            self._recheck_tries[obj_id] += 1
            before = self._requests
            records = await self._records_for_search_object(live[obj_id], "page", recheck_comments=True)
            self._owed_budget -= self._requests - before
            if records:
                batch.extend(records)
                pages_in_batch += 1
                if pages_in_batch >= self._OWED_SAVE_PAGES:
                    if not await self._save_content_records(batch):
                        self._mark_read_failed(_ROW_VALUES_UNSTORED)
                    batch, pages_in_batch = [], 0
            if obj_id in self._comments_refused:
                # Notion refused some of its comments: still owed (the read kept the mark), read by a later run after
                # the others, as a failed one is.
                self._owed_failed.pop(obj_id, None)
                self._owed_failed[obj_id] = None
                continue
            if records is None or records:
                read += 1
                self._comments_saved.add(obj_id)
                self._owed_failed.pop(obj_id, None)
            else:
                # Indexed and kept as it was, with its mark: a later run reads it again, after the others.
                self._mark_read_failed("The comments on the blocks of some pages could not be read yet.")
                unread.append(stored[obj_id])
                self._owed_failed.pop(obj_id, None)
                self._owed_failed[obj_id] = None  # to the end of the queue
        await self._keep_unread_owed_pages(unread)
        # Against what this run last stored, not what it first read: another person's pass may have written since.
        failed = tuple(self._owed_failed)[-self._OWED_FAILED_MAX:]  # full: the oldest attempts drop out
        if failed != self._owed_failed_stored:
            await self.pages_sync_point.update_sync_point(self._recheck_sync_point_key(), {"owed_failed": list(failed)})
            self._owed_failed_stored = failed
        if batch and not await self._save_content_records(batch):
            self._mark_read_failed(_ROW_VALUES_UNSTORED)
        log_event(self.logger, "notion.block_comments.owed_pass", connector_id=self.connector_id,
                  pages=read, owed=len(owed), budget_left=max(self._owed_budget, 0))

    async def _recheck_point_before(self) -> dict[str, Any]:
        """The comment re-check's point as this run first read it. Each person's pass writes the time it ran: read
        after that, a later pass's owed budget would be planned from this run's own time, nothing."""
        if self._recheck_point_read is None:
            self._recheck_point_read = dict(
                (await self.pages_sync_point.read_sync_point(self._recheck_sync_point_key())) or {})
        return self._recheck_point_read

    async def _last_recheck_at(self) -> int | None:
        """When the comment re-check ran before this run."""
        return (await self._recheck_point_before()).get("at")

    async def _keep_unread_owed_pages(self, records: list[Record]) -> None:
        """During a full sync, note the listed owed pages this pass did not read (failed, or past the budget), and their
        files, as kept: nothing wrote them, and the run stays complete, so the unlink after it would strip them. The
        rotation, which owed pages are left out of, marks the run incomplete for such a page instead. The files come
        from one read per run, not one per page: past the budget, that can be most pages of a first sync."""
        if not records or not self.data_entities_processor.full_sync_running(self.connector_id):
            return
        self._note_kept([r.id for r in records])
        try:
            if self._stored_files_by_page is None:
                files = await self.data_entities_processor.get_records_by_record_type(self.connector_id, RecordType.FILE)
                by_page: dict[str, list[str]] = defaultdict(list)
                for file in files or []:
                    if file.parent_external_record_id:
                        by_page[file.parent_external_record_id].append(file.id)
                self._stored_files_by_page = by_page
            self._note_kept([i for r in records for i in self._stored_files_by_page.get(r.external_record_id, ())])
        except Exception as e:
            error_class.log_failure(self.logger, "notion.block_comments.owed_keep_failed", e,
                                    include_error_text=False, connector_id=self.connector_id, pages=len(records))
            self._mark_incomplete("Some pages whose block comments could not be read could not be kept linked.")

    async def _owed_request_budget(self) -> int:
        """Half the requests Notion allows in the time since the comment re-check last ran, within one cycle."""
        at = await self._last_recheck_at()
        now = get_epoch_timestamp_in_ms()
        elapsed = self._COMMENT_RECHECK_UNTIMED_MS if at is None else min(max(now - at, 0), self._COMMENT_RECHECK_CYCLE_MS)
        return int(elapsed / 1000 * self._REQUESTS_PER_S * self._OWED_SHARE_OF_INTERVAL)

    async def _plan_comment_recheck(self, stored_ids: set) -> _CommentRecheck | None:
        ids = sorted(stored_ids - self._comments_saved)
        if not ids:
            return None
        saved = (await self.pages_sync_point.read_sync_point(self._recheck_sync_point_key())) or {}
        after = saved.get("after") or ""
        now = get_epoch_timestamp_in_ms()
        if self._recheck_point_read is None:
            self._recheck_point_read = dict(saved)
        at = saved.get("at")
        elapsed = self._COMMENT_RECHECK_UNTIMED_MS if at is None else min(max(now - at, 0), self._COMMENT_RECHECK_CYCLE_MS)
        size = min(
            self._COMMENT_RECHECK_MAX_PAGES_PER_SYNC,
            max(self._COMMENT_RECHECK_PAGES_PER_SYNC, math.ceil(len(ids) * elapsed / self._COMMENT_RECHECK_CYCLE_MS)),
        )
        start = bisect.bisect_right(ids, after)
        # What the last run left goes first, as the partial-sync notice promises, and counts toward the run's max.
        id_set = set(ids)
        retry = [i for i in saved.get("retry") or [] if i in id_set][: self._COMMENT_RECHECK_MAX_PAGES_PER_SYNC]
        carried = frozenset(retry)
        fresh: list[str] = []
        for page_id in (ids[start:] + ids[:start])[:size]:
            if page_id not in carried:
                if len(retry) + len(fresh) >= self._COMMENT_RECHECK_MAX_PAGES_PER_SYNC:
                    break
                fresh.append(page_id)
            after = page_id  # moves only past pages that are in the plan
        self._recheck = _CommentRecheck(plan=retry + fresh, after=after, at=now, carried=carried)
        return self._recheck

    async def _token_reads_comments(self, page_id: str) -> bool:
        """False only when Notion answers 403. Any other failure is left to the page reads."""
        self._pass_stats["comment_probes"] = self._pass_stats.get("comment_probes", 0) + 1
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_comments(block_id=page_id, page_size=1)
        except Exception as e:
            log_skipped_part(self.logger, e, "Notion comment access check failed: %s", e)
            return True
        return getattr(response, "status_code", None) != HTTPStatus.FORBIDDEN

    def _recheck_sync_point_key(self) -> str:
        return generate_record_sync_point_key(RecordType.WEBPAGE.value, "notion_comment_recheck", "global")

    async def _finish_comment_recheck(self, *, every_view_listed: bool) -> None:
        """The last write of a run that reached its end. Pages that failed are kept. A page no call tried is kept
        only if a view was missing, and only once: nobody may ever list it, and it must not fill the next runs."""
        run = self._recheck
        if run is None:
            return
        unread = [i for i in run.plan if i not in self._comments_saved]
        failed = [i for i in unread if self._recheck_tries[i]]
        untried = [] if every_view_listed else [i for i in unread if not self._recheck_tries[i] and i not in run.carried]
        # shortcut: failed pages beyond this wait for the rotation. Half the run's max, so pages that fail
        # every run at most double the length of a rotation.
        room = self._COMMENT_RECHECK_MAX_PAGES_PER_SYNC // 2
        await self._write_recheck_point(run, failed[:room] + untried)

    async def _write_recheck_point(self, run: _CommentRecheck, retry: list[str]) -> None:
        # ``retry`` is written even when empty: a sync point write merges, so a key left out keeps its old value.
        point: dict[str, Any] = {"after": run.after, "at": run.at, "retry": retry}
        if point != run.written:
            await self.pages_sync_point.update_sync_point(self._recheck_sync_point_key(), point)
            run.written = point

    async def _refresh_touched_data_sources(self) -> None:
        """Save the data sources whose rows changed this sync under a new revision.

        Their table record renders every row, but Notion does not move a data source's
        last_edited_time for a row edit, so it would never be indexed again. One that cannot be
        read now stays touched for the next sync.
        """
        touched = self._touched_data_sources - self._fresh_data_sources
        self._touched_data_sources = set()
        batch: list[tuple[Record, list[Permission]]] = []
        for ds_id in sorted(touched):
            if await self.data_entities_processor.get_record_by_external_id(self.connector_id, ds_id) is None:
                continue
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_data_source_by_id(ds_id)
            obj = response.data.json() if response and response.success and response.data else None
            if not isinstance(obj, dict):
                if not self._is_definitive_not_found(response):
                    self._mark_incomplete("Some Notion databases whose rows changed could not be read.")
                    self._touched_data_sources.add(ds_id)
                continue
            if obj.get("archived") or obj.get("in_trash"):
                continue
            records = await self._records_for_search_object(obj, "data_source", rows_changed=True)
            if records:
                batch.extend(records)
            elif records == []:
                self._mark_incomplete("Some Notion databases whose rows changed could not be saved again.")
                self._touched_data_sources.add(ds_id)
        if batch and not await self._save_content_records(batch):
            self._mark_read_failed(_ROW_VALUES_UNSTORED)
        await self._persist_touched_data_sources()

    def _touched_sync_point_key(self) -> str:
        return generate_record_sync_point_key(RecordType.DATASOURCE.value, "notion_touched_data_sources", "global")

    async def _persist_touched_data_sources(self) -> None:
        """Keep the touched set in a sync point: it is drained only after the walks, so a crash or
        restart before that would leave the tables of rows already saved stale."""
        ids = sorted(self._touched_data_sources)
        if ids != self._persisted_touched:
            await self.pages_sync_point.update_sync_point(self._touched_sync_point_key(), {"ids": ids})
            self._persisted_touched = ids

    async def _delete_records(self, records: list[Record]) -> bool:
        """Delete pages or data sources with their file records; True if every delete succeeded.

        Child pages and data sources stay: each is confirmed on its own, and one that is still
        shared is detached to the workspace root, where browse lists it (Confluence Cloud's
        ``_delete_content_records`` does the same).
        """
        failed = 0
        for record in records:
            try:
                children = await self.data_entities_processor.get_records_by_parent(
                    self.connector_id, record.external_record_id, visibility=RecordVisibility.ALL
                )
                owned = [c for c in children or [] if c.record_type == RecordType.FILE]
                kept = [c for c in children or [] if c.record_type != RecordType.FILE]
                # Detach first: a retry after a failed delete finds the page again, not its orphans.
                if kept:
                    await self.data_entities_processor.on_records_detached_from_parent([c.id for c in kept])
                for child in owned:
                    await self.data_entities_processor.on_record_deleted(child.id)
                await self.data_entities_processor.on_record_deleted(record.id)
            except Exception as e:
                failed += 1
                self.logger.warning("Could not delete Notion record %s: %s", record.external_record_id, e)
        if failed:
            self.logger.warning("%d of %d Notion records could not be deleted; retrying next sync", failed, len(records))
        return not failed

    async def run_incremental_sync(self) -> None:
        """Run incremental sync (delegates to full sync)."""
        await self.run_sync()

    # ==================== Placeholder reconciliation ====================

    # Which endpoint answers for a stub of each record type. A stub whose type is absent
    # here (FILE, or a block id that leaked in) is left alone rather than guessed at.
    _PLACEHOLDER_OBJECT_TYPES = {
        RecordType.WEBPAGE: "page",
        RecordType.DATASOURCE: "data_source",
    }

    async def _fetch_placeholder_object(self, stub: Record) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Resolve one stub against Notion. Returns (verdict, payload).

        Verdicts: ``in_scope`` (payload set), ``gone``, ``unknown``. Only a real 404 or an
        explicitly archived object is ``gone``; every other failure is ``unknown`` and the
        stub is left for the next sync. Getting this wrong the other way would tear down
        good hierarchy on a rate limit.
        """
        object_type = self._PLACEHOLDER_OBJECT_TYPES.get(stub.record_type)
        if not object_type or not stub.external_record_id:
            return "unknown", None

        datasource = await self._get_fresh_datasource()
        if object_type == "page":
            response = await datasource.retrieve_page(stub.external_record_id)
        elif object_type == "data_source":
            response = await datasource.retrieve_data_source_by_id(stub.external_record_id)
        else:
            return "unknown", None

        if self._is_definitive_not_found(response):
            return "gone", None
        if not response or not response.success or not response.data:
            return "unknown", None

        payload = response.data.json()
        if not isinstance(payload, dict):
            return "unknown", None
        if payload.get("archived") or payload.get("in_trash"):
            # Trashed objects still answer 200. Sync skips them (see _sync_objects_by_type),
            # so they will never become real records — treat as gone. A restore bumps
            # last_edited_time, so the object re-syncs and the link re-forms on its own.
            return "gone", None
        return "in_scope", payload

    async def _detach_placeholder_children(self, stub: Record) -> int:
        """Clear the dangling parent pointer on a stub's children, before deleting it.

        Deleting the stub on its own is not enough: the record-group root listing selects
        on the persisted ``externalParentId`` while child expansion walks edges, so a child
        left pointing at a deleted parent is excluded from the root *and* has nothing to
        expand from — it disappears from the browse tree entirely.

        Writes the base node directly rather than going through ``on_new_records``: that
        path gates its only upsert on a revision change, so the field write would be
        silently dropped, and it would republish indexing events for these records.
        """
        children = await self.data_entities_processor.get_records_by_parent(
            self.connector_id, stub.external_record_id
        )
        if not children:
            return 0

        nodes = []
        for child in children:
            child.parent_external_record_id = None
            child.parent_record_type = None
            # Only the parent field: a rerun must not write back state indexing changed since.
            nodes.append({"_key": child.id, "externalParentId": None})

        # Base node only — batch_upsert_records would also rewrite the type doc, and
        # these come back as base Records whose type payload is the wrong shape.
        # execute_in_transaction runs it again on a write conflict.
        updated = await self.data_store_provider.execute_in_transaction(
            lambda tx_store: tx_store.batch_update_nodes(nodes, CollectionNames.RECORDS.value)
        )

        # The providers report a partial write by returning False, not by raising. Deleting
        # the stub anyway would strand whichever children kept their now-dangling parent
        # pointer — the exact orphaning this method exists to prevent — so refuse to let the
        # caller proceed and leave the stub for the next sweep to retry.
        if updated is not True:
            raise RuntimeError(
                f"detach of {len(children)} child record(s) from {stub.external_record_id} "
                f"did not fully apply (batch_update_nodes returned {updated!r})"
            )
        return len(children)

    async def _rehome_children(
        self,
        children: List[Record],
        *,
        new_parent_external_id: Optional[str],
        new_parent_type: Optional[RecordType],
    ) -> None:
        """Point children at a new parent (field + PARENT_CHILD edge), or detach them.

        Browse lists roots by ``externalParentId IS NULL`` and expands children by
        edges. Updating the field without the edge (or the edge without nulling the
        field) hides the child. If the new parent is not in the graph yet, detach
        so they stay visible at the workspace root.
        """
        parent_record = None
        if new_parent_external_id:
            parent_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, new_parent_external_id
            )
            if parent_record is None:
                new_parent_external_id = None
                new_parent_type = None

        nodes = []
        for child in children:
            child.parent_external_record_id = new_parent_external_id
            child.parent_record_type = new_parent_type
            # Only the parent field: a rerun must not write back state indexing changed since.
            nodes.append({"_key": child.id, "externalParentId": new_parent_external_id})

        async def rehome(tx_store: TransactionStore) -> None:
            if nodes:
                updated = await tx_store.batch_update_nodes(
                    nodes, CollectionNames.RECORDS.value
                )
                if updated is not True:
                    raise RuntimeError(
                        f"re-home of {len(children)} child record(s) did not fully apply "
                        f"(batch_update_nodes returned {updated!r})"
                    )
            for child in children:
                await tx_store.delete_parent_child_edge_to_record(child.id)
                if parent_record is not None:
                    await tx_store.create_record_relation(
                        parent_record.id,
                        child.id,
                        RecordRelations.PARENT_CHILD.value,
                    )

        # Run again on a write conflict: the children may be indexing.
        await self.data_store_provider.execute_in_transaction(rehome)

    async def _retire_database_container_record(self, record: Record) -> None:
        """Re-home children of a leftover DATABASE container, then delete it.

        Only a definitive 404/trash is treated as gone. A 429/5xx raises so the
        caller leaves the container for the next run.
        """
        if not record.id:
            return
        if not record.external_record_id:
            await self.data_entities_processor.on_record_deleted(record.id)
            return

        children = await self.data_entities_processor.get_records_by_parent(
            self.connector_id, record.external_record_id
        )

        try:
            payload = await self._retrieve_database_payload(record.external_record_id)
        except _DatabaseGone:
            if children:
                await self._rehome_children(
                    children, new_parent_external_id=None, new_parent_type=None
                )
            await self.data_entities_processor.on_record_deleted(record.id)
            self.logger.debug(
                "Retired unreachable Notion database container %s and detached %d child record(s)",
                record.external_record_id, len(children),
            )
            return

        data_source_id = self._first_data_source_id(payload)
        hop_id, hop_type = await self._parent_ref_from_database_payload(
            payload, {record.external_record_id}
        )

        datasource_children = [
            child for child in children if child.record_type == RecordType.DATASOURCE
        ]
        other_children = [
            child for child in children if child.record_type != RecordType.DATASOURCE
        ]
        if datasource_children:
            await self._rehome_children(
                datasource_children,
                new_parent_external_id=hop_id,
                new_parent_type=hop_type,
            )
        if other_children:
            await self._rehome_children(
                other_children,
                new_parent_external_id=data_source_id or hop_id,
                new_parent_type=(
                    RecordType.DATASOURCE if data_source_id else hop_type
                ),
            )

        await self.data_entities_processor.on_record_deleted(record.id)
        self.logger.debug(
            "Retired leftover Notion database container %s and re-homed %d child record(s)",
            record.external_record_id, len(children),
        )

    async def _retire_leftover_database_records(self) -> None:
        """Drop DATABASE containers the old sweep already promoted to real records."""
        try:
            leftovers = await self.data_entities_processor.get_records_by_record_type(
                self.connector_id, RecordType.DATABASE
            )
        except Exception as e:
            log_skipped_part(
                self.logger, e, "Could not load leftover Notion database containers: %s", e
            )
            # The stored containers are unknown, so they cannot be noted kept.
            self._mark_incomplete("Removing Notion databases that no longer exist failed.")
            return

        if not leftovers:
            return

        retired = 0
        for record in leftovers:
            try:
                await self._retire_database_container_record(record)
                retired += 1
            except Exception as e:
                self.logger.warning(
                    "Leaving Notion database container %s for the next sync: %s",
                    record.external_record_id, e,
                )
                self._note_kept([record.id])
                self._mark_read_failed("Removing some Notion databases that no longer exist failed; the next sync tries again.")
        self.logger.info(
            "Leftover database pass: retired %d of %d container(s)",
            retired, len(leftovers),
        )

    async def _sweep_placeholder_records(self, *, for_user: bool = False) -> None:
        """Reconcile parent stubs left behind when a child synced but its parent did not.

        Notion lets a user share individual nested pages, so "child in scope, parent out of
        scope" is a permanent state, not a race — the framework's stub would otherwise wait
        forever to be reconciled and stay visible as a raw UUID. Resolving each stub by id
        also reaches parents the search pass cannot, since a fetch by id ignores the
        last_edited_time watermark.

        Runs at the tail of every sync; idempotent and keyed by external id, so an
        interrupted sweep is finished by the next one.
        """
        try:
            seeds = await self.data_entities_processor.get_placeholder_records(self.connector_id)
        except Exception as e:
            self._mark_incomplete("Checking pages whose parent page was not synced yet failed.")
            error_class.log_skipped_part(self.logger, e, f"Placeholder sweep: could not load placeholders: {e}")
            return

        visited: set = set()
        frontier: List[Record] = []
        for stub in seeds:
            if stub.external_record_id and stub.external_record_id not in visited:
                visited.add(stub.external_record_id)
                frontier.append(stub)

        if not frontier:
            return

        # A per-user pass sweeps once for every connected user; only the workspace sweep is a step of the run.
        log = self.logger.debug if for_user else self.logger.info
        log(f"Placeholder sweep: {len(frontier)} stub(s) to reconcile")
        promoted = detached = untouched = 0
        total = 0

        while frontier:
            results = await gather_with_concurrency(
                self._PLACEHOLDER_SWEEP_CONCURRENCY,
                *[self._fetch_placeholder_object(stub) for stub in frontier],
                return_exceptions=True,
            )

            next_frontier: List[Record] = []
            for stub, result in zip(frontier, results):
                if isinstance(result, BaseException):
                    self.logger.warning(
                        "Placeholder sweep: %s failed, leaving stub for next sync: %s",
                        stub.external_record_id, result,
                    )
                    untouched += 1
                    self._mark_read_failed(_PLACEHOLDER_UNCHECKED)
                    continue

                if stub.record_type == RecordType.DATABASE:
                    try:
                        await self._retire_database_container_record(stub)
                        detached += 1
                    except Exception as e:
                        error_class.log_skipped_part(
                            self.logger, e, "Placeholder sweep: failed to retire database container %s: %s",
                            stub.external_record_id, e,
                        )
                        untouched += 1
                        self._mark_read_failed(
                            "Removing some Notion databases that no longer exist failed; the next sync tries again."
                        )
                    continue

                verdict, payload = result
                try:
                    if verdict == "in_scope":
                        parent_ref = await self._materialize_placeholder(stub, payload)
                        promoted += 1
                        if parent_ref and parent_ref not in visited:
                            visited.add(parent_ref)
                            parent_record = await self.data_entities_processor.get_record_by_external_id(
                                self.connector_id, parent_ref
                            )
                            if parent_record is not None and parent_record.is_placeholder:
                                next_frontier.append(parent_record)
                    elif verdict == "gone" and active_connection() is not None:
                        # One user's 404: another user may still reach it. Stubs are never
                        # visible, so leaving it costs nothing.
                        untouched += 1
                    elif verdict == "gone":
                        moved = await self._detach_placeholder_children(stub)
                        await self.data_entities_processor.on_record_deleted(stub.id)
                        detached += 1
                        self.logger.debug(
                            "Placeholder sweep: %s is not reachable in Notion; removed the "
                            "stub and moved %d child record(s) to the workspace root",
                            stub.external_record_id, moved,
                        )
                    else:
                        untouched += 1
                        if self._PLACEHOLDER_OBJECT_TYPES.get(stub.record_type) and stub.external_record_id:
                            # A stub that can be looked up answered "unknown": Notion's answer failed, not the stub.
                            self._mark_read_failed(_PLACEHOLDER_UNCHECKED)
                except _DatabaseGone:
                    if active_connection() is not None:
                        untouched += 1  # as for "gone" above: one user's view decides nothing here
                        continue
                    moved = await self._detach_placeholder_children(stub)
                    await self.data_entities_processor.on_record_deleted(stub.id)
                    detached += 1
                    self.logger.debug(
                        "Placeholder sweep: %s parent database is gone; removed the "
                        "stub and moved %d child record(s) to the workspace root",
                        stub.external_record_id, moved,
                    )
                except Exception as e:
                    error_class.log_skipped_part(
                        self.logger, e, "Placeholder sweep: failed to reconcile %s: %s",
                        stub.external_record_id, e,
                    )
                    untouched += 1
                    self._mark_read_failed(_PLACEHOLDER_UNCHECKED)

            total += len(frontier)
            if total > self._PLACEHOLDER_SWEEP_SAFETY_MAX:
                self.logger.error(
                    f"Placeholder sweep exceeded safety bound "
                    f"({self._PLACEHOLDER_SWEEP_SAFETY_MAX}); aborting"
                )
                break
            frontier = next_frontier

        log(
            "Placeholder sweep done: %d promoted, %d removed, %d left for next sync",
            promoted, detached, untouched,
        )

    async def _materialize_placeholder(
        self, stub: Record, payload: Dict[str, Any]
    ) -> Optional[str]:
        """Turn a resolvable stub into the real record. Returns its own parent external id.

        ``on_new_records`` promotes in place: the processor matches on external id, reuses
        the stub's record id, and flips ``is_placeholder`` to False once a real record with
        the same id is upserted.
        """
        object_type = self._PLACEHOLDER_OBJECT_TYPES.get(stub.record_type)
        database_parent_id = None
        database_parent_record_type = None
        if object_type == "data_source":
            parent = payload.get("parent", {}) or {}
            if parent.get("type") == "database_id" and parent.get("database_id"):
                # A failure here must not upsert with parent=None — that would clear the
                # PARENT_CHILD edge — so leave the stub alone and retry next sync.
                database_parent_id, database_parent_record_type = (
                    await self._get_database_parent_ref(parent["database_id"])
                )

        record = await self._transform_to_webpage_record(
            payload,
            object_type,
            database_parent_id=database_parent_id,
            database_parent_record_type=database_parent_record_type,
        )
        if not record:
            raise RuntimeError(f"could not transform {object_type} {stub.external_record_id}")

        record.id = stub.id
        record.record_group_id = stub.record_group_id
        if not record.external_record_group_id:
            record.external_record_group_id = stub.external_record_group_id or self.workspace_id
        record.inherit_permissions = True

        # Same gate the search pass applies (see _sync_objects_by_type). Without it the
        # sweep is a way in for content the user filtered off: promoting a stub publishes a
        # newRecord event and indexes a page whose type has indexing disabled.
        indexing_enabled = self._indexing_wanted(RecordType.WEBPAGE if object_type == "page" else RecordType.DATASOURCE)
        if not indexing_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        if object_type == "page":
            self._set_row_values(record, payload)
        mark = self._row_mark(payload, object_type)
        record.external_revision_id = with_row_mark(record.external_revision_id, mark)
        if mark and indexing_enabled and object_type == "page":
            self._keep_row_properties(payload, record.external_revision_id)
        rows = await self._with_user_grants([(record, [])], active_connection())
        await self.data_entities_processor.on_new_records(rows)
        if not await self._write_row_values([record]):
            self._mark_read_failed(_ROW_VALUES_UNSTORED)
        self.logger.debug(
            "Placeholder sweep: resolved %s -> %r",
            stub.external_record_id, record.record_name,
        )
        return record.parent_external_record_id

    async def _retry_once_after_401[T](self, call: Callable[[], Awaitable[T]]) -> T:
        """A preview or download that Notion refused with 401 (an expired OAuth access token):
        refresh the token once and try again, as run_sync does, before telling the user to reconnect."""
        try:
            return await call()
        except HTTPException as e:
            reconnect = map_source_status(_UNAUTHORIZED_STATUS, connector=self.display_name)
            if (e.status_code, e.detail) != (reconnect.status_code, reconnect.detail):
                raise
            if not await self._refresh_after_unauthorized():
                raise
        await self._get_fresh_datasource()
        return await call()

    async def get_signed_url(self, record: Record) -> str | None:
        async with self._as_a_reader_of(record):
            return await self._retry_once_after_401(lambda: self._get_signed_url_once(record))

    async def _get_signed_url_once(self, record: Record) -> Optional[str]:
        """
        Get a signed URL for a file record by fetching the latest URL from Notion API.

        Routes to appropriate handler based on external_record_id prefix:
        - Comment attachments: "ca_" prefix
        - Block files: no prefix (default)
        """
        try:
            if not self.data_source:
                raise connector_not_ready(self.display_name)

            external_id = record.external_record_id
            if _is_comment_attachment_id(external_id):
                return await self._get_comment_attachment_url(record)
            else:
                return await self._get_block_file_url(record)

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Failed to get signed URL for {record.external_record_id}: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _get_comment_attachment_url(self, record: Record) -> Optional[str]:
        """
        Get signed URL for a comment attachment by fetching from Notion API.

        Extracts comment_id and normalized_filename from external_record_id format: ca_{comment_id}_{normalized_filename}
        Matches attachment by normalized filename.
        """
        external_id = record.external_record_id

        # Extract comment_id and normalized_filename from format: ca_{comment_id}_{normalized_filename}
        if not external_id.startswith("ca_"):
            raise ValueError(
                f"Invalid comment attachment external_record_id format: {external_id}. "
                f"Expected format: ca_{{comment_id}}_{{normalized_filename}}"
            )

        # Remove "ca_" prefix and split
        # The normalized_filename may contain underscores, so we need to split carefully
        # Format: ca_{comment_id}_{normalized_filename}
        # We know comment_id is a UUID (no underscores), so we can split on first underscore after ca_
        parts = external_id[3:].split("_", 1)
        if not parts or not parts[0]:
            raise ValueError(f"Failed to extract comment_id from external_record_id: {external_id}")

        comment_id = parts[0]
        # normalized_filename is everything after the first underscore (may contain more underscores)
        normalized_filename = parts[1] if len(parts) > 1 else None

        if not normalized_filename:
            self.logger.warning(f"No normalized filename found in external_record_id: {external_id}")
            return None

        # Fetch comment data from Notion API
        datasource = await self._get_fresh_datasource()
        response = await datasource.retrieve_comment(comment_id)
        # The stored signed_url expires in ~1h, so falling back to it turns a
        # revoked token into an opaque 403 from Notion's file host.
        if not response.success:
            self.logger.warning(f"Failed to fetch comment {comment_id} for attachment")
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector=self.display_name,
                status=response.status_code,
                message=response.error,
            )
        # The URL stored at sync time expired within the hour: no fresh one means not found.
        if not response.data:
            return None

        comment_data = response.data.json() if hasattr(response.data, 'json') else {}
        attachments = comment_data.get("attachments", [])

        if not attachments:
            return None

        for attachment_id, attachment in self._comment_attachment_ids(comment_id, attachments):
            if attachment_id == external_id:
                return attachment["file"].get("url") or None

        # No match found - return None (removed fallback to first attachment)
        self.logger.warning(
            f"Could not find attachment with normalized filename '{normalized_filename}' "
            f"for comment {comment_id}"
        )
        return None

    async def _get_block_file_url(self, record: Record) -> Optional[str]:
        """
        Get signed URL for a block file by fetching from Notion API.

        The external_record_id is the block_id itself.
        """
        url, _ = await self._get_block_file_source(record)
        return url

    async def _get_file_source(self, record: Record) -> tuple[str | None, bool]:
        """The file's current URL, and whether Notion hosts it. Comment attachments always are;
        a block file is Notion-hosted when its type is "file", and user-supplied when "external"."""
        external_id = record.external_record_id or ""
        if _is_comment_attachment_id(external_id):
            return await self._get_signed_url_once(record), True
        if not self.data_source:
            raise connector_not_ready(self.display_name)
        try:
            return await self._get_block_file_source(record)
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Failed to get file URL for {external_id}: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _get_block_file_source(self, record: Record) -> tuple[str | None, bool]:
        block_id = record.external_record_id

        if not block_id:
            raise ValueError(f"Invalid block file external_record_id: {block_id}")

        datasource = await self._get_fresh_datasource()
        response = await datasource.retrieve_block(block_id)
        # The stored signed_url expires in ~1h, so falling back to it turns a
        # revoked token into an opaque 403 from Notion's file host.
        if not response.success:
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector=self.display_name,
                status=response.status_code,
                message=response.error,
            )
        # The URL stored at sync time expired within the hour: no fresh one means not found.
        if not response.data:
            return None, True

        block_data = response.data.json() if hasattr(response.data, 'json') else {}
        if block_data.get("in_trash") or block_data.get("archived"):
            # Notion still returns a trashed block; its file is gone from the page.
            return None, True
        block_type = block_data.get("type", "")
        type_data = block_data.get(block_type, {})

        for key in ["file", "external"]:
            if key in type_data and isinstance(type_data[key], dict):
                url = type_data[key].get("url")
                if url:
                    return url, key == "file"

        return None, True

    async def _stream_external_file(self, url: str) -> AsyncGenerator[bytes, None]:
        """A file a page links to by URL, through the SSRF guard and capped in size."""
        try:
            fetched = await PublicUrlFetcher().get(url, PublicFetchLimits(max_bytes=_EXTERNAL_FILE_MAX_BYTES))
        except (UnsafeUrlError, ResponseTooLargeError) as e:
            self.logger.warning("Refusing external file %s: %s", redact_url(url), e)
            raise not_downloadable(
                "This file is linked from Notion by URL and cannot be downloaded by the server.",
                connector=self.display_name,
            ) from e
        except PublicFetchError as e:
            self.logger.warning("External file %s could not be fetched: %s", redact_url(url), e)
            raise to_stream_error(e, connector=self.display_name) from e
        raise_for_stream_fetch(
            success=fetched.status_code == HTTPStatus.OK,
            has_payload=True,
            connector=self.display_name,
            status=fetched.status_code,
            message=f"HTTP {fetched.status_code} from the linked file's host",
        )
        for i in range(0, len(fetched.content), 64 * 1024):
            yield fetched.content[i:i + 64 * 1024]

    async def stream_record(self, record: Record) -> StreamingResponse:
        # The content is read before the response is returned, so the reader's credential covers it.
        async with self._as_a_reader_of(record):
            return await self._retry_once_after_401(lambda: self._stream_record_once(record))

    async def _stream_record_once(self, record: Record) -> StreamingResponse:
        """
        Stream record content from Notion.

        For pages: Fetches all block children recursively and converts to BlocksContainer
        For data_sources: Fetches properties and rows, converts to TABLE block structure
        For comments: Fetches comment details using retrieve_comment API
        For files: Not applicable (files are already stored as FileRecord)

        Args:
            record: The record to stream

        Returns:
            StreamingResponse: JSON streaming response with BlocksContainer or comment data
        """
        try:
            self.logger.debug(f"📥 Streaming record: {record.record_name} ({record.external_record_id})")

            if not self.data_source:
                raise connector_not_ready(self.display_name)

            # Handle file records
            if record.record_type == RecordType.FILE:
                signed_url, notion_hosted = await self._get_file_source(record)

                if not signed_url:
                    raise not_found_at_source(self.display_name)

                content = (
                    stream_content(
                        signed_url,
                        record.id,
                        record.record_name,
                        self.display_name,
                        public_only=public_only_for_scope(self.scope),
                    )
                    if notion_hosted else self._stream_external_file(signed_url)
                )
                # The first chunk is read before the response starts, so an expired URL or a
                # refused host is a real status rather than a truncated 200.
                return await start_streaming_response(create_stream_record_response(
                    content,
                    filename=record.record_name,
                    mime_type=record.mime_type or "application/octet-stream",
                    fallback_filename=record.external_record_id,
                    additional_headers={
                        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(record.record_name or "file"),
                    },
                ))
            elif record.record_type == RecordType.DATASOURCE:
                # Fetch data source as table blocks
                parser = NotionBlockParser(self.logger, self.config_service)
                blocks_container = await self._fetch_data_source_as_blocks(
                    record.external_record_id,
                    parser
                )

                # Resolve child records for table rows (database row pages with children)
                await self._resolve_table_row_children(blocks_container.blocks, parent_data_source_record=record)

                # Stream blocks container as JSON in chunks
                async def generate_blocks_json() -> AsyncGenerator[bytes, None]:
                    json_str = blocks_container.model_dump_json(indent=2, exclude_none=True)
                    # Yield in chunks of 8KB for efficient streaming
                    chunk_size = 8192
                    encoded = json_str.encode('utf-8')
                    for i in range(0, len(encoded), chunk_size):
                        yield encoded[i:i + chunk_size]

                return StreamingResponse(
                    generate_blocks_json(),
                    media_type='application/octet-stream',
                    headers={
                        "Content-Disposition": f'inline; filename="{record.external_record_id}_data_source.json"'
                    }
                )
            elif record.record_type == RecordType.DATABASE:
                raise HTTPException(
                    status_code=404,
                    detail="Notion database containers are not indexed",
                )
            elif record.record_type == RecordType.WEBPAGE:
                parser = NotionBlockParser(self.logger, self.config_service)
                # Extract page URL from record.weburl (if available)
                parent_page_url = record.weburl if hasattr(record, 'weburl') and record.weburl else None

                blocks_container = await self._fetch_page_as_blocks(
                    record.external_record_id,
                    parser,
                    parent_page_url=parent_page_url,
                    leading=await self._row_property_blocks(record, parser, parent_page_url),
                )
                # Comments of the blocks just rendered: one walk instead of a second one over the
                # page, and a failed comment fetch fails the stream instead of indexing the page
                # without its comments for good.
                await self._attach_stream_comments(
                    blocks_container, record.external_record_id, parent_page_url, parser,
                    revision=record.external_revision_id, record=record,
                )

                # Resolve child reference block IDs (creates minimal records for unsynced children)
                await self._resolve_child_reference_blocks(blocks_container.blocks, parent_record=record)

                # Stream blocks container as JSON in chunks
                async def generate_blocks_json() -> AsyncGenerator[bytes, None]:
                    json_str = blocks_container.model_dump_json(indent=2, exclude_none=True)
                    # Yield in chunks of 8KB for efficient streaming
                    chunk_size = 8192
                    encoded = json_str.encode('utf-8')
                    for i in range(0, len(encoded), chunk_size):
                        yield encoded[i:i + chunk_size]
                    # Reached only once every chunk was taken: the delivered page gives its cache slot back.
                    cached = self._sync_comments.get(record.external_record_id)
                    if cached is not None and cached[0] == record.external_revision_id:
                        del self._sync_comments[record.external_record_id]

                return StreamingResponse(
                    generate_blocks_json(),
                    media_type='application/octet-stream',
                    headers={
                        "Content-Disposition": f'inline; filename="{record.external_record_id}_page.json"'
                    }
                )
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Streaming not supported for record type: {record.record_type}"
                )

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"❌ Failed to stream record: {e}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _attach_stream_comments(
        self,
        blocks_container: BlocksContainer,
        page_id: str,
        page_url: str | None,
        parser: NotionBlockParser,
        revision: str | None = None,
        record: Record | None = None,
    ) -> None:
        block_ids = list(dict.fromkeys(
            b.source_id for b in blocks_container.blocks
            # A child page or database reference names another record, whose comments are its own.
            if b.source_id and b.sub_type != BlockSubType.CHILD_RECORD and b.source_id != page_id
        ))
        comments_by_block: dict[str, list[tuple[dict[str, Any], str]]] = defaultdict(list)
        # Read here, freed on delivery: an attempt that fails or is not delivered must not read every block's comments again.
        cached = self._sync_comments.get(page_id)
        if cached is not None and revision and cached[0] == revision:
            # The sync read these comments for this very revision: no comments call per block again.
            wanted = set(block_ids) | {page_id}
            comments_by_block.update({bid: items for bid, items in cached[1].items() if bid in wanted})
        elif _comments_read_as_none(revision):
            # The read that stored this revision found no comments. Without this, a page the cache
            # no longer holds (indexed after the next sync began, or after a restart) reads every
            # block's comments a second time. A comment added since waits for the re-check rotation,
            # as on a page whose comments the cache held.
            return
        else:
            if cached is not None and cached[0] != revision:
                del self._sync_comments[page_id]  # a later or an earlier read's: never used by this revision
            # Owed: the stream shows what the revision read, the page's own comments. Unless a refusal left them
            # unknown: the re-check that kept the mark may have read some blocks' comments, which must not drop out.
            blocks = [] if _reads_own_comments_only(revision) else block_ids
            for comment, block_id in await self._read_stream_comments(page_id, blocks, record):
                comments_by_block[block_id].append((comment, block_id))
        if comments_by_block:
            await self._attach_comments_to_blocks(
                blocks_container.blocks, blocks_container.block_groups, dict(comments_by_block),
                page_id, page_url, parser,
            )

    async def _read_stream_comments(
        self, page_id: str, block_ids: list[str], record: Record | None,
    ) -> list[tuple[dict[str, Any], str]]:
        """The comments a page is indexed with.

        Notion refuses them (403) to a credential without "Read comments", which says nothing about the page: in per-user
        mode the other connected people who hold a grant on this very page are asked next, and also when one is told that
        the page's own comments are not there (404). Refused by everyone, the page
        is indexed without them, and a revision that says it holds them is corrected: a later read would find the same
        comments, take the page for unchanged and never bring them back.
        """
        refused: dict[str, bool] = {}
        comments = await self._fetch_comments_for_blocks(page_id, block_ids, refused=refused)
        reader = active_connection()
        if record is None or not (any(refused.values()) or (reader is not None and page_id in refused)):
            return comments
        # Never the connector's own credential: it sees what none of these people may.
        others = (await self._connected_readers(record))[1] if reader is not None else []
        for other in others:
            if reader is not None and other.user_id == reader.user_id:
                continue
            theirs_refused: dict[str, bool] = {}
            try:
                with acting_as(other):
                    theirs = await self._fetch_comments_for_blocks(page_id, block_ids, refused=theirs_refused)
            except Exception as e:
                log_skipped_part(self.logger, e, "Comments of Notion page %s could not be read as another reader: %s", page_id, e)
                continue
            if page_id not in theirs_refused and not any(theirs_refused.values()):
                return theirs
        await self._store_comments_refused(record)
        return comments

    async def _store_comments_refused(self, record: Record) -> None:
        """Say in a page's stored revision that it is indexed without its comments. Raises when that cannot be stored:
        the page is then tried again, as nothing else would bring them back."""
        stored: Record | None = record
        for _ in range(3):
            revision = stored.external_revision_id if stored is not None else None
            if stored is None or not revision or not _holds_comments(revision):
                return  # gone, or its revision already makes the next full read index it again
            if await self.data_store_provider.compare_and_set_record_revisions(
                [(stored.id, revision, _with_comments_refused(revision))]
            ):
                return
            # A sync stored another revision meanwhile: it may say that the comments are in.
            stored = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, record.external_record_id, raise_on_error=True,
            )
        raise RuntimeError(f"The revision of Notion page {record.external_record_id} kept changing")

    async def reindex_records(self, records: List[Record]) -> None:
        """
        Reindex a list of Notion records.

        This method:
        1. For each record, checks if it has been updated at the source
        2. If updated, upserts the record in DB
        3. Publishes reindex events for all records via data_entities_processor

        Args:
            records: List of properly typed Record instances
        """
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            # A reindex reads comments live: ones changed since the sync keep its revision.
            for record in records:
                self._sync_comments.pop(record.external_record_id, None)
            # Before any path below (per-user, a failed page read, an unchanged page): each queues the stored revision.
            unmarked = await self._forget_comments_read_as_none(records)

            if await self._load_access_mode():
                # The source check below reads with one credential and deletes what it cannot
                # see: in per-user mode that is one user's view, not the source's. The sync
                # refreshes content; a reindex only queues the stored records again.
                await self.data_entities_processor.reindex_existing_records(records)
                self._raise_if_unmarked(unmarked)
                return

            self.logger.debug(f"Starting reindex for {len(records)} Notion records")
            await self._ensure_workspace_from_bot()
            if not self._bot_ids_complete:  # a reindex before a complete user sync: a page's untyped bot must not read as a person
                await self._load_bot_user_ids()
            # Taken once, before any page read, and used for every value and stamp of this reindex. A fresh instance
            # has read no properties, so a changed row would save its new version with no claims and its values would
            # read as unknown: it reads the stored catalog, for this reindex only.
            props = self._property_read
            if not props.read and any(r.record_type == RecordType.WEBPAGE for r in records):
                props = await self._stored_property_read()

            updated_records: list[tuple[Record, list[Permission], Record]] = []
            non_updated_records: List[Record] = []
            unchanged_rows: list[tuple[Record, dict[str, Any]]] = []
            gone_count = 0
            gone: list[Record] = []
            for record in records:
                try:
                    updated = await self._check_and_fetch_updated_record(record, unchanged_rows, props)
                    if updated is RECORD_GONE:
                        # Unreachable at source (404 or trashed): the integration can no longer
                        # read it, so it is out of scope and is deleted, not re-queued.
                        gone_count += 1
                        if record.record_type in (RecordType.WEBPAGE, RecordType.DATASOURCE):
                            gone.append(record)
                        continue
                    if updated:
                        fresh, permissions = updated
                        updated_records.append((fresh, permissions, record))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    # Deliberately still reindexed. Only a definitive 404 suppresses a
                    # record; an unrecognised failure here must not silently turn reindex
                    # into a no-op for the whole connector.
                    log_skipped_part(self.logger, e, "Error checking Notion record %s at source: %s", record.id, e,)
                    non_updated_records.append(record)

            if gone_count:
                self.logger.debug(
                    "Notion reindex: %d record(s) unreachable at source (404 or trashed); deleting them",
                    gone_count,
                )
                if gone:
                    await self._delete_records(gone)

            if updated_records:
                routed = []
                for fresh, permissions, stored in updated_records:
                    carry_stored_version(fresh, stored)
                    routed.append(synced(fresh, permissions, stored))
                await save_synced_records(self.data_entities_processor, routed)
                if not await self._write_row_values([fresh for fresh, _, _ in updated_records], props,
                                                    raise_lost_clears=True):
                    # Their values read as unknown until the next sync reads them; a failed clear was marked unread.
                    log_event(self.logger, "notion.reindex.row_values_unstored", level=logging.WARNING,
                              connector_id=self.connector_id, records=len(updated_records))
                self.logger.debug(f"Updated {len(updated_records)} records in DB that changed at source")

            if non_updated_records:
                await self._write_unchanged_row_values(unchanged_rows, props)
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} non updated records")
            self._raise_if_unmarked(unmarked)
        except Exception as e:
            self.logger.error(f"Error during Notion reindex: {e}", exc_info=True)
            raise

    async def _forget_comments_read_as_none(self, records: list[Record]) -> int:
        """A reindex reads comments live: a page whose stored read found none, or that owes its block comments, is
        stored as unknown, so every stream of it (the reindex's, a retry, one after a restart) reads them all until a
        sync reads them all again. An owed page keeps its mark, so the owed pass still reads it. Its revision
        alone is written, and only while it is still the one read: a sync that stored a newer one meanwhile keeps it.
        Returns how many pages could not be written (the store failed); their streams show what the sync read."""
        pages = [r for r in records if r.record_type == RecordType.WEBPAGE and r.id
                 and _without_comments_read(r.external_revision_id) != r.external_revision_id]
        if not pages:
            return 0
        rows = [(p.id, p.external_revision_id, _without_comments_read(p.external_revision_id)) for p in pages]
        try:
            written = set(await self.data_store_provider.compare_and_set_record_revisions(rows))
        except ReindexSuperseded:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "notion.reindex.comment_state_unsaved", e, include_error_text=False,
                                    connector_id=self.connector_id, pages=len(pages))
            return len(pages)
        for page in pages:
            if page.id in written:
                page.external_revision_id = _without_comments_read(page.external_revision_id)
        return 0

    @staticmethod
    def _raise_if_unmarked(unmarked: int) -> None:
        """After every record is queued: a reindex whose pages may stream stale comments says so."""
        if unmarked:
            raise ReindexIncomplete(f"The comments of {unmarked} Notion page(s) could not be marked for a fresh read")

    @staticmethod
    def _is_definitive_not_found(response: Any) -> bool:
        """True only for a real HTTP 404 — never for a transient failure.

        ``NotionResponse`` keeps the ``HTTPResponse`` in ``.data`` on non-2xx, but the
        generated wrappers' ``except`` branch returns ``data=None`` for transport errors,
        so the status has to be read defensively. The ``isinstance`` check also matters:
        test doubles build ``.data`` as a bare ``MagicMock``, whose auto-created ``status``
        would otherwise sail through any comparison.
        """
        if response is None or getattr(response, "success", False):
            return False
        status = getattr(getattr(response, "data", None), "status", None)
        return isinstance(status, int) and status == _NOT_FOUND_STATUS

    async def _check_and_fetch_updated_record(
        self, record: Record, unchanged_rows: list[tuple[Record, dict[str, Any]]] | None = None,
        props: _PropertyRead | None = None,
    ) -> Optional[Union[Tuple[Record, List[Permission]], _RecordGone]]:
        """``unchanged_rows``: a page whose last_edited_time did not move is added with the page object just read.
        ``props``: the reindex's, which a changed row's values are set with."""
        if not record.external_record_id or record.record_type == RecordType.FILE:
            return None

        if record.record_type == RecordType.DATABASE:
            await self._retire_database_container_record(record)
            return RECORD_GONE

        datasource = await self._get_fresh_datasource()
        if record.record_type == RecordType.WEBPAGE:
            response = await datasource.retrieve_page(record.external_record_id)
            object_type = "page"
        elif record.record_type == RecordType.DATASOURCE:
            response = await datasource.retrieve_data_source_by_id(record.external_record_id)
            object_type = "data_source"
        else:
            return None

        if self._is_definitive_not_found(response):
            return RECORD_GONE

        if not response or not response.success or not response.data:
            return None

        obj_data = response.data.json()
        if not isinstance(obj_data, dict):
            return None
        if obj_data.get("archived") or obj_data.get("in_trash"):
            return RECORD_GONE

        database_parent_id = None
        database_parent_record_type = None
        if object_type == "data_source":
            parent = obj_data.get("parent", {})
            if parent.get("type") == "database_id":
                database_id = parent.get("database_id")
                if database_id:
                    try:
                        (
                            database_parent_id,
                            database_parent_record_type,
                        ) = await self._get_database_parent_ref(database_id)
                    except Exception as e:
                        log_skipped_part(
                            self.logger, e, "Error fetching database parent for data source %s: %s. "
                            "Skipping update to avoid clearing parent.",
                            record.external_record_id,
                            e,
                        )
                        return None

        updated = await self._transform_to_webpage_record(
            obj_data,
            object_type,
            database_parent_id=database_parent_id,
            database_parent_record_type=database_parent_record_type,
        )
        if not updated or _edit_part(updated.external_revision_id) == _edit_part(record.external_revision_id):
            if updated and object_type == "page" and unchanged_rows is not None:
                unchanged_rows.append((record, obj_data))
            return None

        if object_type == "page":
            self._set_row_values(updated, obj_data, props)
        if object_type == "page" or _is_unread(record.external_revision_id):
            # Saved without its blocks, files or comments read: the next sync walks it, and its
            # stream reads its comments, instead of taking the new revision for a full read.
            updated.external_revision_id = _as_unread(updated.external_revision_id)
        updated.id = record.id
        updated.record_group_id = record.record_group_id
        if not updated.external_record_group_id:
            updated.external_record_group_id = (
                record.external_record_group_id or self.workspace_id
            )
        updated.inherit_permissions = True
        return (updated, [])

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> NoReturn:
        """Notion connector does not support dynamic filter options."""
        raise NotImplementedError("Notion connector does not support dynamic filter options")

    async def _close_client(self) -> None:
        """Close the pooled httpx client, if one is open.

        HTTPClient holds a keep-alive pool; without this it outlives every
        disable / delete / credential change and every client rebuild.
        """
        await self._close_user_clients()
        if getattr(self, 'notion_client', None):
            try:
                await self.notion_client.get_client().close()
            except Exception as e:
                self.logger.warning(f"Failed to close Notion HTTP client: {e}")
        # Drop the references even if the close failed: if a rebuild after this
        # raises, _get_fresh_datasource must report "not initialized" rather than
        # hand callers a client whose pool is already closed.
        self.notion_client = None
        self.data_source = None

    async def cleanup(self) -> None:
        """
        Cleanup resources when shutting down the connector.

        Notion connector cleanup includes:
        - Closing the pooled HTTP client
        - Clearing client references
        - Clearing datasource reference
        - Logging completion
        """
        try:
            self.logger.info("🧹 Starting Notion connector cleanup")

            await self._close_client()

            # Clear client references
            if hasattr(self, 'notion_client'):
                self.notion_client = None

            if hasattr(self, 'data_source'):
                self.data_source = None

            self.logger.info("✅ Notion connector cleanup completed")

        except Exception as e:
            self.logger.error(f"❌ Error during Notion connector cleanup: {e}", exc_info=True)

    async def handle_webhook_notification(self, notification: Dict) -> None:
        """Handle webhook notifications (not implemented)."""
        self.logger.warning("Webhook notifications not yet supported for Notion")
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
    ) -> "NotionConnector":
        """Factory method to create a Notion connector instance."""
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

    # ==================== Main Sync Methods ====================

    async def _sync_users(self) -> None:
        """
        Sync users from Notion using cursor-based pagination.

        Process:
        1. Call list_users to get all users (paginated)
        2. Filter for "person" type users only (skip "bot" type)
        3. Call retrieve_user only for a person listed without an email
        4. Transform and save to database
        """
        self.logger.info("🔄 Starting user synchronization...")

        # "Guests are not included in the response" (developers.notion.com/reference/get-users), and Notion
        # has no lookup by email: the listing proves the authenticator present but never absent.
        listing = self._user_listing = SourceUserListing(includes_inactive=False)

        # Pagination variables
        page_size = self._SYNC_PAGE_SIZE
        cursor = None
        total_synced = 0
        total_skipped = 0
        user_details_complete = True
        all_pages_read = True
        workspace_emails: List[str] = []
        persons_seen = 0
        persons_without_email = 0
        members_without_email: list[str] = []

        # Paginate through all users
        while True:
            datasource = await self._get_fresh_datasource()
            response = await datasource.list_users(
                start_cursor=cursor,
                page_size=page_size
            )

            if not response or not response.success:
                error_msg = response.error if response else "No response"
                raise ApiCallError(f"Notion API error while fetching users: {error_msg}", getattr(response, "status_code", None))

            response_data = response.data.json() if response.data else {}
            page = response_data if isinstance(response_data, dict) else {}
            users_data = page.get("results")
            has_more = page.get("has_more")
            if not isinstance(users_data, list) or not isinstance(has_more, bool):
                # Not a page of users, or one that does not say whether more follow.
                self.logger.warning("Notion users page has no results list or no has_more")
                listing.cut("a user page had no results list or did not say whether more follow")
                user_details_complete = False
                all_pages_read = False
                if not isinstance(users_data, list):
                    break
                has_more = False
            next_cursor = page.get("next_cursor")
            if next_cursor is not None and next_cursor == cursor:
                self.logger.warning(
                    "Notion users pagination cursor did not advance "
                    "(start_cursor=%s next_cursor=%s has_more=%r)",
                    cursor,
                    next_cursor,
                    has_more,
                )
                user_details_complete = False
                all_pages_read = False
                listing.cut("the user cursor did not advance")

            if not users_data:
                self.logger.info("No more users to process")
                if has_more:
                    # An empty page that says more follows is a listing that stopped early.
                    user_details_complete = False
                    all_pages_read = False
                    listing.cut("an empty user page said more follows")
                else:
                    listing.finish()
                break

            # First pass: Identify bot user and extract workspace info
            # Also collect person user IDs
            person_user_ids = []
            bot_user = None

            for user in users_data:
                user_type = user.get("type")

                if user_type == "person" and user.get("id"):
                    person_user_ids.append(user.get("id"))
                elif user_type == "bot":
                    if user.get("id"):
                        self._bot_user_ids.add(user["id"])
                    # Bot users contain workspace information
                    bot_data = user.get("bot", {})
                    workspace_id = bot_data.get("workspace_id")

                    # If bot has workspace info, use it
                    if workspace_id:
                        bot_user = user
                        self.logger.debug(f"Found bot user with workspace: {user.get('id')}")
                else:
                    self.logger.debug(
                        "Skipping user (type: %s, id: %s)", user_type, user.get("id", "N/A")
                    )
                    total_skipped += 1
                    # A partial user object, or a person without an id, may be anyone.
                    listing.row_failed(f"user {user.get('id')} of type {user_type} could not be read")

            # Extract workspace info from bot user (only on first page if not already set)
            if bot_user and not self.workspace_id:
                bot_data = bot_user.get("bot", {})
                workspace_id = bot_data.get("workspace_id")
                workspace_name = bot_data.get("workspace_name")

                if workspace_id:
                    self.workspace_id = workspace_id
                    self.workspace_name = workspace_name or self._DEFAULT_WORKSPACE_NAME

                    # Id only: a workspace can be named after a person.
                    self.logger.info("Extracted workspace info - ID: %s", self.workspace_id)

                    await self._create_workspace_record_group()
                else:
                    self.logger.warning("Bot user found but missing workspace_id")

            if not person_user_ids:
                self.logger.debug("Notion users page has no person users; advancing cursor")
            else:
                # The listed user object carries the email already; only a person listed
                # without one is read again by id, rather than every member on every sync.
                details: dict[str, Any] = {
                    user["id"]: user for user in users_data
                    if user.get("type") == "person" and user.get("id")
                }
                to_retrieve = [
                    user_id for user_id in person_user_ids
                    if not _user_email(details.get(user_id))
                ]
                user_detail_responses = await gather_with_concurrency(
                    _COMMENT_FETCH_CONCURRENCY,
                    *[datasource.retrieve_user(user_id) for user_id in to_retrieve],
                    return_exceptions=True,
                )
                for user_id, result in zip(to_retrieve, user_detail_responses):
                    if isinstance(result, Exception):
                        log_skipped_part(self.logger, result, f"❌ Failed to process user {user_id}: {result}")
                    elif not result or not result.success:
                        self.logger.warning(
                            f"Failed to retrieve user details for {user_id}: "
                            f"{result.error if result else 'No response'}"
                        )
                    else:
                        details[user_id] = result.data.json() if result.data else {}
                        continue
                    details.pop(user_id, None)
                    total_skipped += 1
                    user_details_complete = False
                    listing.row_failed(f"the details of user {user_id} could not be read")

                app_users = []
                for user_id in person_user_ids:
                    if user_id not in details:
                        continue
                    user_detail = details[user_id]
                    persons_seen += 1
                    # A hidden email is an unidentified row: that member may be the authenticator.
                    listing.add_row(_user_email(user_detail) or None, user_id)
                    if isinstance(user_detail, dict) and not _user_email(user_detail):
                        # A hidden email is not an absence: this member may still be one, so
                        # only their own access is left as it is.
                        persons_without_email += 1
                        members_without_email.append(user_id)
                    app_user = self._transform_to_app_user(user_detail)
                    if app_user:
                        app_users.append(app_user)
                    else:
                        # _transform_to_app_user logs warnings for invalid data
                        total_skipped += 1

                # Save batch to database
                if app_users:
                    await self.data_entities_processor.on_new_app_users(app_users)
                    total_synced += len(app_users)
                    workspace_emails.extend(
                        app_user.email for app_user in app_users if app_user.email
                    )
                    self.logger.debug(f"✅ Synced {len(app_users)} users in this batch")

            if not has_more or not next_cursor:
                if has_more:
                    user_details_complete = False
                    all_pages_read = False
                    listing.cut("a user page said more follows without a cursor")
                else:
                    listing.finish()
                break
            if next_cursor == cursor:
                self.logger.warning("Notion users pagination stopping: next_cursor equals start_cursor (%s)", cursor)
                user_details_complete = False
                all_pages_read = False
                listing.cut("the user cursor did not advance")
                break
            cursor = next_cursor

        if persons_seen and persons_without_email == persons_seen:
            # Every member came back without an email: the integration lacks the "user
            # information including email addresses" capability. Carrying on would grant
            # nobody and, worse, remove everyone's access as "departed".
            raise ConnectorInitError(
                "Notion returned no email address for any workspace member. Enable "
                "\"Read user information including email addresses\" on the integration, "
                "then sync again."
            )
        self._bot_ids_complete = all_pages_read
        if not all_pages_read:
            note_unread_parts()
            self._mark_incomplete("Notion's list of workspace members stopped before the end.")
        if self.workspace_id and workspace_emails:
            await self._add_users_to_workspace_permissions(workspace_emails)
        if user_details_complete:
            await self._remove_departed_workspace_users(workspace_emails, members_without_email)
        else:
            self._mark_incomplete("Notion did not return every member's details, so people who left were not removed.")

        self.logger.info(f"✅ User sync complete. Synced: {total_synced}, Skipped: {total_skipped}")

    async def _remove_departed_workspace_users(
        self, keep_emails: list[str], keep_user_ids: list[str] | None = None
    ) -> None:
        """Drop workspace membership for people Notion no longer returns.

        Search reaches a workspace through the user-app edge. Leaving a leaver's
        edge in place keeps that workspace visible to them. ``keep_user_ids``: members
        Notion listed without an email, whose stored membership is kept as it is.
        """
        keep = {email.lower() for email in keep_emails if email}
        kept_ids = set(keep_user_ids or ())

        async def remove_leavers(tx_store: TransactionStore) -> int:
            removed = 0
            existing = await tx_store.get_app_users(self.data_entities_processor.org_id, self.connector_id)
            for user in existing:
                email = (user.email or "").lower()
                if not email or email in keep or user.source_user_id in kept_ids:
                    continue
                await tx_store.delete_edge(
                    user.id,
                    CollectionNames.USERS.value,
                    self.connector_id,
                    CollectionNames.APPS.value,
                    CollectionNames.USER_APP_RELATION.value,
                )
                removed += 1
            return removed

        removed = await self.data_entities_processor.data_store_provider.execute_in_transaction(remove_leavers)
        if removed:
            self.logger.info("Removed %s Notion user(s) who are no longer in the workspace", removed)

    async def _add_users_to_workspace_permissions(self, user_emails: list[str]) -> None:
        """Point the workspace at the app and drop per-user grants.

        The user sync is the gate. An inherit edge from the workspace to the app
        reaches those people. A read grant on the workspace would only repeat it.
        ``user_emails`` is still required so a run that synced nobody does not
        rewrite the workspace.
        """
        try:
            if not self.workspace_id or not user_emails:
                return

            record_group = await self.data_entities_processor.get_record_group_by_external_id(
                connector_id=self.connector_id,
                external_id=self.workspace_id
            )

            if not record_group:
                record_group = RecordGroup(
                    org_id=self.data_entities_processor.org_id,
                    name=self.workspace_name,
                    external_group_id=self.workspace_id,
                    connector_name=self.connector_name,
                    connector_id=self.connector_id,
                    group_type=RecordGroupType.NOTION_WORKSPACE,
                    permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                    inherit_permissions=True,
                    created_at=get_epoch_timestamp_in_ms(),
                    updated_at=get_epoch_timestamp_in_ms(),
                )
            else:
                record_group.inherit_permissions = True

            # [] clears a per-user grant written before the workspace inherited.
            await self.data_entities_processor.on_new_record_groups([(record_group, [])])

            self.logger.info(
                "Workspace %s inherits from the app (%d synced users)",
                self.workspace_id,
                len(user_emails),
            )

        except Exception as e:
            self.logger.debug(f"❌ Failed to add workspace permissions: {e}", exc_info=True)
            raise

    async def _sync_objects_by_type(self, object_type: str, *, for_user: bool = False) -> None:
        """
        Generic method to sync objects (pages or data_sources) using Search API with delta sync.

        Implements delta sync by:
        1. Sorting by last_edited_time descending (newest first)
        2. Reading sync point to get last sync time
        3. Syncing records until one is older than the sync point minus an overlap (search
           indexes an edit late, so the last few minutes before the checkpoint are re-read)
        4. Updating sync point with latest last_edited_time after sync, held back to the
           oldest page that failed, and not moved at all after an incomplete walk

        Args:
            object_type: "page" or "data_source"
        """
        # A per-user pass runs this twice for every connected user; only the workspace walk is a step of the run.
        log = self.logger.debug if for_user else self.logger.info
        type_display = object_type.capitalize()
        log(f"🔄 Starting {type_display} synchronization...")
        if object_type == "data_source":
            self._fresh_data_sources = set()
            self._walked_pages = set()
            saved = await self.pages_sync_point.read_sync_point(self._touched_sync_point_key())
            self._touched_data_sources.update((saved or {}).get("ids") or [])
            self._persisted_touched = sorted(self._touched_data_sources)

        # Get sync point key for this object type. In per-user mode each user's walk keeps its
        # own checkpoint: what one user's token returned says nothing about another's.
        connection = active_connection()
        sync_point_key = generate_record_sync_point_key(
            RecordType.WEBPAGE.value, f"notion_{object_type}s",
            f"user_{connection.user_id}" if connection else "global",
        )
        last_sync_data = await self.pages_sync_point.read_sync_point(sync_point_key)
        last_sync_time = last_sync_data.get("last_sync_time") if last_sync_data else None
        last_sync_ms = self._parse_iso_timestamp(last_sync_time) if last_sync_time else None
        stop_before_ms = last_sync_ms - _WATERMARK_OVERLAP_MS if last_sync_ms is not None else None

        if last_sync_time:
            # A walk from a checkpoint reads only recent edits: whatever it does not write may
            # still exist, so a full sync that started from one must not unlink the rest.
            self._walked_from_checkpoint = True
            log(f"🔄 Incremental sync: Fetching {object_type}s edited after {last_sync_time}")
        else:
            log(f"🆕 Full sync: Fetching all {object_type}s (first time)")

        cursor = None
        page_size = self._SYNC_PAGE_SIZE
        total_synced = 0
        total_files = 0
        latest_edit_time = None
        oldest_failed_time: str | None = None
        walk_incomplete = False
        should_stop = False
        cursor_restarts = 0
        # id -> last_edited_time of saved records, so a restarted search skips them but
        # retries anything it skipped or failed to transform.
        processed_edit_times: dict[str, str | None] = {}

        while True:
            if should_stop:
                break

            datasource = await self._get_fresh_datasource()

            # Build search request body with sorting by last_edited_time in descending order
            request_body = {
                "filter": {"property": "object", "value": object_type},
                "sort": {"timestamp": "last_edited_time", "direction": "descending"},
                "page_size": page_size,
            }

            if cursor:
                request_body["start_cursor"] = cursor

            # Search for objects by type with sorting
            response = await datasource.search(request_body=request_body)

            if not response or not response.success:
                error_msg = response.error if response else 'No response'
                # Trashing an object mid-walk can invalidate the cursor; start over rather
                # than fail the whole sync.
                if (
                    cursor
                    and response
                    and response.status_code == 400
                    and "start_cursor provided is invalid" in (error_msg or "")
                    and cursor_restarts < self._SEARCH_CURSOR_RESTART_LIMIT
                ):
                    cursor_restarts += 1
                    self.logger.warning(
                        "Notion %s search cursor became invalid; restarting search (%d/%d): %s",
                        object_type,
                        cursor_restarts,
                        self._SEARCH_CURSOR_RESTART_LIMIT,
                        error_msg,
                    )
                    cursor = None
                    continue
                raise ApiCallError(f"Notion API error while searching {object_type}s: {error_msg}", getattr(response, "status_code", None))

            data = response.data.json() if response.data else {}
            if not isinstance(data, dict):
                self.logger.warning(
                    "Notion %s search answered with a %s, not an object; holding the checkpoint",
                    object_type, type(data).__name__,
                )
                walk_incomplete = True
                break
            objects = data.get("results", [])
            has_more = data.get("has_more")
            next_cursor = data.get("next_cursor")
            if (data.get("request_status") or {}).get("type") == "incomplete":
                # Notion stopped answering this search before the end (a result cap).
                self.logger.warning(
                    "Notion %s search reported an incomplete result: %s",
                    object_type, data.get("request_status"),
                )
                walk_incomplete = True

            if not objects:
                if has_more:
                    self.logger.warning(
                        "Notion %s search returned an empty page that still has more; holding "
                        "the checkpoint", object_type,
                    )
                    walk_incomplete = True
                else:
                    log(f"No {object_type}s found after time {last_sync_time}")
                break

            records_with_permissions: List[Tuple[Record, List[Permission]]] = []
            batch_oldest_edit: str | None = None

            for obj_data in objects:
                obj_id = obj_data.get("id")
                last_edited_time = obj_data.get("last_edited_time")

                if obj_id in processed_edit_times and processed_edit_times[obj_id] == last_edited_time:
                    continue

                # Skip archived/trashed
                if obj_data.get("archived") or obj_data.get("in_trash"):
                    self.logger.debug(f"Skipping archived {object_type}: {obj_id}")
                    continue

                # Delta sync check: stop at the first record older than the checkpoint minus
                # the overlap. Records are sorted newest first. Strictly older: Notion
                # truncates last_edited_time to the minute, so stopping on equality would drop
                # the rest of that minute for good.
                edited_ms = self._parse_iso_timestamp(last_edited_time) if last_edited_time else None
                if stop_before_ms is not None and edited_ms is not None and edited_ms < stop_before_ms:
                    log(
                        f"Reached sync point threshold for {object_type}s. "
                        f"Record {obj_id} has last_edited_time {last_edited_time}, before "
                        f"sync point {last_sync_time} minus the overlap."
                    )
                    should_stop = True
                    break

                records = await self._records_for_search_object(obj_data, object_type)
                if records is None:
                    continue
                # Transform or attachments failed: hold the checkpoint at this page so the
                # next sync reads it again.
                if not _read_in_full(records) and last_edited_time and (
                    oldest_failed_time is None or last_edited_time < oldest_failed_time
                ):
                    oldest_failed_time = last_edited_time
                if not records:
                    continue

                records_with_permissions.extend(records)
                total_synced += 1
                total_files += len(records) - 1
                processed_edit_times[obj_id] = last_edited_time
                if last_edited_time and (
                    not latest_edit_time or last_edited_time > latest_edit_time
                ):
                    latest_edit_time = last_edited_time
                if last_edited_time and (batch_oldest_edit is None or last_edited_time < batch_oldest_edit):
                    batch_oldest_edit = last_edited_time

            # Save batch
            if records_with_permissions:
                # Before the rows: a crash after them must still find their tables touched.
                await self._persist_touched_data_sources()
                if not await self._save_content_records(records_with_permissions) and batch_oldest_edit and (
                    oldest_failed_time is None or batch_oldest_edit < oldest_failed_time
                ):
                    # The rows are saved at a new version but their claims are not: their values read as unknown
                    # until a read writes them, and an unedited row is read again only if the checkpoint holds.
                    oldest_failed_time = batch_oldest_edit
                self.logger.debug(f"Saved batch of {len(records_with_permissions)} {object_type}(s) and files")

            # Pagination - only continue if we haven't hit the sync point threshold
            if should_stop:
                break

            if not has_more:
                break
            if not next_cursor or next_cursor == cursor:
                self.logger.warning(
                    "Notion %s search said more follows but gave no new cursor (cursor=%s); holding the checkpoint",
                    object_type,
                    cursor,
                )
                walk_incomplete = True
                break
            cursor = next_cursor

        what = "pages" if object_type == "page" else "databases"
        if walk_incomplete:
            self._mark_incomplete(f"Notion's list of changed {what} stopped before the end.")
        elif oldest_failed_time:
            self._mark_incomplete(f"Some changed {what} could not be read in full.")
        if walk_incomplete:
            note_unread_parts()

        # Commit sync point only after a clean loop exit. Updating per-batch with the
        # newest edit time while search is descending would skip unprocessed pages on a
        # mid-run failure (e.g. 429). A walk that ended early commits nothing; a page that
        # failed holds the checkpoint at its own edit time.
        if walk_incomplete:
            self.logger.warning(
                f"{type_display} walk did not reach its end; the checkpoint stays at {last_sync_time}"
            )
        elif latest_edit_time or oldest_failed_time:
            checkpoint = min(t for t in (latest_edit_time, oldest_failed_time) if t)
            await self.pages_sync_point.update_sync_point(
                sync_point_key,
                {"last_sync_time": checkpoint}
            )
            self.logger.debug(
                f"Updated {object_type}s sync checkpoint to {checkpoint}"
            )
        elif not last_sync_time:
            # First sync - initialize sync point even if no records found. Pages that exist
            # but were not returned (shared later, without an edit) are picked up by the
            # reconciliation pass, which ignores the watermark.
            current_time = self._get_current_iso_time()
            await self.pages_sync_point.update_sync_point(
                sync_point_key,
                {"last_sync_time": current_time}
            )
            log(f"Initialized {object_type}s sync checkpoint to {current_time}")

        log(
            f"✅ {type_display} sync complete. "
            f"{type_display}s: {total_synced}, Files: {total_files}"
        )

    async def _save_content_records(
        self, rows: list[tuple[Record, list[Permission]]],
    ) -> bool:
        """Write pages, data sources and their files on the path their revision asks for.

        A stored record whose source revision moved publishes ``updateRecord``.
        A first write, a placeholder and an unchanged revision stay on ``newRecord``.
        False when the rows' claims were not written (``_write_row_values``).
        """
        if not rows:
            return True
        connection = active_connection()
        rows = await self._with_user_grants(rows, connection)
        routed = []
        stored: list[Record] = []
        saved_as_changed: set[str] = set()
        for record, permissions in rows:
            existing = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, record.external_record_id,
            )
            restored = in_connector_trash(existing)      # the save below brings it back and sends its event
            if (carry_stored_version(record, existing) or restored) and existing.id:
                saved_as_changed.add(existing.id)
            routed.append(synced(record, permissions, existing))
            if existing is not None and existing.record_type in GRANTED_TYPES and not existing.is_placeholder \
                    and (restored or is_live_record(existing)):
                stored.append(existing)
        if connection is not None:
            await self._index_again_for_first_reader(stored, user_grant(connection), saved_as_changed=saved_as_changed)
        await save_synced_records(self.data_entities_processor, routed)
        saved_ids = {record.external_record_id for record, _ in rows}
        # A save without comments also undoes an earlier reader's, so the page is still to be re-checked.
        self._comments_saved -= saved_ids & self._comments_refused
        self._comments_saved |= (saved_ids & self._walked_pages) - self._comments_refused
        # Every save path, not only the watermark walk: the reconcile pass saves rows the walk never returns.
        return await self._write_row_values([record for record, _ in rows])

    async def _records_for_search_object(
        self,
        obj_data: dict[str, Any],
        object_type: str,
        *,
        recheck_comments: bool = False,
        rows_changed: bool = False,
    ) -> list[tuple[Record, list[Permission]]] | None:
        """The records one search result becomes: the page or data source, then (pages) its
        attachment and comment-attachment files.

        None: nothing to sync (its database is gone, or a rechecked page whose comments did not
        change); a data source whose database answers 404 is noted kept. ``[]``: it failed this
        run (transform, its database, attachments or comments) and is not saved, so its stored
        revision stays old and the next sync reads it again. The exception is a page not stored yet
        with a part Notion will keep refusing (``_is_lasting_refusal``): the page alone is returned,
        with an unread revision, so it is visible while it is retried. A page whose last_edited_time is
        unchanged keeps its stored revision and skips the block walk, unless ``recheck_comments``.
        ``rows_changed``: a data source whose rows changed gets a new revision, so its table is
        indexed again.
        """
        obj_id = obj_data.get("id")
        database_parent_id = None
        database_parent_record_type = None
        if object_type == "data_source":
            parent = obj_data.get("parent", {}) or {}
            if parent.get("type") == "database_id" and parent.get("database_id"):
                database_id = parent["database_id"]
                try:
                    database_parent_id, database_parent_record_type = (
                        await self._get_database_parent_ref(database_id)
                    )
                    # None is valid when database parent is workspace
                except _DatabaseGone as e:
                    self.logger.debug(
                        "Skipping data source %s: parent database %s is gone", obj_id, database_id,
                    )
                    # Notion also answers 404 for a database not shared with the integration, so
                    # it is unreadable, not known deleted; archived/trashed is a deletion.
                    if not isinstance(e, _DatabaseArchived):
                        await self._note_stored_record_kept(obj_id)
                    return None
                except Exception as e:
                    if self._is_unauthorized(e):
                        raise
                    # Saving without the parent would clear its PARENT_CHILD edge: skip it this
                    # run (the checkpoint holds at it) and carry on with the rest.
                    self.logger.warning(
                        "Not saving data source %s this run: its database %s could not be read: %s",
                        obj_id, database_id, e,
                    )
                    if obj_id:
                        self._failed_pages.add(obj_id)
                        self._failed_this_pass.add(obj_id)
                    return []

        try:
            record = await self._transform_to_webpage_record(
                obj_data,
                object_type,
                database_parent_id=database_parent_id,
                database_parent_record_type=database_parent_record_type,
            )
        except _DatabaseUnavailable as e:
            # The parent could not be read right now: retry next sync rather than save it
            # without its parent.
            self.logger.warning("Not saving %s %s this run: %s", object_type, obj_id, e)
            record = None
        if not record:
            if obj_id:
                self._failed_pages.add(obj_id)
                self._failed_this_pass.add(obj_id)
            return []

        indexing_enabled = self._indexing_wanted(RecordType.WEBPAGE if object_type == "page" else RecordType.DATASOURCE)
        if not indexing_enabled:
            record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
        out: list[tuple[Record, list[Permission]]] = [(record, [])]
        if object_type == "page":
            self._set_row_values(record, obj_data)
        if not obj_id:
            return out

        mark = self._row_mark(obj_data, object_type)
        existing = await self.data_entities_processor.get_record_by_external_id(self.connector_id, obj_id)
        # One restored in Notion is read whole, unchanged or not: its files are in our trash with it.
        known = (
            existing is not None and not getattr(existing, "is_placeholder", False) and not in_connector_trash(existing)
        )
        same_edit = known and _edit_part(existing.external_revision_id) == _edit_part(record.external_revision_id)
        if known and self._per_user and row_mark_of(existing.external_revision_id) == ROW_FORMAT:
            # Another reader is told this page is a row. Dropping the mark here would have it indexed every sync.
            mark = ROW_FORMAT
        if same_edit:
            # Keeps the comment digest or row marker that last_edited_time alone does not show.
            record.external_revision_id = existing.external_revision_id

        if object_type != "page":
            if rows_changed and record.external_revision_id:
                record.external_revision_id = (
                    f"{_edit_part(record.external_revision_id)}|rows:{get_epoch_timestamp_in_ms()}"
                )
            elif not same_edit:
                self._fresh_data_sources.add(obj_id)
            record.external_revision_id = with_row_mark(record.external_revision_id, mark)
            return out

        # A move may leave last_edited_time as it was.
        moved = same_edit and existing.parent_external_record_id != record.parent_external_record_id
        if not same_edit:
            self._touch_tables_of(record, existing if known else None)
        elif not recheck_comments and not _is_unread(existing.external_revision_id) \
                and not self._is_read_again(existing, obj_data, object_type):
            if moved:
                self._touch_tables_of(record, existing)
            # Unchanged since the last sync (the watermark overlap re-reads it): its attachments
            # and comments were read then, so skip the block walk.
            self.progress.note_unchanged(await self._note_stored_files_kept(obj_id))
            record.external_revision_id = with_row_mark(record.external_revision_id, mark)
            if mark and indexing_enabled and existing.external_revision_id != record.external_revision_id:
                self._keep_row_properties(obj_data, record.external_revision_id)
            return out

        # Only a page never read in full, or still owing them: one read in full keeps its block comments in
        # its text, and a re-check reads them all. Not one whose comments a refusal left unknown: the re-check that
        # kept its mark read some blocks' comments, and its stream shows them; read without them, they would drop out.
        owed = not recheck_comments and (
            existing is None or getattr(existing, "is_placeholder", False)
            or _reads_own_comments_only(existing.external_revision_id)
        )
        try:
            page_url = obj_data.get("url", "")
            refused: dict[str, bool] = {}
            read_block_comments = not owed
            attachment_records, comments_by_block = await self._fetch_page_attachments_and_comments(
                obj_id, page_url, block_comments=read_block_comments, refused=refused,
            )
            files: list[FileRecord] = list(attachment_records)
            if comments_by_block:
                files.extend(await self._extract_comment_attachment_file_records(
                    comments_by_block, obj_id, page_url,
                    revisions={
                        (comment.get("id") or ""): comment.get("last_edited_time")
                        for items in comments_by_block.values() for comment, _ in items
                    },
                ))
        except Exception as error:
            # to_stream_error replaces the text with a user-facing one: log what Notion (or our code) raised. Notion's
            # refusals and outages are WARNINGs; a bug of ours is an ERROR with its stack. Read again next sync.
            cause = error.__cause__ if isinstance(error, HTTPException) and error.__cause__ is not None else error
            error_class.log_skipped_failure(self.logger, "notion.page_files_failed", cause, page_id=obj_id)
            self._failed_pages.add(obj_id)
            self._failed_this_pass.add(obj_id)
            if known or not _is_lasting_refusal(cause, obj_id):
                return []
            record.external_revision_id = _as_unread(record.external_revision_id)
            return out

        if moved:
            self._touch_tables_of(record, existing)  # not before the read: one that fails is not saved, so moves nothing
        # Comments do not move last_edited_time, so their state is part of the revision: a
        # rechecked page whose comments changed is indexed again, an unchanged one is not.
        # A 404 is a block gone meanwhile: one that answers it every time must not keep the page's other comments, or a
        # file taken off the page, from being seen. Only a 403 leaves comments unread.
        forbidden = any(refused.values())
        # Nor does a 404 for the page's own comments say that there are none when other people are read as too.
        unread = forbidden or (self._per_user and obj_id in refused)
        if forbidden:
            self._comments_forbidden.add(obj_id)
        else:
            self._comments_forbidden.discard(obj_id)
        # A read with a refusal did not read every block's comments: a page that owed them still does.
        owed = owed or (unread and existing is not None and _owes_block_comments(existing.external_revision_id))
        revision = _edit_part(record.external_revision_id)
        if forbidden:
            revision = f"{revision}|{_COMMENTS_REFUSED}"
        elif comments_by_block or not refused:
            revision = _with_comment_digest(revision, comments_by_block)
        # else no comment part, never "none": a later stream, whose reader may be shown the 404's, asks again.
        revision = _with_block_comments_owed(revision) if owed else revision
        if same_edit and (
            (forbidden and _holds_comments(existing.external_revision_id) and (
                obj_id in refused or not _reads_own_comments_only(existing.external_revision_id)))
            # What another person's read stored stays, a refusal too: written over by turns, the page would be indexed at
            # every sync.
            or (unread and not forbidden and (
                _comments_read(existing.external_revision_id)
                or _COMMENTS_REFUSED in existing.external_revision_id.split("|")))
        ):
            # Indexed again now, it would lose the comments it is indexed with. Not an owed page whose own comments this
            # read saw: it is indexed with those alone, and would gain the comments of the blocks Notion did show.
            revision = existing.external_revision_id
        record.external_revision_id = with_row_mark(revision, mark)
        if owed:
            self._block_comments_deferred.add(obj_id)
        else:
            self._block_comments_deferred.discard(obj_id)
        self._owed_read[obj_id] = owed
        self._walked_pages.add(obj_id)
        self._sync_comments.pop(obj_id, None)
        files_indexing_enabled = self._indexing_wanted(RecordType.FILE)
        # What was indexed is the whole page, and only the revision's comment state moves: a page stored before a
        # read wrote that it found none, or one whose owed block comments turned out to be none. Not on one in our
        # trash: that write would skip the save's own rules for it.
        revision_only = (
            recheck_comments and same_edit and is_live_record(existing) and not unread
            and existing.external_revision_id != record.external_revision_id
            and (
                _as_indexed(existing.external_revision_id) == _as_indexed(record.external_revision_id)
                # Saved for one person who was refused its comments and not indexed yet, and this one finds there are none.
                or (_COMMENTS_REFUSED in existing.external_revision_id.split("|") and not comments_by_block and not refused
                    and existing.indexing_status in _WAITING_FOR_INDEXING)
            )
        )
        if recheck_comments and same_edit and (
            existing.external_revision_id == record.external_revision_id or revision_only
        ):
            children = await self.data_entities_processor.get_records_by_parent(self.connector_id, obj_id)
            stored = {c.external_record_id: c for c in children or [] if c.record_type == RecordType.FILE}
            # Saving it again would change nothing but its timestamps, on every page the rotation
            # reaches. It is saved below when a failed batch left one of its files unstored or
            # stale, or when its indexing filter was turned on or off since the page or a file was stored.
            if not _indexing_status_outdated(existing, enabled=indexing_enabled) and all(
                f.external_record_id in stored
                and stored[f.external_record_id].external_revision_id == f.external_revision_id
                and not _indexing_status_outdated(stored[f.external_record_id], enabled=files_indexing_enabled)
                for f in files
            ):
                current = {f.external_record_id for f in files}
                # Notion's edit time has minute precision, so a file removed within the minute
                # leaves the revision as it was.
                # Refused comments hide only their own attachments: the blocks were read, so a file missing there is gone.
                await self._prune_removed_files(obj_id, current, block_comments_read=not unread)
                kept = [existing.id, *(stored[i].id for i in current)]
                # Before the write: a failed one still leaves the page stored and listed, so the unlink after a
                # full sync must not strip it.
                if self.data_entities_processor.full_sync_running(self.connector_id):
                    self._note_kept(kept)
                if revision_only and not await self._write_revision_only(existing, record.external_revision_id):
                    # Indexed as it was, its stored revision kept: not read, so the re-check reads it again, and a
                    # page still marked owing its block comments is counted as owing them.
                    if _owes_block_comments(existing.external_revision_id):
                        self._block_comments_deferred.add(obj_id)
                        self._owed_read[obj_id] = True
                    return []
                if is_live_record(existing):
                    self.progress.note_unchanged(kept)
                return None
        # Only for a page indexing will stream: not one with indexing off, nor a rechecked page
        # whose revision did not change. Full: keep the oldest, which indexing streams first.
        will_stream = indexing_enabled and not (
            existing is not None and existing.external_revision_id == record.external_revision_id
        )
        if will_stream and comments_by_block and not unread and len(self._sync_comments) < self._SYNC_COMMENTS_CACHE_MAX:
            self._sync_comments[obj_id] = (record.external_revision_id, comments_by_block)
        if will_stream and self._per_user:
            self._keep_row_properties(obj_data, record.external_revision_id)

        for file_record in files:
            if not files_indexing_enabled:
                file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
            out.append((file_record, []))
        # A refused comments read did not see those comments' attachments: they are not gone.
        if existing is not None:
            await self._prune_removed_files(
                obj_id, {f.external_record_id for f in files}, block_comments_read=read_block_comments and not unread,
            )
        return out

    async def _write_revision_only(self, stored: Record, revision: str | None) -> bool:
        """Write ``revision`` without saving the page again: saved, it would be indexed again for nothing. Only while it
        is still the one read: indexing may have stored meanwhile that it was refused the comments. False when nothing
        was written; the stored revision stays, and a later re-check reads the page again."""
        try:
            if not await self.data_store_provider.compare_and_set_record_revisions(
                [(stored.id, stored.external_revision_id, revision)]
            ):
                return False
        except ReindexSuperseded:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "notion.revision_only.unsaved", e, include_error_text=False,
                                    connector_id=self.connector_id, page_id=stored.external_record_id)
            return False
        stored.external_revision_id = revision
        return True

    def _note_kept(self, record_ids: list[str]) -> None:
        """Note stored records kept: a page through the workspace, a file through its page. The grants a page has in
        per-user mode are read by each user's own pass (``_delete_records_nobody_sees``)."""
        self.data_entities_processor.note_kept_records(self.connector_id, record_ids, access_read=True)

    async def _note_stored_record_kept(self, external_id: Optional[str]) -> None:
        """During a full sync, note a stored record this run leaves unwritten as kept."""
        if not external_id or not self.data_entities_processor.full_sync_running(self.connector_id):
            return
        stored = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, external_id,
        )
        if stored is not None:
            self._note_kept([stored.id])

    async def _note_stored_files_kept(self, page_id: str) -> list[str]:
        """During a full sync, note a page's stored file records as kept: a page whose blocks are
        not walked does not write them, and the unlink after a full sync would strip their access.
        Returns their ids."""
        if not self.data_entities_processor.full_sync_running(self.connector_id):
            return []
        children = await self.data_entities_processor.get_records_by_parent(self.connector_id, page_id)
        kept = [c.id for c in children or [] if c.record_type == RecordType.FILE]
        self._note_kept(kept)
        return kept

    async def _prune_removed_files(self, page_id: str, current_ids: set, *, block_comments_read: bool = True) -> None:
        """Delete the file records of a page whose attachment or comment attachment is gone.

        Called only after the page's attachments and comments were read in full, so a file
        missing from them is gone from the page, not unread. Without ``block_comments_read``
        (an owed page's read), a stored comment attachment may be a block comment's that a
        re-check saved: it is kept, and noted kept through a full sync, until a read of every comment.
        """
        children = await self.data_entities_processor.get_records_by_parent(self.connector_id, page_id)
        unread: list[str] = []
        for child in children or []:
            if child.record_type != RecordType.FILE or child.external_record_id in current_ids:
                continue
            if not block_comments_read and _is_comment_attachment_id(child.external_record_id):
                unread.append(child.id)
                continue
            await self.data_entities_processor.on_record_deleted(child.id)
            self.logger.debug(
                "Removed file %s: no longer on Notion page %s", child.external_record_id, page_id
            )
        if unread and self.data_entities_processor.full_sync_running(self.connector_id):
            self._note_kept(unread)

    # ==================== Fetching Methods ======================

    async def _fetch_page_as_blocks(
        self,
        page_id: str,
        parser: NotionBlockParser,
        parent_page_url: Optional[str] = None,
        comments_by_block: Optional[Dict[str, List[Tuple[Dict[str, Any], str]]]] = None,
        leading: list[Block] | None = None,
    ) -> BlocksContainer:
        """
        Fetch all blocks from a Notion page recursively and build BlocksContainer.

        Args:
            page_id: Notion page ID
            parser: NotionBlockParser instance
            parent_page_url: Optional parent page URL to use for image blocks without weburl
            comments_by_block: Optional dict of block_id -> List of (comment_dict, block_id) for attaching comments
            leading: blocks placed before the page's own

        Returns:
            BlocksContainer with all blocks and block groups
        """
        blocks: List[Block] = list(leading or [])
        block_groups: List[BlockGroup] = []
        unsupported_block_ids: list[str] = []

        # Recursively process all blocks starting from root
        await self._process_blocks_recursive(
            page_id,
            parser,
            blocks,
            block_groups,
            parent_group_index=None,
            parent_page_url=parent_page_url,
            parent_page_id=page_id,  # Root page ID
            unsupported_block_ids=unsupported_block_ids,
        )

        # Post-process blocks: finalize indices, calculate indent, fix numbering, group list items
        parser.post_process_blocks(blocks, block_groups)

        # Convert image blocks to base64 format
        await self._convert_image_blocks_to_base64(blocks, parent_page_url)

        # Attach comments to blocks and create page-level comment BlockGroups
        if comments_by_block:
            await self._attach_comments_to_blocks(blocks, block_groups, comments_by_block, page_id, parent_page_url, parser)

        return BlocksContainer(
            blocks=blocks,
            block_groups=block_groups,
            # Indexing says on the record that part of the page is missing.
            unsupported_content_source="Notion" if unsupported_block_ids else None,
        )

    async def _fetch_data_source_as_blocks(
        self,
        data_source_id: str,
        parser: NotionBlockParser
    ) -> BlocksContainer:
        """
        Fetch data source properties and rows, convert to TABLE block structure.

        Delegates the actual parsing to NotionBlockParser.parse_data_source_to_blocks().

        Args:
            data_source_id: Notion data source ID
            parser: NotionBlockParser instance

        Returns:
            BlocksContainer with TABLE BlockGroup and TABLE_ROW blocks
        """
        # Step 1: Fetch data source metadata to get column definitions
        datasource = await self._get_fresh_datasource()
        metadata_response = await datasource.retrieve_data_source_by_id(data_source_id)

        if not metadata_response.success:
            self.logger.warning(f"Failed to fetch data source metadata: {metadata_response.error}")
            # An empty container here streams a 200 with no content at all.
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector=self.display_name,
                status=metadata_response.status_code,
                message=metadata_response.error,
            )

        metadata = metadata_response.data.json() if metadata_response.data else {}
        if self._per_user:
            hide_page_references(metadata)
            metadata = {**metadata, "properties": shown_columns(metadata.get("properties") or {})}

        # Step 2: Fetch all rows with pagination
        all_rows: List[Dict[str, Any]] = []
        cursor = None
        page_size = 100

        # Per-user mode: a database can hide rows from some members, and this table would be read
        # with one user's credential and shown to everyone who can open the data source. Each row
        # is its own page with its own grant, so the table keeps only its columns.
        while not self._per_user:
            try:
                query_body = {"page_size": page_size}
                if cursor:
                    query_body["start_cursor"] = cursor

                response = await datasource.query_data_source_by_id(
                    data_source_id=data_source_id,
                    request_body=query_body
                )

                if not response.success:
                    self.logger.warning(f"Failed to query data source: {response.error}")
                    # The rows read so far would index as the whole table.
                    raise_for_stream_fetch(
                        success=False,
                        has_payload=False,
                        connector=self.display_name,
                        status=response.status_code,
                        message=response.error,
                    )

                data = response.data.json() if response.data else {}
                results = data.get("results", [])

                if not results:
                    break

                all_rows.extend(results)

                # Check for more pages
                if not data.get("has_more") or not data.get("next_cursor"):
                    break
                cursor = data.get("next_cursor")

            except HTTPException:
                raise
            except Exception as e:
                self.logger.error(f"Error querying data source {data_source_id}: {e}", exc_info=True)
                raise to_stream_error(e, connector=self.display_name) from e

        # Step 3: Delegate parsing to NotionBlockParser with callbacks. A row's own page has this
        # data source as its parent; a relation target lives in another data source, so it gets
        # no parent here and the placeholder sweep gives it its real one. Each id is looked up
        # once per stream: a relation repeated on many rows costs one lookup.
        row_ids = {row.get("id") for row in all_rows if row.get("id")}
        record_children: dict[str, ChildRecord | None] = {}
        user_children: dict[str, ChildRecord | None] = {}

        async def record_child(external_id: str) -> ChildRecord | None:
            if external_id not in record_children:
                record_children[external_id] = await self.get_record_child_by_external_id(
                    external_id, data_source_id if external_id in row_ids else None
                )
            return record_children[external_id]

        async def user_child(user_id: str) -> ChildRecord | None:
            if user_id not in user_children:
                user_children[user_id] = await self.get_user_child_by_external_id(user_id)
            return user_children[user_id]

        blocks, block_groups = await parser.parse_data_source_to_blocks(
            data_source_metadata=metadata,
            data_source_rows=all_rows,
            data_source_id=data_source_id,
            get_record_child_callback=record_child,
            get_user_child_callback=user_child,
            # Relations, people and text cut at 25 items in the row are read in full.
            property_items_fetcher=property_items_fetcher(datasource, self.logger),
            note=TABLE_NOTE if self._per_user else None,
        )

        self.logger.debug(f"Fetched data source {data_source_id}: {len(block_groups)} tables, {len(blocks)} rows")

        return BlocksContainer(blocks=blocks, block_groups=block_groups)

    # ==================== Database rows (per-user mode) ====================

    def _row_mark(self, obj: dict[str, Any], object_type: str) -> str | None:
        """The mark a per-user page or data source carries in its revision; no other record has one."""
        if not self._per_user:
            return None
        return ROW_FORMAT if object_type == "data_source" or is_row(obj) else PAGE_FORMAT

    def _is_read_again(self, stored: Record, obj: dict[str, Any], object_type: str) -> bool:
        if _is_unread(stored.external_revision_id):
            return False  # it carries no mark, and _stored_pages_to_save_again tries it, once a pass
        mark = self._row_mark(obj, object_type)
        # A row another reader saw as one keeps its mark: not read again for a reader who sees no row.
        return mark is not None and row_mark_of(stored.external_revision_id) not in (mark, ROW_FORMAT)

    def _keep_row_properties(self, page: dict[str, Any], revision: str | None) -> None:
        # A page that is not a row keeps none: the stream then needs no read to find that out. A marked one
        # was a row to another reader: nothing is kept, and the stream reads it.
        if not is_row(page) and row_mark_of(revision) == ROW_FORMAT:
            replaced = self._row_properties.pop(page["id"], None)
            self._row_properties_bytes -= replaced[2] if replaced else 0
            return
        # Only what is shown is held; None for a page that is not a row.
        properties = shown_columns(page.get("properties") or {}) if is_row(page) else None
        size = len(json.dumps(properties))
        replaced = self._row_properties.pop(page["id"], None)
        self._row_properties_bytes -= replaced[2] if replaced else 0
        if self._row_properties_bytes + size <= self._ROW_CACHE_MAX_BYTES:
            self._row_properties[page["id"]] = (revision, properties, size)
            self._row_properties_bytes += size

    async def _row_property_blocks(
        self, record: Record, parser: NotionBlockParser, page_url: str | None
    ) -> list[Block]:
        """A database row's own property values, as the first block of its page. One page read,
        and none when the sync just listed this revision."""
        # Whether the page is a row is its parent's to say, as Notion holds it, never the record's revision's.
        if not self._per_user:
            return []
        page_id = record.external_record_id
        datasource = await self._get_fresh_datasource()
        cached = self._row_properties.pop(page_id, None)
        if cached is not None:
            self._row_properties_bytes -= cached[2]
        if cached is not None and cached[0] == record.external_revision_id:
            properties = cached[1]
        else:
            response = await datasource.retrieve_page(page_id)
            # Without this read the page would be indexed as if the row had no values.
            raise_for_stream_fetch(
                success=response.success,
                has_payload=response.data is not None,
                connector=self.display_name,
                status=response.status_code,
                message=response.error,
            )
            page = response.data.json()
            properties = (page.get("properties") or {}) if is_row(page) else None
        if properties is None:
            return []
        text = await render_row_properties(
            page_id, properties, parser,
            fetch_items=property_items_fetcher(datasource, self.logger, raise_unavailable=True),
        )
        # No source_id: it is not a Notion block, so no comments are asked for or attached to it.
        return [Block(
            id=str(uuid4()), index=0, type=BlockType.TEXT, sub_type=BlockSubType.PARAGRAPH,
            format=DataFormat.TXT, data=text, weburl=page_url,
        )]

    async def _fetch_page_attachments_and_comments(
        self,
        page_id: str,
        page_url: str = "",
        *,
        block_comments: bool = True,
        refused: dict[str, bool] | None = None,
    ) -> Tuple[List[FileRecord], Dict[str, List[Tuple[Dict[str, Any], str]]]]:
        """
        Fetch all attachments and comments from a Notion page in a single traversal.

        ``refused`` gets the ids whose comments read Notion refused, each True for a 403 (no Read comments, or a reader
        who cannot see them) and False for a 404 (a block gone meanwhile): those comments are unknown, not none. It belongs to this call, so a read of the same page running
        at the same time (a reindex, another person's pass) cannot clear it.

        Uses efficient single-traversal approach:
        - Single recursive pass collects attachment blocks AND all block IDs
        - Then fetches comments for page + collected block IDs
        - Returns comments grouped by block_id for later processing

        Args:
            page_id: Notion page ID
            page_url: Optional page URL (will be fetched if not provided)

        Returns:
            Tuple of (List of FileRecord objects, Dict of block_id -> List of (comment_dict, block_id) tuples)
        """
        file_records: List[FileRecord] = []

        # Single traversal to collect attachment blocks and all block IDs
        attachment_blocks, all_block_ids = await self._fetch_attachment_blocks_and_block_ids_recursive(page_id)

        # Create file records from attachment blocks
        for block in attachment_blocks:
            file_record = self._transform_to_file_record(block, page_id, page_url)
            if file_record:
                file_records.append(file_record)

        # Fetch comments for page and all collected block IDs
        self._comments_refused.difference_update([page_id, *all_block_ids])
        own: dict[str, bool] = {} if refused is None else refused
        # Without block_comments, the page's own comments only: one request instead of one per block.
        all_comments = await self._fetch_comments_for_blocks(
            page_id, all_block_ids if block_comments else [], refused=own,
        )
        if any(own.values()) or (self._per_user and page_id in own):
            # The page's comments are unknown: the re-check does not count it read, and tries it again, as the next
            # person too.
            self._comments_refused.add(page_id)
        else:
            self._comments_refused.discard(page_id)  # a 404 for the page's own

        # Group comments by block_id
        comments_by_block: Dict[str, List[Tuple[Dict[str, Any], str]]] = {}
        for comment, block_id in all_comments:
            if block_id not in comments_by_block:
                comments_by_block[block_id] = []
            comments_by_block[block_id].append((comment, block_id))

        return file_records, comments_by_block

    async def _fetch_attachment_blocks_and_block_ids_recursive(
        self,
        block_id: str
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """
        Recursively fetch attachment blocks and collect all block IDs in a single traversal.

        This is more efficient than separate traversals - we collect both attachment blocks
        and block IDs in one pass, then fetch comments for those block IDs separately.

        Traversal strategy:
        - Fetches children with pagination (page_size=50)
        - Collects attachment block types: file, video, pdf, audio
        - Collects all block IDs (for comment fetching)
        - Skips: image (as FileRecord), bookmark, embed (parsed as LINK blocks), child_page, child_database, data_source
        - Recurses into blocks with has_children=true (except skipped types)

        Args:
            block_id: Notion block or page ID

        Returns:
            Tuple of (List of attachment blocks, List of all block IDs encountered)
        """
        attachment_blocks: List[Dict[str, Any]] = []
        all_block_ids: List[str] = []
        cursor: Optional[str] = None
        page_size = 100  # Notion API max

        while True:
            datasource = await self._get_fresh_datasource()
            self._requests += 1
            response = await datasource.retrieve_block_children(
                block_id=block_id,
                start_cursor=cursor,
                page_size=page_size
            )

            if not response.success:
                error_msg = response.error if response else "No response"
                # The status lets the page's one failure line class a refusal or an outage as a WARNING.
                raise _BlockListingFailed(
                    block_id,
                    f"Notion API error while fetching block children for {block_id}: {error_msg}",
                    getattr(response, "status_code", None),
                )

            data = response.data.json() if response.data else {}

            if not isinstance(data, dict):
                # Read as "no blocks", it would have the page's stored files deleted.
                raise _BlockListingFailed(
                    block_id,
                    f"Notion answered the block children of {block_id} with a {type(data).__name__}, not an object",
                    None,
                )

            results = data.get("results", [])
            if not results:
                break

            # Process each block
            for block in results:
                block_type = block.get("type", "")
                block_id_found = block.get("id")

                # Skip child pages, databases, and data sources (don't recurse)
                if block_type in ["child_page", "child_database", "data_source"]:
                    continue

                # A copy of a synced block shows another page's files and comments (see _process_children_of).
                if self._per_user and block_type == "synced_block" and (block.get(block_type) or {}).get("synced_from"):
                    continue

                # Collect block ID for comment fetching (all blocks except skipped types)
                # Note: Image blocks are included for comment fetching, but skipped as FileRecords
                if block_id_found:
                    all_block_ids.append(block_id_found)

                # Skip image blocks (we don't want images as FileRecords)
                if block_type == "image":
                    # Still recurse into image blocks if they have children
                    has_children = block.get("has_children", False)
                    if has_children and block_id_found:
                        child_attachments, child_block_ids = await self._fetch_attachment_blocks_and_block_ids_recursive(block_id_found)
                        attachment_blocks.extend(child_attachments)
                        all_block_ids.extend(child_block_ids)
                    continue

                # Check if this is an attachment block (file, video, pdf, audio)
                # Note: bookmark and embed are handled by parser as LINK blocks, not FileRecords
                if block_type in ["file", "video", "pdf", "audio"]:
                    attachment_blocks.append(block)

                # Recurse into blocks with children (except skipped types)
                has_children = block.get("has_children", False)
                if has_children and block_id_found:
                    child_attachments, child_block_ids = await self._fetch_attachment_blocks_and_block_ids_recursive(block_id_found)
                    attachment_blocks.extend(child_attachments)
                    all_block_ids.extend(child_block_ids)

            # Check for more pages
            has_more = data.get("has_more", False)
            cursor = data.get("next_cursor")

            if not has_more or not cursor:
                break

        return attachment_blocks, all_block_ids

    async def _fetch_comments_for_block(
        self,
        block_id: str,
        refused: dict[str, bool] | None = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch all comments for a specific block with pagination.

        Args:
            block_id: Notion block or page ID

        Returns:
            List of comment objects from Notion API
        """
        # Validate block_id before making API call
        if not block_id or not block_id.strip():
            return []

        all_comments: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        page_size = 100  # Notion API max for comments

        while True:
            try:
                datasource = await self._get_fresh_datasource()
                self._requests += 1
                response = await datasource.retrieve_comments(
                    block_id=block_id,
                    start_cursor=cursor,
                    page_size=page_size
                )

                if not response.success:
                    # 404 is Notion's answer for both "deleted" and "not shared with this
                    # integration", and 403 for an integration without the Read comments
                    # capability: no comments to read. Anything else (429, 5xx, 401) is a
                    # failure the caller must see, or the page indexes without its comments.
                    if self._comments_unavailable(response):
                        self._comments_refused.add(block_id)
                        if refused is not None:
                            refused[block_id] = not self._is_definitive_not_found(response)
                        self.logger.debug(
                            "Comments unavailable for block %s (status %s); skipping",
                            block_id, response.status_code,
                        )
                        break
                    try:
                        raise_for_stream_fetch(
                            success=False,
                            has_payload=False,
                            connector=self.display_name,
                            status=response.status_code,
                            message=response.error,
                        )
                    except HTTPException as mapped:
                        # The mapped error is for the reader; the status it came from decides the log level of a skipped page.
                        raise mapped from ApiCallError(f"Notion refused the comments of block {block_id}", response.status_code)

                if not response.data:
                    break
                # A body that is not a JSON object raises: read as "no comments", it would have the page
                # saved without them and its stored comment files deleted.
                data = response.data.json()
                if not isinstance(data, dict):
                    raise ApiCallError(
                        f"Notion answered the comments of block {block_id} with a {type(data).__name__}, not an object"
                    )

                if data.get("object") == "error":
                    error_code = data.get("code", "unknown")
                    if error_code in ("object_not_found", "restricted_resource"):
                        self._comments_refused.add(block_id)
                        if refused is not None:
                            refused[block_id] = error_code == "restricted_resource"
                        self.logger.debug(
                            "Comments unavailable for block %s (%s); skipping", block_id, error_code,
                        )
                        break
                    raise_for_stream_fetch(
                        success=False,
                        has_payload=False,
                        connector=self.display_name,
                        status=data.get("status"),
                        message=data.get("message", "Unknown error"),
                    )

                results = data.get("results", [])
                if not results:
                    break

                all_comments.extend(results)

                # Check for more pages
                has_more = data.get("has_more", False)
                cursor = data.get("next_cursor")

                if not has_more or not cursor:
                    break

            except HTTPException:
                raise
            except Exception as e:
                raise to_stream_error(e, connector=self.display_name) from e

        return hide_page_references(all_comments) if self._per_user else all_comments

    def _comments_unavailable(self, response: object) -> bool:
        """A failed comments call that means "there are none to read": not found, or the
        integration lacks the Read comments capability (403 restricted_resource)."""
        if self._is_definitive_not_found(response):
            return True
        statuses = (getattr(response, "status_code", None), getattr(getattr(response, "data", None), "status", None))
        if any(isinstance(st, int) and st == HTTPStatus.FORBIDDEN for st in statuses):
            return True
        try:
            body = response.data.json() if response.data is not None else None
        except Exception:
            return False
        return isinstance(body, dict) and body.get("code") in ("object_not_found", "restricted_resource")

    async def _fetch_comments_for_blocks(
        self,
        page_id: str,
        block_ids: List[str],
        *,
        refused: dict[str, bool] | None = None,
    ) -> List[Tuple[Dict[str, Any], str]]:
        """
        Fetch comments for a page and a list of block IDs.

        Returns a flat list of (comment_dict, block_id) tuples where:
        - block_id is page_id for page-level comments
        - block_id is the actual block_id for block-level comments

        Args:
            page_id: Notion page ID
            block_ids: List of block IDs to fetch comments for

        Returns:
            List of (comment_dict, block_id) tuples. All original comment fields
            including discussion_id are preserved for future threading support.
        """
        # A failure propagates: comments missing from one block would leave the page indexed
        # without them, and its revision would not change to bring them back.
        page_comments = await self._fetch_comments_for_block(page_id, refused)
        all_comments: list[tuple[dict[str, Any], str]] = [(comment, page_id) for comment in page_comments]

        comment_results = await gather_with_concurrency(
            _STREAM_FETCH_CONCURRENCY,
            *[self._fetch_comments_for_block(block_id, refused) for block_id in block_ids],
        )
        all_comments.extend(
            (comment, block_id) for block_id, comments in zip(block_ids, comment_results) for comment in comments
        )

        self.logger.debug(f"Fetched {len(all_comments)} total comments for page {page_id} ({len(block_ids)} blocks)")
        return all_comments

    async def _extract_block_text_content(
        self,
        block_id: str,
        parser: 'NotionBlockParser'
    ) -> Optional[str]:
        """
        Fetch a block and extract plain text content from its rich_text fields.

        Args:
            block_id: Notion block ID
            parser: NotionBlockParser instance to use for text extraction

        Returns:
            Plain text string extracted from the block, or None if block has no text content.
        """
        try:
            # Fetch block from Notion API
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_block(block_id=block_id)

            if not response.success:
                self.logger.warning(f"Failed to fetch block {block_id} for text extraction: {response.error}")
                return None

            data = response.data.json() if response.data else {}
            if self._per_user:
                hide_page_references(data)

            # Extract rich_text using parser utility method
            rich_text = parser.extract_rich_text_from_block_data(data)

            if rich_text:
                # Extract plain text (without markdown formatting)
                return parser.extract_rich_text(rich_text, plain_text=True)

            return None

        except Exception as e:
            self.logger.warning(
                f"Failed to extract text content from block {block_id}: {e}",
                exc_info=True
            )
            return None

    async def _fetch_block_children_recursive(
        self,
        block_id: str
    ) -> List[Dict[str, Any]]:
        """
        Fetch all children blocks from a Notion block/page with pagination.

        Args:
            block_id: Notion block or page ID

        Returns:
            List of all child blocks (flattened, no pagination)
        """
        all_blocks: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        page_size = 100  # Notion API max

        while True:
            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.retrieve_block_children(
                    block_id=block_id,
                    start_cursor=cursor,
                    page_size=page_size
                )
                # Convert response.data to dictionary (response.data is a Response object with .json() method)
                data = response.data.json() if response.success and response.data else {}
            except Exception as e:
                self.logger.error(
                    f"Error fetching block children for {block_id}: {e}",
                    exc_info=True
                )
                # Returning the blocks gathered so far would stream a silently
                # truncated page with a 200. This is a streaming-only path, so
                # there is no sync caller relying on partial results.
                raise to_stream_error(e, connector=self.display_name) from e

            if not response.success:
                self.logger.warning(
                    "recursive_flatten: retrieve_block_children failed block_id=%s error=%r",
                    block_id,
                    response.error,
                )
                raise_for_stream_fetch(
                    success=False,
                    has_payload=False,
                    connector=self.display_name,
                    status=response.status_code,
                    message=response.error,
                )

            if not isinstance(data, dict):
                # Never the body: it can hold page content.
                message = f"Notion answered the block children of {block_id} with a {type(data).__name__}, not an object"
                self.logger.warning(message)
                # Read as "no blocks", it would have the page indexed empty or cut short.
                raise to_stream_error(ApiCallError(message), connector=self.display_name)

            results = data.get("results", [])
            if not results:
                break

            all_blocks.extend(results)

            # Check for more pages
            has_more = data.get("has_more", False)
            cursor = data.get("next_cursor")

            if not has_more or not cursor:
                break

        return hide_page_references(all_blocks) if self._per_user else all_blocks

    # ==================== Data Processing Methods ===================

    async def _process_blocks_recursive(
        self,
        parent_id: str,
        parser: NotionBlockParser,
        blocks: List[Block],
        block_groups: List[BlockGroup],
        parent_group_index: Optional[int],
        parent_page_url: Optional[str] = None,
        parent_page_id: Optional[str] = None,
        unsupported_block_ids: list[str] | None = None,
    ) -> List[BlockContainerIndex]:
        """
        Recursively process Notion blocks and their children.

        Args:
            parent_id: Notion block/page ID to fetch children from
            parser: NotionBlockParser instance
            blocks: List to append blocks to
            block_groups: List to append block groups to
            parent_group_index: Index of parent BlockGroup (if nested)
            parent_page_url: URL of parent page for constructing block URLs
            parent_page_id: ID of root page (stays same throughout recursion)
            unsupported_block_ids: List to append the ids of blocks Notion's API does not provide to

        Returns:
            List of BlockContainerIndex for immediate children processed at this level.
            This allows parent BlockGroups to know which blocks/groups are their direct children.
        """
        # Fetch children blocks
        child_blocks = await self._fetch_block_children_recursive(parent_id)

        if not child_blocks:
            return []

        current_level_indices: List[BlockContainerIndex] = []

        # Process each child block
        for notion_block in child_blocks:
            # Skip archived/trashed blocks
            if notion_block.get("archived", False) or notion_block.get("in_trash", False):
                continue

            # Skip unsupported block types (and their children)
            block_type = notion_block.get("type", "")
            if block_type == "unsupported":
                self.logger.warning(
                    f"Skipping unsupported block type (id: {notion_block.get('id', 'unknown')}) "
                    f"and its children"
                )
                if unsupported_block_ids is not None:
                    unsupported_block_ids.append(notion_block.get("id", ""))
                continue

            # Parse the block
            parsed_block, parsed_group, _ = await parser.parse_block(
                notion_block,
                parent_group_index,
                0,  # Index will be set when appending
                parent_page_url,  # Pass parent page URL
                parent_page_id  # Pass parent page ID for file references
            )

            # A child page / database is its own record: render only the reference, or streaming
            # this page would pull in that record's whole subtree.
            has_children = notion_block.get("has_children", False) and block_type not in (
                "child_page", "child_database"
            )
            block_id = notion_block.get("id", "")
            # Get type_data for synced_block handling
            type_data = notion_block.get(block_type, {}) if block_type else {}

            # Handle parsed block
            if parsed_block:
                block_index = len(blocks)
                parsed_block.index = block_index
                parsed_block.parent_index = parent_group_index
                blocks.append(parsed_block)

                # Fix #1: If block has children, create wrapper BlockGroup to preserve hierarchy
                if has_children and block_id:
                    # Determine appropriate sub-type based on block type
                    sub_type_map = {
                        "callout": GroupSubType.CALLOUT,
                        "quote": GroupSubType.QUOTE,
                    }
                    sub_type = sub_type_map.get(block_type, GroupSubType.NESTED_BLOCK)

                    # Create wrapper BlockGroup for the block with children
                    wrapper_group = BlockGroup(
                        id=str(uuid4()),
                        index=len(block_groups),
                        parent_index=parent_group_index,
                        type=GroupType.TEXT_SECTION,
                        sub_type=sub_type,
                        data=parsed_block.data,  # Store block content in group data
                        source_group_id=block_id,
                        description=f"Wrapper for {parsed_block.type.value} with children",
                        format=parsed_block.format,
                    )
                    block_groups.append(wrapper_group)

                    # Update block's parent to point to wrapper
                    parsed_block.parent_index = wrapper_group.index

                    # Initialize children as BlockGroupChildren (optimized range-based format)
                    wrapper_group.children = BlockGroupChildren()
                    # The wrapper's first child is the block itself
                    wrapper_group.children.add_block_index(block_index)

                    # Special handling for synced_block references
                    # If this is a synced_block reference, fetch children from the original block
                    children_block_id = block_id
                    if block_type == "synced_block":
                        synced_from = type_data.get("synced_from")
                        if synced_from and isinstance(synced_from, dict):
                            original_block_id = synced_from.get("block_id")
                            # Per person, a copy that names no original still counts as one (_process_children_of).
                            if original_block_id or self._per_user:
                                children_block_id = original_block_id or ""
                                self.logger.debug(
                                    f"Synced block {block_id} is a reference to {original_block_id}, "
                                    f"fetching children from original block"
                                )

                    # Process children with wrapper as parent
                    child_indices = await self._process_children_of(
                        block_id,
                        children_block_id,
                        parser,
                        blocks,
                        block_groups,
                        wrapper_group.index,  # Wrapper becomes the parent
                        parent_page_url,  # Pass parent page URL
                        parent_page_id,  # Pass parent page ID
                        unsupported_block_ids,
                    )

                    # Add child indices directly to BlockGroupChildren (ranges are built incrementally)
                    for child_idx in child_indices:
                        if child_idx.block_index is not None:
                            wrapper_group.children.add_block_index(child_idx.block_index)
                        if child_idx.block_group_index is not None:
                            wrapper_group.children.add_block_group_index(child_idx.block_group_index)

                    # Add wrapper group to current level indices (not the block)
                    current_level_indices.append(BlockContainerIndex(block_group_index=wrapper_group.index))
                else:
                    # Block without children - add directly
                    current_level_indices.append(BlockContainerIndex(block_index=block_index))

            # Handle parsed group
            elif parsed_group:
                group_index = len(block_groups)
                parsed_group.index = group_index
                parsed_group.parent_index = parent_group_index
                block_groups.append(parsed_group)
                current_level_indices.append(BlockContainerIndex(block_group_index=group_index))

                # Fix #2: Process children and set them on the group
                if has_children and block_id:
                    # Special handling for synced_block references
                    # If this is a synced_block reference, fetch children from the original block
                    children_block_id = block_id
                    if block_type == "synced_block":
                        synced_from = type_data.get("synced_from")
                        if synced_from and isinstance(synced_from, dict):
                            original_block_id = synced_from.get("block_id")
                            # Per person, a copy that names no original still counts as one (_process_children_of).
                            if original_block_id or self._per_user:
                                children_block_id = original_block_id or ""
                                self.logger.debug(
                                    f"Synced block {block_id} is a reference to {original_block_id}, "
                                    f"fetching children from original block"
                                )

                    # Initialize children as BlockGroupChildren (optimized range-based format)
                    parsed_group.children = BlockGroupChildren()

                    child_indices = await self._process_children_of(
                        block_id,
                        children_block_id,
                        parser,
                        blocks,
                        block_groups,
                        group_index,  # This group becomes the parent for its children
                        parent_page_url,  # Pass parent page URL
                        parent_page_id,  # Pass parent page ID
                        unsupported_block_ids,
                    )

                    # Add child indices directly to BlockGroupChildren (ranges are built incrementally)
                    for child_idx in child_indices:
                        if child_idx.block_index is not None:
                            parsed_group.children.add_block_index(child_idx.block_index)
                        if child_idx.block_group_index is not None:
                            parsed_group.children.add_block_group_index(child_idx.block_group_index)

            # Fix #3: Handle unknown/ignored blocks with children
            elif has_children and block_id:
                # Unknown block type with children - still process children to avoid data loss
                self.logger.warning(
                    f"Block type {notion_block.get('type')} returned None from parser "
                    f"but has children (id: {block_id}). Processing children anyway to avoid data loss."
                )
                # The children keep their nesting under a wrapper of their own (an empty toggle or
                # paragraph, a tab): flattened into the parent, they would be in no group's children.
                wrapper_group = BlockGroup(
                    id=str(uuid4()),
                    index=len(block_groups),
                    parent_index=parent_group_index,
                    type=GroupType.TEXT_SECTION,
                    sub_type=GroupSubType.NESTED_BLOCK,
                    source_group_id=block_id,
                    description=f"Wrapper for the children of a {block_type} block",
                    children=BlockGroupChildren(),
                )
                block_groups.append(wrapper_group)
                child_indices = await self._process_blocks_recursive(
                    block_id,
                    parser,
                    blocks,
                    block_groups,
                    wrapper_group.index,
                    parent_page_url,  # Pass parent page URL
                    parent_page_id,  # Pass parent page ID
                    unsupported_block_ids,
                )
                for child_idx in child_indices:
                    if child_idx.block_index is not None:
                        wrapper_group.children.add_block_index(child_idx.block_index)
                    if child_idx.block_group_index is not None:
                        wrapper_group.children.add_block_group_index(child_idx.block_group_index)
                current_level_indices.append(BlockContainerIndex(block_group_index=wrapper_group.index))

        return current_level_indices

    async def _process_children_of(
        self,
        block_id: str,
        children_block_id: str,
        *args: object,
    ) -> list[BlockContainerIndex]:
        """Children of a block. A synced block whose original lives on a page the integration
        cannot see gets a 404 for the original's children: it renders empty rather than failing
        the whole page."""
        if self._per_user and children_block_id != block_id:
            # A synced block shows its original's content, which lives on another page whose
            # audience may differ: read with one user's credential, it would reach every reader
            # of this page. Rendered empty instead.
            return []
        try:
            return await self._process_blocks_recursive(children_block_id, *args)
        except HTTPException as e:
            if children_block_id == block_id or e.status_code != _NOT_FOUND_STATUS:
                raise
            self.logger.debug(
                "Synced block %s: original %s is not readable; rendering it empty", block_id, children_block_id,
            )
            return []

    @staticmethod
    def _demote_image_block_to_text(block: Block) -> None:
        """Turn an unconvertible image into a text block carrying its caption.

        Indexing rejects any IMAGE block whose format is not base64 — a hard
        validation error that fails the whole record. So skipping the conversion
        is only safe if the block stops claiming to be an image; otherwise the
        page streams fine and then dies in the indexing pipeline instead.
        """
        block.type = BlockType.TEXT
        block.format = DataFormat.TXT
        block.data = block.data if isinstance(block.data, str) else ""
        block.public_data_link = None

    async def _convert_image_blocks_to_base64(
        self,
        blocks: List[Block],
        parent_page_url: Optional[str] = None
    ) -> None:
        """
        Convert image blocks to base64 format by fetching images from URLs.

        Modifies blocks in-place:
        - Updates Block.data to {"uri": "data:image/{ext};base64,{base64}"}
        - Sets Block.format to DataFormat.BASE64
        - Block.weburl remains as Notion block URL
        - Block.public_data_link is cleared after conversion

        Args:
            blocks: List of Block objects (modified in-place)
            parent_page_url: Optional parent page URL (not used, kept for backwards compatibility)

        Raises:
            Exception: on a transient failure (network, timeout, 5xx), so the
                record is retried. Permanently unconvertible images are logged
                and left untouched instead — see :class:`UnconvertibleImageError`.
        """
        # Filter image blocks with public_data_link (signed URLs from Notion)
        image_blocks = [
            block for block in blocks
            if block.type == BlockType.IMAGE and block.public_data_link is not None
        ]

        if not image_blocks:
            return

        # Initialize ImageParser for SVG conversion
        image_parser = ImageParser(self.logger)

        # Batch fetch images in parallel
        async def fetch_image(block: Block) -> Tuple[Block, Optional[str], Optional[Exception]]:
            """Fetch a single image and return block, base64_data_url, and any error"""
            image_url = str(block.public_data_link)  # Signed URL from Notion
            block_id = block.source_id or block.id
            shown_url = redact_url(image_url)  # the query of a Notion file URL is its signature

            try:
                try:
                    fetched = await self._fetch_image(image_url)
                except (UnsafeUrlError, ResponseTooLargeError) as e:
                    raise UnconvertibleImageError(str(e)) from e
                if fetched.status_code in _PERMANENT_IMAGE_STATUSES:
                    raise UnconvertibleImageError(f"HTTP {fetched.status_code}")
                if fetched.status_code != HTTPStatus.OK:
                    raise Exception(f"HTTP {fetched.status_code}")

                content_type = fetched.headers.get('content-type', '').lower()
                content_type_clean = content_type.split(';')[0].strip()
                if not content_type_clean.startswith('image/'):
                    # A pasted page link, a login redirect or an HTML error page: retrying
                    # fails the same way and would keep the whole page from indexing.
                    raise UnconvertibleImageError(f"Invalid content type: {content_type_clean}")

                image_bytes = fetched.content
                if not image_bytes:
                    # Retryable: an empty body is more often a truncated
                    # transfer than an image that will never have bytes.
                    raise Exception("Empty image content received")

                # Determine if SVG
                is_svg = (
                    content_type_clean == 'image/svg+xml' or
                    'svg' in content_type_clean or
                    image_url.lower().endswith('.svg')
                )

                if is_svg:
                    # Convert SVG to base64, then to PNG base64
                    svg_base64 = base64.b64encode(image_bytes).decode('utf-8')
                    try:
                        png_base64 = await image_parser.svg_base64_to_png_base64_async(svg_base64)
                    except Exception as svg_error:
                        # A missing cairosvg or a malformed SVG: fetching
                        # the same bytes again cannot change the outcome.
                        raise UnconvertibleImageError(
                            f"SVG conversion failed: {svg_error}"
                        ) from svg_error
                    base64_data_url = f"data:image/png;base64,{png_base64}"
                else:
                    # Get extension from MIME type
                    extension = get_extension_from_mimetype(content_type_clean)
                    if not extension:
                        # Fallback: try to get from URL
                        parsed_url = urlparse(image_url)
                        path = parsed_url.path
                        if '.' in path:
                            extension = path.split('.')[-1].lower()
                        else:
                            extension = 'png'  # Default fallback

                    # Convert to base64
                    image_base64 = base64.b64encode(image_bytes).decode('utf-8')
                    base64_data_url = f"data:image/{extension};base64,{image_base64}"

                return block, base64_data_url, None

            except UnconvertibleImageError as e:
                return block, None, UnconvertibleImageError(
                    f"Skipping image for block {block_id} ({shown_url}): {e}"
                )
            except Exception as e:
                return block, None, Exception(f"Failed to fetch image for block {block_id} from URL {shown_url}: {e}")

        # A page can hold hundreds of images: a few at a time, each capped in size.
        results = await gather_with_concurrency(
            _IMAGE_FETCH_CONCURRENCY,
            *[fetch_image(block) for block in image_blocks],
            return_exceptions=True,
        )

        # Process results and update blocks
        for result in results:
            # Handle case where gather returned an exception directly
            if isinstance(result, Exception):
                raise result

            # Unpack the tuple
            block, base64_data_url, error = result

            if error:
                if isinstance(error, UnconvertibleImageError):
                    self.logger.warning(str(error))
                    self._demote_image_block_to_text(block)
                    continue
                # Re-raise exception with block ID and URL
                raise error

            if not base64_data_url:
                block_id = block.source_id or block.id
                raise Exception(f"Failed to convert image for block {block_id}: no base64 data returned")

            # Update block data and format
            block.data = {"uri": base64_data_url}
            block.format = DataFormat.BASE64

            # Keep weburl as Notion block URL (already set correctly by parser)
            # Clear public_data_link since image is now embedded as base64
            block.public_data_link = None

    async def _fetch_image(self, url: str) -> PublicFetchResponse | httpx.Response:
        """GET an image a page shows. Image URLs come from the page (an "external" image is any
        URL its editor typed), so the fetch is SSRF-guarded. The one exception is the scheme, host
        and port of the configured Notion API itself (NOTION_API_BASE_URL pointing at a test server on a
        private network), whose files are as trusted as the API."""
        if _origin(url) == _origin(notion_api_base_url()):
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                response = await client.get(url)
            if len(response.content) > _IMAGE_MAX_BYTES:
                raise ResponseTooLargeError(f"Response body exceeds {_IMAGE_MAX_BYTES} bytes")
            return response
        return await PublicUrlFetcher().get(url, PublicFetchLimits(max_bytes=_IMAGE_MAX_BYTES, timeout_s=10))

    async def _batch_get_or_create_child_records(
        self,
        children_to_resolve: Dict[str, tuple]
    ) -> Dict[str, ChildRecord]:
        """
        Batch get or create child records for multiple external IDs.

        Looks up each external ID via the shared data entities processor and issues
        a single on_new_records call for creation, avoiding race conditions and
        improving performance.

        Args:
            children_to_resolve: Dict mapping external_id -> (name, record_type, parent_external_id)

        Returns:
            Dict mapping external_id -> ChildRecord
        """
        if not children_to_resolve:
            return {}

        external_ids = list(children_to_resolve.keys())
        child_record_map: Dict[str, ChildRecord] = {}

        # Step 1: Batch lookup all external IDs
        existing_records: Dict[str, Record] = {}
        for ext_id in external_ids:
            record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=ext_id
            )
            if record:
                existing_records[ext_id] = record

        # Step 2: Build ChildRecord for existing records
        for ext_id, record in existing_records.items():
            self.logger.debug(f"Resolved child: {ext_id} -> {record.id}")
            child_record_map[ext_id] = ChildRecord(
                child_type=ChildType.RECORD,
                child_id=record.id,
                child_name=record.record_name
            )

        # Step 3: Create minimal records for missing ones
        missing_ids = [ext_id for ext_id in external_ids if ext_id not in existing_records]
        if missing_ids:
            records_to_create: List[Tuple[Record, List]] = []

            for ext_id in missing_ids:
                spec = children_to_resolve[ext_id]
                name, record_type, parent_ext_id = spec[0], spec[1], spec[2]
                explicit_parent_type = spec[3] if len(spec) > 3 else None

                if record_type == RecordType.FILE:
                    minimal_record = FileRecord(
                        id=new_record_id(self.connector_id, ext_id),
                        org_id=self.data_entities_processor.org_id,
                        record_name=name,
                        record_type=record_type,
                        external_record_id=ext_id,
                        external_revision_id="minimal",
                        connector_id=self.connector_id,
                        connector_name=self.connector_name,
                        record_group_type=RecordGroupType.NOTION_WORKSPACE,
                        external_record_group_id=self.workspace_id or "",
                        mime_type=MimeTypes.BIN.value,
                        indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
                        version=0,
                        is_placeholder=True,
                        origin=OriginTypes.CONNECTOR,
                        inherit_permissions=True,
                        parent_external_record_id=parent_ext_id,
                        parent_record_type=RecordType.WEBPAGE,  # Files are attached to pages
                        is_file=True,
                        size_in_bytes=0,
                        weburl="",
                    )
                else:
                    # Determine parent_record_type based on record_type
                    # For datasources, parent is a webpage (WEBPAGE)
                    parent_record_type = explicit_parent_type
                    if parent_ext_id and parent_record_type is None:
                        if record_type == RecordType.DATASOURCE:
                            parent_record_type = RecordType.WEBPAGE

                    minimal_record = WebpageRecord(
                        id=new_record_id(self.connector_id, ext_id),
                        org_id=self.data_entities_processor.org_id,
                        record_name=name,
                        record_type=record_type,
                        external_record_id=ext_id,
                        external_revision_id="minimal",
                        connector_id=self.connector_id,
                        connector_name=self.connector_name,
                        record_group_type=RecordGroupType.NOTION_WORKSPACE,
                        external_record_group_id=self.workspace_id or "",
                        mime_type=MimeTypes.BLOCKS.value,
                        preview_renderable=False,
                        indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
                        # A stub the end-of-sync sweep resolves by id (real parent and content) or
                        # removes when the target is out of scope; never searchable meanwhile.
                        version=0,
                        is_placeholder=True,
                        origin=OriginTypes.CONNECTOR,
                        inherit_permissions=True,
                        parent_external_record_id=parent_ext_id,
                        parent_record_type=parent_record_type,
                    )

                records_to_create.append((minimal_record, []))

            # Batch create all missing records in one call
            await self.data_entities_processor.on_new_records(records_to_create)
            self.logger.debug(f"Created {len(records_to_create)} placeholder records")
            # After the write: a record the sync stored since the lookup keeps its id, and the
            # processor hands that id back on the record, so the block points at what is stored.
            for minimal_record, _ in records_to_create:
                child_record_map[minimal_record.external_record_id] = ChildRecord(
                    child_type=ChildType.RECORD,
                    child_id=minimal_record.id,
                    child_name=minimal_record.record_name
                )

        return child_record_map

    async def _resolve_database_to_data_sources(self, database_id: str) -> List[ChildRecord]:
        """
        Resolve a database to its data_sources and return ChildRecords for each.

        Fetches the database from Notion API, extracts its data_sources array,
        and resolves each data_source to a ChildRecord.

        Args:
            database_id: Notion database ID

        Returns:
            List of ChildRecord objects, one for each data_source in the database
        """
        try:
            # Fetch database from Notion API
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_database(database_id)

            if not response.success or not response.data:
                self.logger.warning(f"Failed to retrieve database {database_id}: {response.error if response else 'No response'}")
                return []

            database_data = response.data.json() if response.data else {}
            data_sources = database_data.get("data_sources", [])

            if not data_sources:
                self.logger.debug(f"Database {database_id} has no data_sources")
                return []

            # A transient failure falls through to the outer handler: no stubs beats stubs
            # created without their parent.
            try:
                database_parent_id, database_parent_type = (
                    await self._parent_ref_from_database_payload(
                        database_data, {database_id}
                    )
                )
            except _DatabaseGone as e:
                self.logger.debug(
                    "Parent of database %s is gone; its data sources get no parent: %s",
                    database_id, e,
                )
                database_parent_id, database_parent_type = None, None

            data_sources_to_resolve: Dict[str, Tuple[str, RecordType, Optional[str], Optional[RecordType]]] = {}
            for data_source in data_sources:
                data_source_id = data_source.get("id")
                data_source_name = data_source.get("name", "Untitled Data Source")

                if not data_source_id:
                    continue

                data_sources_to_resolve[data_source_id] = (
                    data_source_name,
                    RecordType.DATASOURCE,
                    database_parent_id,
                    database_parent_type,
                )

            # Batch resolve/create all data_sources using the same logic as other child records
            if data_sources_to_resolve:
                child_record_map = await self._batch_get_or_create_child_records(data_sources_to_resolve)
                child_records = list(child_record_map.values())
            else:
                child_records = []

            self.logger.debug(f"Resolved database {database_id} to {len(child_records)} data_sources")
            return child_records

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error resolving database {database_id} to data_sources: {e}")
            return []

    async def _resolve_child_reference_blocks(
        self,
        blocks: List[Block],
        parent_record: Optional[Record] = None
    ) -> None:
        """
        Resolve internal record IDs for child reference blocks.
        Creates real records with minimal info for children that haven't synced yet.
        These records will be automatically updated with full data when they sync.

        Populates table_row_metadata.children_records with ChildRecord objects
        by querying ArangoDB for records with matching external_record_id.
        If not found, creates a minimal record.

        Uses deduplication to prevent race conditions: collects unique child references,
        resolves each once sequentially, then maps back to all blocks.

        Args:
            blocks: List of blocks (modified in-place)
            parent_record: Optional parent record for permission inheritance
        """
        # Filter child reference blocks that need resolution
        child_ref_blocks = [
            block for block in blocks
            if block.sub_type == BlockSubType.CHILD_RECORD
            and block.source_id
            and (not block.table_row_metadata or not block.table_row_metadata.children_records)
        ]

        if not child_ref_blocks:
            return

        if self._per_user:
            await self._link_stored_references(child_ref_blocks)
            return

        # Step 1: Separate database container references from other references.
        # Databases are containers only; resolve to their data_sources, never as records.
        _DATABASE_REFERENCE_TYPES = frozenset({"link_to_database", "child_database"})
        database_blocks: List[Block] = []
        other_blocks: List[Block] = []

        for block in child_ref_blocks:
            reference_type = block.source_type or ""
            if reference_type in _DATABASE_REFERENCE_TYPES:
                database_blocks.append(block)
            else:
                other_blocks.append(block)

        # Step 2: Handle database references - resolve to data_sources
        database_child_records_map: Dict[str, List[ChildRecord]] = {}
        if database_blocks:
            # Collect unique database IDs
            unique_database_ids = set()
            for block in database_blocks:
                database_id = block.source_id
                if database_id:
                    unique_database_ids.add(database_id)

            # Resolve each database to its data_sources
            for database_id in unique_database_ids:
                data_source_child_records = await self._resolve_database_to_data_sources(database_id)
                if data_source_child_records:
                    database_child_records_map[database_id] = data_source_child_records

        # Step 3: Handle non-database references using existing logic
        child_record_map: Dict[str, ChildRecord] = {}
        if other_blocks:
            # Collect unique child references (deduplicate by external_id)
            parent_ext_id = parent_record.external_record_id if parent_record else None
            children_to_resolve: Dict[str, Tuple[str, RecordType, Optional[str]]] = {}
            for block in other_blocks:
                ext_id = block.source_id
                if ext_id and ext_id not in children_to_resolve:
                    # data is now just the text/name string
                    name = block.data if isinstance(block.data, str) else "Untitled"
                    # name field stores child_record_type
                    type_str = block.name or "WEBPAGE"
                    # A child page sits under this page; a link_to_page target lives elsewhere,
                    # and its placeholder gets its real parent from the sweep.
                    parent = parent_ext_id if block.source_type == "child_page" else None
                    children_to_resolve[ext_id] = (name, RecordType[type_str], parent)

            # Batch resolve/create all unique children
            child_record_map = await self._batch_get_or_create_child_records(children_to_resolve)

        # Step 4: Apply mapping to all blocks
        for block in child_ref_blocks:
            ext_id = block.source_id
            reference_type = block.source_type or ""

            if reference_type in _DATABASE_REFERENCE_TYPES:
                # Database container reference - use data_source ChildRecords only
                if ext_id and ext_id in database_child_records_map:
                    if not block.table_row_metadata:
                        block.table_row_metadata = TableRowMetadata()
                    block.table_row_metadata.children_records = database_child_records_map[ext_id]
            else:
                # Non-database reference - use single ChildRecord
                if ext_id and ext_id in child_record_map:
                    if not block.table_row_metadata:
                        block.table_row_metadata = TableRowMetadata()
                    block.table_row_metadata.children_records = [child_record_map[ext_id]]
            # A link carries only an id; the parser put "Page 1a2b3c4d" there until the title is known.
            names = [c.child_name for c in (block.table_row_metadata.children_records if block.table_row_metadata
                                           else None) or [] if c.child_name]
            if reference_type in ("link_to_page", "link_to_database") and names:
                block.data = block.source_name = ", ".join(names)

    async def _link_stored_references(self, blocks: list[Block]) -> None:
        """Per-user mode: link a reference to the record already stored for it, under the label the block has.

        No name is copied from a record and none is made or looked up: the one stored copy of this page is shown to
        everyone who can open it, and they may not all open what it links to. A database id is no record.
        """
        for block in blocks:
            if block.source_type in ("link_to_database", "child_database"):
                continue
            record = await self.data_entities_processor.get_record_by_external_id(self.connector_id, block.source_id)
            if record is None or record.is_placeholder:
                continue
            block.table_row_metadata = block.table_row_metadata or TableRowMetadata()
            block.table_row_metadata.children_records = [
                ChildRecord(child_type=ChildType.RECORD, child_id=record.id, child_name=block.data)
            ]

    async def _resolve_table_row_children(
        self,
        blocks: List[Block],
        parent_data_source_record: Optional[Record] = None
    ) -> None:
        """
        Resolve child records for table rows that have child pages.

        Uses deduplication to prevent race conditions: fetches child pages for all rows,
        collects unique child IDs, resolves each once sequentially, then maps back.
        """
        table_row_blocks = [
            block for block in blocks
            if block.type == BlockType.TABLE_ROW
            and block.source_id  # Row page ID
        ]

        if not table_row_blocks:
            return

        # A row's sub-pages are records of their own, synced with the row as their parent, so
        # the graph has them: one lookup per row instead of one Notion call per row (a
        # 4,000-row table would otherwise take over 20 minutes of API budget to preview).
        async def stored_children(block: Block) -> Tuple[Block, List[Record]]:
            return block, await self.data_entities_processor.get_records_by_parent(
                self.connector_id, block.source_id, RecordType.WEBPAGE.value
            )

        for block, children in await gather_with_concurrency(
            _STREAM_FETCH_CONCURRENCY, *[stored_children(block) for block in table_row_blocks]
        ):
            children_records = [
                ChildRecord(child_type=ChildType.RECORD, child_id=child.id, child_name=child.record_name)
                for child in children if not child.is_placeholder
            ]
            if children_records:
                if not block.table_row_metadata:
                    block.table_row_metadata = TableRowMetadata()
                existing = block.table_row_metadata.children_records or []
                known = {c.child_id for c in existing}
                block.table_row_metadata.children_records = existing + [
                    c for c in children_records if c.child_id not in known
                ]

    async def _extract_comment_attachment_file_records(
        self,
        comments_by_block: Dict[str, List[Tuple[Dict[str, Any], str]]],
        page_id: str,
        page_url: Optional[str] = None,
        revisions: dict[str, str | None] | None = None,
    ) -> List[FileRecord]:
        """
        Extract FileRecords from comment attachments for database storage during sync.

        ``revisions``: comment id -> last_edited_time, the revision of its attachment records.

        This is called during the sync process to save comment attachment FileRecords.
        The actual BlockComment objects are created later during BlocksContainer streaming.

        Args:
            comments_by_block: Dict of block_id -> List of (comment_dict, block_id) tuples
            page_id: Parent page ID
            page_url: Page URL

        Returns:
            List of FileRecord objects from all comment attachments
        """
        all_file_records: List[FileRecord] = []

        # Process all comments to extract attachment FileRecords
        for block_id, comment_list in comments_by_block.items():
            for comment_dict, _ in comment_list:
                try:
                    comment_id = comment_dict.get("id")
                    if not comment_id:
                        continue

                    attachments = comment_dict.get("attachments", [])
                    for external_id, attachment in self._comment_attachment_ids(comment_id, attachments):
                        try:
                            file_record = await self._transform_to_comment_file_record(
                                attachment, comment_id, page_id, page_url,
                                revision=(revisions or {}).get(comment_id), external_id=external_id,
                            )
                            if file_record:
                                all_file_records.append(file_record)
                        except Exception as e:
                            self.logger.warning(f"Failed to create FileRecord from comment attachment: {e}")
                            continue

                except Exception as e:
                    log_skipped_part(self.logger, e, f"Failed to process comment attachments for block {block_id}: {e}")
                    continue

        return all_file_records

    async def _attach_comments_to_blocks(
        self,
        blocks: List[Block],
        block_groups: List[BlockGroup],
        comments_by_block: Dict[str, List[Tuple[Dict[str, Any], str]]],
        page_id: str,
        page_url: Optional[str],
        parser: 'NotionBlockParser'
    ) -> List[FileRecord]:
        """
        Attach comments to blocks and create COMMENT_THREAD BlockGroups for page-level comments.

        For block-level comments: Groups by thread_id and attaches to Block.comments as List[List[BlockComment]]
        For page-level comments: Creates one COMMENT_THREAD BlockGroup per thread with COMMENT Blocks

        Args:
            blocks: List of Block objects to attach comments to
            block_groups: List of BlockGroup objects (page-level comment groups will be appended)
            comments_by_block: Dict of block_id -> List of (comment_dict, block_id) tuples
            page_id: Parent page ID
            page_url: Page URL for comment weburl construction
            parser: NotionBlockParser instance for text extraction

        Returns:
            List of FileRecord objects from comment attachments
        """
        all_file_records: List[FileRecord] = []

        # Create a map of block source_id -> Block for quick lookup
        block_by_source_id: Dict[str, Block] = {}
        for block in blocks:
            if block.source_id:
                block_by_source_id[block.source_id] = block

        # The quoted text of a commented block is the text already rendered for it; only a block
        # that is not among the rendered ones is fetched.
        block_text_map: dict[str, str | None] = {}
        blocks_with_comments = [bid for bid in comments_by_block if bid != page_id]
        to_fetch: list[str] = []
        for bid in blocks_with_comments:
            rendered = block_by_source_id.get(bid)
            if rendered is not None and isinstance(rendered.data, str):
                block_text_map[bid] = rendered.data or None
            else:
                to_fetch.append(bid)
        if to_fetch:
            block_text_results = await gather_with_concurrency(
                _STREAM_FETCH_CONCURRENCY,
                *[self._extract_block_text_content(block_id, parser) for block_id in to_fetch],
                return_exceptions=True,
            )
            for block_id, text_or_error in zip(to_fetch, block_text_results):
                block_text_map[block_id] = None if isinstance(text_or_error, BaseException) else text_or_error

        # Process block-level comments
        for block_id, comment_list in comments_by_block.items():
            if block_id == page_id:
                continue  # Handle page-level comments separately

            # Group comments by thread_id (discussion_id)
            comments_by_thread: Dict[str, List[BlockComment]] = defaultdict(list)

            for comment_dict, _ in comment_list:
                try:
                    block_comment, file_records = await self._create_block_comment_from_notion_comment(
                        notion_comment=comment_dict,
                        page_id=page_id,
                        parser=parser,
                        page_url=page_url,
                        quoted_text=block_text_map.get(block_id)
                    )

                    if block_comment:
                        thread_id = block_comment.thread_id or "default"
                        comments_by_thread[thread_id].append(block_comment)
                        all_file_records.extend(file_records)

                except Exception as e:
                    log_skipped_part(self.logger, e, f"Failed to create BlockComment for block {block_id}: {e}")
                    continue

            # Attach threaded comments to block
            if block_id in block_by_source_id:
                block = block_by_source_id[block_id]
                # Convert dict to List[List[BlockComment]]
                block.comments = list(comments_by_thread.values())

        # Create COMMENT_THREAD BlockGroups for page-level comments
        page_level_comments = comments_by_block.get(page_id, [])
        if page_level_comments:
            file_records_from_page_comments = await self._create_page_level_comment_groups(
                block_groups, blocks, page_level_comments, page_id, parser, page_url
            )
            all_file_records.extend(file_records_from_page_comments)

        return all_file_records

    async def _resolve_author_name(self, notion_comment: Dict[str, Any]) -> Optional[str]:
        """
        Resolve author name from Notion comment via user lookup.

        Args:
            notion_comment: Raw comment data from Notion API

        Returns:
            Author name or None
        """
        created_by = notion_comment.get("created_by", {})
        author_id = created_by.get("id", "") if isinstance(created_by, dict) else ""

        if not author_id:
            return None

        try:
            user_child = await self.get_user_child_by_external_id(author_id)
            return user_child.child_name if user_child else None
        except Exception:
            return None

    async def _process_comment_attachments(
        self,
        notion_comment: Dict[str, Any],
        comment_id: str,
        page_id: str,
        page_url: Optional[str]
    ) -> Tuple[List[FileRecord], List[CommentAttachment]]:
        """
        Process comment attachments and create FileRecords.

        Args:
            notion_comment: Raw comment data from Notion API
            comment_id: Comment ID
            page_id: Parent page ID
            page_url: Page URL

        Returns:
            Tuple of (List of FileRecord objects, List of CommentAttachment objects)
        """
        file_records: List[FileRecord] = []
        comment_attachments: List[CommentAttachment] = []

        attachments = notion_comment.get("attachments", [])
        for external_id, attachment in self._comment_attachment_ids(comment_id, attachments):
            try:
                file_record = await self._transform_to_comment_file_record(
                    attachment, comment_id, page_id, page_url, external_id=external_id
                )
                if file_record:
                    file_records.append(file_record)
                    # Link to the record sync stored, not to this freshly built one, whose id
                    # exists nowhere. Not synced yet: no link.
                    stored = await self.get_record_by_external_id(file_record.external_record_id)
                    if stored is not None:
                        # Same id on both, so page-level comment groups find the file by it.
                        file_record.id = stored.id
                        comment_attachments.append(CommentAttachment(name=stored.record_name, id=stored.id))
            except Exception as e:
                self.logger.warning(f"Failed to create FileRecord from comment attachment: {e}")
                continue

        return file_records, comment_attachments

    async def _create_block_comment_from_notion_comment(
        self,
        notion_comment: Dict[str, Any],
        page_id: str,
        parser: 'NotionBlockParser',
        page_url: Optional[str] = None,
        quoted_text: Optional[str] = None
    ) -> Tuple[Optional[BlockComment], List[FileRecord]]:
        """
        Create BlockComment from a Notion comment object.

        Handles async operations (user lookup, FileRecord creation) then delegates
        to parser for BlockComment creation.

        Args:
            notion_comment: Raw comment data from Notion API
            page_id: Parent page ID
            parser: NotionBlockParser instance
            page_url: Page URL
            quoted_text: The text that was commented on (for block-level comments)

        Returns:
            Tuple of (BlockComment object or None, List of FileRecord objects from attachments)
        """
        try:
            comment_id = notion_comment.get("id")
            if not comment_id:
                return None, []

            # Async: Resolve author name via user lookup
            author_name = await self._resolve_author_name(notion_comment)

            # Async: Create FileRecords for attachments
            file_records, comment_attachments = await self._process_comment_attachments(
                notion_comment, comment_id, page_id, page_url
            )

            # Sync: Parse to BlockComment (parser handles all parsing logic)
            block_comment = parser.parse_notion_comment_to_block_comment(
                notion_comment=notion_comment,
                author_name=author_name,
                quoted_text=quoted_text,
                comment_attachments=comment_attachments if comment_attachments else None,
                page_url=page_url,
            )

            return block_comment, file_records

        except Exception as e:
            error_class.log_skipped_part(self.logger, e, f"Error creating BlockComment: {e}")
            return None, []

    async def _create_page_level_comment_groups(
        self,
        block_groups: List[BlockGroup],
        blocks: List[Block],
        page_level_comments: List[Tuple[Dict[str, Any], str]],
        page_id: str,
        parser: 'NotionBlockParser',
        page_url: Optional[str] = None
    ) -> List[FileRecord]:
        """
        Create COMMENT_THREAD BlockGroups for page-level comments.

        Orchestrates async operations and uses parser to create Block/BlockGroup objects.
        One BlockGroup per discussion thread.

        Args:
            block_groups: List to append COMMENT_THREAD BlockGroups to
            blocks: List to append COMMENT Blocks to
            page_level_comments: List of (comment_dict, block_id) tuples for page-level comments
            page_id: Parent page ID
            parser: NotionBlockParser instance
            page_url: Page URL

        Returns:
            List of FileRecord objects from comment attachments
        """
        all_file_records: List[FileRecord] = []

        # Group comments by discussion_id (thread)
        comments_by_thread: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for comment_dict, _ in page_level_comments:
            discussion_id = comment_dict.get("discussion_id", "default")
            comments_by_thread[discussion_id].append(comment_dict)

        # Create one BlockGroup per thread
        for discussion_id, thread_comments in comments_by_thread.items():
            thread_group_indices: List[BlockContainerIndex] = []

            # Calculate thread group index (will be after all comment groups in this thread)
            thread_group_index = len(block_groups) + len(thread_comments)

            # Create COMMENT BlockGroups for each comment in the thread
            for comment_dict in thread_comments:
                try:
                    comment_id = comment_dict.get("id", "")
                    if not comment_id:
                        continue

                    # Async: Create BlockComment with FileRecords
                    block_comment, file_records = await self._create_block_comment_from_notion_comment(
                        notion_comment=comment_dict,
                        page_id=page_id,
                        parser=parser,
                        page_url=page_url,
                        quoted_text=None  # Page-level comments don't have quoted text
                    )

                    if not block_comment:
                        continue

                    all_file_records.extend(file_records)

                    # Calculate comment group index
                    comment_group_index = len(block_groups)

                    comment_block_indices: List[BlockContainerIndex] = []

                    # The body as a child TEXT block, as Confluence does. Indexing only
                    # embeds blocks, so text kept solely in the group's data is invisible.
                    # The author is prefixed because the group's name/description are not
                    # embedded either, leaving "who said this" unsearchable otherwise.
                    if block_comment.text and block_comment.text.strip():
                        author = block_comment.author_name
                        body_block = Block(
                            id=str(uuid4()),
                            index=len(blocks),
                            parent_index=comment_group_index,
                            type=BlockType.TEXT,
                            format=DataFormat.TXT,
                            data=f"{author}: {block_comment.text}" if author else block_comment.text,
                            source_id=comment_id,
                            weburl=block_comment.weburl or page_url,
                        )
                        blocks.append(body_block)
                        comment_block_indices.append(
                            BlockContainerIndex(block_index=body_block.index)
                        )

                    # Create CHILD_RECORD blocks for attachments
                    if block_comment.attachments:
                        for attachment in block_comment.attachments:
                            # attachment.id is the FileRecord.id (internal DB ID)
                            # We need to find the FileRecord to get its external_record_id
                            file_record = next(
                                (fr for fr in file_records if fr.id == attachment.id),
                                None
                            )
                            if file_record:
                                # Create CHILD_RECORD block for attachment
                                attachment_block = Block(
                                    id=str(uuid4()),
                                    index=len(blocks),
                                    parent_index=comment_group_index,  # Parent is the comment group
                                    type=BlockType.TEXT,
                                    sub_type=BlockSubType.CHILD_RECORD,
                                    format=DataFormat.TXT,
                                    data=file_record.record_name,
                                    source_name=file_record.record_name,
                                    source_id=file_record.external_record_id,  # ca_{comment_id}_{normalized_filename}
                                    source_type="file",
                                    name="FILE",
                                    weburl=file_record.weburl or page_url,
                                )
                                blocks.append(attachment_block)
                                comment_block_indices.append(BlockContainerIndex(block_index=attachment_block.index))

                    # Sync: Create COMMENT BlockGroup (parser)
                    comment_group = parser.create_comment_group(
                        block_comment=block_comment,
                        group_index=comment_group_index,
                        parent_group_index=thread_group_index,  # Parent is the thread group
                        source_id=comment_id,
                        attachment_block_indices=comment_block_indices if comment_block_indices else None
                    )

                    # Orchestration: Add to list
                    block_groups.append(comment_group)
                    thread_group_indices.append(BlockContainerIndex(block_group_index=comment_group.index))

                except Exception as e:
                    error_class.log_skipped_part(self.logger, e, f"Failed to create COMMENT BlockGroup for page-level comment: {e}")
                    continue

            # Sync: Create COMMENT_THREAD BlockGroup (parser)
            if thread_group_indices:
                thread_group = parser.create_comment_thread_group(
                    discussion_id=discussion_id,
                    group_index=len(block_groups),
                    comment_group_indices=thread_group_indices
                )

                # Orchestration: Add to list
                block_groups.append(thread_group)

        return all_file_records

    # ==================== Transform Helpers ====================

    async def _load_bot_user_ids(self) -> None:
        """The bots the workspace lists, as the user sync records them; a failure leaves them unknown."""
        cursor = None
        try:
            while True:
                datasource = await self._get_fresh_datasource()
                response = await datasource.list_users(start_cursor=cursor, page_size=100)
                if not response or not response.success or not response.data:
                    return
                data = response.data.json()
                self._bot_user_ids.update(
                    u["id"] for u in data.get("results") or [] if u.get("type") == "bot" and u.get("id"))
                next_cursor = data.get("next_cursor")
                if not data.get("has_more"):
                    self._bot_ids_complete = True
                    return
                if not next_cursor or next_cursor == cursor:
                    return
                cursor = next_cursor
        except Exception as e:
            self.logger.warning("Could not load Notion bot users: %s", e)

    async def _ensure_workspace_from_bot(self, *, refresh: bool = False) -> None:
        """Load the token's workspace from ``/users/me``; with ``refresh``, even when one is known.

        Notion returns ``workspace_name: null`` for a bot owned by a user (OAuth), and the
        workspace record group needs a name, so a default stands in.
        """
        if self.workspace_id and not refresh:
            return
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_bot_user()
            if not response or not response.success or not response.data:
                return
            bot_user = response.data.json()
            if not isinstance(bot_user, dict):
                return
            bot_data = bot_user.get("bot") or {}
            workspace_id = bot_data.get("workspace_id") or bot_user.get("workspace_id")
            workspace_name = bot_data.get("workspace_name") or bot_user.get("workspace_name")
            if isinstance(workspace_id, str) and workspace_id:
                if self.workspace_id and workspace_id != self.workspace_id:
                    self.logger.warning(
                        "Notion token now belongs to workspace %s (was %s); records go to the new one",
                        workspace_id, self.workspace_id,
                    )
                self.workspace_id = workspace_id
                await save_workspace_name(self.config_service, self.connector_id, workspace_id, workspace_name)
                self.workspace_name = (
                    workspace_name if isinstance(workspace_name, str) and workspace_name
                    else self.workspace_name or self._DEFAULT_WORKSPACE_NAME
                )
        except Exception as e:
            self.logger.warning("Could not load Notion workspace from bot user: %s", e)

    async def _remove_what_only_people_could_open(self) -> None:
        """Delete the pages and data sources that came from a person's own account and that the connector's sign-in
        cannot open. Raises _WorkspaceNotCleared when Notion did not answer for all of them, or a delete failed: some
        may still be stored.

        The reconcile deletes them too, but only after the walks, and never in a run whose list was cut short.
        """
        left: list[Record] = []
        unclear = 0

        async def ask(record: Record) -> str:
            # Enough unclear answers and Notion is down or rate limiting: the workspace stays closed either way, and asking for
            # thousands of pages, each with its retries, would hold the connector for hours.
            nonlocal unclear
            if unclear >= self._UNCLEAR_ANSWERS_LIMIT:
                return "unknown"
            try:
                answer, _ = await self._fetch_placeholder_object(record)
            except Exception:
                answer = "unknown"
            unclear += answer == "unknown"
            return answer

        for record_type in GRANTED_TYPES:
            # A list cut short vouches for nothing: every page is then asked for by its id. Notion may cut a large workspace's
            # list each time, so waiting for a whole one could keep the workspace closed for good.
            listed = await self._list_visible_objects(self._PLACEHOLDER_OBJECT_TYPES[record_type]) or {}
            live = {i for i, obj in listed.items() if not (obj.get("archived") or obj.get("in_trash"))}
            unlisted = [
                r for r in await self.data_entities_processor.get_records_by_record_type(self.connector_id, record_type)
                if r.external_record_id and r.external_record_id not in live
                and not r.is_placeholder and not in_connector_trash(r)
            ]
            answers = await gather_with_concurrency(self._PLACEHOLDER_SWEEP_CONCURRENCY, *[ask(r) for r in unlisted])
            gone = [r for r, answer in zip(unlisted, answers, strict=True) if answer == "gone"]
            self._touched_data_sources.update(
                r.parent_external_record_id for r in gone
                if r.parent_record_type == RecordType.DATASOURCE and r.parent_external_record_id
            )
            left += [r for r, answer in zip(unlisted, answers, strict=True) if answer == "unknown"]
            if gone and not await self._delete_records(gone):
                left += gone
        if left:
            self.logger.warning(
                "Workspace stays closed: %d pages not checked or not deleted, first ids: %s",
                len(left), [r.external_record_id for r in left[:10]],
            )
            raise _WorkspaceNotCleared(f"{len(left)} pages that may belong to one person only could not all be checked and removed.")

    async def _resume_inheritance(self, workspace_group_id: str | None) -> None:
        """Every page and data source inherits again from what it hangs under, as in workspace mode."""
        for record_type in GRANTED_TYPES:
            for record in await self.data_entities_processor.get_records_by_record_type(self.connector_id, record_type):
                if not record.id:
                    continue
                parent = None
                if record.parent_external_record_id:
                    parent = await self.data_entities_processor.get_record_by_external_id(
                        self.connector_id, record.parent_external_record_id
                    )
                await self.data_entities_processor.resume_inheriting_permissions(
                    record.id, self.connector_id,
                    parent_record_id=parent.id if parent is not None else None,
                    record_group_id=record.record_group_id or workspace_group_id,
                )

    async def _create_workspace_record_group(self) -> None:
        """
        Create a RecordGroup for the Notion workspace.

        This should be called once when workspace info is first extracted from bot owner.
        """
        try:
            if not self.workspace_id:
                self.logger.warning("Cannot create workspace record group: missing workspace info")
                return
            self.workspace_name = self.workspace_name or self._DEFAULT_WORKSPACE_NAME

            async with self.data_store_provider.transaction() as tx_store:
                existing = await tx_store.get_record_group_by_external_id(
                    connector_id=self.connector_id,
                    external_id=self.workspace_id,
                )
            if existing:
                if getattr(existing, "permission_model", None) == PermissionModel.RECORD_LEVEL:
                    # Back from per-user mode: the workspace is everyone's again, and a later switch
                    # to per-user mode sees it was left and cuts inheritance again. Pages nobody edits
                    # are never saved again, so give each its inheritance back here, before the marker
                    # moves (a run cut short restores again).
                    # The marker opens everything the group holds, so what the workspace may not see goes first.
                    await self._remove_what_only_people_could_open()
                    await self._resume_inheritance(existing.id)
                    existing.permission_model = PermissionModel.RECORD_GROUP_LEVEL
                    existing.inherit_permissions = True
                    await self.data_entities_processor.on_new_record_groups([(existing, [])])
                self.logger.info(
                    "Workspace record group already exists: %s", self.workspace_id
                )
                return

            record_group = RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=self.workspace_name,
                external_group_id=self.workspace_id,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.NOTION_WORKSPACE,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                inherit_permissions=True,
                created_at=get_epoch_timestamp_in_ms(),
                updated_at=get_epoch_timestamp_in_ms(),
            )

            await self.data_entities_processor.on_new_record_groups([(record_group, [])])

            self.logger.info(
                "✅ Created workspace record group (ID: %s)", self.workspace_id
            )

        except Exception as e:
            self.logger.debug(f"❌ Failed to create workspace record group: {e}", exc_info=True)
            raise

    def _transform_to_app_user(self, user_data: Dict[str, Any]) -> Optional[AppUser]:
        """
        Transform Notion user data to AppUser entity.

        Args:
            user_data: Full user data from retrieve_user API (includes email)

        Returns:
            AppUser object or None if transformation fails

        Expected user_data format:
        {
            "object": "user",
            "id": "6794760a-1f15-45cd-9c65-0dfe42f5135a",
            "name": "Aman Gupta",
            "avatar_url": null,
            "type": "person",
            "person": {
                "email": "aman@example.com"
            }
        }
        """
        try:
            user_id = user_data.get("id")
            user_type = user_data.get("type")
            name = user_data.get("name")

            # Only process person users
            if user_type != "person":
                self.logger.debug(f"Skipping non-person user type: {user_type}")
                return None

            # Extract email from nested person object
            person_data = user_data.get("person", {}) or {}
            email = person_data.get("email", "").strip()

            # Validate required fields
            if not user_id:
                self.logger.warning("User data missing ID")
                return None

            if not email:
                self.logger.warning("User %s has no email address", user_id)
                return None

            return AppUser(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_id=user_id,
                org_id=self.data_entities_processor.org_id,
                email=email,
                full_name=name or email,
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to transform user: {e}")
            return None

    async def _resolve_block_parent_recursive(
        self,
        block_id: str,
        max_depth: int = 10,
        visited: Optional[set] = None
    ) -> Tuple[Optional[str], Optional[RecordType]]:
        """
        Recursively resolve a block_id parent until we find a page or data source.

        This handles the case where a page/datasource has a block_id as parent,
        and we need to traverse up the block hierarchy to find the actual page/datasource parent.

        Args:
            block_id: Notion block ID to resolve
            max_depth: Maximum recursion depth to prevent infinite loops (default: 10)
            visited: Set of visited block IDs to detect cycles (internal use)

        Returns:
            Tuple of (parent_id, parent_record_type) where:
            - parent_id: The resolved parent ID (page_id or data_source_id)
            - parent_record_type: WEBPAGE or DATASOURCE
            Returns (None, None) if no parent found, error occurred, or max depth reached
        """
        if visited is None:
            visited = set()

        # Prevent infinite loops
        if max_depth <= 0:
            self.logger.warning(f"Max depth reached while resolving block parent for {block_id}")
            return None, None

        # Detect cycles
        if block_id in visited:
            self.logger.warning(f"Cycle detected while resolving block parent: {block_id} (visited: {visited})")
            return None, None

        visited.add(block_id)

        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_block(block_id)

            if self._is_definitive_not_found(response):
                self.logger.warning(f"Parent block {block_id} is not reachable (404)")
                return None, None
            if not response or not response.success or not response.data:
                # Not knowing the parent is not "no parent": saving the page without one would
                # move it to the workspace root and drop its PARENT_CHILD edge. Fail the record
                # the way an unreachable database parent does, so the checkpoint stays put.
                raise _DatabaseUnavailable(
                    f"Failed to retrieve parent block {block_id}: "
                    f"{response.error if response else 'No response'}"
                )

            block_data = response.data.json()
            parent = block_data.get("parent", {})
            parent_type = parent.get("type")

            if parent_type == "page_id":
                return parent.get("page_id"), RecordType.WEBPAGE
            elif parent_type == "database_id":
                database_id = parent.get("database_id")
                if database_id:
                    return await self._resolve_database_id_as_record_parent(database_id)
                return None, None
            elif parent_type == "data_source_id":
                return parent.get("data_source_id"), RecordType.DATASOURCE
            elif parent_type == "block_id":
                # Recursively resolve the parent block
                next_block_id = parent.get("block_id")
                if next_block_id:
                    return await self._resolve_block_parent_recursive(
                        next_block_id,
                        max_depth=max_depth - 1,
                        visited=visited
                    )
                else:
                    return None, None
            else:
                # No parent or workspace parent
                return None, None

        except _DatabaseGone:
            return None, None  # the chain ends in a database that is gone: no parent left
        except _DatabaseUnavailable:
            raise
        except Exception as e:
            raise _DatabaseUnavailable(f"Error resolving block parent for {block_id}: {e}") from e

    @staticmethod
    def _first_data_source_id(payload: Dict[str, Any]) -> Optional[str]:
        for source in payload.get("data_sources") or []:
            if isinstance(source, dict) and source.get("id"):
                return source["id"]
        return None

    async def _retrieve_database_payload(self, database_id: str) -> Dict[str, Any]:
        datasource = await self._get_fresh_datasource()
        response = await datasource.retrieve_database(database_id)

        if self._is_definitive_not_found(response):
            raise _DatabaseGone(f"database {database_id} not found")

        if not response or not response.success or not response.data:
            error_msg = response.error if response else "No response"
            raise _DatabaseUnavailable(
                f"Failed to retrieve database {database_id} for parent lookup: {error_msg}"
            )

        database_data = response.data.json()
        if not isinstance(database_data, dict):
            raise _DatabaseUnavailable(
                f"Invalid database payload for {database_id}: expected object"
            )
        if database_data.get("archived") or database_data.get("in_trash"):
            raise _DatabaseArchived(f"database {database_id} is archived")
        return database_data

    async def _parent_ref_from_database_payload(
        self,
        database_data: Dict[str, Any],
        visited: set,
    ) -> Tuple[Optional[str], Optional[RecordType]]:
        """Hop over a database container to a page, data source, or workspace."""
        database_parent = database_data.get("parent", {}) or {}
        parent_type = database_parent.get("type")
        if parent_type == "page_id":
            return database_parent.get("page_id"), RecordType.WEBPAGE
        if parent_type == "database_id":
            parent_db_id = database_parent.get("database_id")
            if parent_db_id:
                return await self._get_database_parent_ref(parent_db_id, visited)
            return None, None
        if parent_type == "block_id":
            block_id = database_parent.get("block_id")
            if block_id:
                return await self._resolve_block_parent_recursive(block_id)
            return None, None
        if parent_type == "data_source_id":
            return database_parent.get("data_source_id"), RecordType.DATASOURCE
        return None, None

    async def _get_database_parent_ref(
        self,
        database_id: str,
        visited: Optional[set] = None,
    ) -> Tuple[Optional[str], Optional[RecordType]]:
        """
        Fetch a database and return its parent as an (id, record_type) pair.

        Databases are containers, not records. If the parent is another database
        (wikis), hop again until a page, data source, or workspace.

        Raises:
            RuntimeError: If the database cannot be retrieved (API failure). Callers must not
                treat this as "no parent" — that would clear PARENT_CHILD edges.
        """
        if visited is None:
            visited = set()
        if database_id in visited:
            return None, None
        visited.add(database_id)
        database_data = await self._retrieve_database_payload(database_id)
        return await self._parent_ref_from_database_payload(database_data, visited)

    async def _resolve_database_id_as_record_parent(
        self, database_id: str
    ) -> Tuple[Optional[str], Optional[RecordType]]:
        """Map a leftover database_id parent to the record we actually store.

        Row-like objects belong to the database's data source. If the container
        has no data sources, hop to the database's own parent instead.
        """
        payload = await self._retrieve_database_payload(database_id)
        data_source_id = self._first_data_source_id(payload)
        if data_source_id:
            return data_source_id, RecordType.DATASOURCE
        return await self._parent_ref_from_database_payload(payload, {database_id})

    async def _transform_to_webpage_record(
        self,
        obj_data: Dict[str, Any],
        object_type: str,
        database_parent_id: Optional[str] = None,
        database_parent_record_type: Optional[RecordType] = None,
    ) -> Optional[WebpageRecord]:
        """
        Unified transform for pages and data_sources to WebpageRecord.

        Args:
            obj_data: Raw data from Notion API (page or data_source)
            object_type: "page" or "data_source"
            database_parent_id: Optional parent ID for data sources (when parent is a database)

        Returns:
            WebpageRecord, or None when the object is not a page/data source

        Raises:
            _DatabaseUnavailable: a database parent could not be resolved right now
        """
        try:
            obj_id = obj_data.get("id")

            if object_type == "database":
                return None
            if self._per_user:
                # A title can mention another page.
                hide_page_references([obj_data.get("title"), obj_data.get("properties")])
            if object_type == "data_source":
                # Data Source: title is directly in the response (same as database)
                title_parts = obj_data.get("title", [])
                title = "".join([t.get("plain_text", "") for t in title_parts]) or "Untitled Data Source"
                record_type = RecordType.DATASOURCE
            else:  # page
                # Page: title is in properties
                title = self._extract_page_title(obj_data)
                record_type = RecordType.WEBPAGE

            # Parse timestamps (same for all)
            created_time = obj_data.get("created_time")
            last_edited_time = obj_data.get("last_edited_time")

            source_created_at = self._parse_iso_timestamp(created_time) if created_time else None
            source_updated_at = self._parse_iso_timestamp(last_edited_time) if last_edited_time else None

            # Determine parent based on type
            parent_id = None
            parent_record_type = None

            if object_type == "data_source":
                if database_parent_id:
                    parent_id = database_parent_id
                    parent_record_type = database_parent_record_type or RecordType.WEBPAGE
                else:
                    raw_parent = obj_data.get("parent") or {}
                    if raw_parent.get("type") == "data_source_id" and raw_parent.get(
                        "data_source_id"
                    ):
                        parent_id = raw_parent["data_source_id"]
                        parent_record_type = RecordType.DATASOURCE
            else:
                parent = obj_data.get("parent", {})
                parent_type = parent.get("type")

                if parent_type == "page_id":
                    parent_id = parent.get("page_id")
                    parent_record_type = RecordType.WEBPAGE
                elif parent_type == "database_id":
                    database_id = parent.get("database_id")
                    if database_id:
                        try:
                            parent_id, parent_record_type = (
                                await self._resolve_database_id_as_record_parent(database_id)
                            )
                        except _DatabaseGone:
                            self.logger.debug(
                                "Database parent %s of %s is gone; syncing it without a parent",
                                database_id, obj_id,
                            )
                elif parent_type == "block_id":
                    # Recursively resolve block_id to find the actual page/database/datasource parent
                    block_id = parent.get("block_id")
                    if block_id:
                        resolved_parent_id, resolved_parent_type = await self._resolve_block_parent_recursive(block_id)
                        if resolved_parent_id and resolved_parent_type:
                            parent_id = resolved_parent_id
                            parent_record_type = resolved_parent_type
                        else:
                            self.logger.warning(
                                f"Failed to resolve block parent for {obj_id}: block_id={block_id}"
                            )
                    # If resolution fails, parent_id and parent_record_type remain None
                elif parent_type == "data_source_id":
                    parent_id = parent.get("data_source_id")
                    parent_record_type = RecordType.DATASOURCE

            # Create WebpageRecord
            workspace_group_id = self.workspace_id if self.workspace_id else None

            return WebpageRecord(
                id=new_record_id(self.connector_id, obj_id),
                org_id=self.data_entities_processor.org_id,
                record_name=title,
                record_type=record_type,
                external_record_id=obj_id,
                record_group_type=RecordGroupType.NOTION_WORKSPACE,
                external_record_group_id=workspace_group_id,
                external_revision_id=self._revision_for(last_edited_time),
                parent_external_record_id=parent_id,
                parent_record_type=parent_record_type,
                version=0,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                preview_renderable=False,
                inherit_permissions=True,
                weburl=obj_data.get("url"),
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                authored_by=notion_person(
                    obj_data.get("created_by"), self._bot_user_ids, bots_known=self._bot_ids_complete),
                last_modified_by=notion_person(
                    obj_data.get("last_edited_by"), self._bot_user_ids, bots_known=self._bot_ids_complete),
            )

        except _DatabaseUnavailable:
            # Saving without the parent would clear its PARENT_CHILD edge; let the caller retry.
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Failed to transform {object_type}: {e}")
            return None

    def _transform_to_file_record(
        self,
        notion_block: Dict[str, Any],
        page_id: str,
        page_url: str = ""
    ) -> Optional[FileRecord]:
        """
        Create FileRecord from a Notion attachment block.

        Strategy:
        - Downloadable/streamable content → FileRecord created
          * Images (Notion-hosted or external URLs)
          * Files/PDFs (Notion-hosted or external)
          * Notion-hosted video/audio
        - Non-downloadable embeds → Skip (become LINK blocks)
          * External video (YouTube, Vimeo, etc.)
          * External audio embeds

        Args:
            notion_block: Raw block data from Notion API
            page_id: Parent page ID
            page_url: Parent page URL

        Returns:
            FileRecord object or None if block should be skipped or creation fails
        """
        try:
            block_id = notion_block.get("id")
            block_type = notion_block.get("type", "")

            if not block_id:
                return None

            # Skip bookmark and embed blocks - they're handled as LINK blocks by the parser
            if block_type in ["bookmark", "embed"]:
                self.logger.debug(f"Skipping {block_type} block {block_id} - handled as LINK block by parser")
                return None

            # Extract file info based on block type
            type_data = notion_block.get(block_type, {})
            is_external = type_data.get("type") == "external"

            # Skip external video/audio if they're embed platforms (not direct file URLs)
            if is_external and block_type in ("video", "audio"):
                if "external" in type_data and isinstance(type_data["external"], dict):
                    check_url = type_data["external"].get("url", "")
                    if self._is_embed_platform_url(check_url):
                        self.logger.debug(f"Skipping {block_type} embed platform {block_id} (YouTube/Vimeo etc.)")
                        return None

            # Validate block type is supported
            supported_types = ["image", "file", "video", "audio", "pdf"]
            if block_type not in supported_types:
                self.logger.debug(f"Unsupported file block type: {block_type}")
                return None

            # Extract file URL (same logic as block parser)
            file_url = NotionBlockParser._extract_media_file_url(type_data)
            if not NotionBlockParser._normalize_url(file_url):
                self.logger.debug(
                    "Skipping %s block %s - no valid file URL",
                    block_type,
                    block_id,
                )
                return None

            # Extract or generate file name
            file_name = type_data.get("name", "") or unquote(urlparse(file_url).path.rsplit("/", 1)[-1])
            if not file_name:
                file_name = "document.pdf" if block_type == "pdf" else f"attachment_{block_id[:8]}"

            # Determine extension and MIME type
            extension = file_name.split(".")[-1].lower() if "." in file_name else None

            # Try to guess MIME type from filename, with fallbacks per block type
            mime_type, _ = mimetypes.guess_type(file_name)
            if not mime_type:
                mime_type_defaults = {
                    "image": MimeTypes.PNG.value,
                    "pdf": MimeTypes.PDF.value,
                    "video": "video/mp4",
                    "audio": "audio/mpeg",
                }
                mime_type = mime_type_defaults.get(block_type, MimeTypes.UNKNOWN.value)

            file_id = block_id

            # Parse timestamps from block
            created_time = notion_block.get("created_time")
            last_edited_time = notion_block.get("last_edited_time")
            source_created_at = self._parse_iso_timestamp(created_time) if created_time else None
            source_updated_at = self._parse_iso_timestamp(last_edited_time) if last_edited_time else None

            return FileRecord(
                id=new_record_id(self.connector_id, file_id),
                org_id=self.data_entities_processor.org_id,
                record_name=file_name,
                record_type=RecordType.FILE,
                external_record_id=file_id,
                parent_record_type=RecordType.WEBPAGE,
                parent_external_record_id=page_id,
                record_group_type=RecordGroupType.NOTION_WORKSPACE,
                external_record_group_id=self.workspace_id or "",
                # A replaced file keeps its block id; the block's edit time is what changes.
                external_revision_id=self._revision_for(last_edited_time),
                version=0,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                mime_type=mime_type,
                signed_url=file_url,
                weburl=page_url or "",
                is_file=True,
                extension=extension,
                size_in_bytes=0,  # Notion doesn't provide file size in block data
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Failed to create file record from block {notion_block.get('id')}: {e}")
            return None

    async def _transform_to_comment_file_record(
        self,
        attachment: Dict[str, Any],
        comment_id: str,
        page_id: str,
        page_url: Optional[str] = None,
        revision: str | None = None,
        external_id: str | None = None,
    ) -> Optional[FileRecord]:
        """
        Create FileRecord from a comment attachment. ``revision``: the comment's last_edited_time;
        ``external_id``: from ``_comment_attachment_ids`` (default: the first file of its name).

        Args:
            attachment: Attachment dict from Notion comment
            comment_id: Comment ID
            page_id: Parent page ID
            page_url: Page URL

        Returns:
            FileRecord object or None
        """
        try:
            # Extract file URL and name
            file_url = None
            file_name = None

            if "file" in attachment:
                file_obj = attachment["file"]
                if isinstance(file_obj, dict):
                    file_url = file_obj.get("url", "")

            if not file_url:
                return None

            # Extract filename from URL
            parsed_url = urlparse(file_url)
            path = unquote(parsed_url.path)
            url_filename = path.split("/")[-1] if "/" in path else ""
            file_name = url_filename if url_filename else (attachment.get("name") or "attachment")

            # Normalize filename for external_record_id
            normalized_filename = self._normalize_filename_for_id(file_name)

            # The file's own type first: Notion's category is coarse ("productivity" covers pdf,
            # docx, csv, ...), so it is only the fallback for a name without a known extension.
            mime_type, _ = mimetypes.guess_type(file_name)
            if not mime_type:
                mime_type = {
                    "image": MimeTypes.PNG.value,
                    "video": "video/mp4",
                    "audio": "audio/mpeg",
                }.get(attachment.get("category", ""), MimeTypes.BIN.value)

            # Extract extension
            extension = ""
            if file_name and "." in file_name:
                extension = file_name.split(".")[-1]

            file_id = external_id or f"ca_{comment_id}_{normalized_filename}"

            file_record = FileRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=file_name,
                record_type=RecordType.FILE,
                external_record_id=file_id,
                parent_record_type=RecordType.WEBPAGE,
                parent_external_record_id=page_id,
                record_group_type=RecordGroupType.NOTION_WORKSPACE,
                external_record_group_id=self.workspace_id or "",
                external_revision_id=self._revision_for(revision),
                version=0,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                mime_type=mime_type,
                signed_url=file_url,
                weburl=page_url or "",
                is_file=True,
                extension=extension,
                size_in_bytes=0,
            )

            return file_record

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error creating FileRecord from comment attachment: {e}")
            return None

    @staticmethod
    def _attachment_file_name(attachment: dict[str, Any]) -> str | None:
        """A comment attachment's file name: the URL path's last segment, else its name."""
        file_url = ((attachment.get("file") or {}).get("url")) if isinstance(attachment.get("file"), dict) else None
        if not file_url:
            return None
        path = unquote(urlparse(file_url).path)
        url_filename = path.split("/")[-1] if "/" in path else ""
        return url_filename or attachment.get("name") or "attachment"

    def _comment_attachment_ids(self, comment_id: str, attachments: list[dict[str, Any]]
                                ) -> list[tuple[str, dict[str, Any]]]:
        """(external id, attachment) for each attachment of a comment that has a file. The first file of a name
        is ``ca_{comment}_{name}``; a later file of the same name is ``ca_{comment}_{name}~{n}``, so two different
        files never collapse into one record and the first keeps the id it always had."""
        out: list[tuple[str, dict[str, Any]]] = []
        seen: dict[str, int] = {}
        for attachment in attachments or []:
            file_name = self._attachment_file_name(attachment)
            if not file_name:
                continue
            normalized = self._normalize_filename_for_id(file_name)
            seen[normalized] = seen.get(normalized, 0) + 1
            suffix = f"~{seen[normalized]}" if seen[normalized] > 1 else ""
            out.append((f"ca_{comment_id}_{normalized}{suffix}", attachment))
        return out

    def _normalize_filename_for_id(self, filename: str) -> str:
        """
        Normalize filename for use in external_record_id.
        - URL decode the filename
        - Remove/replace invalid characters
        - Trim whitespace
        - Handle empty filenames

        Args:
            filename: Original filename (may be URL-encoded)

        Returns:
            Normalized filename safe for use in external_record_id
        """
        if not filename:
            return "attachment"

        # URL decode the filename
        normalized = unquote(filename)

        # Remove/replace invalid characters: /, \, :, *, ?, ", <, >, |
        invalid_chars = ['/', '\\', ':', '*', '?', '"', '<', '>', '|']
        for char in invalid_chars:
            normalized = normalized.replace(char, '_')

        # Trim whitespace
        normalized = normalized.strip()

        # Handle empty after normalization
        if not normalized:
            return "attachment"

        return normalized

    # ==================== Utility Methods ====================

    def _extract_page_title(self, page_data: Dict[str, Any]) -> str:
        """Extract title from page data."""
        properties = page_data.get("properties", {})

        # Try common title property names
        for prop_name in ["title", "Title", "Name", "name"]:
            prop = properties.get(prop_name, {})
            if prop.get("type") == "title":
                title_array = prop.get("title", [])
                return "".join([t.get("plain_text", "") for t in title_array]) or "Untitled"

        # Fallback: look for any title-type property
        for prop in properties.values():
            if isinstance(prop, dict) and prop.get("type") == "title":
                title_array = prop.get("title", [])
                return "".join([t.get("plain_text", "") for t in title_array]) or "Untitled"

        return "Untitled"

    async def resolve_page_title_by_id(self, page_id: str) -> Optional[str]:
        """
        Resolve a Notion page ID to its title.

        Fetches the page from Notion API and extracts the title.
        Can also check ArangoDB for existing record first.

        Args:
            page_id: Notion page ID

        Returns:
            Page title string, or None if not found
        """
        try:
            # First check if we have the record in ArangoDB
            record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, page_id
            )
            if record and record.record_name:
                return record.record_name

            # If not in DB, fetch from Notion API
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_page(page_id)

            if response.success and response.data:
                page_data = response.data.json()
                return self._extract_page_title(page_data)

            return None
        except Exception as e:
            self.logger.warning(f"Failed to resolve page title for {page_id}: {e}")
            return None

    async def resolve_user_name_by_id(self, user_id: str) -> Optional[str]:
        """
        Resolve a Notion user ID to the user's name.

        Fetches the user from Notion API and extracts name/email.

        Args:
            user_id: Notion user ID

        Returns:
            User name (or email if name not available), or None if not found
        """
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.retrieve_user(user_id)

            if response.success and response.data:
                user_data = response.data.json()
                user_obj = user_data.get("object")

                if user_obj == "user":
                    user_type = user_data.get("type", "")

                    if user_type == "person":
                        # Person user - get name or email
                        person = user_data.get("person", {})
                        name = user_data.get("name", "")
                        if name:
                            return name
                        # Fallback to email if available
                        email = person.get("email", "")
                        if email:
                            return email
                    elif user_type == "bot":
                        # Bot user - get name
                        bot = user_data.get("bot", {})
                        name = user_data.get("name", "")
                        if name:
                            return name
                        # Fallback to owner info
                        owner = bot.get("owner", {})
                        if owner.get("type") == "user":
                            return owner.get("user", {}).get("name", "Bot")

            return None
        except Exception as e:
            self.logger.warning(f"Failed to resolve user name for {user_id}: {e}")
            return None

    async def get_record_by_external_id(self, external_id: str) -> Optional[Record]:
        """
        Get record by external ID from ArangoDB.

        Args:
            external_id: Notion external record ID

        Returns:
            Record object if found, None otherwise
        """
        try:
            return await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, external_id
            )
        except Exception as e:
            self.logger.warning(f"Failed to get record for {external_id}: {e}")
            return None

    async def get_record_child_by_external_id(
        self,
        external_id: str,
        parent_data_source_id: Optional[str] = None
    ) -> Optional[ChildRecord]:
        """
        Get or create ChildRecord for a record (page/datasource) by external ID.

        Combines record lookup, title resolution, and ChildRecord creation.

        Args:
            external_id: Notion page/datasource ID
            parent_data_source_id: Optional parent data source ID (for creating temporary records)

        Returns:
            ChildRecord object if found/created, None otherwise
        """
        try:
            # Query for existing record by external ID
            record = await self.get_record_by_external_id(external_id)

            if record:
                # Existing record found - return ChildRecord
                return ChildRecord(
                    child_type=ChildType.RECORD,
                    child_id=record.id,
                    child_name=record.record_name
                )

            # Not synced yet (or out of scope): a placeholder the end-of-sync sweep resolves by id,
            # with its real parent, or removes. Linking to an id that is no record would break.
            page_title = await self.resolve_page_title_by_id(external_id)

            self.logger.debug(f"Record not found: {external_id}, creating a placeholder")
            minimal_record = WebpageRecord(
                id=new_record_id(self.connector_id, external_id),
                org_id=self.data_entities_processor.org_id,
                record_name=page_title or ("Database Row" if parent_data_source_id else f"Page {external_id[:8]}"),
                record_type=RecordType.WEBPAGE,
                external_record_id=external_id,
                external_revision_id="temporary",
                connector_id=self.connector_id,
                connector_name=self.connector_name,
                record_group_type=RecordGroupType.NOTION_WORKSPACE,
                external_record_group_id=self.workspace_id or "",
                mime_type=MimeTypes.BLOCKS.value,
                preview_renderable=False,
                indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
                version=0,
                is_placeholder=True,
                origin=OriginTypes.CONNECTOR,
                inherit_permissions=True,
                parent_external_record_id=parent_data_source_id,
                parent_record_type=RecordType.DATASOURCE if parent_data_source_id else None,
            )

            await self.data_entities_processor.on_new_records([(minimal_record, [])])

            self.logger.debug(f"Created placeholder record: {external_id} -> {minimal_record.id}")

            return ChildRecord(
                child_type=ChildType.RECORD,
                child_id=minimal_record.id,
                child_name=minimal_record.record_name
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error getting record child for {external_id}: {e}")
            return None

    async def get_user_child_by_external_id(self, user_id: str) -> Optional[ChildRecord]:
        """
        Get ChildRecord for a user by external ID (Notion user ID).

        Queries the database to get the user's database ID and name.
        Falls back to resolving name from Notion API if user not in DB.

        Args:
            user_id: Notion user ID (external/source user ID)

        Returns:
            ChildRecord object with database user ID if found, None otherwise
        """
        try:
            # Query user from database by source_user_id
            user = await self.data_entities_processor.get_user_by_source_id(
                source_user_id=user_id,
                connector_id=self.connector_id
            )

            if user:
                # User found in database - use database user ID
                self.logger.debug(f"✅ Found user in DB: {user_id} -> {user.id}")
                return ChildRecord(
                    child_type=ChildType.USER,
                    child_id=user.id,  # Database user ID
                    child_name=user.full_name or user.email or f"User {user_id[:8]}",
                )

            # User not in database - resolve name from Notion API
            user_name = await self.resolve_user_name_by_id(user_id)

            # Return ChildRecord with external ID as fallback
            # Note: This user should eventually sync via user sync process
            self.logger.debug(f"⚠️ User not in DB yet: {user_id}, using external ID")
            return ChildRecord(
                child_type=ChildType.USER,
                child_id=user_id,  # External user ID as fallback
                child_name=user_name or f"User {user_id[:8]}",
            )

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error getting user child for {user_id}: {e}")
            return None

    def _revision_for(self, last_edited_time: str | None) -> str | None:
        """The revision of a record edited at ``last_edited_time``.

        Notion truncates the time to the minute, so a second edit within the minute of a sync
        would leave the revision unchanged and never be indexed. While that minute is recent the
        revision is marked open; the next sync sees the closed minute, the revision differs,
        and the record is indexed once more.
        """
        if not last_edited_time:
            return last_edited_time
        edited_ms = self._parse_iso_timestamp(last_edited_time)
        if edited_ms is not None and get_epoch_timestamp_in_ms() - edited_ms < _OPEN_MINUTE_MS:
            return f"{last_edited_time}#open"
        return last_edited_time

    def _parse_iso_timestamp(self, timestamp_str: str) -> Optional[int]:
        """Parse ISO 8601 timestamp to epoch milliseconds."""
        try:
            return parse_timestamp(timestamp_str)
        except Exception as e:
            self.logger.debug(f"Failed to parse timestamp {timestamp_str}: {e}")
            return None

    def _get_current_iso_time(self) -> str:
        """Now, in the exact shape Notion emits: minute-truncated, millisecond-padded.

        Used only to seed the delta checkpoint when a sync processes no records, and that
        value is later string-compared against Notion's own ``last_edited_time``. Notion
        truncates to the minute and always writes ``.000Z``, so a wall-clock timestamp with
        real seconds compares as *newer* than anything edited in the same minute and skips
        it for good. ``isoformat()`` also drops the fractional part entirely at exactly
        zero microseconds, and ``'Z' > '.'``, which flips the comparison the other way —
        hence the explicit format rather than a ``replace()``.
        """
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:00.000Z")

    def _is_embed_platform_url(self, url: Optional[str]) -> bool:
        """
        Check if a URL is from an embed platform (YouTube, Vimeo, etc.) vs. a direct file URL.

        Embed platforms require special player/iframe and can't be directly downloaded/streamed.
        Direct file URLs (*.mp4, *.mp3, etc.) can be downloaded and streamed.

        Args:
            url: The URL to check

        Returns:
            True if it's an embed platform URL, False if it's a direct file URL
        """
        if not url:
            return False

        url_lower = url.lower()

        # Common embed platforms
        embed_domains = [
            'youtube.com', 'youtu.be',
            'vimeo.com',
            'soundcloud.com',
            'spotify.com',
            'dailymotion.com',
            'twitch.tv',
            'tiktok.com',
            'facebook.com/watch',
            'instagram.com',
        ]

        # Check if URL contains any embed platform domain
        for domain in embed_domains:
            if domain in url_lower:
                return True

        # Check if URL has a direct file extension (not an embed)
        video_extensions = ['.mp4', '.webm', '.ogg', '.mov', '.avi', '.mkv', '.flv', '.wmv', '.m4v']
        audio_extensions = ['.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac', '.wma', '.opus']

        for ext in video_extensions + audio_extensions:
            if url_lower.endswith(ext) or f'{ext}?' in url_lower:
                return False  # Direct file URL

        # If we can't determine, assume it's an embed (safer default)
        # This prevents trying to download platform pages
        return True

    async def _get_fresh_datasource(self) -> NotionDataSource:
        """
        Get NotionDataSource with ALWAYS-FRESH access token.

        Supports both OAuth (`credentials.access_token`) and API token
        (`auth.apiToken`) connectors. Updates the client only when the
        configured token differs from what the client is currently using.
        """
        if not self.notion_client:
            raise connector_not_ready(self.display_name)

        connection = active_connection()
        if connection is not None and connection.method != METHOD_CONNECTOR:
            return NotionDataSource(self._client_for(connection.token))

        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config"
        )

        if not config:
            raise connector_not_ready(self.display_name)

        auth = config.get("auth", {}) or {}
        auth_type = auth.get("authType", "API_TOKEN")
        if auth_type == "OAUTH":
            credentials = config.get("credentials", {}) or {}
            fresh_token = credentials.get("access_token", "")
        else:
            fresh_token = auth.get("apiToken", "")

        if not fresh_token:
            raise connector_not_ready(self.display_name)

        internal_client = self.notion_client.get_client()
        current_token = getattr(internal_client, "access_token", None) or ""
        if not current_token:
            auth_header = (getattr(internal_client, "headers", None) or {}).get(
                "Authorization", ""
            )
            if isinstance(auth_header, str) and auth_header.startswith("Bearer "):
                current_token = auth_header[len("Bearer ") :]

        if current_token != fresh_token:
            self.logger.debug("🔄 Updating client with refreshed access token")
            if hasattr(internal_client, "access_token"):
                internal_client.access_token = fresh_token
            if getattr(internal_client, "headers", None) is not None:
                internal_client.headers["Authorization"] = f"Bearer {fresh_token}"

        return NotionDataSource(self.notion_client)
