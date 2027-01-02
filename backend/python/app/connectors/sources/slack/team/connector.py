"""
Slack Connector — Production-ready implementation

Sync pipeline (in order):
  1. Users       → AppUser nodes + user_id_to_email_cache + user_id_to_internal_id_cache
  2. UserGroups  → AppUserGroup nodes with resolved AppUser members
  3. Channels    → RecordGroup nodes (public/private/DM/MPIM) + HAS_PERMISSION edges,
                   plus READ for the user who authenticated the connector on each one
                   (the token reads it, so they can; a bot token has no account to link),
                   and the app membership those grants need when they are not a member
  4. Messages    → MessageRecord / FileRecord / LinkRecord per channel (incremental,
                   per-channel checkpoint via messages_sync_point)
  5. Thread-growth → detects threads with new replies since last run.
                   Uses per-channel checkpoints (audit_log_sync_point keyed by channel_id);
                   each run re-reads at least the last 24 hours (THREAD_GROWTH_LOOKBACK_SECONDS)
                   so a reply to a thread started before the previous run is found.
                   First run falls back to the sync-window filter (same range as messages).
                   Full cursor-based pagination prevents silent truncation on busy channels.

Graph edges produced:
  HAS_PERMISSION   AppUser        → RecordGroup
  BELONGS_TO       Any Record     → RecordGroup  (via record_group_id on every record)
  MENTIONED_IN     AppUser        → MessageRecord  (from <@U…> in text)
  MENTIONED_IN     RecordGroup    → MessageRecord  (from <#C…> in text)
  ATTACHMENT       FileRecord     → MessageRecord  (via RecordRelations.ATTACHMENT)
  parent_node_id   child record   → parent record (files, links, thread replies, burst children)

Change-detection limitations (inherent to polling conversations.history):
  - conversations.history orders messages by creation time, not modification time.
    Edits on messages whose ts predates the current window cannot be detected.
  - For complete real-time coverage use Slack's Events API (push webhooks).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cached_property
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    PermissionModel,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.record_links import (
    canonical_address,
    related_for_urls,
)
from app.connectors.core.base.error.stream_errors import (
    map_source_status,
    not_downloadable,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
)
from app.connectors.core.registry.connector_builder import (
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
from app.connectors.sources.slack.common import channel_fields
from app.connectors.sources.slack.common.apps import SlackWorkspaceApp
from app.connectors.sources.slack.common.bursts import (
    SlackRegroupMixin,
    bursts_to_write,
    channel_burst_id,
    channel_record_ids,
    is_tombstone,
    joins_burst,
    live_messages,
    reconcile_window_start,
    thread_burst_id,
    thread_group_id,
    thread_record_ids,
    unsaved_ts,
)
from app.connectors.sources.slack.common.file_urls import slack_hosted_file_url
from app.connectors.sources.slack.common.full_sync_keep import (
    AppSkipBoundNotStoredError,
    SlackFullSyncKeepMixin,
)
from app.connectors.sources.slack.common.message_flags import message_flags
from app.connectors.sources.slack.common.people import file_uploader, message_authors
from app.connectors.sources.slack.common.pins import group_writer, read_channel_pins
from app.connectors.sources.slack.common.rate_limits import Tier
from app.connectors.sources.slack.common.stream_errors import (
    sanitize_retry_after,
    slack_stream_error,
)
from app.connectors.sources.slack.common.threads import is_thread_reply
from app.connectors.sources.slack.common.token_renewal import (
    PASTED_ROTATING_TOKEN_MESSAGE,
    RENEWABLE_ERRORS,
    RenewingSlackDataSource,
    SlackTokenRenewal,
    source_outage,
)
from app.connectors.sources.slack.common.writers import (
    SLACKBOT_USER_ID,
    app_posted,
    message_app_fields,
    set_message_app_fields,
)
from app.ee.permission_sync.slack_team import SlackWorkspacePermissionsMixin
from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import (
    Block,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockSubType,
    BlockType,
    ChildRecord,
    ChildType,
    DataFormat,
    GroupSubType,
    GroupType,
    IndexRange,
)
from app.models.entities import (
    AppUser,
    FileRecord,
    LinkPublicStatus,
    LinkRecord,
    MessageRecord,
    ProgressStatus,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.slack.slack import SlackClient
from app.sources.external.slack.slack import SlackDataSource
from app.utils.error_class import log_skipped_failure, log_skipped_part
from app.utils.logging_fields import log_event
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.connectors.core.thread_pool import ThreadPoolLease
    from app.services.rate_budget import AccountBudget

# ── Constants ──────────────────────────────────────────────────────────────────
BURST_WINDOW_SECONDS        = 300           # 5-minute conversational burst window

PAGE_SIZE_MESSAGES          = 999
PAGE_SIZE_THREADS           = 999
PAGE_SIZE_USERS             = 999
PAGE_SIZE_CHANNELS          = 999
# users.list may answer a page with no members that points further; this many in a row ends the read as short.
MAX_EMPTY_USER_PAGES        = 20

# Slack rate-limits each Web API method by tier (per-method, not per-app).
# https://api.slack.com/apis/rate-limits
SLACK_TIER_LIMITS_PER_MINUTE: dict[int, int] = {
    2: 20,   # users.list, conversations.list, usergroups.*
    3: 50,   # conversations.history, conversations.replies
    4: 100,  # conversations.members, team.info, files.info
}
# Leave ~10% headroom so transient bursts don't trip Slack's 429.
RATE_LIMIT_HEADROOM = 0.9

ALL_CHANNEL_API_TYPES = {"public_channel", "private_channel"}

_SLACK_MAX_TIMESTAMP_LENGTH = 13


def _ts_ms(ts: str) -> int:
    """A Slack ts in whole milliseconds, as a record's span is stored."""
    return int(float(ts) * 1000)


def _numeric_epoch_to_ms(value: int | float | str | None) -> int | None:
    """Normalize a numeric Unix timestamp to epoch milliseconds.

    Slack channel ``created`` is in seconds; ``updated`` is already in ms.
    Values with at least 13 digits are returned as-is.
    """
    if value is None:
        return None
    ts = int(float(value))
    if len(str(abs(ts))) >= _SLACK_MAX_TIMESTAMP_LENGTH:
        return ts
    return ts * 1000


# Concurrency bounds for parallel fan-out within a single sync run.
MAX_CONCURRENT_CHANNEL_MEMBERS = 10  # private/mpim member fetches in Phase 3
MAX_CONCURRENT_CHANNEL_SYNCS   = 6   # parallel channel message syncs in Phase 4
MAX_CONCURRENT_USER_INFO       = 10  # users.info fan-out for unknown mention IDs

# Slack SDK calls are blocking and run in the connector's thread lease; enough
# slots for every parallel fan-out above to be in flight at once.
MAX_CONCURRENT_SLACK_CALLS     = 16

# The thread-growth pass re-reads at least this much channel history every run, so
# a new reply to a thread started before the previous sync is still found. Slack
# lists a thread under its first message's time, and history cannot be filtered by
# the time of the latest reply.
THREAD_GROWTH_LOOKBACK_SECONDS = 24 * 3600

# What Slack answers when the token itself is no good; every later call fails the same way.
SLACK_AUTH_ERRORS = frozenset({
    "invalid_auth", "not_authed", "token_revoked", "token_expired",
    "account_inactive", "team_access_not_granted", "ekm_access_denied",
})

# Bot token scopes the workspace connector cannot sync without.
REQUIRED_BOT_SCOPES: tuple[str, ...] = (
    "channels:read", "channels:history",
    "groups:read", "groups:history",
    "users:read", "users:read.email",
    "files:read",
)

# Returned by _hash_download when Slack served its sign-in page instead of the file.
_SIGN_IN_PAGE = object()

# Slack user mention syntax: <@U…> or <@U…|display_name>; W-prefix = SSO users.
_USER_MENTION_RE = re.compile(r"<@([UW]\w+)(?:\|[^>]+)?>")


class SlackTokenRefusedError(ConnectorInitError, NonRetryableError):
    """Slack refused the connector's token or its grant: setup fails, or the sync stops and tells the user.

    Slack answers with HTTP 200 and ``ok: false``, so no status reaches the classifiers: the type
    says it is not retried and is an ``auth_expired`` failure, also for a grant an admin withdrew."""

    log_error_class = "auth_expired"


# ── Internal dataclasses ───────────────────────────────────────────────────────

@dataclass
class ConversationalBurst:
    """All messages within BURST_WINDOW_SECONDS regardless of author."""
    messages:  list[dict[str, Any]]
    start_ts:  float
    end_ts:    float

    @property
    def message_count(self) -> int:
        return len(self.messages)

    @property
    def aggregated_text(self) -> str:
        return "\n\n".join(
            m.get("text", "") for m in self.messages if m.get("text")
        )


@dataclass
class ProcessingContext:
    """Immutable snapshot of workspace state passed through the message pipeline."""
    channel_id:         str
    channel_groups_map: dict[str, str]   # external channel_id → internal RecordGroup.id
    user_id_to_email:   dict[str, str]   # Slack user_id → email  (snapshot)
    user_id_to_name:    dict[str, str]   # Slack user_id → name  (snapshot)
    channel_id_to_name: dict[str, str]   # Slack channel_id → name  (snapshot)
    rate_limiter:       "RateLimiter"
    # Set when channel_groups_map is keyed on a thread instead of a channel.
    root_rg_id:         Optional[str] = None
    # True when root_rg_id was resolved explicitly, so None means "no root",
    # not "not looked up". The reindex paths key channel_groups_map on the
    # record's own group, which for a threaded record is the thread — falling
    # back to it would store the thread as its own root, and _derive_group_root
    # only fills a root in when one is absent, so nothing would repair it.
    root_resolved:      bool = False


@dataclass
class DeferredThread:
    """Thread parent message whose processing is deferred until after channel records are published."""
    msg: dict[str, Any]
    ctx: ProcessingContext
    rg_id: Optional[str]


class RateLimiter:
    """Per-tier sliding-window limiter for Slack's Web API.

    Slack rate-limits each method by tier independently; a single global bucket
    either over-uses Tier-2 (e.g. users.list at 20/min) or wastes budget on
    Tier-4 (e.g. conversations.members at 100/min). Each tier gets its own
    bucket and lock so concurrent callers can safely share one limiter.
    """

    def __init__(
        self,
        limits: Optional[dict[int, int]] = None,
        headroom: float = RATE_LIMIT_HEADROOM,
        logger: Optional[Logger] = None,
        shared: "AccountBudget | None" = None,
    ) -> None:
        src = limits if limits is not None else SLACK_TIER_LIMITS_PER_MINUTE
        self._limits: dict[int, int] = {
            t: max(1, int(src[t] * headroom)) for t in src
        }
        self._calls: dict[int, list[datetime]] = {t: [] for t in self._limits}
        self._locks: dict[int, asyncio.Lock] = {
            t: asyncio.Lock() for t in self._limits
        }
        self._logger = logger
        # The org's Slack budget, which agent toolsets spend too (G-31); taken after the tier's own window.
        self._shared = shared

    async def acquire(self, tier: Tier) -> None:
        key = int(tier)
        async with self._locks[key]:
            window = self._calls[key]
            now = datetime.now()
            window[:] = [t for t in window if now - t < timedelta(minutes=1)]

            if len(window) >= self._limits[key]:
                wait = (window[0] + timedelta(minutes=1) - now).total_seconds()
                if wait > 0:
                    if self._logger:
                        self._logger.debug(
                            f"⏱️  Tier {key} rate limit — waiting {wait:.2f}s"
                        )
                    await asyncio.sleep(wait)
                    now = datetime.now()
                    window[:] = [
                        t for t in window if now - t < timedelta(minutes=1)
                    ]

            window.append(datetime.now())
        if self._shared is not None:
            await self._shared.acquire()


# ── Connector declaration ──────────────────────────────────────────────────────

@ConnectorBuilder("Slack Workspace")\
    .in_group("Slack")\
    .with_description("Sync messages and channels from Slack")\
    .with_categories(["Messaging"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_resilience_config(
        # A ceiling across all methods; RateLimiter below paces each Slack tier.
        rate_limit=20,
        max_retries=3,  # a 429 is retried after its Retry-After, up to max_delay
        base_delay=1.0,
        max_delay=60.0,
    )\
    .with_auth([
        # AuthBuilder.type(AuthType.OAUTH).oauth(
        #     connector_name="Slack Workspace",
        #     authorize_url="https://slack.com/oauth/v2/authorize",
        #     token_url="https://slack.com/api/oauth.v2.access",
        #     redirect_uri="connectors/oauth/callback/Slack%20Workspace",
        #     scopes=OAuthScopeConfig(
        #         personal_sync=[],
        #         team_sync=[
        #             "channels:read",      "channels:history",
        #             "channels:join",
        #             "groups:read",        "groups:history",
        #             "mpim:read",          "mpim:history",
        #             "im:read",            "im:history",
        #             "users:read",         "users:read.email",
        #             "users.profile:read",
        #             "files:read",
        #             "usergroups:read",    "usergroups.users:read",
        #         ],
        #         agent=[]
        #     ),
        #     fields=[
        #         CommonFields.client_id("Slack App Console"),
        #         CommonFields.client_secret("Slack App Console"),
        #     ],
        #     icon_path="/assets/icons/connectors/slack.svg",
        #     app_group="Communication",
        #     app_description="OAuth application for accessing Slack workspace data",
        #     app_categories=["Messaging"],
        #     scope_parameter_name="user_scope",
        #     token_response_path="authed_user",
        # ),
        AuthBuilder.type(AuthType.API_TOKEN).fields([
            CommonFields.api_token("Bot Access Token")
        ]),
    ])\
    .configure(lambda b: b
        .with_icon("/icons/connectors/slackworkspace.svg")
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Slack API Setup", "https://api.slack.com/authentication/basics", "setup"))
        .add_documentation_link(DocumentationLink(
            "Pipeshub Docs", "https://docs.pipeshub.com/connectors/slack/slack", "pipeshub"))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
        # Sync filters
        .add_filter_field(FilterField(
            name="channel_ids", display_name="Channel",
            description="Include or exclude specific channels",
            filter_type=FilterType.LIST, category=FilterCategory.SYNC,
            option_source_type=OptionSourceType.DYNAMIC))
        .add_filter_field(FilterField(
            name="channel_types", display_name="Channel Types",
            description="Filter by channel type (public, private)",
            filter_type=FilterType.MULTISELECT, category=FilterCategory.SYNC,
            options=["public_channel", "private_channel"],
            option_source_type=OptionSourceType.STATIC,
            default_value=["public_channel", "private_channel"]))
        .add_filter_field(FilterField(
            name="sync_window",
            display_name="Sync Messages From",
            description=(
                "How far back to sync messages on the first sync. If this filter "
                "is not set, only the last 30 days are synced; choose an earlier "
                "date to include older history."
            ),
            filter_type=FilterType.DATETIME,
            category=FilterCategory.SYNC,
            default_operator=FilterOperator.LAST_30_DAYS,
            # What _compute_sync_window_oldest uses when no filter is saved; the
            # panel shows it while the filter is cleared.
            fallback_operator=FilterOperator.LAST_30_DAYS))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        # Indexing filters
        .add_filter_field(FilterField(
            name="messages", display_name="Index Messages",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING,
            description="Enable indexing of messages", default_value=True))
        .add_filter_field(FilterField(
            name="threads", display_name="Index Threads",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING,
            description="Enable indexing of thread replies", default_value=True))
        .add_filter_field(FilterField(
            name="bot_messages", display_name="Index Bot Messages",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING,
            description=(
                "Enable indexing of messages posted by bots/apps. "
                "When disabled: single bot messages and threads whose parent "
                "is a bot are skipped."
            ),
            default_value=True))
        .add_filter_field(FilterField(
            name="files", display_name="Index Files",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING,
            description="Enable indexing of files shared in messages", default_value=True))
        .add_filter_field(FilterField(
            name="links", display_name="Index Links",
            filter_type=FilterType.BOOLEAN, category=FilterCategory.INDEXING,
            description="Enable indexing of links shared in messages", default_value=True))
    )\
    .build_decorator()
class SlackConnector(SlackWorkspacePermissionsMixin, SlackFullSyncKeepMixin, SlackRegroupMixin, BaseConnector):
    """
    Slack Connector — full graph-aware implementation.

    Three categories of caches live on the instance:
      user_id_to_email_cache      Slack user_id  → email
      user_id_to_internal_id_cache Slack user_id → internal AppUser._key
      channel_groups_cache         Slack channel_id → internal RecordGroup._key

    All caches are re-populated on every run_sync() so stale data never persists
    across runs.  Every downstream method receives a snapshot of the warm caches
    via ProcessingContext — mid-batch updates to the instance caches cannot affect
    in-flight processing.
    """

    _replies_page_size = PAGE_SIZE_THREADS

    # ── Constructor ────────────────────────────────────────────────────────────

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
            SlackWorkspaceApp(connector_id), logger,
            data_entities_processor, data_store_provider,
            config_service, connector_id,
            scope, created_by,
        )

        self.connector_id = connector_id
        self.external_client: Optional[SlackClient] = None
        self.data_source:     Optional[SlackDataSource] = None
        # Acquired in init(): slack_sdk is synchronous, so its calls run here.
        self._slack_executor: ThreadPoolLease | None = None
        # Channel names whose messages this run could not read, for one notice per run.
        self._unreadable_channels: list[str] = []
        self._unreadable_archived_channels: list[str] = []
        self._archived_channel_ids: set[str] = set()
        # Listed channels whose history Slack refused this run; their stored records are kept.
        self._kept_channel_ids: set[str] = set()
        # Of those, the oldest message ts read before Slack refused a later page.
        self._kept_channel_read_from: dict[str, str] = {}
        # Private channels whose members Slack refused this run: their stored grants are
        # kept, so nothing new of theirs is written until the members can be read.
        self._members_unread_channel_ids: set[str] = set()
        self._channel_list_failed = False
        # Set once Slack refuses the token in a run; parallel channel syncs see it too.
        self._token_refused = False

        # Workspace identity (set in init())
        self.workspace_domain: Optional[str] = None
        self.team_id:          Optional[str] = None
        self._guest_user_ids: set[str] = set()

        # ── Sync points ──────────────────────────────────────────────────────
        def _sp(t: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=t,
                data_store_provider=self.data_store_provider,
            )

        # messages_sync_point  → RECORDS   : per-channel incremental cursor
        # audit_log_sync_point → RECORDS   : global change-detection watermark
        self.messages_sync_point  = _sp(SyncDataPointType.RECORDS)
        self.audit_log_sync_point = _sp(SyncDataPointType.RECORDS)

        # ── Rate limiter ─────────────────────────────────────────────────────
        self.rate_limiter = RateLimiter(logger=logger, shared=self.rate_budget)

        # ── Workspace-wide caches ────────────────────────────────────────────
        # Populated during _sync_users(); re-populated on every run_sync().
        self.user_id_to_email_cache:       dict[str, str] = {}
        # Populated in _build_user_id_caches() after _sync_users().
        # Key: Slack user_id  Value: internal ArangoDB AppUser._key
        # Used to create MENTIONED_IN edges without per-message DB lookups.
        self.user_id_to_internal_id_cache: dict[str, str] = {}
        # Populated in _build_user_id_caches() after _sync_users().
        # Key: Slack user_id  Value: user full_name
        # Used to replace mentions in message content.
        self.user_id_to_name_cache:        dict[str, str] = {}
        # Populated in _build_user_id_caches() after _sync_users().
        # Key: Slack user_id  Value: AppUser
        # Reused by _sync_user_groups to avoid a second get_all_app_users call.
        self._source_id_to_app_user:       dict[str, AppUser] = {}
        # Populated during _sync_channels(); extended lazily.
        self.channel_groups_cache:         dict[str, str] = {}
        # Populated during _sync_channels().
        # Key: Slack channel_id  Value: channel name
        # Used to replace channel mentions in message content.
        self.channel_id_to_name_cache:     dict[str, str] = {}
        # Populated by channel cache refresh methods and used by get_filter_options().
        # Key: Slack channel_id  Value: {"id": str, "label": str}
        self.channel_filter_cache:         dict[str, dict[str, str]] = {}
        self._cache_rebuild_event:         Optional[asyncio.Event]   = None
        # Set each run_sync by _authenticator_grant(); added to every channel's grants.
        self._authenticator_permission:    Permission | None         = None
        # This sync's user listing; None until the user sync builds it.
        self._user_listing:                SourceUserListing | None  = None

        # ── Filter state ─────────────────────────────────────────────────────
        self.sync_filters:     FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

    # =========================================================================
    # 0.  Helpers
    # =========================================================================

    _OPERATOR_SECONDS: dict[str, int] = {
        FilterOperator.LAST_7_DAYS:   7   * 86400,
        FilterOperator.LAST_14_DAYS:  14  * 86400,
        FilterOperator.LAST_30_DAYS:  30  * 86400,
        FilterOperator.LAST_90_DAYS:  90  * 86400,
        FilterOperator.LAST_180_DAYS: 180 * 86400,
        FilterOperator.LAST_365_DAYS: 365 * 86400,
    }

    full_sync_deletes_unseen = True
    # The run's ``appMessagesSkippedFrom`` (epoch ms), and the value stored for it; set from the store by ``run_sync``.
    _app_skip_from: int | None = None
    _app_skip_from_stored: int | None = None
    _history_limited: bool = False

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync reads messages from the sync window on, and a thread only
        when its first message is inside the window. So a message or thread
        older than the window that it did not see was not read, not deleted.

        Asked after the sync: the window start is computed now, a little later
        than the one the sync used, so nothing the sync could have read is
        counted as outside it.
        """
        oldest = self._compute_sync_window_oldest()
        return FullSyncCoverage(
            complete=not getattr(self, "_full_sync_read_failed", False),
            window_start_ms=int(float(oldest) * 1000) if oldest else None,
            windowed_group_types=frozenset({RecordGroupType.SLACK_THREAD.value}),
        )

    def _compute_sync_window_oldest(self) -> Optional[str]:
        """
        Compute the Slack ``oldest`` ts from the sync_window DATETIME filter.

        The filter operator determines the time range:
          - LAST_7_DAYS … LAST_365_DAYS  → relative window
          - IS_AFTER                     → absolute custom start date

        Falls back to 30 days when no filter is configured.
        """
        sw = self.sync_filters.get("sync_window")
        if not sw:
            return f"{time.time() - 30 * 86400:.6f}"

        op = sw.operator_value
        secs = self._OPERATOR_SECONDS.get(op)
        # Guard against a 0 / negative entry slipping into _OPERATOR_SECONDS:
        # `time.time() - 0` would send "now" as Slack's `oldest` and silently
        # return zero messages.
        if secs and secs > 0:
            self.logger.debug(f"Computing sync window oldest from seconds: {secs}")
            return f"{time.time() - secs:.6f}"

        if op == FilterOperator.IS_AFTER:
            start_epoch = sw.get_datetime_start()
            self.logger.debug(f"[SyncWindow] IS_AFTER branch: start_epoch_ms={start_epoch!r}")
            if start_epoch:
                return f"{start_epoch / 1000.0:.6f}"

        return f"{time.time() - 30 * 86400:.6f}"

    # =========================================================================
    # 0b. Initialisation
    # =========================================================================

    async def init(self) -> bool:
        """Build the Slack client and fetch workspace identity.

        Raises ConnectorInitError when the token is malformed or Slack refuses it, so
        the user sees why instead of "Failed to initialize connector".
        """
        try:
            self.logger.info("🔧 Initialising Slack connector…")
            self._slack_executor = self._thread_lease(MAX_CONCURRENT_SLACK_CALLS)
            try:
                self.external_client = await SlackClient.build_from_services(
                    logger=self.logger,
                    config_service=self.config_service,
                    connector_instance_id=self.connector_id,
                )
            except ValueError as exc:
                # The token's format, or a token missing from the saved settings.
                raise ConnectorInitError(str(exc)) from exc
            self.data_source = SlackDataSource(self.external_client, executor=self._slack_executor)

            ds = await self._fresh_datasource()
            resp = await ds.team_info()
            if resp and resp.success:
                team = resp.data.get("team", {})
                self.workspace_domain = team.get("domain")
                self.team_id = team.get("id")
                self.logger.info(f"Workspace: {self.workspace_domain} ({self.team_id})")
            else:
                self._raise_if_token_refused(resp)
                self.logger.warning(
                    f"team.info failed ({getattr(resp, 'error', 'no response')}); "
                    f"reading the workspace from auth.test"
                )

            # Fallback: extract workspace_domain from auth.test if team.info failed
            if not self.workspace_domain:
                try:
                    auth_resp = await ds.auth_test()
                except Exception as exc:
                    self.logger.warning(f"auth.test fallback failed: {exc}")
                    auth_resp = None
                if auth_resp and auth_resp.success:
                    auth_url = auth_resp.data.get("url", "")
                    self.team_id = self.team_id or auth_resp.data.get("team_id")
                    if auth_url:
                        host = urlparse(auth_url).hostname or ""
                        if host.endswith(".slack.com"):
                            self.workspace_domain = host.replace(".slack.com", "")
                            self.logger.info(
                                f"Resolved workspace_domain from auth.test: "
                                f"{self.workspace_domain}"
                            )
                elif auth_resp is not None:
                    self._raise_if_token_refused(auth_resp)
                    self.logger.warning(
                        f"auth.test fallback failed: {getattr(auth_resp, 'error', 'no response')}"
                    )

            self.logger.info("✅ Slack connector initialised")
            return True

        except ConnectorInitError:
            raise
        except Exception as exc:
            self.logger.error(f"❌ Init failed: {exc}", exc_info=True)
            return False

    def _raise_if_token_refused(self, resp: object) -> None:
        """Raise when Slack's answer ``resp`` refuses the token; see ``_token_refused_error``."""
        error = getattr(resp, "error", None)
        if error in SLACK_AUTH_ERRORS:
            raise self._token_refused_error(error)

    def _token_refused_error(self, error: str | None) -> ConnectorInitError:
        """SlackTokenRefusedError, or a retryable ConnectorInitError while renewing the token may still work."""
        # Only a renewable error went through the renewal, so only it can read its outcome.
        if error in RENEWABLE_ERRORS and self._token_renewal.refresh_failed_transiently:
            return ConnectorInitError(
                f"Slack refused the expired token saved in {self.display_name} and renewing it "
                f"failed for now; it is renewed again on the next try."
            )
        return SlackTokenRefusedError(self._token_refused_message(error))

    def _token_refused_message(self, error: str | None) -> str:
        if error == "token_expired":
            return f"{self.display_name}: {PASTED_ROTATING_TOKEN_MESSAGE}"
        return (
            f"Slack refused the token saved in {self.display_name} ({error}). The token "
            f"was revoked, the app was removed from the workspace, or the workspace is "
            f"inactive. Reinstall the Slack app, then paste its current Bot User OAuth "
            f"Token into the connector's settings."
        )

    async def _fail_if_token_refused(self, resp: object) -> None:
        """Stop the sync and tell the user, once per run, when Slack refuses the token.

        A bot token has no refresh, and token renewal has already had its try, so
        every later call would fail the same way and the run would end as a success
        having written nothing.
        """
        error = getattr(resp, "error", None)
        if error not in SLACK_AUTH_ERRORS:
            return
        refused = self._token_refused_error(error)
        if isinstance(refused, SlackTokenRefusedError) and not self._token_refused:
            self._token_refused = True
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title=f"{self.display_name}: Slack token refused",
                message=str(refused),
            )
        raise refused

    async def _report_unreadable_channels(self) -> None:
        """One notice per run for the channels whose messages could not be read."""

        def listed(channels: list[str]) -> str:
            names = list(dict.fromkeys(channels))
            more = f" and {len(names) - 5} more" if len(names) > 5 else ""
            return ", ".join(f"#{n}" for n in names[:5]) + more

        if self._unreadable_channels:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name}: some Slack channels were not synced",
                message=(
                    f"{self.display_name}: the Slack app cannot read {listed(self._unreadable_channels)}. Invite the "
                    f"app to these channels (/invite in the channel), or add the channels:join "
                    f"scope for public channels."
                ),
            )
        if self._unreadable_archived_channels:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name}: some archived Slack channels were not synced",
                message=(
                    f"These channels are archived and the Slack app is not a member: "
                    f"{listed(self._unreadable_archived_channels)}. Slack does not allow joining an archived "
                    f"channel, so their messages are not synced. Unarchive the channel and invite the app "
                    f"(/invite), then sync again, or ignore this notice."
                ),
            )

    @cached_property
    def _token_renewal(self) -> SlackTokenRenewal:
        return SlackTokenRenewal(
            self.connector_id, type(self)._connector_metadata["name"], self.config_service, self.logger,
            executor=self._slack_executor, resilience=self.resilience,
        )

    async def _fresh_datasource(self, *, retry_rate_limits: bool = True) -> RenewingSlackDataSource:
        """Return a SlackDataSource backed by the always-current token, renewed when it expires.

        Sync retries a 429 after its Retry-After. Streaming passes ``retry_rate_limits=False``:
        a user is waiting, so the 429 goes back with its Retry-After instead.
        """
        if not self.external_client:
            raise RuntimeError("Call init() first.")
        return await self._token_renewal.datasource(
            self.external_client, self._current_token, retry_rate_limits=retry_rate_limits,
        )

    async def _current_token(self) -> tuple[dict[str, Any], str]:
        # Cache the connector config to avoid an etcd/Redis round-trip on every
        # Slack call. The config service invalidates the cache via its watch /
        # pubsub on key changes, so token rotation still propagates.
        cfg = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config",
            use_cache=True,
        )
        if not cfg:
            raise RuntimeError("Connector config not found.")

        auth = cfg.get("auth", {}) or {}
        auth_type = auth.get("authType", "API_TOKEN")
        if auth_type == "OAUTH":
            credentials = cfg.get("credentials", {}) or {}
            token = credentials.get("access_token", "")
        else:
            token = auth.get("apiToken", "")
        if not token:
            raise RuntimeError("No access token in config.")
        return cfg, token

    # =========================================================================
    # 1.  Main orchestration
    # =========================================================================

    async def run_sync(self) -> None:
        """
        Full workspace synchronisation.

        Phase 1 — Users       (_sync_users)
        Phase 2 — UserGroups  (_sync_user_groups)
        Phase 3 — Channels    (_sync_channels)          → RecordGroups + HAS_PERMISSION edges
        Phase 4 — Messages    (sync_channel_messages)   → per-RecordGroup checkpoint
        Phase 5 — Changes     (_sync_message_changes)   → AUDIT_LOG checkpoint
        """
        try:
            # First, with no source call, so a sync that fails early still removes a link
            # the creator should not hold.
            self._user_listing = None
            await self.drop_authenticator_link_if_listed()

            self.logger.info(f"🚀 Slack sync — org {self.data_entities_processor.org_id}")

            if not self.external_client:
                raise RuntimeError("Call init() first.")
            # Detached: the copy of older records' authors never holds the sync up, and stops at once when stamped.
            self.data_entities_processor.start_chat_author_backfill(self.connector_id)

            # Set when a read fails and the sync carries on without it; see
            # full_sync_coverage.
            self._full_sync_read_failed = False
            self._unreadable_channels = []
            self._unreadable_archived_channels = []
            self._kept_channel_ids = set()
            self._kept_channel_read_from = {}
            self._members_unread_channel_ids = set()
            self._channel_list_failed = False
            self._token_refused = False

            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "slack_workspace", self.connector_id, self.logger
            )
            self._read_from_sync_point = False
            self._threads_left_pending = False
            self._history_limited = False
            app_messages_indexed = self.indexing_filters.is_enabled(IndexingFilterKey.BOT_MESSAGES)
            # Where app-only messages began to be left out: this run only lowers it, and the clear below reads it.
            self._app_skip_from_stored = await self.data_entities_processor.app_messages_skipped_from(self.connector_id)
            self._app_skip_from = self._app_skip_from_stored
            if not app_messages_indexed:
                # Before any record is written, so no answer over this sync reads as exact on who posted.
                await self.data_entities_processor.mark_app_messages_skipped(self.connector_id, skipped=True)

            # Phase 1 — Users (warms all user caches as a side-effect)
            await self._sync_users()

            # Phase 1a — Who the token belongs to; needs the user caches Phase 1 warmed
            await self._register_authenticated_identity()
            self._authenticator_permission = await self._authenticator_grant()

            # Phase 1b — Workspace roles (AppRole for permission resolution)
            await self._sync_workspace_roles()

            # Phase 2 — User groups
            await self._sync_user_groups()

            # Phase 3 — Channels → RecordGroups + HAS_PERMISSION
            channels = await self._sync_channels()

            # Phase 3a — App membership for the authenticator's grants, judged against
            # the channels Phase 3 committed
            await self._sync_authenticator_membership()

            # Phase 4 — Messages per channel (per-RecordGroup sync point).
            # Channels are independent (separate sync-point keys, separate
            # transactions), so we fan out under a bounded semaphore. The
            # tier-3 rate limiter still gates Slack's history/replies calls.
            msg_sem = asyncio.Semaphore(MAX_CONCURRENT_CHANNEL_SYNCS)

            async def _sync_one(rg: RecordGroup) -> None:
                if not rg.external_group_id:
                    return
                async with msg_sem:
                    if self._token_refused:
                        return
                    try:
                        await self.sync_channel_messages(rg.external_group_id)
                    except (SlackTokenRefusedError, AppSkipBoundNotStoredError):
                        raise
                    except Exception as exc:
                        self._full_sync_read_failed = True
                        log_skipped_part(
                            self.logger, exc, f"Channel message sync failed for "
                            f"{rg.external_group_id}: {exc}",
                        )
                    self.progress.advance_units("channel")

            self.progress.set_units("channel", 0, sum(1 for rg in channels if rg.external_group_id))
            # Channels already reading finish before a refused token is raised, so
            # none is left running after the sync has failed.
            results = await asyncio.gather(
                *(_sync_one(rg) for rg in channels), return_exceptions=True,
            )
            refused = next((r for r in results if isinstance(r, SlackTokenRefusedError)), None)
            if refused:
                raise refused
            unstored = next((r for r in results if isinstance(r, AppSkipBoundNotStoredError)), None)
            if unstored:
                raise unstored

            await self._keep_unread_channels()

            # Phase 5 — Thread-growth detection (edit detection bypassed for now)
            await self._sync_thread_growth()

            # Phase 6 — Pins, a bounded share of the channels each sync
            await self._read_channel_pins(channels)

            await self._report_unreadable_channels()
            if self._channel_list_failed:
                await self.notify(
                    type=NotificationType.CONNECTOR_SYNC_ERROR,
                    severity=NotificationSeverity.ERROR,
                    title=f"{self.display_name}: Slack channels could not be listed",
                    message=(
                        f"{self.display_name}: Slack did not return the full channel list, so "
                        f"some channels were not synced this time. The next sync tries again."
                    ),
                )
                raise RuntimeError("conversations.list failed; channels not listed were not synced")

            if app_messages_indexed:
                await self._settle_app_messages_mark()
            self.logger.info("✅ Slack sync complete")

        except SlackTokenRefusedError:
            raise  # the user was notified where Slack refused it; sync_run.end logs it

    async def _read_channel_pins(self, channels: list[RecordGroup]) -> None:
        """Phase 6 — each listed channel's pins in turn (``common/pins.py``). Never fails the sync: a pin not read
        leaves the channel's records not known for ``pinned``."""
        groups = {rg.external_group_id: self.channel_groups_cache.get(rg.external_group_id) or rg.id
                  for rg in channels if rg.external_group_id}
        groups = {cid: gid for cid, gid in groups.items() if gid}

        async def pins_list(cid: str) -> object:
            await self.rate_limiter.acquire(Tier.T2)
            return await (await self._fresh_datasource()).pins_list(channel=cid)

        try:
            await read_channel_pins(groups, pins_list=pins_list, write=group_writer(self.data_store_provider),
                                    sync_point=self.messages_sync_point, logger=self.logger,
                                    connector_id=self.connector_id)
        except Exception as exc:  # the messages are synced; only pinned stays not known
            log_skipped_part(self.logger, exc, "slack.pins_pass_failed")

    # =========================================================================
    # 2.  Phase 1 — User sync
    # =========================================================================

    async def _sync_users(self) -> None:
        """
        Sync all human workspace members.

        Side-effects (both caches re-built from scratch every run):
          • user_id_to_email_cache        populated inline
          • user_id_to_internal_id_cache  populated by _build_user_id_caches()
                                          called once after all pages are done
          • _non_guest_app_users          populated for workspace role sync
        """
        self.logger.info("👥 Syncing users…")

        # Clear caches so stale data from a previous run never persists
        self.user_id_to_email_cache.clear()
        self.user_id_to_internal_id_cache.clear()
        self.user_id_to_name_cache.clear()
        self._non_guest_app_users: list[AppUser] = []
        # Set when a page fails: the caches above then miss users, and every
        # permission list built from them would be short (see _sync_channels).
        self._users_read_failed = False
        # Who the listing shows: users.list returns deleted members too.
        listing = self._user_listing = SourceUserListing(includes_inactive=True)
        self._guest_user_ids: set[str] = set()

        cursor: Optional[str] = None
        synced = skipped = bots_cached = 0
        unusable: set[str] = set()
        empty_pages = 0

        try:
            while True:
                await self.rate_limiter.acquire(Tier.T2)
                ds = await self._fresh_datasource()
                resp = await ds.users_list(limit=PAGE_SIZE_USERS, cursor=cursor)

                if not resp or not resp.success:
                    await self._fail_if_token_refused(resp)
                    # The workspace_member role is written from these pages: with one
                    # missing it is left out or short, and must not be unlinked as unseen.
                    self._full_sync_read_failed = True
                    self._users_read_failed = True
                    listing.cut(f"users.list failed: {getattr(resp, 'error', 'no response')}")
                    self.logger.warning(f"❌ users.list failed: {getattr(resp, 'error', 'no response')}")
                    break

                members = resp.data.get("members") if isinstance(resp.data, dict) else None
                if not isinstance(members, list):
                    # Not a page of users: it says nothing about whether more follow.
                    self._full_sync_read_failed = True
                    self._users_read_failed = True
                    listing.cut("a user page had no members list")
                    self.logger.warning("users.list returned a page with no members list")
                    break
                if not members:
                    next_cursor = (resp.data.get("response_metadata") or {}).get("next_cursor")
                    empty_pages += 1
                    if next_cursor and next_cursor != cursor and empty_pages <= MAX_EMPTY_USER_PAGES:
                        # Slack can answer a page with no members and still point further: read on.
                        cursor = next_cursor
                        continue
                    if next_cursor:
                        # It keeps pointing further with nothing on the way: what was read is short, so the
                        # workspace_member role is left as stored, as on a failed page.
                        self._full_sync_read_failed = True
                        self._users_read_failed = True
                        listing.cut("empty user pages that keep pointing further")
                        self.logger.warning("users.list kept answering empty pages that point further")
                    else:
                        listing.finish()
                    break
                empty_pages = 0

                batch: list[AppUser] = []
                for m in members:
                    uid = m.get("id")
                    is_bot = bool(m.get("is_bot"))
                    profile = m.get("profile", {}) or {}
                    email = (profile.get("email") or "").strip()

                    # Cache display name BEFORE any skip so mentions of users we
                    # won't materialise as AppUsers (no email, deactivated, etc.)
                    # still resolve to a name instead of a raw Slack ID.
                    # `*_normalized` are ASCII-stripped duplicates and add no value.
                    display_name = (
                        profile.get("real_name")
                        or profile.get("display_name")
                        or m.get("name")
                    )
                    if uid and display_name:
                        self.user_id_to_name_cache[uid] = display_name

                    # users.list "includes both invited users and deleted/deactivated users"
                    # (https://docs.slack.dev/reference/methods/users.list/). Neither can use Slack, so neither is
                    # linked, and one linked before is withdrawn below: linked, one sharing an active member's
                    # address reads as that address changing hands. Reactivated or signed in, the member is linked
                    # when it is listed again. Checked before the email, which such a member may no longer show.
                    if m.get("deleted") or m.get("is_invited_user"):
                        if uid:
                            unusable.add(uid)
                        if not is_bot and uid != SLACKBOT_USER_ID:
                            # Still a listed account: the listing names members whatever their state.
                            listing.add_row(email or None, uid)
                        continue

                    if not email and not is_bot:
                        self.logger.debug(f"Skipping {m.get('name')}: no email")
                        skipped += 1
                        if uid != SLACKBOT_USER_ID:
                            # A person whose email Slack did not show may be the authenticator.
                            listing.add_row(None, uid)
                        continue

                    if is_bot:
                        bots_cached += 1
                        continue

                    # Guest accounts are listed members too, though they get no workspace grants.
                    listing.add_row(email, uid)
                    app_user = self._to_app_user(m)
                    if not app_user:
                        listing.row_failed(f"member {uid} could not be read")
                    if app_user:
                        batch.append(app_user)
                        self.user_id_to_email_cache[m["id"]] = email
                        is_guest = m.get("is_restricted", False) or m.get("is_ultra_restricted", False)
                        if is_guest:
                            self._guest_user_ids.add(m["id"])
                        else:
                            self._non_guest_app_users.append(app_user)

                if batch:
                    await self.data_entities_processor.on_new_app_users(batch)
                    synced += len(batch)

                cursor = resp.data.get("response_metadata", {}).get("next_cursor", "")
                if not cursor:
                    listing.finish()
                    break
        finally:
            # Also when linking raised part-way: the members a read page reported unusable are withdrawn all the same.
            # A short list still withdraws the members its pages reported deactivated or invited: that is stated, not
            # inferred from absence, and the role rewrite that would also leave them out is skipped on a short list.
            if unusable:
                # A failed withdrawal must not stop the role rewrite after it, which already leaves these members out.
                try:
                    gone = [
                        u for u in await self.data_entities_processor.get_app_user_links(self.connector_id)
                        if u.source_user_id in unusable
                    ]
                    if gone:
                        await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Withdrawing deactivated or invited members failed; tried again next sync: {e}")

        # After all pages, build the internal-ID cache for fast mention resolution
        await self._build_user_id_caches(unusable)

        self.logger.info(
            f"✅ Users — synced: {synced}, skipped: {skipped}, "
            f"bots_cached (no AppUser): {bots_cached}"
        )

    def _to_app_user(self, m: dict[str, Any]) -> Optional[AppUser]:
        uid    = m.get("id")
        profile = m.get("profile", {})
        email  = (profile.get("email") or "").strip()
        updated_at = m.get("updated", get_epoch_timestamp_in_ms())
        if not uid or not email:
            return None

        name = (
            profile.get("real_name")
            or profile.get("display_name")
            or m.get("name")
            or email
        )
        try:
            return AppUser(
                app_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                source_user_id=uid,
                org_id=self.data_entities_processor.org_id,
                email=email,
                full_name=name,
                is_active=not m.get("deleted", False),
                # Multi- and single-channel guests reach only the channels they are
                # in, so they must not get the org-wide grants org members get.
                is_guest=bool(m.get("is_restricted") or m.get("is_ultra_restricted")),
                created_at=updated_at,
                updated_at=updated_at,
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_to_app_user failed for {uid}: {exc}")
            return None

    async def _build_user_id_caches(self, unusable: set[str] = frozenset()) -> None:
        """
        Query the DB for all synced AppUsers and build user_id_to_internal_id_cache.

        Called once after all user pages are processed.  This is a single DB
        call — cheap compared to per-message lookups during mention resolution.
        """
        try:
            all_users = await self.data_entities_processor.get_all_app_users(
                connector_id=self.connector_id
            )
            self.user_id_to_internal_id_cache.clear()
            self._source_id_to_app_user.clear()
            for u in all_users:
                if u.source_user_id and u.id:
                    self.user_id_to_internal_id_cache[u.source_user_id] = u.id
                    # ``unusable``: listed deactivated or invited this run, so no grant or group membership goes to
                    # its stored row. Mentions still resolve through the internal-id cache.
                    if u.source_user_id not in unusable:
                        self._source_id_to_app_user[u.source_user_id] = u
                    if (u.source_user_id not in self.user_id_to_email_cache and u.source_user_id not in unusable
                            and u.email and u.is_active is not False):
                        self.user_id_to_email_cache[u.source_user_id] = u.email
                    # Populate name cache if not already set
                    if u.source_user_id not in self.user_id_to_name_cache and u.full_name:
                        self.user_id_to_name_cache[u.source_user_id] = u.full_name
            self.logger.debug(
                f"user_id_to_internal_id_cache warmed: {len(self.user_id_to_internal_id_cache)} entries"
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_build_user_id_caches failed: {exc}")

    # =========================================================================
    # 2b. Workspace roles (AppRole)
    # =========================================================================

    # =========================================================================
    # 3.  Phase 2 — User group sync
    # =========================================================================

    # =========================================================================
    # 4.  Phase 3 — Channel sync → RecordGroups + HAS_PERMISSION edges
    # =========================================================================

    async def _sync_channels(self) -> list[RecordGroup]:
        """
        Sync every channel type → RecordGroup.
        Builds HAS_PERMISSION edges based on channel accessibility:

        Public channel  → workspace_member AppRole gets READ permission
        Private channel → members from conversations.members get READ permission
        IM (DM)         → the other user (channel_data['user']) gets READ permission
        MPIM (group DM) → members from conversations.members get READ permission
        """
        self.logger.info("📢 Syncing channels…")

        # Apply channel_ids filter
        ch_filter = self.sync_filters.get(SyncFilterKey.CHANNEL_IDS)
        include_ids: Optional[set[str]] = None
        exclude_ids: Optional[set[str]] = None
        if ch_filter is not None:
            op = ch_filter.get_operator()
            if op == FilterOperator.IN:
                include_ids = set(ch_filter.get_value() or [])
            elif op == FilterOperator.NOT_IN:
                exclude_ids = set(ch_filter.get_value() or [])

        # Apply channel_types filter (DMs not supported — only public, private channels).
        # NOT_IN is inverted to IN against the fixed 2-type universe.
        # Empty value = no explicit selection → default to all types.
        ch_types_filter = self.sync_filters.get(SyncFilterKey.CHANNEL_TYPES)
        allowed_types: set[str] | None = None
        if ch_types_filter is not None:
            raw = set(ch_types_filter.get_value() or []) - {"im", "mpim"}
            if raw:
                if ch_types_filter.get_operator() == FilterOperator.NOT_IN:
                    allowed_types = ALL_CHANNEL_API_TYPES - raw
                else:
                    allowed_types = raw
                if not allowed_types:
                    self.logger.info("channel_types filter excludes all types — nothing to sync")
                    return []
        types_param = ",".join(allowed_types) if allowed_types else "public_channel,private_channel"

        # Clear channel caches so stale entries from a previous sync (with different
        # channel filters) never bleed into Phase 5 (thread-growth / change detection)
        self.channel_groups_cache.clear()
        self.channel_id_to_name_cache.clear()
        self._archived_channel_ids.clear()

        cursor: Optional[str] = None
        record_groups: list[RecordGroup] = []
        total = 0

        while True:
            await self.rate_limiter.acquire(Tier.T2)
            ds   = await self._fresh_datasource()
            # Archived channels stay readable in Slack, and a channel dropped from the
            # list would lose its grants at the next full sync: list them, same ACL.
            resp = await ds.conversations_list(
                types=types_param,
                limit=PAGE_SIZE_CHANNELS,
                cursor=cursor,
            )

            if not resp or not resp.success:
                await self._fail_if_token_refused(resp)
                self._full_sync_read_failed = True
                self._channel_list_failed = True
                self.logger.warning(
                    f"❌ conversations.list failed: {getattr(resp, 'error', 'no response')}"
                )
                break

            data = resp.data
            channels: list[dict[str, Any]] = data.get("channels", [])
            if not channels:
                break

            # Apply channel_ids filter
            if exclude_ids:
                channels = [c for c in channels if c.get("id") not in exclude_ids]

            # Build RecordGroups synchronously, then resolve permissions in
            # parallel. Public/IM channels short-circuit locally; only private
            # and mpim channels hit Slack (one+ conversations.members call each).
            page_items: list[tuple[RecordGroup, dict[str, Any]]] = []
            for cd in channels:
                cid = cd.get("id")
                if not cid:
                    continue
                if include_ids and cid not in include_ids:
                    continue
                if (
                    getattr(self, "_users_read_failed", False)
                    and (cd.get("is_im") or cd.get("is_private") or cd.get("is_mpim"))
                ):
                    # Its permission list is built from the user caches, which
                    # this sync could not fill: members would be dropped, a DM
                    # left with nobody. Leave it as it is until a sync reads the
                    # users in full; the sync is already marked incomplete.
                    self.logger.warning(
                        f"User list was not read in full; channel {cd.get('name') or cid} left as it is"
                    )
                    continue
                try:
                    rg = self._to_channel_record_group(cd)
                    if not rg:
                        # It logs and answers None when it cannot build the group:
                        # the channel goes unwritten, so it must not be unlinked.
                        self._full_sync_read_failed = True
                        continue
                    if rg.name:
                        self.channel_id_to_name_cache[cid] = rg.name
                    if cd.get("is_archived"):
                        self._archived_channel_ids.add(cid)
                    page_items.append((rg, cd))
                except Exception as exc:
                    self._full_sync_read_failed = True
                    log_skipped_part(
                        self.logger, exc, f"❌ Failed to build RecordGroup for {cd.get('name')}: {exc}"
                    )

            perm_sem = asyncio.Semaphore(MAX_CONCURRENT_CHANNEL_MEMBERS)

            async def _resolve_perms(cd: dict[str, Any]) -> list[Permission] | None:
                async with perm_sem:
                    return await self._channel_permissions(cd)

            perms_results = await asyncio.gather(
                *(_resolve_perms(cd) for _, cd in page_items),
                return_exceptions=True,
            )

            batch: list[tuple[RecordGroup, list[Permission] | None]] = []
            for (rg, cd), perms in zip(page_items, perms_results):
                if isinstance(perms, Exception):
                    # Written with no permissions, the channel would lose every
                    # member: on_new_record_groups replaces an existing group's
                    # grants. Leave it as it is until a sync can read its members,
                    # and skip its messages this time; their checkpoint stays put.
                    self._full_sync_read_failed = True
                    self.logger.warning(
                        f"❌ Permission resolution failed for "
                        f"{cd.get('name')}: {perms}; channel left unchanged"
                    )
                    continue
                # None: the grants are unknown, so the processor keeps the stored ones.
                if perms is None and rg.external_group_id:
                    self._members_unread_channel_ids.add(rg.external_group_id)
                batch.append((rg, perms))
                record_groups.append(rg)
                total += 1

            if batch:
                await self.data_entities_processor.on_new_record_groups(batch)
                for rg_item, _ in batch:
                    ext_id = rg_item.external_group_id
                    if ext_id and rg_item.id:
                        self.channel_groups_cache[ext_id] = rg_item.id
                self.logger.debug(f"Synced batch of {len(batch)} channels")

            cursor = data.get("response_metadata", {}).get("next_cursor", "")
            if not cursor:
                break

        self.logger.info(f"✅ Channels — {total} synced")
        return record_groups

    # ── Permission helpers ─────────────────────────────────────────────────────

    async def _register_authenticated_identity(self) -> None:
        """Link the user who authenticated this connector to the Slack account the token
        belongs to, as the other connectors do. A bot token names a bot, which has no
        account to link: any link left from an earlier user token is removed, and
        _authenticator_grant() gives them the channels instead."""
        # First: a read below that fails must not keep a link this sync's listing rules out.
        await self.drop_authenticator_link_if_listed(getattr(self, "_user_listing", None))
        try:
            ds = await self._fresh_datasource()
            resp = await ds.auth_test()
        except Exception as exc:
            self.logger.debug(f"Could not read who the Slack token belongs to: {exc}")
            return
        data = resp.data if resp and resp.success and isinstance(resp.data, dict) else {}
        if data.get("bot_id"):
            try:
                await self.data_entities_processor.unlink_authenticator(self.connector_id)
            except Exception as exc:
                self.logger.warning(f"Could not remove the user-token link of connector {self.connector_id}: {exc}")
            return
        user_id = data.get("user_id")
        email = self.user_id_to_email_cache.get(user_id) if user_id else None
        if user_id and not email:
            # Not in this sync's user list (a page may have failed): read the token's own account. users.info
            # needs the users:read.email scope for the email, as users.list does ("The `users:read.email` OAuth
            # scope is now required to access the `email` field", https://docs.slack.dev/reference/methods/users.info).
            # A read that fails tells nothing, so the link is left as it is.
            try:
                await self.rate_limiter.acquire(Tier.T4)
                info = await (await self._fresh_datasource()).users_info(user=user_id)
            except Exception as exc:
                self.logger.debug(f"users.info({user_id}) failed: {exc}")
                info = None
            if not info or not info.success:
                user_id = None
            else:
                account = (info.data or {}).get("user") or {}
                email = None if account.get("deleted") else ((account.get("profile") or {}).get("email") or "").strip() or None
        await self.register_authenticated_source_user(
            email, user_id, listing=getattr(self, "_user_listing", None),
        )

    async def _authenticator_grant(self) -> Permission | None:
        """READ for the user who authenticated this connector, on every channel the token
        reads. They hold the token, so Slack already shows them whatever it fetches; a bot
        token has no Slack account to link them to, so this grant is how they reach it.

        Not for an authenticator the user list shows, or showed on an earlier sync
        (``authenticator_gets_token_view``): a member sees their own channels through their
        membership, not the token's view."""
        email = await self.authenticator_email()
        if not email:
            self.logger.warning(
                f"Connector {self.connector_id}: the user who authenticated it could not be "
                f"read; they will only see the channels their own email is a member of"
            )
            return None
        if not await self.authenticator_gets_token_view(getattr(self, "_user_listing", None)):
            return None
        # shortcut: this grant is for the PipesHub user holding the token, not a Slack account (a bot token has none),
        # so it names no Slack id; after the authenticator's address passes to another Slack account, the address check
        # refuses it. Upgrade by exempting the authenticator's own grant from that check.
        return Permission(email=email, entity_type=EntityType.USER, type=PermissionType.READ)

    def _with_authenticator(self, perms: list[Permission]) -> list[Permission]:
        """The channel's grants plus the authenticator's, unless they are already a member."""
        grant = getattr(self, "_authenticator_permission", None)
        if not grant:
            return perms
        email = (grant.email or "").lower()
        if any(
            p.entity_type == EntityType.USER and (p.email or "").lower() == email for p in perms
        ):
            return perms
        return [*perms, grant]

    async def _sync_authenticator_membership(self) -> None:
        """Let the authenticator reach the channels _with_authenticator() granted them.

        A connector's records open only to members of its app, and the user sync makes
        only Slack members members. An authenticator outside the workspace holds the
        grants alone, so they get the membership an external collaborator gets, which
        never touches a member's own. A former authenticator's goes once a sync has
        taken their last grant. Non-fatal: the next sync tries both again."""
        grant = self._authenticator_permission
        if grant and grant.email:
            try:
                await self.data_entities_processor.on_external_app_users([grant.email], self.connector_id)
            except Exception as exc:
                self.logger.warning(
                    f"Connector {self.connector_id}: could not make the authenticator a member: {exc}"
                )
        try:
            await self.data_entities_processor.reap_external_app_users(self.connector_id)
        except Exception as exc:
            self.logger.warning(
                f"Connector {self.connector_id}: could not remove a former authenticator's membership: {exc}"
            )

    def _to_channel_record_group(
        self, cd: dict[str, Any]
    ) -> Optional[RecordGroup]:
        cid = cd.get("id")
        if not cid:
            return None

        name = cd.get("name", "")

        if cd.get("is_im"):
            uid   = cd.get("user", "")
            if uid == "USLACKBOT":
                display = "Slackbot"
            else:
                display = (
                    self.user_id_to_name_cache.get(uid)
                    or self.user_id_to_email_cache.get(uid)
                    or uid
                    or cid
                )
            name  = f"DM: {display}"
        elif cd.get("is_mpim"):
            name = name or f"Group DM: {cid}"

        web_url = (
            f"https://{self.workspace_domain}.slack.com/archives/{cid}"
            if self.workspace_domain else None
        )
        src_ts = _numeric_epoch_to_ms(cd.get("created"))
        upd_ts = _numeric_epoch_to_ms(cd.get("updated"))
        current_ts = get_epoch_timestamp_in_ms()

        try:
            return RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=name or f"Channel {cid}",
                short_name=name or cid,
                description=(
                    cd.get("topic", {}).get("value", "")
                    if not cd.get("is_im") else ""
                ),
                external_group_id=cid,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                group_type=RecordGroupType.SLACK_CHANNEL,
                # Slack has no per-message ACL, so channel membership is the
                # whole permission story and search can trust the group.
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                web_url=web_url,
                created_at=current_ts,
                updated_at=current_ts,
                source_created_at=src_ts,
                source_updated_at=upd_ts,
                # A channel is not open to everyone with the workspace app, so it
                # must not inherit from the App: membership is the grant.
                inherit_permissions=False,
                hide_children=True,
                channel_type=channel_fields.channel_type(cd),
                channel_sharing=channel_fields.channel_sharing(cd),
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_to_channel_record_group({cid}): {exc}")
            return None

    # =========================================================================
    # 5.  Phase 4 — Messages (per-RecordGroup / per-channel sync point)
    # =========================================================================

    async def sync_channel_messages(self, channel_id: str) -> None:
        """
        Incremental message sync for one channel.

        Checkpoint key:  generate_record_sync_point_key(MESSAGE, "slack_messages", channel_id)
        Checkpoint value: {"last_sync_time": "<slack ts of newest message>"}

        The checkpoint is written ONLY after ALL pages succeed, guaranteeing
        at-least-once delivery even if the process crashes mid-channel.
        """
        self.logger.debug(f"📨 Syncing messages — channel: {channel_id}")
        if channel_id in self._members_unread_channel_ids:
            # Written now, its new messages would open to the stored grants, which
            # may still hold someone removed from the channel. Read them once the
            # members can be read; a full sync keeps what is stored.
            self.logger.info(
                f"Channel {channel_id}: members not read, so its new messages wait "
                f"for a sync that can read them"
            )
            self._kept_channel_ids.add(channel_id)
            return

        # Per-channel (per-RecordGroup) sync point
        sync_key      = generate_record_sync_point_key(
            RecordType.MESSAGE.value, "slack_messages", channel_id
        )
        last_data     = await self.messages_sync_point.read_sync_point(sync_key)
        last_ts: Optional[str] = last_data.get("last_sync_time") if last_data else None
        if last_ts:
            # Not every conversation is read from its start: app-only records skipped before stay unread.
            self._read_from_sync_point = True
        self.logger.debug(
            f"[MsgSync] sync_point read: key={sync_key!r}, "
            f"last_data={last_data!r}, last_ts_from_checkpoint={last_ts!r}"
        )

        # On first sync (no checkpoint), apply the sync_window filter
        if not last_ts:
            last_ts = self._compute_sync_window_oldest()
            self.logger.debug(f"[MsgSync] no checkpoint, sync-window oldest = {last_ts!r}")

        self.logger.debug(
            f"  {'Incremental from ts=' + last_ts if last_ts else 'Full sync (no window limit)'}"
        )

        ctx = ProcessingContext(
            channel_id=channel_id,
            channel_groups_map=await self._channel_group_map([channel_id]),
            user_id_to_email=dict(self.user_id_to_email_cache),   # snapshot
            user_id_to_name=dict(self.user_id_to_name_cache),     # snapshot
            channel_id_to_name=dict(self.channel_id_to_name_cache), # snapshot
            rate_limiter=self.rate_limiter,
        )

        msg_enabled  = self.indexing_filters.is_enabled(IndexingFilterKey.MESSAGES)
        file_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.FILES)
        link_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.LINKS)

        cursor:     Optional[str] = None
        newest_ts:  Optional[str] = None   # newest across ALL pages (Slack newest-first)
        oldest_read: Optional[str] = None
        total_msgs = 0
        all_deferred_threads: list[DeferredThread] = []
        # Set when a page fails for a reason that is not a permanent skip
        # (rate limit, server error, no response). Older pages were never
        # fetched, so the checkpoint must not move past them.
        history_error: Optional[str] = None
        # Messages read in this sync that no saved record holds: a stored record spanning one is kept.
        unsaved: set[str] = set()
        join_attempted = False

        while True:
            await self.rate_limiter.acquire(Tier.T3)
            ds   = await self._fresh_datasource()
            resp = await ds.conversations_history(
                channel=channel_id,
                oldest=last_ts,          # exclusive lower bound → only new messages
                limit=PAGE_SIZE_MESSAGES,
                cursor=cursor,
            )

            if not resp or not resp.success:
                error = getattr(resp, "error", "no response")
                if error == "not_in_channel" and channel_id in self._archived_channel_ids:
                    # Slack does not let anyone join an archived channel.
                    self.logger.warning(f"Channel {channel_id} is archived and the bot is not in it, skipping.")
                    self._unreadable_archived_channels.append(
                        self.channel_id_to_name_cache.get(channel_id, channel_id)
                    )
                    self._kept_channel_ids.add(channel_id)
                    break
                if error == "not_in_channel" and not join_attempted:
                    # Bot is not a member — try joining (works for public channels)
                    self.logger.debug(
                        f"Bot not in channel {channel_id}, attempting to join…"
                    )
                    join_ds = await self._fresh_datasource()
                    join_resp = await join_ds.conversations_join(channel=channel_id)
                    if join_resp and join_resp.success:
                        self.logger.debug(
                            f"✅ Joined channel {channel_id}, retrying sync…"
                        )
                        join_attempted = True
                        continue
                    else:
                        join_err = getattr(join_resp, "error", "unknown")
                        self.logger.warning(
                            f"Could not join channel {channel_id} ({join_err}), skipping."
                        )
                        self._unreadable_channels.append(
                            self.channel_id_to_name_cache.get(channel_id, channel_id)
                        )
                        self._kept_channel_ids.add(channel_id)
                        break
                elif error == "channel_not_found":
                    self.logger.warning(
                        f"Skipping channel {channel_id}: {error}"
                    )
                    self._kept_channel_ids.add(channel_id)
                    break
                elif error == "not_in_channel":
                    # Already attempted join but still failing
                    self.logger.warning(
                        f"Skipping channel {channel_id}: still not_in_channel after join attempt"
                    )
                    self._unreadable_channels.append(
                        self.channel_id_to_name_cache.get(channel_id, channel_id)
                    )
                    self._kept_channel_ids.add(channel_id)
                    break
                elif error in SLACK_AUTH_ERRORS:
                    await self._fail_if_token_refused(resp)
                else:
                    self.logger.warning(
                        f"❌ conversations.history({channel_id}) failed: {error}"
                    )
                    history_error = error
                    break

            msgs: list[dict[str, Any]] = resp.data.get("messages", [])
            # Slack hides history past a plan limit: app-only messages there are not read back by this run.
            self._history_limited = self._history_limited or bool(resp.data.get("is_limited"))
            if not msgs:
                break

            # Slack returns newest-first; first message of the first page is the global newest
            if newest_ts is None:
                newest_ts = msgs[0].get("ts")
            oldest_read = msgs[-1].get("ts") or oldest_read

            records, deferred_threads = await self._process_message_batch(msgs, ctx)

            # Apply indexing filters
            for rec, _ in records:
                if rec.record_type == RecordType.MESSAGE and not msg_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                elif rec.record_type == RecordType.FILE and not file_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                elif rec.record_type == RecordType.LINK and not link_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            await self._enrich_link_records_linked_id(records)
            await self._save_and_delete_regrouped(
                records, live_messages(msgs), lambda ts: channel_record_ids(channel_id, ts), channel_id,
                unsaved=unsaved,
            )
            if records:
                total_msgs += sum(
                    1 for r, _ in records if r.record_type == RecordType.MESSAGE
                )

            all_deferred_threads.extend(deferred_threads)

            cursor = resp.data.get("response_metadata", {}).get("next_cursor", "")
            if not cursor:
                break

        await self._finish_channel_messages(
            channel_id, sync_key, all_deferred_threads,
            newest_ts=newest_ts, oldest_read=oldest_read,
            history_error=history_error, total_msgs=total_msgs,
        )

    # ── Message batch processing ───────────────────────────────────────────────

    async def _process_message_batch(
        self,
        msgs: list[dict[str, Any]],
        ctx: ProcessingContext,
    ) -> tuple[list[tuple[Record, list[Permission]]], list[DeferredThread]]:
        await self._warm_user_cache_for_messages(msgs, ctx)
        out: list[tuple[Record, list[Permission]]] = []
        deferred_threads: list[DeferredThread] = []
        # A deleted parent with replies is no channel message, but its thread is still read.
        deferred_threads.extend(
            DeferredThread(msg=m, ctx=ctx, rg_id=ctx.channel_groups_map.get(ctx.channel_id))
            for m in msgs
            if is_tombstone(m) and m.get("reply_count", 0) > 0 and m.get("thread_ts") == m.get("ts")
        )
        for burst in self._detect_bursts(live_messages(msgs)):
            if burst.message_count > 1:
                recs, threads = await self._process_burst(burst, ctx)
                out.extend(recs)
                deferred_threads.extend(threads)
            else:
                recs, threads = await self._process_single(burst.messages[0], ctx)
                out.extend(recs)
                deferred_threads.extend(threads)
        return out, deferred_threads

    # =========================================================================
    # 5b.  Block-building helpers
    # =========================================================================

    @staticmethod
    def _format_reactions_line(reactions: list[dict[str, Any]]) -> str | None:
        """Format Slack message reactions for inclusion in block text."""
        if not reactions:
            return None
        parts = [
            f":{r.get('name', '?')}: ({r.get('count', 1)})"
            for r in reactions[:20]
        ]
        return f"Reactions: {', '.join(parts)}"

    def _format_mentioned_users_line(
        self,
        raw_text: str,
        ctx: ProcessingContext,
    ) -> str | None:
        """Format <@U…> mentions with resolved id/email for block text (indexing/retrieval)."""
        mentioned_ids = list(dict.fromkeys(self._extract_user_mentions(raw_text or "")))
        if not mentioned_ids:
            return None
        parts: list[str] = []
        for uid in mentioned_ids:
            name = (
                ctx.user_id_to_name.get(uid)
                or ctx.user_id_to_email.get(uid)
                or uid
            )
            segment = f"{name} (ID: {uid}"
            email = (ctx.user_id_to_email.get(uid) or "").strip()
            if email:
                segment += f", Email: {email}"
            segment += ")"
            parts.append(segment)
        return f"Mentioned Users: {'; '.join(parts)}"

    def _build_message_block(
        self,
        msg: dict[str, Any],
        block_index: int,
        parent_bg_index: int,
        ctx: ProcessingContext,
        children_records: Optional[list[ChildRecord]] = None,
    ) -> Block:
        """Build a single TEXT Block from a Slack message dict.

        The block ``data`` field is prefixed with the author's display name
        so that each message within a multi-user burst is attributable.
        """
        ts   = msg.get("ts", "")
        text = self._replace_mentions_in_text(
            msg.get("text", ""),
            ctx.user_id_to_name,
            ctx.channel_id_to_name,
        )

        # Prefix the message content with the author name. For bot/app
        # messages without a `user` field (e.g. incoming webhooks) fall back
        # to bot_profile.name / username so the burst block still attributes
        # the line to a sender.
        user_id = msg.get("user", "")
        author_name = (
            ctx.user_id_to_name.get(user_id)
            or ctx.user_id_to_email.get(user_id)
            or self._bot_display_name(msg)
            or user_id
        )
        author_email = (ctx.user_id_to_email.get(user_id) or "").strip() or None
        if author_name and text:
            block_data = f"**{author_name}**: {text}"
        elif author_name:
            block_data = f"**{author_name}**:"
        else:
            block_data = text or ""

        author_meta: list[str] = []
        if user_id:
            author_meta.append(f"Author ID: {user_id}")
        if author_email:
            author_meta.append(f"Author Email: {author_email}")
        if author_meta:
            block_data = f"{block_data}\n\n{', '.join(author_meta)}"

        mentioned_line = self._format_mentioned_users_line(msg.get("text", ""), ctx)
        if mentioned_line:
            block_data = f"{block_data}\n\n{mentioned_line}"

        src_ts_ms = int(float(ts) * 1000) if ts else None
        is_edited = "edited" in msg
        upd_ts_ms = src_ts_ms
        if is_edited:
            raw_ets = msg.get("edited", {}).get("ts")
            if raw_ets:
                upd_ts_ms = int(float(raw_ets) * 1000)

        from datetime import timezone as _tz
        src_dt = (
            datetime.fromtimestamp(src_ts_ms / 1000, tz=_tz.utc)
            if src_ts_ms else None
        )
        upd_dt = (
            datetime.fromtimestamp(upd_ts_ms / 1000, tz=_tz.utc)
            if upd_ts_ms else None
        )

        try:
            weburl_str = self._message_url(ctx.channel_id, ts)
        except Exception:
            weburl_str = None

        # Append attachment and link metadata to block data so they are stored in blob
        # and included in indexing/retrieval (vectorstore uses block.data only).
        if children_records:
            att_parts = [
                f"{cr.child_name or 'attachment'} (record_id: {cr.child_id})"
                for cr in children_records
            ]
            block_data = f"{block_data}\n\nAttachments: {', '.join(att_parts)}"
        urls = self._extract_urls(msg.get("text", ""))
        if urls:
            block_data = f"{block_data}\n\nLinks: {', '.join(urls)}"
        reaction_line = self._format_reactions_line(msg.get("reactions") or [])
        if reaction_line:
            block_data = f"{block_data}\n\n{reaction_line}"
        reply_count = msg.get("reply_count")
        if isinstance(reply_count, int) and reply_count > 0:
            block_data = f"{block_data}\n\nReply Count: {reply_count}"

        return Block(
            index=block_index,
            parent_index=parent_bg_index,
            type=BlockType.TEXT,
            sub_type=BlockSubType.MESSAGE,
            format=DataFormat.MARKDOWN,
            data=block_data,
            source_id=ts,
            source_name=author_name or None,
            source_creation_date=src_dt,
            source_update_date=upd_dt,
            weburl=weburl_str,
            children_records=children_records,
        )

    def _build_burst_block_containers(
        self,
        messages: list[dict[str, Any]],
        burst_id: str,
        ctx: ProcessingContext,
        file_child_records: Optional[dict[str, list[ChildRecord]]] = None,
        thread_ts: Optional[str] = None,
    ) -> BlocksContainer:
        """
        Build a BlocksContainer for a burst record.

        Structure:
          block_groups[0]: CONVERSATION / BURST  (covers all blocks via IndexRange)
          blocks[i]:       one TEXT block per message

        ``thread_ts`` should be set when the burst lives inside a thread, so the
        BlockGroup ``weburl`` opens the thread side-panel on the first reply.
        """
        first_ts = messages[0].get("ts", "") if messages else ""
        try:
            first_url = self._message_url(ctx.channel_id, first_ts, thread_ts=thread_ts)
        except Exception:
            first_url = None

        blocks: list[Block] = []
        for i, msg in enumerate(messages):
            ts = msg.get("ts", "")
            cr = (file_child_records or {}).get(ts)
            block = self._build_message_block(msg, i, 0, ctx, children_records=cr)
            blocks.append(block)

        n = len(blocks)
        bg = BlockGroup(
            index=0,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.BURST,
            source_group_id=burst_id,
            weburl=first_url,
            children=BlockGroupChildren(
                block_ranges=[IndexRange(start=0, end=n - 1)] if n > 0 else []
            ),
        )

        return BlocksContainer(block_groups=[bg], blocks=blocks)

    def _build_single_block_containers(
        self,
        msg: dict[str, Any],
        ctx: ProcessingContext,
        children_records: Optional[list[ChildRecord]] = None,
    ) -> BlocksContainer:
        """
        Build a BlocksContainer for a single message record.

        Structure:
          block_groups[0]: CONVERSATION / SINGLE_MESSAGE
          blocks[0]:       one TEXT block
        """
        ts = msg.get("ts", "")
        try:
            url = self._message_url(ctx.channel_id, ts)
        except Exception:
            url = None

        block = self._build_message_block(msg, 0, 0, ctx, children_records=children_records)

        bg = BlockGroup(
            index=0,
            type=GroupType.CONVERSATION,
            sub_type=GroupSubType.SINGLE_MESSAGE,
            source_group_id=ts,
            weburl=url,
            children=BlockGroupChildren(
                block_ranges=[IndexRange(start=0, end=0)]
            ),
        )
        return BlocksContainer(block_groups=[bg], blocks=[block])


    # =========================================================================
    # 5c.  Thread record-group / record builder
    # =========================================================================

    def _create_thread_record_group(
        self,
        parent_msg: dict[str, Any],
        ctx: ProcessingContext,
        parent_rg_id: Optional[str],
    ) -> Optional[RecordGroup]:
        """Create a SLACK_THREAD RecordGroup for a thread-parent message."""
        thread_ts = parent_msg.get("ts", "")
        if not thread_ts:
            self.logger.warning(
                f"[ThreadRG] Skipping — parent_msg has no ts, channel={ctx.channel_id}"
            )
            return None

        channel_name = ctx.channel_id_to_name.get(ctx.channel_id, ctx.channel_id)
        name = f"{channel_name}_{self._slack_ts_to_utc_label(thread_ts)}"

        try:
            url = self._message_url(ctx.channel_id, thread_ts)
        except Exception:
            url = None

        src_ts_ms = int(float(thread_ts) * 1000)
        now = get_epoch_timestamp_in_ms()
        ext_group_id = f"thread_{ctx.channel_id}_{thread_ts}"

        try:
            rg = RecordGroup(
                org_id=self.data_entities_processor.org_id,
                name=name,
                external_group_id=ext_group_id,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                group_type=RecordGroupType.SLACK_THREAD,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                web_url=url,
                created_at=now,
                updated_at=now,
                source_created_at=src_ts_ms,
                source_updated_at=src_ts_ms,
                parent_external_group_id=ctx.channel_id,
                inherit_permissions=True,
            )
            self.logger.debug(
                f"[ThreadRG] Built SLACK_THREAD RecordGroup: "
                f"ext_id={ext_group_id}, parent_ext_id={ctx.channel_id}, "
                f"name={name[:60]}, auto_id={rg.id}"
            )
            return rg
        except Exception as exc:
            log_skipped_part(
                self.logger, exc, f"[ThreadRG] Failed to build RecordGroup for thread_ts={thread_ts}, "
                f"channel={ctx.channel_id}: {exc}",
            )
            return None

    async def _build_thread_burst_record(
        self,
        burst: ConversationalBurst,
        thread_ts: str,
        thread_rg_id: str,
        ctx: ProcessingContext,
        file_child_records: Optional[dict[str, list[ChildRecord]]] = None,
    ) -> Optional[MessageRecord]:
        """
        Build a thread-burst MessageRecord from a 5-min burst window of thread
        messages.  These records are indexed (blob storage + vectorization).
        """
        if not burst.messages:
            return None

        first_ts = burst.messages[0].get("ts", "")
        last_ts  = burst.messages[-1].get("ts", "")
        if not first_ts:
            return None

        mentioned_user_ids:  set[str] = set()
        mentioned_group_ids: set[str] = set()
        for msg in burst.messages:
            t = msg.get("text", "")
            mentioned_user_ids.update(self._extract_user_mentions(t))
            mentioned_group_ids.update(self._extract_channel_mentions(t))

        src_ts_ms  = int(float(first_ts) * 1000)
        last_ts_ms = int(float(last_ts) * 1000) if last_ts else src_ts_ms

        burst_id = thread_burst_id(ctx.channel_id, thread_ts, first_ts)

        bc = self._build_burst_block_containers(
            burst.messages, burst_id, ctx,
            file_child_records=file_child_records,
            thread_ts=thread_ts,
        )

        aggregated_text = self._replace_mentions_in_text(
            burst.aggregated_text, ctx.user_id_to_name, ctx.channel_id_to_name
        )

        try:
            url = self._message_url(ctx.channel_id, first_ts, thread_ts=thread_ts)
        except Exception:
            url = None

        burst_authors = list(dict.fromkeys(
            m.get("user", "") for m in burst.messages if m.get("user")
        ))

        channel_name = ctx.channel_id_to_name.get(ctx.channel_id, ctx.channel_id)
        try:
            return MessageRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=f"{channel_name}_{self._slack_ts_to_utc_label(first_ts)}",
                record_type=RecordType.MESSAGE,
                external_record_id=burst_id,
                external_record_group_id=f"thread_{ctx.channel_id}_{thread_ts}",
                record_group_id=thread_rg_id,
                root_record_group_id=self._root_rg_id(ctx),
                version=0,
                external_revision_id=self._content_revision(burst.messages),
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=url,
                source_created_at=src_ts_ms,
                source_updated_at=last_ts_ms,
                content=aggregated_text,
                thread_id=thread_ts,
                # The thread's first burst holds its parent message.
                has_replies=any(
                    m.get("ts") == thread_ts and m.get("reply_count", 0) > 0
                    for m in burst.messages
                ),
                is_reply=True,
                in_thread=True,
                mentioned_user_ids=list(mentioned_user_ids),
                mentioned_group_ids=list(mentioned_group_ids),
                start_ts=first_ts,
                end_ts=last_ts,
                inherit_permissions=True,
                preview_renderable=False,
                block_containers=bc,
                involved_user_source_ids=burst_authors,
                authors=message_authors(burst.messages, ctx.user_id_to_email, ctx.user_id_to_name),
                **message_flags(burst.messages),
                **message_app_fields(burst.messages),
                related_external_records=self._related_for_messages(burst.messages),
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_build_thread_burst_record({burst_id}): {exc}")
            return None

    # =========================================================================
    # 5d.  Shared thread processing
    # =========================================================================

    async def _process_thread(
        self,
        parent_msg: dict[str, Any],
        ctx: ProcessingContext,
        rg_id: Optional[str],
    ) -> Optional[bool]:
        """
        Full thread processing for a thread-parent message.

        Returns True when every reply was read, False when the replies could
        only be partly fetched (the read is incomplete), and None when Slack
        refused them and the stored records were kept instead. Only True lets
        the caller write the thread's sync point.

        Creates:
          1. SLACK_THREAD RecordGroup
          2. Thread-burst/single MessageRecords (5-min windows, indexed)
          3. FileRecords attached to burst records
          4. MENTIONED_IN / INVOLVED_IN edges for burst records
        """
        ts = parent_msg.get("ts", "")
        reply_count = parent_msg.get("reply_count", 0)
        self.logger.debug(
            f"[ThreadProcess] Starting full thread processing: "
            f"ts={ts}, channel={ctx.channel_id}, reply_count={reply_count}, "
            f"channel_rg_id={rg_id}"
        )

        thread_rg = self._create_thread_record_group(parent_msg, ctx, rg_id)
        if not thread_rg:
            self.logger.warning(
                f"[ThreadProcess] Could not build thread RecordGroup for ts={ts} "
                f"in {ctx.channel_id} — skipping thread"
            )
            return True

        try:
            await self.data_entities_processor.on_new_record_groups([(thread_rg, [])])
        except Exception as exc:
            self.logger.debug(
                f"[ThreadProcess] on_new_record_groups FAILED for thread ts={ts}, "
                f"channel={ctx.channel_id}, ext_id={thread_rg.external_group_id}: {exc}",
                exc_info=True,
            )
            raise

        thread_rg_id = thread_rg.id or ""
        self.logger.debug(
            f"[ThreadProcess] Thread RecordGroup persisted: "
            f"id={thread_rg_id}, ext_id={thread_rg.external_group_id}, "
            f"group_type={thread_rg.group_type}"
        )

        replies, replies_complete = await self._fetch_thread_replies_raw(
            ctx.channel_id, ts, ctx
        )
        if replies_complete is None or (replies_complete and not replies and reply_count > 0):
            # Slack refused the replies: a parent-only burst would get a new id and
            # leave the stored thread bursts unseen, so keep those instead.
            await self._keep_unread_thread(thread_rg.external_group_id)
            return None
        # A deleted parent (a tombstone) keeps its replies, not its text.
        all_msgs = [*live_messages([parent_msg]), *replies]
        self.logger.debug(
            f"[ThreadProcess] Fetched {len(replies)} replies for thread ts={ts}"
        )

        await self._warm_user_cache_for_messages(all_msgs, ctx)

        # -- Collect file records keyed by message ts --------------------------
        thread_ext_group_id = f"thread_{ctx.channel_id}_{ts}"
        file_children_by_ts: dict[str, list[ChildRecord]] = {}
        file_recs_by_ts: dict[str, list[FileRecord]] = {}
        for msg in all_msgs:
            mts = msg.get("ts", "")
            for fd in msg.get("files", []):
                fr = await self._process_file_raw(fd, ctx)
                if fr:
                    fr.record_group_id = thread_rg_id
                    fr.root_record_group_id       = self._root_rg_id(ctx)
                    fr.external_record_group_id = thread_ext_group_id
                    fr.record_group_type = RecordGroupType.SLACK_THREAD
                    file_recs_by_ts.setdefault(mts, []).append(fr)
                    cr = ChildRecord(
                        child_type=ChildType.RECORD,
                        child_id=fr.id,
                        child_name=fr.record_name,
                    )
                    file_children_by_ts.setdefault(mts, []).append(cr)

        # -- Thread-burst MessageRecords (5-min windows, indexed) ---------------
        bursts = bursts_to_write(self._detect_bursts(all_msgs), replies_complete=replies_complete)
        burst_recs_batch: list[tuple[Record, list[Permission]]] = []
        thread_unsaved: set[str] = set()
        deletions_done = True

        for burst in bursts:
            burst_file_children: dict[str, list[ChildRecord]] = {}
            burst_file_recs: list[FileRecord] = []
            for msg in burst.messages:
                mts = msg.get("ts", "")
                if mts in file_children_by_ts:
                    burst_file_children[mts] = file_children_by_ts[mts]
                if mts in file_recs_by_ts:
                    burst_file_recs.extend(file_recs_by_ts[mts])

            burst_rec = await self._build_thread_burst_record(
                burst, ts, thread_rg_id, ctx,
                file_child_records=burst_file_children,
            )
            if not burst_rec:
                continue

            burst_recs_batch.append((burst_rec, []))

            for fr in burst_file_recs:
                fr.parent_node_id            = burst_rec.id
                fr.is_dependent_node         = True
                fr.inherit_permissions       = True
                fr.parent_external_record_id = burst_rec.external_record_id
                fr.parent_record_type        = RecordType.MESSAGE
                self.logger.debug(
                    f"[ThreadFile] File '{fr.record_name}' linked to thread burst "
                    f"parent_node_id={burst_rec.id}, rg={fr.external_record_group_id}"
                )
                burst_recs_batch.append((fr, []))

            for msg in burst.messages:
                for url_str in self._extract_urls(msg.get("text", "")):
                    lr = await self._process_link(url_str, burst_rec, ctx, msg)
                    if lr:
                        burst_recs_batch.append((lr, []))

            burst_authors = list(dict.fromkeys(
                m.get("user", "") for m in burst.messages if m.get("user")
            ))
            burst_rec.involved_user_source_ids = burst_authors
            burst_rec.authors = message_authors(burst.messages, ctx.user_id_to_email, ctx.user_id_to_name)

        if burst_recs_batch:
            thread_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.THREADS)
            file_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.FILES)
            link_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.LINKS)
            for rec, _ in burst_recs_batch:
                if rec.record_type == RecordType.MESSAGE and not thread_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                elif rec.record_type == RecordType.FILE and not file_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                elif rec.record_type == RecordType.LINK and not link_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            await self._enrich_link_records_linked_id(burst_recs_batch)
            burst_msg_count = sum(
                1 for r, _ in burst_recs_batch if getattr(r, 'record_type', None) == RecordType.MESSAGE
            )
            burst_file_count = sum(
                1 for r, _ in burst_recs_batch if getattr(r, 'record_type', None) == RecordType.FILE
            )
            self.logger.debug(
                f"[ThreadProcess] Creating {burst_msg_count} burst records and "
                f"{burst_file_count} file records for thread ts={ts}"
            )
            deletions_done = await self._save_and_delete_regrouped(
                burst_recs_batch, all_msgs, lambda mts: thread_record_ids(ctx.channel_id, ts, mts),
                thread_group_id(ctx.channel_id, ts), unsaved=thread_unsaved, delete=bool(replies_complete),
                # Deletes happen only after a complete read, so all_msgs is the whole thread.
                before_delete=lambda record: self._delete_gone_children(record, all_msgs),
            )
        else:
            thread_unsaved |= unsaved_ts(all_msgs, [])

        if replies_complete:
            try:
                deletions_done = await self._reconcile_thread_group(
                    ctx.channel_id, ts, all_msgs,
                    {
                        thread_burst_id(ctx.channel_id, ts, b.messages[0].get("ts", ""))
                        for b in bursts
                    },
                    thread_unsaved,
                ) and deletions_done
            except Exception as exc:
                deletions_done = False
                self.logger.warning(
                    f"Deleted replies of thread ts={ts} in {ctx.channel_id} not reconciled: {exc}"
                )
            if not deletions_done:
                # The thread's sync point stays as it is, so the next scan reads it again.
                replies_complete = False

        self.logger.debug(
            f"[ThreadProcess] Completed thread processing for ts={ts}, "
            f"channel={ctx.channel_id}: thread_rg_id={thread_rg_id}, "
            f"{len(burst_recs_batch)} burst/file records"
        )
        return replies_complete

    async def _process_thread_incremental(
        self,
        parent_msg: dict[str, Any],
        ctx: ProcessingContext,
        thread_rg_id: str,
        last_reply_ts: str,
    ) -> Optional[bool]:
        """
        Incremental thread processing: only fetch and process replies newer
        than ``last_reply_ts``.

        Creates thread-burst/single records for the new replies only.
        Returns False when the new replies could only be partly fetched (their
        last burst, perhaps cut short, is not written), and None when Slack
        refused them (the stored records are kept), so the caller must not
        move the thread's sync point.
        """
        thread_ts = parent_msg.get("ts", "")
        new_replies, replies_complete = await self._fetch_thread_replies_raw(
            ctx.channel_id, thread_ts, ctx, oldest=last_reply_ts,
        )
        if replies_complete is None:
            await self._keep_unread_thread(f"thread_{ctx.channel_id}_{thread_ts}")
            return None
        if not new_replies:
            return replies_complete

        self.logger.debug(
            f"  Thread {thread_ts}: {len(new_replies)} new replies "
            f"(after ts={last_reply_ts})"
        )

        await self._warm_user_cache_for_messages([parent_msg, *new_replies], ctx)

        # -- Collect file records for new replies -----------------------------
        thread_ext_group_id = f"thread_{ctx.channel_id}_{thread_ts}"
        file_children_by_ts: dict[str, list[ChildRecord]] = {}
        file_recs_by_ts: dict[str, list[FileRecord]] = {}
        for msg in new_replies:
            mts = msg.get("ts", "")
            for fd in msg.get("files", []):
                fr = await self._process_file_raw(fd, ctx)
                if fr:
                    fr.record_group_id = thread_rg_id
                    fr.root_record_group_id       = self._root_rg_id(ctx)
                    fr.external_record_group_id = thread_ext_group_id
                    fr.record_group_type = RecordGroupType.SLACK_THREAD
                    file_recs_by_ts.setdefault(mts, []).append(fr)
                    cr = ChildRecord(
                        child_type=ChildType.RECORD,
                        child_id=fr.id,
                        child_name=fr.record_name,
                    )
                    file_children_by_ts.setdefault(mts, []).append(cr)

        # -- Thread-burst MessageRecords for new replies -----------------------
        bursts = bursts_to_write(self._detect_bursts(new_replies), replies_complete=replies_complete)
        burst_recs_batch: list[tuple[Record, list[Permission]]] = []

        for burst in bursts:
            burst_file_children: dict[str, list[ChildRecord]] = {}
            burst_file_recs: list[FileRecord] = []
            for msg in burst.messages:
                mts = msg.get("ts", "")
                if mts in file_children_by_ts:
                    burst_file_children[mts] = file_children_by_ts[mts]
                if mts in file_recs_by_ts:
                    burst_file_recs.extend(file_recs_by_ts[mts])

            burst_rec = await self._build_thread_burst_record(
                burst, thread_ts, thread_rg_id, ctx,
                file_child_records=burst_file_children,
            )
            if not burst_rec:
                continue

            burst_recs_batch.append((burst_rec, []))

            for fr in burst_file_recs:
                fr.parent_node_id            = burst_rec.id
                fr.is_dependent_node         = True
                fr.inherit_permissions       = True
                fr.parent_external_record_id = burst_rec.external_record_id
                fr.parent_record_type        = RecordType.MESSAGE
                burst_recs_batch.append((fr, []))

            for msg in burst.messages:
                for url_str in self._extract_urls(msg.get("text", "")):
                    lr = await self._process_link(url_str, burst_rec, ctx, msg)
                    if lr:
                        burst_recs_batch.append((lr, []))

            burst_authors = list(dict.fromkeys(
                m.get("user", "") for m in burst.messages if m.get("user")
            ))
            burst_rec.involved_user_source_ids = burst_authors
            burst_rec.authors = message_authors(burst.messages, ctx.user_id_to_email, ctx.user_id_to_name)

        if burst_recs_batch:
            thread_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.THREADS)
            file_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.FILES)
            link_enabled = self.indexing_filters.is_enabled(IndexingFilterKey.LINKS)
            for rec, _ in burst_recs_batch:
                if rec.record_type == RecordType.MESSAGE and not thread_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                elif rec.record_type == RecordType.FILE and not file_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
                elif rec.record_type == RecordType.LINK and not link_enabled:
                    rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            await self._enrich_link_records_linked_id(burst_recs_batch)
            await self._save_and_delete_regrouped(
                burst_recs_batch, new_replies, lambda mts: thread_record_ids(ctx.channel_id, thread_ts, mts),
                thread_group_id(ctx.channel_id, thread_ts), unsaved=set(), delete=bool(replies_complete),
            )

        return replies_complete

    # =========================================================================
    # 5e.  Burst / single processing
    # =========================================================================

    async def _process_burst(
        self,
        burst: ConversationalBurst,
        ctx: ProcessingContext,
    ) -> tuple[list[tuple[Record, list[Permission]]], list[DeferredThread]]:
        """
        Multi-message burst → ONE burst MessageRecord with block_containers.
        Thread-parent messages are collected for deferred processing.
        """
        recs: list[tuple[Record, list[Permission]]] = []
        deferred_threads: list[DeferredThread] = []

        first_ts = burst.messages[0].get("ts", "")
        last_ts  = burst.messages[-1].get("ts", "")
        if not first_ts:
            return recs, deferred_threads

        # Bot-indexing filter: skip the burst entirely when EVERY message in
        # it is bot-authored. Mixed bursts (any human user present) flow
        # through normally — bots are treated as users for indexing.
        bot_messages_enabled = self.indexing_filters.is_enabled(
            IndexingFilterKey.BOT_MESSAGES
        )
        if not bot_messages_enabled and all(
            app_posted(m) for m in burst.messages
        ):
            for m in burst.messages:
                await self._note_app_skip(m)
            self.logger.debug(
                f"[BotFilter] Skipping all-bot burst in channel={ctx.channel_id} "
                f"({len(burst.messages)} msgs, first_ts={first_ts})"
            )
            return recs, deferred_threads

        # ── Aggregate burst-level metadata ────────────────────────────────────
        mentioned_user_ids:  set[str] = set()
        mentioned_group_ids: set[str] = set()
        reply_count = 0

        for msg in burst.messages:
            t = msg.get("text", "")
            mentioned_user_ids.update(self._extract_user_mentions(t))
            mentioned_group_ids.update(self._extract_channel_mentions(t))
            rc = msg.get("reply_count", 0)
            if rc > reply_count:
                reply_count = rc

        # ── Build file FileRecords first so we can attach ChildRecords ────────
        file_children_by_ts: dict[str, list[ChildRecord]] = {}
        file_recs: list[FileRecord] = []

        for msg in burst.messages:
            ts = msg.get("ts", "")
            for fd in msg.get("files", []):
                fr = await self._process_file_raw(fd, ctx)
                if fr:
                    # fr.record_group_type = RecordGroupType.SLACK_CHANNEL
                    file_recs.append(fr)
                    cr = ChildRecord(
                        child_type=ChildType.RECORD,
                        child_id=fr.id,
                        child_name=fr.record_name,
                    )
                    file_children_by_ts.setdefault(ts, []).append(cr)

        # ── Generate burst id ─────────────────────────────────────────────────
        burst_id = channel_burst_id(ctx.channel_id, first_ts)

        # ── Build block_containers ────────────────────────────────────────────
        bc = self._build_burst_block_containers(
            burst.messages, burst_id, ctx,
            file_child_records=file_children_by_ts,
        )

        # ── Aggregated display name ───────────────────────────────────────────
        aggregated_text = self._replace_mentions_in_text(
            burst.aggregated_text, ctx.user_id_to_name, ctx.channel_id_to_name
        )
        rg_id     = ctx.channel_groups_map.get(ctx.channel_id)
        src_ts_ms = int(float(first_ts) * 1000)
        last_ts_ms = int(float(last_ts) * 1000) if last_ts else src_ts_ms

        # Collect unique authors in this burst
        burst_authors = list(dict.fromkeys(
            m.get("user", "") for m in burst.messages if m.get("user")
        ))

        channel_name = ctx.channel_id_to_name.get(ctx.channel_id, ctx.channel_id)
        try:
            burst_rec = MessageRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=f"{channel_name}_{self._slack_ts_to_utc_label(first_ts)}",
                record_type=RecordType.MESSAGE,
                external_record_id=burst_id,
                external_record_group_id=ctx.channel_id,
                record_group_id=rg_id,
                root_record_group_id=self._root_rg_id(ctx),
                version=0,
                external_revision_id=self._content_revision(burst.messages),
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=self._message_url(ctx.channel_id, first_ts),
                source_created_at=src_ts_ms,
                source_updated_at=last_ts_ms,
                content=aggregated_text,
                mentioned_user_ids=list(mentioned_user_ids),
                mentioned_group_ids=list(mentioned_group_ids),
                in_thread=all(is_thread_reply(m) for m in burst.messages),
                # True when any message in the burst started a thread, as the
                # deferred-thread loop below decides it.
                has_replies=any(
                    m.get("reply_count", 0) > 0 and m.get("thread_ts") == m.get("ts")
                    for m in burst.messages
                ),
                start_ts=first_ts,
                end_ts=last_ts,
                inherit_permissions=True,
                preview_renderable=False,
                block_containers=bc,
                involved_user_source_ids=burst_authors,
                authors=message_authors(burst.messages, ctx.user_id_to_email, ctx.user_id_to_name),
                **message_flags(burst.messages),
                **message_app_fields(burst.messages),
                related_external_records=self._related_for_messages(burst.messages),
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_process_burst create burst_rec ({burst_id}): {exc}")
            return recs, deferred_threads

        recs.append((burst_rec, []))

        # ── File dependencies ─────────────────────────────────────────────────
        for fr in file_recs:
            fr.parent_node_id = burst_rec.id
            fr.is_dependent_node = True
            fr.inherit_permissions = True
            fr.parent_external_record_id = burst_id
            fr.parent_record_type = RecordType.MESSAGE
            self.logger.debug(
                f"[BurstFile] File '{fr.record_name}' linked to burst "
                f"parent_node_id={burst_rec.id}, parent_ext_id={burst_id}"
            )
            recs.append((fr, []))

        # ── Links at burst level ──────────────────────────────────────────────
        for msg in burst.messages:
            for url in self._extract_urls(msg.get("text", "")):
                lr = await self._process_link(url, burst_rec, ctx, msg)
                if lr:
                    recs.append((lr, []))

        # ── Collect thread parents for deferred processing ──────────────────
        for msg in burst.messages:
            ts = msg.get("ts", "")
            if msg.get("reply_count", 0) > 0 and msg.get("thread_ts") == ts:
                # When bot indexing is disabled, threads whose parent is a
                # bot are skipped wholesale (parent + all replies, no thread
                # RecordGroup). Bot replies in user-parent threads are still
                # indexed because those flow through the normal thread path
                # downstream.
                if not bot_messages_enabled and app_posted(msg):
                    await self._note_app_skip(msg)
                    self.logger.debug(
                        f"[BotFilter] Skipping bot-parent thread ts={ts} in "
                        f"channel={ctx.channel_id}"
                    )
                    continue
                deferred_threads.append(DeferredThread(msg=msg, ctx=ctx, rg_id=rg_id))

        if deferred_threads:
            self.logger.debug(
                f"[BurstThread] Found {len(deferred_threads)} thread parent(s) "
                f"in burst, channel={ctx.channel_id} (deferred)"
            )

        return recs, deferred_threads

    async def _process_single(
        self,
        msg: dict[str, Any],
        ctx: ProcessingContext,
    ) -> tuple[list[tuple[Record, list[Permission]]], list[DeferredThread]]:
        """
        Single-message burst → ONE MessageRecord with block_containers.
        Thread-parent messages are collected for deferred processing.
        """
        recs: list[tuple[Record, list[Permission]]] = []
        deferred_threads: list[DeferredThread] = []
        ts   = msg.get("ts", "")
        if not ts:
            return recs, deferred_threads

        # Bot-indexing filter: skip the record (and any thread under it) when
        # this is a single bot-authored message and the filter is off. Replies
        # inside a user-parent thread are fetched via conversations.replies in
        # `_process_thread`/`_process_thread_incremental` and never reach this
        # method, so a bot reply in a user thread is unaffected.
        if (
            app_posted(msg)
            and not self.indexing_filters.is_enabled(IndexingFilterKey.BOT_MESSAGES)
        ):
            await self._note_app_skip(msg)
            self.logger.debug(
                f"[BotFilter] Skipping single bot message ts={ts} in "
                f"channel={ctx.channel_id}"
            )
            return recs, deferred_threads

        rg_id = ctx.channel_groups_map.get(ctx.channel_id)

        # ── Build file ChildRecords ───────────────────────────────────────────
        file_children: list[ChildRecord] = []
        file_recs:     list[FileRecord]  = []
        for fd in msg.get("files", []):
            fr = await self._process_file_raw(fd, ctx)
            if fr:
                file_recs.append(fr)
                # fr.record_group_type = RecordGroupType.SLACK_CHANNEL
                file_children.append(ChildRecord(
                    child_type=ChildType.RECORD,
                    child_id=fr.id,
                    child_name=fr.record_name,
                ))

        # ── Build block_containers ────────────────────────────────────────────
        bc = self._build_single_block_containers(
            msg, ctx, children_records=file_children or None
        )

        # ── Build message record ──────────────────────────────────────────────
        text = self._replace_mentions_in_text(
            msg.get("text", ""), ctx.user_id_to_name, ctx.channel_id_to_name
        )
        src_ts_ms = int(float(ts) * 1000)
        is_edited = "edited" in msg
        upd_ts_ms = src_ts_ms
        if is_edited:
            raw_ets = msg.get("edited", {}).get("ts")
            if raw_ets:
                upd_ts_ms = int(float(raw_ets) * 1000)

        thread_ts = msg.get("thread_ts")
        has_replies = (
            (thread_ts == ts if thread_ts else False)
            and msg.get("reply_count", 0) > 0
        )

        try:
            url = self._message_url(ctx.channel_id, ts)
        except Exception:
            url = None

        mentioned_user_ids  = self._extract_user_mentions(msg.get("text", ""))
        mentioned_group_ids = self._extract_channel_mentions(msg.get("text", ""))

        channel_name = ctx.channel_id_to_name.get(ctx.channel_id, ctx.channel_id)
        try:
            rec = MessageRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=f"{channel_name}_{self._slack_ts_to_utc_label(ts)}",
                record_type=RecordType.MESSAGE,
                external_record_id=ts,
                external_record_group_id=ctx.channel_id,
                record_group_id=rg_id,
                root_record_group_id=self._root_rg_id(ctx),
                version=0,
                external_revision_id=self._content_revision([msg]),
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=url,
                source_created_at=src_ts_ms,
                source_updated_at=upd_ts_ms,
                content=text,
                thread_id=thread_ts,
                in_thread=is_thread_reply(msg),
                has_replies=has_replies,
                mentioned_user_ids=mentioned_user_ids,
                mentioned_group_ids=mentioned_group_ids,
                is_edited=is_edited,
                start_ts=ts,
                end_ts=ts,
                inherit_permissions=True,
                preview_renderable=False,
                block_containers=bc,
                involved_user_source_ids=[msg.get("user", "")] if msg.get("user") else [],
                authors=message_authors([msg], ctx.user_id_to_email, ctx.user_id_to_name),
                **message_flags([msg]),
                **message_app_fields([msg]),
                related_external_records=self._related_for_messages([msg]),
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_process_single({ts}): {exc}")
            return recs, deferred_threads

        recs.append((rec, []))

        # ── File dependencies ─────────────────────────────────────────────────
        for fr in file_recs:
            fr.parent_node_id = rec.id
            fr.is_dependent_node = True
            fr.inherit_permissions = True
            fr.parent_external_record_id = ts
            fr.parent_record_type = RecordType.MESSAGE
            self.logger.debug(
                f"[ChannelFile] File '{fr.record_name}' linked to msg "
                f"parent_node_id={rec.id}, parent_ext_id={ts}, rg={fr.external_record_group_id}"
            )
            recs.append((fr, []))

        # ── Link dependencies ─────────────────────────────────────────────────
        for url_str in self._extract_urls(msg.get("text", "")):
            lr = await self._process_link(url_str, rec, ctx, msg)
            if lr:
                recs.append((lr, []))

        # ── Collect thread parent for deferred processing ──────────────────
        if has_replies:
            deferred_threads.append(DeferredThread(msg=msg, ctx=ctx, rg_id=rg_id))

        return recs, deferred_threads

    # ── File record helpers ────────────────────────────────────────────────────

    @staticmethod
    def _get_file_extension(filename: str) -> Optional[str]:
        """Extract the file extension from a filename, lowercased and without dot."""
        if filename and "." in filename:
            parts = filename.rsplit(".", 1)
            if len(parts) > 1 and parts[1]:
                return parts[1].lower()
        return None

    @staticmethod
    def _resolve_file_mime_type(filename: str, slack_mimetype: Optional[str]) -> str:
        """
        Determine the best MIME type for a file.

        Slack often returns 'application/octet-stream' (binary) for files it
        doesn't recognise (e.g. .md, .yaml).  When that happens we fall back
        to Python's mimetypes.guess_type which uses the filename extension.
        """
        UNRELIABLE_MIME_TYPES = {
            None,
            "",
            "application/octet-stream",
            "binary/octet-stream",
        }
        # If Slack gave a useful MIME type, validate it against our enum
        if slack_mimetype and slack_mimetype not in UNRELIABLE_MIME_TYPES:
            return slack_mimetype

        # Fall back to guessing from filename
        if filename:
            guessed, _ = mimetypes.guess_type(filename, strict=False)
            if guessed:
                return guessed

        return MimeTypes.UNKNOWN.value

    @staticmethod
    def _resolve_file_extension(
        filename: str, slack_filetype: Optional[str]
    ) -> Optional[str]:
        """
        Determine the best extension for a Slack file.

        Slack's ``filetype`` field sometimes returns ``'binary'`` for files it
        doesn't recognise (e.g. .md, .yaml).  When that happens we derive the
        extension from the filename instead.
        """
        UNRELIABLE_FILETYPES = {None, "", "binary", "undefined"}

        # Always prefer filename-derived extension when Slack's is unreliable
        fname_ext = None
        if filename and "." in filename:
            parts = filename.rsplit(".", 1)
            if len(parts) > 1 and parts[1]:
                fname_ext = parts[1].lower()

        if slack_filetype and slack_filetype not in UNRELIABLE_FILETYPES:
            return slack_filetype.lower()

        return fname_ext

    def _shared_conversation_ids(self, fd: dict[str, Any]) -> list[str]:
        """Conversation ids a file is shared into. Slack lists them under shares."""
        shares = fd.get("shares") or {}
        if not isinstance(shares, dict):
            return []
        ids: list[str] = []
        for bucket in shares.values():
            if isinstance(bucket, dict):
                ids.extend(str(cid) for cid in bucket if cid)
        return list(dict.fromkeys(ids))

    async def _process_file_raw(
        self,
        fd: dict[str, Any],
        ctx: ProcessingContext,
    ) -> Optional[FileRecord]:
        """
        Create a FileRecord for a Slack file attachment.
        parent_node_id is intentionally NOT set here; the caller sets it after
        the parent record has been created.
        """
        fid = fd.get("id")
        if not fid:
            return None

        file_hash: Optional[str] = None
        # A file kept outside Slack is recorded with its link; it has no content to hash.
        url_dl = slack_hosted_file_url(fd)
        if url_dl:
            try:
                # files.slack.com downloads aren't covered by the Web API tiers;
                # T3 keeps a sane upper bound on parallel binary transfers.
                await ctx.rate_limiter.acquire(Tier.T3)
                token = (await self._fresh_datasource()).access_token
                async with httpx.AsyncClient(timeout=30.0) as http:
                    file_hash = await self._hash_download(http, url_dl, token)
                    # Slack answers a token it no longer accepts with 200 and its sign-in
                    # page. Right after a scheduled rotation the connector can still hold
                    # the old token, so try once more with the stored one if it is newer.
                    if file_hash is _SIGN_IN_PAGE:
                        newer = await self._token_renewal.newer_stored_token(token)
                        file_hash = await self._hash_download(http, url_dl, newer) if newer else None
                    if file_hash is _SIGN_IN_PAGE:
                        file_hash = None
            except Exception as exc:
                self.logger.warning(f"File download failed {fid}: {exc}")
                file_hash = None

        rg_id = ctx.channel_groups_map.get(ctx.channel_id)
        filename = fd.get("name", f"file_{fid}")
        extension = self._resolve_file_extension(filename, fd.get("filetype"))
        mime_type = self._resolve_file_mime_type(filename, fd.get("mimetype"))

        try:
            record = FileRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=filename,
                record_type=RecordType.FILE,
                external_record_id=fid,
                external_record_group_id=ctx.channel_id,
                record_group_id=rg_id,
                root_record_group_id=self._root_rg_id(ctx),
                version=0,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                mime_type=mime_type,
                weburl=fd.get("permalink"),
                source_created_at=int(fd.get("created", 0)) * 1000,
                source_updated_at=int(fd.get("created", 0)) * 1000,
                is_file=True,
                extension=extension,
                size_in_bytes=fd.get("size"),
                sha256_hash=file_hash,
                is_dependent_node=True,
                inherit_permissions=True,
                authored_by=file_uploader(fd, ctx.user_id_to_email, ctx.user_id_to_name),
            )
            others = [
                cid for cid in self._shared_conversation_ids(fd)
                if cid and cid != ctx.channel_id
            ]
            record.shared_with_me_record_group_ids = others
            # A file object without shares does not say which channels it left.
            record.shared_groups_complete = isinstance(fd.get("shares"), dict)
            return record
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_process_file_raw({fid}): {exc}")
            return None

    async def _hash_download(
        self, http: httpx.AsyncClient, url: str, token: str | None,
    ) -> str | None | object:
        """SHA-256 of the file at ``url``, read in chunks so memory stays bounded.

        ``_SIGN_IN_PAGE`` when Slack served its sign-in page instead of the file,
        None for any other failure.
        """
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with http.stream("GET", url, headers=headers) as r:
            if r.status_code != HttpStatusCode.SUCCESS.value:
                self.logger.warning(f"Slack file download failed with status {r.status_code}")
                return None
            if "text/html" in r.headers.get("content-type", ""):
                return _SIGN_IN_PAGE
            digest = hashlib.sha256()
            async for chunk in r.aiter_bytes(64 * 1024):
                digest.update(chunk)
            return digest.hexdigest()

    async def _process_file(
        self,
        fd: dict[str, Any],
        parent: MessageRecord,
        ctx: ProcessingContext,
    ) -> Optional[FileRecord]:
        """Compatibility wrapper — creates a file record linked to parent."""
        fr = await self._process_file_raw(fd, ctx)
        if fr:
            fr.parent_node_id              = parent.id
            fr.parent_external_record_id   = parent.external_record_id
            fr.parent_record_type          = RecordType.MESSAGE
            other_channels = [
                cid for cid in self._shared_conversation_ids(fd)
                if cid and cid != ctx.channel_id
            ]
            fr.shared_with_me_record_group_ids = other_channels
            fr.shared_groups_complete = isinstance(fd.get("shares"), dict)
        return fr


    # ── Link record ────────────────────────────────────────────────────────────

    async def _process_link(
        self,
        url: str,
        parent: MessageRecord,
        ctx: ProcessingContext,
        msg: dict[str, Any],
    ) -> Optional[LinkRecord]:
        try:
            unfurl       = self._unfurl_data(url, msg)

            return LinkRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=unfurl.get("title") or url[:100],
                record_type=RecordType.LINK,
                external_record_id=hashlib.md5(url.encode(), usedforsecurity=False).hexdigest(),
                # A link in a thread reply sits in the thread group with its message.
                external_record_group_id=parent.external_record_group_id or ctx.channel_id,
                record_group_id=parent.record_group_id or ctx.channel_groups_map.get(ctx.channel_id),
                root_record_group_id=self._root_rg_id(ctx),
                parent_external_record_id=parent.external_record_id,
                parent_record_type=RecordType.MESSAGE,
                version=0,
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                # The full-sync window keeps or unlinks a link with its message.
                source_created_at=parent.source_created_at,
                mime_type=MimeTypes.MARKDOWN.value,
                # The canonical address, which a record indexed later looks for
                # (record_links.addresses_linking_to); the paste stays on url.
                weburl=canonical_address(url),
                url=url,
                title=unfurl.get("title"),
                is_public=LinkPublicStatus.UNKNOWN,
                linked_record_id=None,
                is_dependent_node=True,
                parent_node_id=parent.id,
                inherit_permissions=True,
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_process_link({url[:60]}): {exc}")
            return None

    async def _enrich_link_records_linked_id(
        self,
        batch: list[tuple[Record, list[Permission]]],
    ) -> None:
        """Look up related record by weburl for LinkRecords (same as Linear)."""
        link_records = [
            rec for rec, _ in batch
            if rec.record_type == RecordType.LINK and getattr(rec, "weburl", None)
        ]
        if not link_records:
            return
        for rec in link_records:
            try:
                related_record = await self.data_entities_processor.get_record_by_weburl(
                    rec.weburl
                )
                if related_record:
                    rec.linked_record_id = related_record.id
                    self.logger.debug(
                        f"🔗 Found related record {related_record.id} for link URL: {rec.weburl}"
                    )
            except Exception as e:
                self.logger.debug(
                    f"⚠️ Could not fetch related record for URL {rec.weburl}: {e}"
                )

    # ── Message record transformation ──────────────────────────────────────────

    async def _to_message_record(
        self,
        msg: dict[str, Any],
        ctx: ProcessingContext,
        parent_external_record_id: Optional[str] = None,
    ) -> Optional[MessageRecord]:
        ts = msg.get("ts")
        if not ts:
            return None

        text       = msg.get("text", "")
        user_id    = msg.get("user", "")
        thread_ts  = msg.get("thread_ts")
        src_ts     = int(float(ts) * 1000)
        upd_ts     = src_ts
        is_edited  = "edited" in msg

        if is_edited:
            raw_ets = msg.get("edited", {}).get("ts")
            if raw_ets:
                upd_ts = int(float(raw_ets) * 1000)

        # Replace mentions in content
        content_with_mentions = self._replace_mentions_in_text(
            text, ctx.user_id_to_name, ctx.channel_id_to_name
        )

        rg_id           = ctx.channel_groups_map.get(ctx.channel_id)

        channel_name = ctx.channel_id_to_name.get(ctx.channel_id, ctx.channel_id)
        try:
            return MessageRecord(
                org_id=self.data_entities_processor.org_id,
                record_name=f"{channel_name}_{self._slack_ts_to_utc_label(ts)}",
                record_type=RecordType.MESSAGE,
                external_record_id=ts,
                external_record_group_id=ctx.channel_id,
                record_group_id=rg_id,
                root_record_group_id=self._root_rg_id(ctx),
                parent_external_record_id=parent_external_record_id,
                parent_record_type=(
                    RecordType.MESSAGE if parent_external_record_id else None
                ),
                version=0,
                external_revision_id=self._content_revision([msg]),
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=self._message_url(ctx.channel_id, ts),
                source_created_at=src_ts,
                source_updated_at=upd_ts,
                # Content (with mentions replaced)
                content=content_with_mentions,
                thread_id=thread_ts,
                in_thread=is_thread_reply(msg),
                has_replies=(
                    (thread_ts == ts if thread_ts else False)
                    and msg.get("reply_count", 0) > 0
                ),
                mentioned_user_ids=self._extract_user_mentions(text),  # Keep original IDs for edges
                mentioned_group_ids=self._extract_channel_mentions(text),  # Keep original IDs for edges
                is_edited=is_edited,
                involved_user_source_ids=[user_id] if user_id else [],
                authors=message_authors([msg], ctx.user_id_to_email, ctx.user_id_to_name),
                **message_flags([msg]),
                **message_app_fields([msg]),
                # Rebuilt for a reindex, which leaves the link records alone: None keeps
                # the message's link edges as they are, in step with those records.
                related_external_records=None,
                # Hierarchy
                inherit_permissions=True,
                preview_renderable=False,
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_to_message_record({ts}): {exc}")
            return None

    @staticmethod
    def _content_revision(msgs: list[dict[str, Any]]) -> str:
        """A revision that changes exactly when what a record's blocks show changes.

        Built from the fields the message blocks are made of, so an edit, a new
        reaction or reply count re-indexes the record and a re-read of the same
        messages does not.
        """
        parts = [
            {
                "ts": m.get("ts"),
                "user": m.get("user"),
                "text": m.get("text"),
                "edited": (m.get("edited") or {}).get("ts"),
                "reply_count": m.get("reply_count"),
                "reactions": [(r.get("name"), r.get("count")) for r in m.get("reactions") or []],
                # A deleted file keeps its id as a tombstone: it is marked, so the record loses it (and its
                # has_file) at the next read, and a live file's part is what it always was.
                "files": [
                    {"tombstone": f.get("id")} if f.get("mode") == "tombstone" else f.get("id")
                    for f in m.get("files") or []
                ],
            }
            for m in sorted(msgs, key=lambda m: m.get("ts") or "")
        ]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _slack_ts_to_utc_label(ts: str) -> str:
        """Format Slack ts as UTC human-readable label (e.g. 2025-02-28_14-30-45)."""
        try:
            t = float(ts)
            dt = datetime.fromtimestamp(t, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d_%H-%M-%S")
        except (ValueError, OSError):
            return ts.replace(".", "-")

    def _message_url(
        self,
        channel_id: str,
        ts: str,
        thread_ts: Optional[str] = None,
    ) -> str:
        clean = ts.replace(".", "")
        if self.workspace_domain:
            url = (
                f"https://{self.workspace_domain}.slack.com"
                f"/archives/{channel_id}/p{clean}"
            )
        else:
            url = f"https://app.slack.com/client/{self.team_id or ''}/{channel_id}/p{clean}"
        # Slack opens the thread side-panel and highlights the reply only when
        # both ?thread_ts=<parent> and &cid=<channel> are present on the URL.
        if thread_ts and thread_ts != ts:
            url += f"?thread_ts={thread_ts}&cid={channel_id}"
        return url

    # ── Burst detection ────────────────────────────────────────────────────────

    def _detect_bursts(self, msgs: list[dict[str, Any]]) -> list[ConversationalBurst]:
        """
        Group messages into conversational bursts (oldest-first processing).

        A burst contains ALL messages from ALL users that fall within a
        BURST_WINDOW_SECONDS gap between consecutive messages. A gap larger
        than the window, or a system event message, starts a new burst.

        Bot/app messages are NOT a hard break — they are treated as user
        messages and merged into bursts naturally. The bot-indexing filter
        is applied later in `_process_burst` / `_process_single`.
        """
        if not msgs:
            return []

        SYSTEM = {
            "channel_join", "channel_leave", "channel_topic",
            "channel_purpose", "channel_name", "channel_archive",
        }

        # Slack returns newest-first; reverse to process chronologically
        sorted_msgs = sorted(msgs, key=lambda m: float(m.get("ts", "0")))
        bursts: list[ConversationalBurst] = []
        cur:    list[dict[str, Any]]      = [sorted_msgs[0]]
        writers: set[str] = set()
        joins_burst(writers, sorted_msgs[0])

        for i in range(1, len(sorted_msgs)):
            curr = sorted_msgs[i]
            prev = sorted_msgs[i - 1]

            # Hard break: system event message
            if curr.get("subtype") in SYSTEM:
                bursts.append(ConversationalBurst(
                    messages=cur,
                    start_ts=float(cur[0].get("ts", "0")),
                    end_ts=float(cur[-1].get("ts", "0")),
                ))
                cur = [curr]
                writers = set()
                joins_burst(writers, curr)
                continue

            within_time = (
                float(curr.get("ts", "0")) - float(prev.get("ts", "0"))
                <= BURST_WINDOW_SECONDS
            )

            if within_time and joins_burst(writers, curr):
                cur.append(curr)
            else:
                bursts.append(ConversationalBurst(
                    messages=cur,
                    start_ts=float(cur[0].get("ts", "0")),
                    end_ts=float(cur[-1].get("ts", "0")),
                ))
                cur = [curr]
                writers = set()
                joins_burst(writers, curr)

        # Flush final burst
        bursts.append(ConversationalBurst(
            messages=cur,
            start_ts=float(cur[0].get("ts", "0")),
            end_ts=float(cur[-1].get("ts", "0")),
        ))
        return bursts

    # =========================================================================
    # Threads whose replies Slack refused, read again on later syncs
    # =========================================================================

    async def _pending_parent_skipped(self, channel_id: str, ts: str, parent: dict[str, Any]) -> bool:
        """A bot parent is not retried while bot messages are not indexed."""
        if self.indexing_filters.is_enabled(
            IndexingFilterKey.BOT_MESSAGES
        ) or not app_posted(parent):
            return False
        await self._note_app_skip(parent)
        self.logger.debug(
            f"Thread ts={ts} in {channel_id} has a bot parent and bot messages "
            f"are not indexed; no longer retried"
        )
        return True

    # =========================================================================
    # 7.  Phase 5 — Thread-growth detection (lightweight incremental)
    # =========================================================================

    async def _sync_thread_growth(self) -> None:
        """
        Per-channel scan that detects threads with new replies and
        incrementally creates records + burst records for those new replies.

        Edit detection is bypassed — only thread growth (reply_count > 0 on a
        parent message whose thread RecordGroup may already exist) is handled.

        Checkpoint logic mirrors ``sync_channel_messages``:
          - First run (no checkpoint) → use the sync-window filter so the scan
            covers the same range as the initial message sync.
          - Subsequent runs → the stored ``last_check_time``, or 24 hours back if
            that is earlier (never before the sync window). Replies to threads
            started before that are not found until a full sync.
        """
        self.logger.info("🔍 Thread-growth detection (per-channel)…")
        try:
            now_ms = int(time.time() * 1000)
            await self._refresh_user_caches()

            sync_window_ts = self._compute_sync_window_oldest()

            channel_ids = [
                cid for cid in self.channel_groups_cache
                if cid not in self._members_unread_channel_ids
            ]
            self.logger.info(f"  Scanning {len(channel_ids)} channels for thread growth…")

            for cid in channel_ids:
                if not cid:
                    continue

                chan_key = generate_record_sync_point_key(
                    RecordType.MESSAGE.value, "thread_growth", cid
                )
                last = await self.audit_log_sync_point.read_sync_point(chan_key)

                oldest_ts: Optional[str] = None
                if last and last.get("last_check_time"):
                    # Look back at least THREAD_GROWTH_LOOKBACK_SECONDS, never before
                    # the sync window. Slack ts is canonical "<seconds>.<6-digit
                    # microseconds>"; str(float) can produce 7+ decimals, which
                    # Slack's `oldest`/`latest` parser silently rejects.
                    since = min(
                        last["last_check_time"] / 1000.0,
                        time.time() - THREAD_GROWTH_LOOKBACK_SECONDS,
                    )
                    if sync_window_ts:
                        since = max(since, float(sync_window_ts))
                    oldest_ts = f"{since:.6f}"
                else:
                    oldest_ts = sync_window_ts

                try:
                    scan_complete = await self._scan_channel_thread_growth(
                        cid, oldest_ts
                    )
                    if not scan_complete:
                        self.logger.warning(
                            f"Thread-growth checkpoint NOT updated for {cid}: "
                            f"channel history was only partly scanned"
                        )
                        continue
                    await self.audit_log_sync_point.update_sync_point(
                        chan_key, {"last_check_time": now_ms}
                    )
                except AppSkipBoundNotStoredError:
                    raise
                except Exception as exc:
                    log_skipped_part(
                        self.logger, exc, f"Thread-growth detection failed for {cid}: {exc}",
                    )

            self.logger.info("✅ Thread-growth detection complete")

        except AppSkipBoundNotStoredError:
            raise
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"❌ Thread-growth detection failed: {exc}")

    async def _scan_channel_thread_growth(
        self, channel_id: str, oldest_ts: Optional[str]
    ) -> bool:
        """
        Paginate through channel history within [oldest_ts, now] and call
        ``_handle_new_thread()`` for every thread-root message (reply_count > 0),
        and for one read before with replies that has none left.

        Returns True when the whole range was scanned, False when Slack refused
        or failed a page, or a thread's replies could not all be read, so the
        caller must not advance its checkpoint. A thread whose replies Slack
        refused goes to the channel's pending threads instead.
        """
        bot_messages_enabled = self.indexing_filters.is_enabled(
            IndexingFilterKey.BOT_MESSAGES
        )
        # `bot_message` subtype is dropped here only when the user has
        # disabled bot indexing — otherwise bot-parent threads must be
        # detectable so their growth is processed.
        SKIP_SUBTYPES_BASE: frozenset = frozenset({
            "channel_join",        "channel_leave",
            "channel_archive",     "channel_unarchive",
            "channel_name",        "channel_purpose",      "channel_topic",
            "group_join",          "group_leave",
            "group_archive",       "group_unarchive",
            "group_name",          "group_purpose",        "group_topic",
            "file_comment",        "pinned_item",          "unpinned_item",
            "reminder_add",        "reminder_delete",
            "slackbot_response",   "thread_broadcast",
        })
        SKIP_SUBTYPES: frozenset = (
            SKIP_SUBTYPES_BASE
            if bot_messages_enabled
            else SKIP_SUBTYPES_BASE | {"bot_message"}
        )

        cursor: Optional[str] = None
        # Slack expects canonical "<sec>.<6-digit μs>"; `str(time.time())` can
        # emit 7 decimals, which the API silently rejects.
        now_ts = f"{time.time():.6f}"
        threads_complete = True
        # The messages of the fixed lookback, which the channel's records are reconciled with.
        reconcile_from = float(now_ts) - THREAD_GROWTH_LOOKBACK_SECONDS
        if oldest_ts:
            reconcile_from = max(reconcile_from, float(oldest_ts))
        lookback_msgs: list[dict[str, Any]] = []
        limited = False

        while True:
            await self.rate_limiter.acquire(Tier.T3)
            ds = await self._fresh_datasource()

            try:
                kwargs: dict[str, Any] = dict(
                    channel=channel_id,
                    latest=now_ts,
                    limit=200,
                    cursor=cursor,
                )
                if oldest_ts:
                    kwargs["oldest"] = oldest_ts
                resp = await ds.conversations_history(**kwargs)
            except Exception as exc:
                log_skipped_part(
                    self.logger, exc, f"conversations.history for thread-growth in {channel_id}: {exc}",
                )
                return False

            if not resp or not resp.success:
                error = getattr(resp, "error", "no response")
                # channel_not_found / not_in_channel included: the channel is still
                # listed, so the range is unread, not empty.
                self.logger.warning(
                    f"conversations.history for thread-growth in {channel_id} "
                    f"failed: {error}"
                )
                return False

            msgs: list[dict[str, Any]] = resp.data.get("messages", [])
            # Slack hides part of the history (a plan limit): what it leaves out is not deleted.
            limited = limited or bool(resp.data.get("is_limited"))
            self._history_limited = self._history_limited or limited
            if not msgs:
                break
            lookback_msgs.extend(
                m for m in msgs if m.get("ts") and float(m["ts"]) >= reconcile_from
            )

            for md in msgs:
                ts = md.get("ts")
                if not ts:
                    continue

                subtype: str = md.get("subtype", "")
                if subtype == "message_changed":
                    inner = md.get("message") or {}
                    if inner:
                        md      = inner
                        ts      = md.get("ts", ts)
                        subtype = md.get("subtype", "")

                if subtype in SKIP_SUBTYPES:
                    if subtype == "bot_message":
                        # Left out like any app post while bot messages are not indexed: it lowers the bound.
                        await self._note_app_skip(md)
                    continue
                # Pure bot messages (bot_id without user) are dropped only
                # when bot indexing is off; otherwise they participate in
                # thread-growth detection like any other thread parent.
                if (
                    app_posted(md)
                    and not md.get("user")
                    and not bot_messages_enabled
                ):
                    await self._note_app_skip(md)
                    continue
                if md.get("thread_ts") and md.get("thread_ts") != ts:
                    continue

                if md.get("thread_ts") == ts:
                    # Bot-parent threads: skip when filter is off
                    # (no parent record, no thread RG, no replies).
                    if not bot_messages_enabled and app_posted(md):
                        await self._note_app_skip(md)
                        continue
                    try:
                        parent = md
                        if md.get("reply_count", 0) <= 0:
                            # Slack lists a thread that lost its last reply without a reply
                            # count. Only one read before with replies is read again, in full.
                            if not await self._thread_had_replies(channel_id, ts):
                                continue
                            parent = {**md, "reply_count": 0}
                        result = await self._handle_new_thread(parent, channel_id, ts)
                        if result is None:
                            await self._add_pending_thread(channel_id, ts)
                        elif not result:
                            threads_complete = False
                    except Exception as exc:
                        threads_complete = False
                        log_skipped_part(
                            self.logger, exc, f"Thread-growth for ts={ts} in {channel_id}: {exc}",
                        )

            cursor = (
                resp.data.get("response_metadata", {}).get("next_cursor") or ""
            )
            if not cursor:
                break

        if limited:
            self.logger.info(
                f"Channel {channel_id}: Slack limited its history, so no deleted messages are looked for"
            )
        else:
            try:
                await self._reconcile_channel_window(
                    channel_id, lookback_msgs, f"{reconcile_from:.6f}", now_ts,
                )
            except AppSkipBoundNotStoredError:
                raise
            except Exception as exc:
                # Nothing more is deleted: the stored records stay until a later read.
                self.logger.warning(
                    f"Deleted messages of channel {channel_id} not reconciled: {exc}"
                )
        return threads_complete

    async def _reconcile_channel_window(
        self, channel_id: str, msgs: list[dict[str, Any]], oldest_ts: str, now_ts: str,
    ) -> None:
        """Bring the channel's records of a fully read window in line with Slack: a burst
        that gained, lost or changed messages is written again, and a stored record no
        burst of the read is named after is deleted, unless it spans a message read that
        no record now holds (``_delete_regrouped_records``). Slack omits a deleted message
        from its history, so this is how a deletion is seen.

        The bursts rebuilt start at the first burst that certainly starts inside the read
        (``reconcile_window_start``). The stored records looked at start after the last
        message read before it (or after ``oldest_ts``): a record starting there begins
        at a message Slack no longer has, while one starting earlier may continue before
        the read and is left alone. Only a burst that replaces a stored record (same id,
        another revision) or holds a message a stored record spans is built again: one
        that is new is the channel read's to write."""
        start = reconcile_window_start(msgs, oldest_ts, BURST_WINDOW_SECONDS)
        before = [float(m["ts"]) for m in msgs if start is None or float(m["ts"]) < float(start)]
        after_ms = _ts_ms(f"{max([float(oldest_ts), *before]):.6f}")
        window = (
            [m for m in live_messages(msgs) if float(m["ts"]) >= float(start)] if start is not None else []
        )
        stored = await self.data_entities_processor.get_slack_message_records_in_span(
            self.connector_id, channel_id, after_ms + 1, _ts_ms(now_ts),
        )
        stored_revisions = {r.external_record_id: r.external_revision_id for r in stored}
        stored_spans = [(r.source_created_at, r.source_updated_at) for r in stored]

        def overlaps_stored(burst: ConversationalBurst) -> bool:
            return any(
                first <= _ts_ms(m["ts"]) <= last for m in burst.messages for first, last in stored_spans
            )

        bursts = self._detect_bursts(window)
        burst_ids: set[str] = set()
        changed: list[ConversationalBurst] = []
        rewritten_ids: set[str] = set()
        for burst in bursts:
            first_ts = burst.messages[0].get("ts", "")
            burst_id = first_ts if burst.message_count == 1 else channel_burst_id(channel_id, first_ts)
            burst_ids.add(burst_id)
            # A burst no stored record holds is new: the channel's own read writes it.
            if burst_id in stored_revisions:
                if stored_revisions[burst_id] != self._content_revision(burst.messages):
                    changed.append(burst)
                    rewritten_ids.add(burst_id)
            elif overlaps_stored(burst):
                changed.append(burst)

        unsaved: set[str] = set()
        if changed:
            ctx = ProcessingContext(
                channel_id=channel_id,
                channel_groups_map=await self._channel_group_map([channel_id]),
                user_id_to_email=dict(self.user_id_to_email_cache),
                user_id_to_name=dict(self.user_id_to_name_cache),
                channel_id_to_name=dict(self.channel_id_to_name_cache),
                rate_limiter=self.rate_limiter,
            )
            changed_msgs = [m for burst in changed for m in burst.messages]
            await self._warm_user_cache_for_messages(changed_msgs, ctx)
            records: list[tuple[Record, list[Permission]]] = []
            for burst in changed:
                recs, _ = await (
                    self._process_burst(burst, ctx) if burst.message_count > 1
                    else self._process_single(burst.messages[0], ctx)
                )
                records.extend(recs)
            self._apply_indexing_filters(records, IndexingFilterKey.MESSAGES)
            await self._enrich_link_records_linked_id(records)
            await self._save_and_delete_regrouped(
                records, changed_msgs, lambda ts: channel_record_ids(channel_id, ts), channel_id,
                unsaved=unsaved,
                before_delete=lambda record: self._delete_gone_children(record, window),
            )
            # A record written again under its id may have lost a message, and with it
            # that message's links and files.
            for record in stored:
                if record.external_record_id not in rewritten_ids:
                    continue
                try:
                    await self._delete_gone_children(record, window)
                except Exception as exc:
                    self.logger.warning(
                        f"Children of message record {record.external_record_id} not reconciled: {exc}"
                    )

        gone = [r.external_record_id for r in stored if r.external_record_id not in burst_ids]
        if gone:
            await self._delete_regrouped_records(
                gone, channel_id, unsaved,
                before_delete=lambda record: self._delete_gone_children(record, window),
            )

    async def _reconcile_thread_group(
        self, channel_id: str, thread_ts: str, msgs: list[dict[str, Any]],
        written_ids: set[str], unsaved: set[str],
    ) -> bool:
        """After every reply of a thread was read and saved, delete its stored records that
        no burst of the read is named after (a deleted reply, a deleted parent), unless they
        span a message read that no record now holds. Returns False when one of them could
        not be deleted."""
        group = thread_group_id(channel_id, thread_ts)
        stored = await self.data_entities_processor.get_slack_message_records_in_span(
            self.connector_id, group, _ts_ms(thread_ts), int(time.time() * 1000),
        )
        gone = [r.external_record_id for r in stored if r.external_record_id not in written_ids]
        if not gone:
            return True
        return await self._delete_regrouped_records(
            gone, group, unsaved,
            before_delete=lambda record: self._delete_gone_children(record, msgs),
        )

    async def _delete_gone_children(self, record: Record, live_msgs: list[dict[str, Any]]) -> None:
        """Delete the link and file records of a message record whose messages are gone
        from Slack. A link that a message still in Slack (among ``live_msgs``) pastes is
        kept. A file is deleted only when Slack says it is deleted: it may still be shared
        elsewhere, and a file kept is re-parented when its message record is deleted."""
        processor = self.data_entities_processor
        children = await processor.get_records_by_parent(self.connector_id, record.external_record_id)
        live_links = {
            hashlib.md5(url.encode(), usedforsecurity=False).hexdigest()
            for m in live_msgs for url in self._extract_urls(m.get("text", ""))
        }
        for child in children:
            if child.record_type == RecordType.LINK:
                if child.external_record_id in live_links:
                    continue
            elif child.record_type != RecordType.FILE or not await self._file_deleted_in_slack(
                child.external_record_id
            ):
                continue
            await processor.on_record_deleted(child.id)
            self.logger.debug(
                f"Deleted {child.record_type.value} record {child.external_record_id}: "
                f"its message is gone from Slack"
            )

    async def _file_deleted_in_slack(self, file_id: str) -> bool:
        """Whether ``files.info`` says the file is deleted. Any other answer, or none,
        keeps the file."""
        try:
            await self.rate_limiter.acquire(Tier.T4)
            ds = await self._fresh_datasource()
            resp = await ds.files_info(file=file_id)
        except Exception as exc:
            self.logger.warning(f"files.info({file_id}) failed; the file is kept: {exc}")
            return False
        if resp and resp.success:
            fd = (resp.data or {}).get("file") or {}
            return bool(fd.get("is_deleted") or fd.get("is_tombstoned"))
        return getattr(resp, "error", None) == "file_deleted"

    async def current_shared_groups(self, file_ids: list[str]) -> dict[str, list[str]]:
        """The conversations each file is shared into now, by ``files.info``: asked before the licence access limit
        lifts, for files older than the sync window that hold a share (``settle_shares_outside_window``). A deleted
        file is shared nowhere. A file Slack no longer finds, or answers without its shares, is left out, so its
        shares are dropped. Any other answer (throttled, a failed call, a refused token) says nothing about the file
        and raises: its shares stay, and the next full sync asks again."""
        current: dict[str, list[str]] = {}
        for fid in file_ids:
            await self.rate_limiter.acquire(Tier.T4)
            ds = await self._fresh_datasource()
            resp = await ds.files_info(file=fid)
            if not resp or not resp.success:
                error = getattr(resp, "error", None)
                if error == "file_deleted":
                    current[fid] = []
                elif error != "file_not_found":
                    raise RuntimeError(f"files.info did not say where a file is shared: {error}")
                continue
            fd = (resp.data or {}).get("file") or {}
            if fd.get("is_deleted") or fd.get("is_tombstoned"):
                current[fid] = []
            elif isinstance(fd.get("shares"), dict):
                current[fid] = self._shared_conversation_ids(fd)
        return current

    def _apply_indexing_filters(
        self, records: list[tuple[Record, list[Permission]]], message_filter: IndexingFilterKey,
    ) -> None:
        enabled = {
            RecordType.MESSAGE: self.indexing_filters.is_enabled(message_filter),
            RecordType.FILE: self.indexing_filters.is_enabled(IndexingFilterKey.FILES),
            RecordType.LINK: self.indexing_filters.is_enabled(IndexingFilterKey.LINKS),
        }
        for rec, _ in records:
            if enabled.get(rec.record_type) is False:
                rec.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

    # =========================================================================
    # 7b. Phase 5 — Full change detection (bypassed for now)
    # =========================================================================

    async def _sync_message_changes(self) -> None:
        """
        Per-channel incremental change detection.

        Each channel maintains its own change-detection checkpoint
        (``audit_log_sync_point`` keyed per channel_id).  The change window for
        a given channel is:

          - First run (no checkpoint) → sync-window filter (same range as
            the initial message sync).
          - Subsequent runs → stored ``last_check_time``.

        Benefits over a single global checkpoint:
        - A channel checked 5 min ago only scans 5 min of history, not 24 h.
        - A newly-added channel falls back to the sync-window filter.
        - A failed channel does NOT update its checkpoint, so the next run
          automatically retries from the last successful check time.

        Limitation (inherent to polling conversations.history):
        - ``conversations.history`` returns messages ordered by creation time,
          not modification time.  Edits / new thread replies on messages whose
          ``ts`` falls outside the current window cannot be detected here.
          For complete real-time coverage, integrate with Slack's Events API.
        """
        self.logger.info("🔍 Change detection (per-channel)…")
        try:
            now_ms = int(time.time() * 1000)
            total_updated = 0

            sync_window_ts = self._compute_sync_window_oldest()

            # Refresh user cache before the per-channel loop
            await self._refresh_user_caches()

            channel_ids = list(self.channel_groups_cache.keys())
            self.logger.info(f"  Scanning {len(channel_ids)} channels for changes…")

            for cid in channel_ids:
                if not cid:
                    continue

                # ── Per-channel change window ────────────────────────────────
                chan_key = generate_record_sync_point_key(
                    RecordType.MESSAGE.value, "changes", cid
                )
                last = await self.audit_log_sync_point.read_sync_point(chan_key)

                oldest_ts: Optional[str] = None
                if last and last.get("last_check_time"):
                    # Slack ts is canonical "<seconds>.<6-digit microseconds>";
                    # str(float) can produce 7+ decimals (e.g.
                    # "1777530605.9567418") which Slack's `oldest`/`latest`
                    # parser silently rejects (success=True, msg_count=0).
                    oldest_ts = f"{last['last_check_time'] / 1000.0:.6f}"
                else:
                    oldest_ts = sync_window_ts

                self.logger.debug(
                    f"  [{cid}] window: "
                    f"{'ts=' + oldest_ts if oldest_ts else 'full (no window limit)'} → now"
                )

                try:
                    count = await self._check_channel_changes(cid, oldest_ts)
                    total_updated += count
                    # Only persist checkpoint after a fully-successful scan so that
                    # a partial failure retries from the old window on the next run.
                    await self.audit_log_sync_point.update_sync_point(
                        chan_key, {"last_check_time": now_ms}
                    )
                except Exception as exc:
                    log_skipped_part(
                        self.logger, exc, f"Change detection failed for {cid}: {exc}"
                    )
                    # Do NOT update checkpoint — next run will retry from old window.

            self.logger.info(f"✅ Change detection — {total_updated} records updated")

        except Exception as exc:
            log_skipped_part(self.logger, exc, f"❌ Change detection failed: {exc}")

    async def _refresh_user_caches(self) -> None:
        """
        Re-sync user caches from the DB without hitting the Slack API.
        Called at the start of change detection to capture any users
        added after the initial _sync_users() phase.
        """
        try:
            all_users = await self.data_entities_processor.get_all_app_users(
                connector_id=self.connector_id
            )
            for u in all_users:
                if u.source_user_id:
                    if u.email:
                        self.user_id_to_email_cache.setdefault(
                            u.source_user_id, u.email
                        )
                    if u.id:
                        self.user_id_to_internal_id_cache.setdefault(
                            u.source_user_id, u.id
                        )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_refresh_user_caches: {exc}")

    async def _find_burst_record_by_message_ts(
        self, channel_id: str, ts: str
    ) -> Optional[MessageRecord]:
        """
        Find the burst MessageRecord that contains the message with the given ts.

        Delegates to the data-store abstraction layer so that the query is
        properly encapsulated in the provider (ArangoDB / Neo4j) rather than
        in the connector.

        Returns None if no such record exists (e.g. the message is standalone).
        """
        try:
            async with self.data_store_provider.transaction() as tx:
                return await tx.find_slack_burst_record_by_ts(
                    connector_id=self.connector_id,
                    channel_id=channel_id,
                    ts=ts,
                )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"_find_burst_record_by_message_ts({ts}): {exc}")
            return None

    async def _check_channel_changes(
        self, channel_id: str, oldest_ts: Optional[str]
    ) -> int:
        """
        Fully-paginated change scan for one channel within [oldest_ts, now].

        Handles:
          A) Single-message record edited  → rebuild block_containers, republish
          B) Burst member edited           → find burst, update block, republish
          C) Newly-threaded / grown thread → create or update thread RecordGroup
          D) ``message_changed`` subtype   → unwrap inner message, treat as edit

        Skips (non-actionable events in history):
          - Bot-only messages (no human ``user`` field)
          - System event messages (join, leave, archive, pin, reminder …)
          - ``message_deleted`` events
          - Thread replies (``thread_ts != ts``): replies are processed via
            ``_handle_new_thread`` which fetches them from the thread directly.

        Pagination:
          Iterates through ALL pages returned by ``conversations.history`` using
          the ``next_cursor`` from ``response_metadata``.  Each page acquires
          the rate limiter independently so we never exceed Slack's tier limits.

        Returns:
          Count of records that were updated (Cases A + B).
        """
        bot_messages_enabled = self.indexing_filters.is_enabled(
            IndexingFilterKey.BOT_MESSAGES
        )
        # `bot_message` subtype is dropped only when the user disabled bot
        # indexing — otherwise bot edits and bot-parent thread growth must
        # be detected by this scan.
        SKIP_SUBTYPES_BASE: frozenset = frozenset({
            "channel_join",        "channel_leave",
            "channel_archive",     "channel_unarchive",
            "channel_name",        "channel_purpose",      "channel_topic",
            "group_join",          "group_leave",
            "group_archive",       "group_unarchive",
            "group_name",          "group_purpose",        "group_topic",
            "file_comment",        "pinned_item",          "unpinned_item",
            "reminder_add",        "reminder_delete",
            "slackbot_response",   "thread_broadcast",
        })
        SKIP_SUBTYPES: frozenset = (
            SKIP_SUBTYPES_BASE
            if bot_messages_enabled
            else SKIP_SUBTYPES_BASE | {"bot_message"}
        )

        # Permanent errors that mean we should stop and not retry for this channel
        TERMINAL_ERRORS: frozenset = frozenset({
            "channel_not_found", "not_in_channel", "is_archived",
            "missing_scope", "invalid_auth", "account_inactive",
        })

        updated = 0
        cursor: Optional[str] = None
        page   = 0

        # Stable upper-bound for the window — avoids fetching messages posted
        # mid-run that have not yet been processed by the messages sync phase.
        # `f"{...:.6f}"` matches Slack's canonical ts format; `str(time.time())`
        # can emit 7 decimals, which the API silently rejects.
        now_ts = f"{time.time():.6f}"

        while True:
            page += 1
            await self.rate_limiter.acquire(Tier.T3)
            ds = await self._fresh_datasource()

            try:
                hist_kwargs: dict[str, Any] = dict(
                    channel=channel_id,
                    latest=now_ts,
                    limit=200,
                    cursor=cursor,
                )
                if oldest_ts:
                    hist_kwargs["oldest"] = oldest_ts
                resp = await ds.conversations_history(**hist_kwargs)
            except Exception as exc:
                log_skipped_part(
                    self.logger, exc, f"conversations.history page {page} for {channel_id}: {exc}",
                )
                break

            if not resp or not resp.success:
                error = getattr(resp, "error", "unknown") if resp else "no_response"
                if error in TERMINAL_ERRORS:
                    self.logger.warning(
                        f"Channel {channel_id} skipped in change detection: {error}"
                    )
                else:
                    self.logger.warning(
                        f"conversations.history({channel_id}) page {page} → {error}"
                    )
                break

            msgs: list[dict[str, Any]] = resp.data.get("messages", [])
            if not msgs:
                break

            self.logger.debug(
                f"  [{channel_id}] page {page}: {len(msgs)} messages"
            )

            for md in msgs:
                ts = md.get("ts")
                if not ts:
                    continue

                subtype: str = md.get("subtype", "")

                # ── D: unwrap message_changed events ──────────────────────
                # Rarely appears in conversations.history but handle defensively.
                if subtype == "message_changed":
                    inner = md.get("message") or {}
                    if inner:
                        md      = inner
                        ts      = md.get("ts", ts)
                        subtype = md.get("subtype", "")

                # ── Skip non-content messages ──────────────────────────────
                if subtype in SKIP_SUBTYPES:
                    continue

                # Pure bot messages (bot_id without user): dropped only when
                # bot indexing is off. With the filter on, treat them like
                # user messages so edits / thread growth flow through.
                if (
                    app_posted(md)
                    and not md.get("user")
                    and not bot_messages_enabled
                ):
                    continue

                # Skip deleted messages
                if subtype == "message_deleted":
                    continue

                # Skip thread replies — they live inside threads, not channel history.
                # The parent message check (Case C) will pull all replies via
                # conversations.replies when it detects reply_count > 0.
                if md.get("thread_ts") and md.get("thread_ts") != ts:
                    continue


                if not bot_messages_enabled and app_posted(md):
                    continue

                try:
                    # ── A / B: edits ───────────────────────────────────────
                    if self._is_edited(md):
                        updated += await self._handle_edited_message(
                            md, channel_id, ts
                        )

                    # ── C: newly-threaded or grown thread ──────────────────
                    # reply_count > 0 and thread_ts == ts → this is a thread root.
                    if md.get("reply_count", 0) > 0 and md.get("thread_ts") == ts:
                        await self._handle_new_thread(md, channel_id, ts)

                except Exception as exc:
                    log_skipped_part(
                        self.logger, exc, f"Change check ts={ts} in {channel_id}: {exc}",
                    )

            # ── Advance pagination cursor ──────────────────────────────────
            cursor = (
                resp.data.get("response_metadata", {}).get("next_cursor") or ""
            )
            if not cursor:
                break

        return updated

    def _is_edited(self, md: dict[str, Any]) -> bool:
        return "edited" in md

    async def _handle_edited_message(
        self, md: dict[str, Any], channel_id: str, ts: str
    ) -> int:
        """
        Handle an edited Slack message.  Returns 1 if a record was updated, else 0.

        Case A: standalone single-message record (external_record_id == ts).
        Case B: message is a member of a burst record (start_ts ≤ ts ≤ end_ts).

        In both cases we build a fresh, properly-typed MessageRecord so that
        ``to_kafka_record()`` works and the DB is force-updated via a synthetic
        ``external_revision_id``.
        """
        # ── Case A: standalone single-message record ──────────────────────
        existing_base: Optional[Record] = None
        try:
            existing_base = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=ts
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"DB lookup for ts={ts}: {exc}")
            return 0

        if existing_base:
            if not self._record_changed(md, existing_base):
                return 0

            rg_id = getattr(existing_base, "record_group_id", None)
            # Pass the root explicitly: for a threaded message rg_id is the
            # *thread* group, and _root_rg_id's channel_groups_map fallback
            # would then persist the thread as its own root. A stored wrong
            # value is worse than none — _derive_group_root only fills a root
            # in when one is absent, so the backfill could not repair it.
            ctx   = self._make_ctx(
                channel_id,
                rg_id,
                root_rg_id=await self._reindex_root_rg_id(existing_base, channel_id),
                root_resolved=True,
            )
            text  = self._replace_mentions_in_text(
                md.get("text", ""), ctx.user_id_to_name, ctx.channel_id_to_name
            )
            bc = self._build_single_block_containers(md, ctx)

            src_ts_ms = int(float(ts) * 1000)
            is_edited = "edited" in md
            upd_ts_ms = src_ts_ms
            if is_edited:
                raw_ets = md.get("edited", {}).get("ts")
                if raw_ets:
                    upd_ts_ms = int(float(raw_ets) * 1000)

            channel_name = ctx.channel_id_to_name.get(ctx.channel_id, ctx.channel_id)
            updated_rec = MessageRecord(
                id=existing_base.id,
                org_id=self.data_entities_processor.org_id,
                record_name=f"{channel_name}_{self._slack_ts_to_utc_label(ts)}",
                record_type=RecordType.MESSAGE,
                external_record_id=ts,
                external_record_group_id=channel_id,
                record_group_id=rg_id,
                root_record_group_id=self._root_rg_id(ctx),
                version=existing_base.version + 1,
                external_revision_id=str(get_epoch_timestamp_in_ms()),
                origin=OriginTypes.CONNECTOR,
                connector_name=Connectors.SLACK_WORKSPACE,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                weburl=existing_base.weburl,
                source_created_at=existing_base.source_created_at or src_ts_ms,
                source_updated_at=upd_ts_ms,
                content=text,
                in_thread=is_thread_reply(md),
                is_edited=is_edited,
                start_ts=ts,
                end_ts=ts,
                inherit_permissions=True,
                preview_renderable=False,
                block_containers=bc,
                mentioned_user_ids=self._extract_user_mentions(md.get("text", "")),
                mentioned_group_ids=self._extract_channel_mentions(md.get("text", "")),
                involved_user_source_ids=[md.get("user", "")] if md.get("user") else [],
                authors=message_authors([md], ctx.user_id_to_email, ctx.user_id_to_name),
                **message_flags([md]),
                **message_app_fields([md]),
                related_external_records=self._related_for_messages([md]),
            )
            await self.data_entities_processor.on_record_content_update(updated_rec)
            return 1

        # ── Case B: message is a member of a burst record ─────────────────
        burst_rec = await self._find_burst_record_by_message_ts(channel_id, ts)
        if not burst_rec:
            return 0  # message not yet synced — nothing to update

        ctx = self._make_ctx(channel_id, burst_rec.record_group_id)

        # Fetch all messages in the burst window from Slack and rebuild block_containers
        # (block_containers are NOT stored in the DB; we must reconstruct them).
        try:
            await self.rate_limiter.acquire(Tier.T3)
            ds   = await self._fresh_datasource()
            resp = await ds.conversations_history(
                channel=channel_id,
                oldest=burst_rec.start_ts,
                latest=burst_rec.end_ts,
                inclusive=True,
                limit=200,
            )
            if not resp or not resp.success:
                self.logger.warning(
                    f"Could not fetch burst messages for channel={channel_id} "
                    f"ts={ts}; skipping burst update"
                )
                return 0

            burst_msgs = sorted(
                [
                    m for m in resp.data.get("messages", [])
                    if (
                        m.get("ts")
                        and burst_rec.start_ts <= m["ts"] <= burst_rec.end_ts
                    )
                ],
                key=lambda m: m["ts"],
            )
        except Exception as exc:
            log_skipped_part(self.logger, exc, f"Fetching burst messages for ts={ts}: {exc}")
            return 0

        if not burst_msgs:
            return 0

        # Rebuild the block_containers with the updated message content
        bc = self._build_burst_block_containers(
            burst_msgs, burst_rec.external_record_id, ctx
        )
        # Update aggregated content
        new_content = "\n\n".join(
            self._replace_mentions_in_text(
                m.get("text", ""), ctx.user_id_to_name, ctx.channel_id_to_name
            )
            for m in burst_msgs if m.get("text")
        )
        burst_rec.content       = new_content
        burst_rec.block_containers = bc
        # Rebuilt from every message, as the links are: saving drops the ones left out.
        burst_rec.related_external_records = self._related_for_messages(burst_msgs)
        set_message_app_fields(burst_rec, burst_msgs)
        burst_rec.version      += 1
        # Synthetic revision forces _handle_updated_record to DB-upsert
        burst_rec.external_revision_id = str(get_epoch_timestamp_in_ms())

        await self.data_entities_processor.on_record_content_update(burst_rec)
        return 1


    def _root_rg_id(self, ctx: ProcessingContext) -> Optional[str]:
        """Channel record group id: the root of a Slack record's group chain."""
        if ctx.root_resolved:
            return ctx.root_rg_id
        return ctx.root_rg_id or ctx.channel_groups_map.get(ctx.channel_id)

    async def _reindex_root_rg_id(
        self, rec: Record, external_group_id: str
    ) -> Optional[str]:
        """Root (channel) group for a record being reindexed.

        A threaded record's ``record_group_id`` is its thread group, so the
        ``channel_groups_map`` fallback in :meth:`_root_rg_id` would publish the
        thread as its own root; container filtering drops a root-scoped
        connector's descendants, so the record would then vanish from search.
        Records written before ``rootRecordGroupId`` existed have none stored.
        """
        stored = getattr(rec, "root_record_group_id", None)
        if stored:
            return stored
        cid = self._channel_ext_id(external_group_id)
        return (await self._channel_group_map([cid])).get(cid)

    def _make_ctx(
        self,
        channel_id: str,
        rg_id: Optional[str],
        root_rg_id: Optional[str] = None,
        root_resolved: bool = False,
    ) -> ProcessingContext:
        return ProcessingContext(
            channel_id=channel_id,
            channel_groups_map={channel_id: rg_id} if rg_id else {},
            root_rg_id=root_rg_id,
            root_resolved=root_resolved,
            user_id_to_email=dict(self.user_id_to_email_cache),
            user_id_to_name=dict(self.user_id_to_name_cache),
            channel_id_to_name=dict(self.channel_id_to_name_cache),
            rate_limiter=self.rate_limiter,
        )

    async def _handle_new_thread(
        self, md: dict[str, Any], channel_id: str, ts: str
    ) -> Optional[bool]:
        """
        Handle a thread root discovered during change detection.

        Returns False when the thread's replies could not all be read, so
        the thread-growth scan must not advance its checkpoint, and None when
        Slack refused them (the stored records were kept).

        Decision is gated on the per-thread sync_point, not on whether the
        thread RecordGroup node already exists. A full sync deletes sync_points
        (and sync edges) but keeps RG nodes; gating on RG existence would
        silently take the incremental path on full sync and leave the RG's
        edges (BELONGS_TO / INHERIT_PERMISSIONS / PERMISSION) unrecreated.

        sync_point absent  → _process_thread: re-emits the RG and refetches
                             every reply, rebuilding all edges.
        sync_point present → incremental: only fetch replies newer than the
                             stored ts.
        """
        rg_id: Optional[str] = None
        try:
            existing_rg_chan = await self.data_entities_processor.get_record_group_by_external_id(
                connector_id=self.connector_id,
                external_id=channel_id,
            )
            if existing_rg_chan:
                rg_id = existing_rg_chan.id
        except Exception:
            pass

        ctx = self._make_ctx(channel_id, rg_id)

        thread_sp_key = generate_record_sync_point_key(
            RecordType.MESSAGE.value, "slack_thread", f"{channel_id}_{ts}"
        )

        sp_data = await self.audit_log_sync_point.read_sync_point(thread_sp_key)
        last_reply_ts = (sp_data or {}).get("last_reply_ts")

        # The look-back lists threads already read; only one with a reply newer
        # than its checkpoint needs its replies fetched again, or one that lost
        # messages since, which is read in full so the lost ones are deleted.
        latest_reply = md.get("latest_reply")
        lost_messages = bool(last_reply_ts) and self._thread_lost_messages(md, sp_data or {})
        if (
            last_reply_ts and latest_reply and not lost_messages
            and float(latest_reply) <= float(last_reply_ts)
        ):
            return True

        # If we have a checkpoint, look up the thread RG arango id for the
        # incremental path. Failure here is fatal for the incremental branch
        # (we'd publish bursts with an empty record_group_id), so we fall
        # through to the full path on lookup error.
        thread_rg_id = ""
        if last_reply_ts:
            try:
                existing_rg = await self.data_entities_processor.get_record_group_by_external_id(
                    connector_id=self.connector_id,
                    external_id=f"thread_{channel_id}_{ts}",
                )
                if existing_rg:
                    thread_rg_id = existing_rg.id or ""
            except Exception as exc:
                log_skipped_part(self.logger, exc, f"[ThreadGrowth] RG lookup for thread {ts}: {exc}")

        # No checkpoint, or checkpoint exists but RG node missing/lookup
        # failed (orphan sync_point) ⇒ full path that rebuilds the RG.
        if not last_reply_ts or not thread_rg_id or lost_messages:
            self.logger.debug(
                f"[ThreadGrowth] Fresh sync for thread ts={ts}, channel={channel_id}, "
                f"reply_count={md.get('reply_count')}, channel_rg_id={rg_id}"
            )
            replies_complete = await self._process_thread(md, ctx, rg_id)
            if replies_complete is None:
                return None
            if not replies_complete:
                self.logger.warning(
                    f"[ThreadGrowth] Thread checkpoint NOT updated for ts={ts}, "
                    f"channel={channel_id}: replies were only partly fetched"
                )
                return False

            await self.audit_log_sync_point.update_sync_point(
                thread_sp_key, self._thread_sync_point_value(
                    md, md.get("latest_reply") or ts, parent_dropped=True,
                ),
            )
            return True

        # ── Incremental ───────────────────────────────────────────────────
        replies_complete = await self._process_thread_incremental(
            md, ctx, thread_rg_id, last_reply_ts,
        )
        if replies_complete is None:
            return None
        if not replies_complete:
            self.logger.warning(
                f"[ThreadGrowth] Thread checkpoint NOT updated for ts={ts}, "
                f"channel={channel_id}: replies were only partly fetched"
            )
            return False

        await self.audit_log_sync_point.update_sync_point(
            thread_sp_key, self._thread_sync_point_value(
                md, md.get("latest_reply") or last_reply_ts,
                parent_dropped=bool((sp_data or {}).get("parent_deleted")),
            ),
        )
        return True

    def _thread_sync_point_value(
        self, parent: dict[str, Any], latest_reply: str, *, parent_dropped: bool,
    ) -> dict[str, Any]:
        """The thread's sync point, with what tells a later sync that the thread lost
        messages: its reply count, and whether its records already left out a deleted
        parent. A deleted parent only an incremental read saw is not marked, so the next
        scan reads the thread in full and drops the parent's text."""
        value: dict[str, Any] = {
            "last_reply_ts": latest_reply, "parent_deleted": is_tombstone(parent) and parent_dropped,
        }
        if isinstance(parent.get("reply_count"), int):
            value["reply_count"] = parent["reply_count"]
        return value

    async def _thread_had_replies(self, channel_id: str, ts: str) -> bool:
        """Whether the thread's sync point says an earlier read saw replies in it."""
        sp_data = await self.audit_log_sync_point.read_sync_point(generate_record_sync_point_key(
            RecordType.MESSAGE.value, "slack_thread", f"{channel_id}_{ts}"
        ))
        stored_count = self._stored_reply_count(sp_data or {}, ts)
        return stored_count is not None and stored_count > 0

    @staticmethod
    def _stored_reply_count(sync_point: dict[str, Any], thread_ts: Optional[str]) -> Optional[int]:
        """The reply count the thread's sync point stored. One written before the count was
        stored says only that the thread had a reply (a last reply after the parent): at
        least 1. None when the sync point says neither."""
        stored_count = sync_point.get("reply_count")
        if isinstance(stored_count, int):
            return stored_count
        read_to = sync_point.get("last_reply_ts")
        if read_to and thread_ts and float(read_to) > float(thread_ts):
            return 1
        return None

    @staticmethod
    def _thread_lost_messages(parent: dict[str, Any], sync_point: dict[str, Any]) -> bool:
        """Whether a thread read before lost a reply or its parent since: fewer replies than
        stored, a latest reply older than the one read, or a parent deleted since. A sync
        point written before the reply count was stored tells only a thread with no reply
        left from fewer replies (``_stored_reply_count``)."""
        stored_count = SlackConnector._stored_reply_count(sync_point, parent.get("ts"))
        count = parent.get("reply_count")
        if isinstance(stored_count, int) and isinstance(count, int) and count < stored_count:
            return True
        latest, read_to = parent.get("latest_reply"), sync_point.get("last_reply_ts")
        if latest and read_to and float(latest) < float(read_to):
            return True
        return is_tombstone(parent) and not sync_point.get("parent_deleted")

    def _record_changed(
        self, md: dict[str, Any], existing: Any
    ) -> bool:
        """Return True if any detectable field has changed since last sync."""
        # Edit newly detected
        if "edited" in md and not getattr(existing, "is_edited", False):
            return True
        # Re-edit detected via Slack edited timestamp vs stored source_updated_at
        if "edited" in md:
            raw_ets = md.get("edited", {}).get("ts")
            if raw_ets:
                edited_ms = int(float(raw_ets) * 1000)
                existing_ts = (
                    getattr(existing, "source_updated_at", None)
                    or getattr(existing, "source_created_at", None)
                )
                if existing_ts is None or edited_ms > existing_ts:
                    return True
        return False

    # =========================================================================
    # 8.  DB / cache helpers
    # =========================================================================

    async def _channel_group_map(
        self, channel_ids: list[str]
    ) -> dict[str, str]:
        """
        Return channel_id → RecordGroup._key for the given channels.
        Serves from cache first; falls back to a single DB transaction
        for any cache misses.
        """
        result:   dict[str, str] = {}
        uncached: list[str]      = []

        for cid in channel_ids:
            if cid in self.channel_groups_cache:
                result[cid] = self.channel_groups_cache[cid]
            else:
                uncached.append(cid)

        if uncached:
            try:
                for cid in uncached:
                    rg = await self.data_entities_processor.get_record_group_by_external_id(
                        connector_id=self.connector_id, external_id=cid
                    )
                    if rg:
                        result[cid] = rg.id
                        self.channel_groups_cache[cid] = rg.id
            except Exception as exc:
                log_skipped_part(self.logger, exc, f"_channel_group_map DB fallback: {exc}")

        return result

    # =========================================================================
    # 8b. Channel filter cache helpers
    # =========================================================================

    @staticmethod
    def _is_invalid_cursor_error(error: Optional[str]) -> bool:
        if not error:
            return False
        err = error.lower()
        return "invalid_cursor" in err or "no longer valid" in err

    async def _populate_channel_filter_cache(self) -> None:
        """Fetch all channels from Slack and rebuild the in-memory filter cache.
        """
        # Fast path: another coroutine is already rebuilding — wait for it.
        if self._cache_rebuild_event is not None:
            await self._cache_rebuild_event.wait()
            return

        self._cache_rebuild_event = asyncio.Event()
        try:
            tmp: dict[str, dict[str, str]] = {}
            cursor: Optional[str] = None

            while True:
                await self.rate_limiter.acquire(Tier.T2)
                ds = await self._fresh_datasource()
                resp = await ds.conversations_list(
                    types="public_channel,private_channel",
                    limit=PAGE_SIZE_CHANNELS,
                    cursor=cursor,
                )

                if not resp or not resp.success:
                    error = getattr(resp, "error", "no response") if resp else "no response"
                    raise RuntimeError(f"conversations.list cache rebuild failed: {error}")

                data = resp.data or {}
                for ch in data.get("channels", []):
                    cid = ch.get("id")
                    if not cid:
                        continue
                    tmp[cid] = {
                        "id": cid,
                        "label": ch.get("name") or f"Channel: {cid}",
                    }

                cursor = data.get("response_metadata", {}).get("next_cursor") or None
                if not cursor:
                    break

            # Atomic swap — readers never observe a partially-empty cache.
            self.channel_filter_cache = tmp
            self.logger.info(
                "Channel filter cache rebuilt: %d channels", len(self.channel_filter_cache)
            )
        finally:
            # Always signal waiters (even on error) and reset the sentinel so
            # the next caller can trigger a fresh rebuild if needed.
            ev = self._cache_rebuild_event
            self._cache_rebuild_event = None
            ev.set()

    # =========================================================================
    # 9.  Text extraction utilities
    # =========================================================================

    @staticmethod
    def _extract_user_mentions(text: str) -> list[str]:
        """Extract Slack user IDs from <@U…> / <@W…> / <@U…|label> syntax."""
        return re.findall(r"<@([UW]\w+)(?:\|[^>]+)?>", text)

    async def _warm_user_cache_for_messages(
        self,
        msgs: list[dict[str, Any]],
        ctx: Optional[ProcessingContext] = None,
    ) -> None:
        """Resolve mention IDs missing from the name cache via ``users.info``.

        ``users.list`` doesn't return external Slack-Connect users and historic
        runs may have skipped emailless users, so mentions of those users
        otherwise embed as raw ``@U…`` IDs. Fan out a single ``users.info``
        per unknown ID under the Tier-4 limiter and update both the instance
        cache and the per-batch ``ProcessingContext`` snapshot so block-building
        within the same batch sees the freshly-resolved names.
        """
        seen_names = self.user_id_to_name_cache
        ctx_names = ctx.user_id_to_name if ctx is not None else None
        ctx_emails = ctx.user_id_to_email if ctx is not None else None
        unknown: set[str] = set()
        for m in msgs:
            candidate_ids: set[str] = set()
            author_uid = m.get("user")
            if author_uid:
                candidate_ids.add(author_uid)
            candidate_ids.update(self._extract_user_mentions(m.get("text") or ""))
            for uid in candidate_ids:
                has_name = uid in seen_names or (ctx_names is not None and uid in ctx_names)
                has_email = bool(
                    self.user_id_to_email_cache.get(uid)
                    or (ctx_emails is not None and ctx_emails.get(uid))
                )
                if has_name and has_email:
                    continue
                unknown.add(uid)

        if not unknown:
            return

        sem = asyncio.Semaphore(MAX_CONCURRENT_USER_INFO)
        resolved: dict[str, tuple[Optional[str], Optional[str]]] = {}

        async def _fetch(uid: str) -> None:
            async with sem:
                try:
                    await self.rate_limiter.acquire(Tier.T4)
                    ds = await self._fresh_datasource()
                    resp = await ds.users_info(user=uid)
                except Exception as exc:
                    self.logger.debug(f"users.info({uid}) failed: {exc}")
                    return
                if not resp or not resp.success:
                    return
                u = (resp.data or {}).get("user", {}) or {}
                profile = u.get("profile", {}) or {}
                name = (
                    profile.get("real_name")
                    or profile.get("display_name")
                    or u.get("name")
                )
                email = (profile.get("email") or "").strip() or None
                if name or email:
                    resolved[uid] = (name, email)

        await asyncio.gather(*(_fetch(uid) for uid in unknown))

        for uid, (name, email) in resolved.items():
            if name:
                self.user_id_to_name_cache[uid] = name
                if ctx is not None:
                    ctx.user_id_to_name[uid] = name
            if email:
                self.user_id_to_email_cache.setdefault(uid, email)
                if ctx is not None:
                    ctx.user_id_to_email.setdefault(uid, email)

    @staticmethod
    def _extract_channel_mentions(text: str) -> list[str]:
        """Extract Slack channel IDs from <#C…> / <#G…> syntax."""
        return re.findall(r"<#([CG]\w+)(?:\|[^>]+)?>", text)

    def _replace_mentions_in_text(
        self,
        text: str,
        user_id_to_name: dict[str, str],
        channel_id_to_name: dict[str, str],
    ) -> str:
        """
        Replace Slack mention syntax with actual names:
        - <@U09AEBH69JS> → @John Doe (or @email if name not available)
        - <#C123|general> → #general
        - <#C123> → #Channel Name

        Args:
            text: Original message text with Slack mention syntax
            user_id_to_name: Mapping of Slack user_id → user name
            channel_id_to_name: Mapping of Slack channel_id → channel name

        Returns:
            Text with mentions replaced by names
        """
        if not text:
            return text

        # Replace user mentions: <@U09AEBH69JS> or <@U09AEBH69JS|display_name>
        def replace_user_mention(match) -> str:
            user_id = match.group(1)
            display_name = match.group(2) if match.group(2) else None

            # Use display name from mention if available, otherwise lookup in cache
            if display_name:
                return f"@{display_name}"

            # Lookup user name in cache
            name = user_id_to_name.get(user_id)
            if name:
                return f"@{name}"

            # Fallback to email if available
            email = self.user_id_to_email_cache.get(user_id)
            if email:
                return f"@{email}"

            # Final fallback: keep the user ID (log warning for cache miss)
            self.logger.debug(f"User mention cache miss for user_id: {user_id}")
            return f"@{user_id}"

        # Pattern: <@U09AEBH69JS> or <@U09AEBH69JS|display_name>
        text = re.sub(r"<@([UW]\w+)(?:\|([^>]+))?>", replace_user_mention, text)

        # Replace channel mentions: <#C123> or <#C123|channel-name>
        def replace_channel_mention(match) -> str:
            channel_id = match.group(1)
            display_name = match.group(2) if match.group(2) else None

            # Use display name from mention if available
            if display_name:
                return f"#{display_name}"

            # Lookup channel name in cache
            name = channel_id_to_name.get(channel_id)
            if name:
                return f"#{name}"

            # Fallback: keep the channel ID (log warning for cache miss)
            self.logger.debug(f"Channel mention cache miss for channel_id: {channel_id}")
            return f"#{channel_id}"

        # Pattern: <#C123> or <#C123|channel-name>
        return re.sub(r"<#([CG]\w+)(?:\|([^>]+))?>", replace_channel_mention, text)


    @staticmethod
    def _extract_urls(text: str) -> list[str]:
        """Extract HTTP/HTTPS URLs from both Slack mrkdwn and plain text."""
        return [
            m[0] or m[1]
            for m in re.findall(r"<(https?://[^>|]+)(?:\|[^>]+)?>|(https?://\S+)", text)
            if m[0] or m[1]
        ]

    def _related_for_messages(self, msgs: list[dict[str, Any]]) -> list[RelatedExternalRecord]:
        """The records these messages link to, named by address.

        Saved on the message record, so the message is joined to the pull request,
        ticket or page it pastes, in whichever connector holds it (see
        ``record_links``). Built from every message the record holds: saving the
        record drops the links left out.
        """
        return related_for_urls([
            url for msg in msgs for url in self._extract_urls(msg.get("text", ""))
        ])

    async def _note_app_skip(self, msg: dict[str, Any]) -> None:
        """An app-only message left with no record: the bound falls to its conversation's start, since a thread is read
        only by a run that reads from at or before its first message. A lower bound is written before this returns, so
        no exit of the caller, a failed page included, loses it; a failed write raises ``AppSkipBoundNotStoredError``
        and stops the run. Written only when it falls, under one lock across the channels synced side by side, so a
        higher value never lands after a lower one."""
        start = msg.get("thread_ts") or msg.get("ts")
        try:
            start_ms = int(float(start) * 1000)
        except (TypeError, ValueError):
            return
        if start_ms <= 0:
            return
        async with self._app_skip_lock():
            if self._app_skip_from is None or start_ms < self._app_skip_from:
                self._app_skip_from = start_ms
            if self._app_skip_from_stored is not None and start_ms >= self._app_skip_from_stored:
                return
            try:
                await self.data_entities_processor.lower_app_messages_skipped_from(self.connector_id, start_ms)
            except Exception as exc:
                raise AppSkipBoundNotStoredError("app message skip bound not stored") from exc
            self._app_skip_from_stored = start_ms

    def _app_skip_lock(self) -> asyncio.Lock:
        lock = self.__dict__.get("_app_skip_write_lock")
        if lock is None:
            lock = self.__dict__["_app_skip_write_lock"] = asyncio.Lock()
        return lock

    async def _settle_app_messages_mark(self) -> None:
        """After a run with app messages indexed: clear the mark and its bound together when this run read every
        conversation from before the bound (no bound: no app-only message was ever left out); else keep both and
        tell the admin how to read them back. Where Slack hid history (a plan limit), no sync reads it back and both
        stay: Slack does not say how far back it hid, so the bound may lie there."""
        bound = self._app_skip_from_stored
        window_start = self.full_sync_coverage().window_start_ms
        read_all = self._read_every_message()
        limited = self._history_limited
        # Strictly before: Slack's ``oldest`` is exclusive, so a read from the bound itself leaves out a conversation
        # that starts on it, and the window's millisecond is floored, so the same millisecond may start after it.
        if read_all and not limited and (bound is None or (window_start is not None and window_start < bound)):
            try:
                await self.data_entities_processor.mark_app_messages_skipped(self.connector_id, skipped=False)
            except Exception as exc:
                # Both stay: answers on who posted keep saying they may miss app-only records.
                log_skipped_failure(
                    self.logger, "slack.app_messages_mark.not_cleared", exc, connector_id=self.connector_id,
                )
            return
        log_event(self.logger, "slack.app_messages_mark.kept", connector_id=self.connector_id,
                  skipped_from_ms=bound, window_start_ms=window_start, read_all=read_all, history_limited=limited)
        if read_all and not limited and bound is not None:
            since_day = datetime.fromtimestamp(bound / 1000, tz=timezone.utc).date()
            since = since_day.isoformat()
            # A day earlier: a read must start before the bound, and the setting's day may be read in another zone.
            read_from = (since_day - timedelta(days=1)).isoformat()
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=f"{self.display_name}: app messages since {since} are not indexed",
                message=(
                    f"{self.display_name}: messages posted only by apps since {since} were left out while app "
                    f"messages were not indexed, and this sync did not read back that far. Set \"Sync Messages From\" "
                    f"to {read_from} or earlier and run a full sync."
                ),
            )

    def _read_every_message(self) -> bool:
        """Whether this run read every conversation from its start, so app-only records an earlier run left out are
        stored now. A channel kept unread (refused, archived, gone, members not read) or a thread left pending is not
        read, though no read failed: the deletion coverage (``_full_sync_read_failed``) does not count those."""
        return not (self._read_from_sync_point or self._full_sync_read_failed or self._kept_channel_ids
                    or self._threads_left_pending)

    @staticmethod
    def _bot_display_name(msg: dict[str, Any]) -> Optional[str]:
        """Extract a human-readable bot name from a Slack message payload.

        Used when `user` is empty (e.g. incoming-webhook posts) so the
        message is still attributable in burst blocks and message records.
        """
        bp = msg.get("bot_profile") or {}
        name = bp.get("name") or msg.get("username")
        return name.strip() if isinstance(name, str) and name.strip() else None

    # =========================================================================
    # 10.  Link classification
    # =========================================================================

    @staticmethod
    def _classify_url(url: str) -> tuple[str, dict[str, Any]]:
        from urllib.parse import urlparse
        try:
            p    = urlparse(url)
            host = (p.hostname or "").lower()

            def _host_matches(h: str, *domains: str) -> bool:
                # Exact host or proper dot-prefixed subdomain only; prevents
                # spoofs like "evil-atlassian.net" or "github.com.attacker.io".
                return any(h == d or h.endswith("." + d) for d in domains)

            if _host_matches(host, "atlassian.net") or "jira" in host.split("."):
                m = re.search(r"/browse/([A-Z]+-\d+)", p.path)
                return "jira", {"ticket_key": m.group(1), "url": url} if m else {"url": url}

            if _host_matches(host, "github.com"):
                m = re.search(r"/([^/]+)/([^/]+)/(issues|pull)/(\d+)", p.path)
                if m:
                    return "github", {
                        "owner": m.group(1), "repo": m.group(2),
                        "type":  m.group(3), "number": m.group(4), "url": url,
                    }
                return "github", {"url": url}

            if _host_matches(host, "drive.google.com", "docs.google.com"):
                m = re.search(r"/d/([a-zA-Z0-9-_]+)", p.path)
                return "gdrive", {"file_id": m.group(1), "url": url} if m else {"url": url}

            return "web", {"url": url}
        except Exception:
            return "web", {"url": url}

    @staticmethod
    def _unfurl_data(url: str, msg: dict[str, Any]) -> dict[str, Any]:
        """Match a URL to its Slack attachment (unfurl) metadata."""
        for att in msg.get("attachments", []):
            from_url = att.get("from_url", "")
            if from_url == url or url in from_url:
                return {
                    "service_name": att.get("service_name"),
                    "title":        att.get("title"),
                    "text":         att.get("text"),
                    "image_url":    att.get("image_url"),
                    "fields":       att.get("fields", []),
                    "author_name":  att.get("author_name"),
                }
        return {}

    # =========================================================================
    # 11.  Streaming
    # =========================================================================

    async def stream_record(
        self,
        record:    Record,
        user_id:   Optional[str] = None,
        convertTo: Optional[str] = None,
    ) -> StreamingResponse:
        try:
            if record.record_type == RecordType.MESSAGE:
                content_bytes = await self._build_message_blocks_for_streaming(record)

                return StreamingResponse(
                    iter([content_bytes]),
                    media_type=MimeTypes.BLOCKS.value,
                    headers={"Content-Disposition":
                             f'inline; filename="msg_{record.external_record_id}.json"'}
                )

            if record.record_type == RecordType.FILE:
                return create_stream_record_response(
                    self._stream_file_bytes(record),
                    filename=record.record_name or record.external_record_id,
                    mime_type=record.mime_type,
                    fallback_filename=f"file_{record.id}",
                )

            if record.record_type == RecordType.LINK:
                # Stream link as markdown (same as Linear connector)
                if not record.weburl:
                    raise not_downloadable(
                        f"LinkRecord {record.external_record_id} has no URL to open.",
                        connector=self.display_name,
                    )
                link_name = record.record_name or "Link"
                markdown_content = f"# {link_name}\n\n[{record.weburl}]({record.weburl})"
                return StreamingResponse(
                    iter([markdown_content.encode("utf-8")]),
                    media_type=MimeTypes.MARKDOWN.value,
                    headers={
                        "Content-Disposition": f'inline; filename="{record.external_record_id}.md"'
                    },
                )

            raise HTTPException(400, f"Unsupported record type: {record.record_type}")

        except HTTPException:
            raise
        except Exception as exc:
            self.logger.error(f"stream_record failed: {exc}", exc_info=True)
            raise to_stream_error(exc, connector=self.display_name) from exc

    async def _build_message_blocks_for_streaming(
        self, record: MessageRecord
    ) -> bytes:
        """
        Rebuild a BlocksContainer on-demand for a message record and return
        serialised JSON bytes.  Handles burst, thread, and single-message
        record sub-types by fetching the relevant messages from the Slack API.
        """
        ext_id = record.external_record_id
        ch     = record.external_record_group_id
        if not ext_id or not ch:
            raise HTTPException(400, f"Missing id/channel for record {record.id}")

        ch = self._channel_ext_id(ch)

        rg_id = getattr(record, "record_group_id", None)
        ctx   = self._make_ctx(ch, rg_id)

        # ── Burst record: fetch messages in the time window ───────────────
        if ext_id.startswith("burst_"):
            start_ts = getattr(record, "start_ts", None)
            end_ts   = getattr(record, "end_ts", None)
            if not start_ts or not end_ts:
                raise HTTPException(400, f"Burst record {ext_id} missing start_ts/end_ts")

            window_msgs = await self._read_all_pages_for_streaming(
                "conversations_history",
                channel=ch, oldest=start_ts, latest=end_ts, inclusive=True,
            )
            burst_msgs = sorted(
                [m for m in window_msgs
                 if m.get("ts") and start_ts <= m["ts"] <= end_ts],
                key=lambda m: m["ts"],
            )
            if not burst_msgs:
                raise HTTPException(404, f"No messages found for burst: {ext_id}")

            await self._warm_user_cache_for_messages(burst_msgs, ctx)

            # Resolve file ChildRecords from DB, keyed by message ts
            file_children_by_ts: dict[str, list[ChildRecord]] = {}
            try:
                child_records = await self.data_entities_processor.get_records_by_parent(
                    connector_id=self.connector_id,
                    parent_external_record_id=ext_id,
                    record_type=RecordType.FILE.value,
                )
                ext_id_to_child: dict[str, ChildRecord] = {}
                for cr in (child_records or []):
                    ext_id_to_child[cr.external_record_id] = ChildRecord(
                        child_type=ChildType.RECORD, child_id=cr.id, child_name=cr.record_name
                    )
                for msg in burst_msgs:
                    mts = msg.get("ts", "")
                    for fd in msg.get("files", []):
                        fid = fd.get("id", "")
                        if fid in ext_id_to_child:
                            file_children_by_ts.setdefault(mts, []).append(ext_id_to_child[fid])
            except Exception:
                pass

            bc = self._build_burst_block_containers(
                burst_msgs, ext_id, ctx, file_child_records=file_children_by_ts
            )

        # ── Thread burst record: fetch thread replies in burst window ────
        elif ext_id.startswith("thread_burst_"):
            start_ts = getattr(record, "start_ts", None)
            end_ts   = getattr(record, "end_ts", None)
            thread_ts_val = getattr(record, "thread_id", None)
            if not start_ts or not end_ts or not thread_ts_val:
                raise HTTPException(
                    400,
                    f"Thread burst record {ext_id} missing start_ts/end_ts/thread_id",
                )

            window_msgs = await self._read_all_pages_for_streaming(
                "conversations_replies",
                channel=ch, ts=thread_ts_val, oldest=start_ts, latest=end_ts, inclusive=True,
            )
            burst_msgs = sorted(
                [m for m in window_msgs
                 if m.get("ts") and start_ts <= m["ts"] <= end_ts],
                key=lambda m: m["ts"],
            )
            if not burst_msgs:
                raise HTTPException(404, f"No messages found for thread burst: {ext_id}")

            await self._warm_user_cache_for_messages(burst_msgs, ctx)

            file_children_by_ts: dict[str, list[ChildRecord]] = {}
            try:
                child_records = await self.data_entities_processor.get_records_by_parent(
                    connector_id=self.connector_id,
                    parent_external_record_id=ext_id,
                    record_type=RecordType.FILE.value,
                )
                ext_id_to_child: dict[str, ChildRecord] = {}
                for cr in (child_records or []):
                    ext_id_to_child[cr.external_record_id] = ChildRecord(
                        child_type=ChildType.RECORD, child_id=cr.id, child_name=cr.record_name
                    )
                for msg in burst_msgs:
                    mts = msg.get("ts", "")
                    for fd in msg.get("files", []):
                        fid = fd.get("id", "")
                        if fid in ext_id_to_child:
                            file_children_by_ts.setdefault(mts, []).append(ext_id_to_child[fid])
            except Exception:
                pass

            bc = self._build_burst_block_containers(
                burst_msgs, ext_id, ctx, file_child_records=file_children_by_ts
            )

        # ── Single message record ─────────────────────────────────────────
        else:
            await self.rate_limiter.acquire(Tier.T3)
            ds   = await self._fresh_datasource(retry_rate_limits=False)
            resp = await ds.conversations_history(
                channel=ch, oldest=ext_id, latest=ext_id,
                inclusive=True, limit=1,
            )
            msg = None
            if resp and resp.success:
                msgs = resp.data.get("messages", [])
                if msgs:
                    msg = msgs[0]

            if not msg:
                tid = getattr(record, "thread_id", None)
                if tid and tid != ext_id:
                    await self.rate_limiter.acquire(Tier.T3)
                    resp = await (await self._fresh_datasource(retry_rate_limits=False)).conversations_replies(
                        channel=ch, ts=tid, oldest=ext_id, latest=ext_id,
                        inclusive=True, limit=1,
                    )
                    if resp and resp.success:
                        msgs = resp.data.get("messages", [])
                        if msgs:
                            msg = msgs[0]

            if not msg:
                # Only an empty result from a *successful* fetch means the
                # message is gone; a failed call says nothing about that.
                if not resp or not resp.success:
                    raise slack_stream_error(resp, connector=self.display_name)
                raise HTTPException(404, f"Message not found: {ext_id}")

            await self._warm_user_cache_for_messages([msg], ctx)

            # Resolve file ChildRecords
            file_children: list[ChildRecord] = []
            try:
                child_records = await self.data_entities_processor.get_records_by_parent(
                    connector_id=self.connector_id,
                    parent_external_record_id=ext_id,
                    record_type=RecordType.FILE.value,
                )
                for cr in (child_records or []):
                    file_children.append(
                        ChildRecord(child_type=ChildType.RECORD, child_id=cr.id, child_name=cr.record_name)
                    )
            except Exception:
                pass

            bc = self._build_single_block_containers(
                msg, ctx, children_records=file_children or None
            )

        blocks_json = bc.model_dump_json(indent=2, exclude_none=True)
        return blocks_json.encode("utf-8")

    async def _read_all_pages_for_streaming(
        self, method: str, **params: Any,  # noqa: ANN401 - any Slack method parameter
    ) -> list[dict[str, Any]]:
        """Every message ``method`` returns for ``params``, read to the last page.

        A conversation record has no cap on its message count, and one page would
        drop its earliest messages from the rebuilt record. A failed page raises the
        mapped source error.
        """
        messages: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            await self.rate_limiter.acquire(Tier.T3)
            ds   = await self._fresh_datasource(retry_rate_limits=False)
            resp = await getattr(ds, method)(**params, limit=PAGE_SIZE_MESSAGES, cursor=cursor)
            if not resp or not resp.success:
                raise slack_stream_error(resp, connector=self.display_name)
            messages.extend(resp.data.get("messages", []))
            cursor = (resp.data.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                return messages

    async def _stream_file_bytes(
        self, record: FileRecord
    ) -> AsyncGenerator[bytes, None]:
        fid = record.external_record_id
        if not fid:
            raise HTTPException(400, f"No file ID for {record.id}")

        await self.rate_limiter.acquire(Tier.T4)
        ds   = await self._fresh_datasource(retry_rate_limits=False)
        info = await ds.files_info(file=fid)
        if not info or not info.success:
            raise slack_stream_error(info, connector=self.display_name)

        fd  = info.data.get("file", {})
        url = slack_hosted_file_url(fd)
        if not url:
            raise not_downloadable(
                f"Slack does not expose a download URL for file {fid}.",
                connector=self.display_name,
            )

        token = ds.access_token
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as http:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            async with http.stream("GET", url, headers=headers) as r:
                if r.status_code != 200:
                    self.logger.error(
                        f"Slack file download for {fid} failed with status {r.status_code}"
                    )
                    raise map_source_status(
                        r.status_code,
                        connector=self.display_name,
                        retry_after=sanitize_retry_after(r.headers.get("retry-after")),
                    )
                content_type = r.headers.get("content-type", "")
                if "text/html" in content_type:
                    # Slack serves its sign-in page (200 text/html) instead of the
                    # file when the token no longer authorises the download.
                    self.logger.error(
                        f"Received HTML instead of file content for {fid} — likely an auth issue"
                    )
                    raise map_source_status(
                        HttpStatusCode.UNAUTHORIZED.value, connector=self.display_name
                    )
                async for chunk in r.aiter_bytes(8192):
                    yield chunk


    # =========================================================================
    # 12.  Reindexing
    # =========================================================================

    async def reindex_records(self, record_results: list[Record]) -> None:
        """
        Reindex a batch of records:
          - Changed records → on_record_content_update (DB write + re-index event)
          - Unchanged records → reindex_existing_records (re-index event only)
        """
        if not record_results:
            return

        self.logger.debug(f"Re-indexing {len(record_results)} records…")
        updated:     list[tuple[Record, list[Permission]]] = []
        not_updated: list[Record]                          = []

        for rec in record_results:
            try:
                result = await self._check_updated(rec)
                if result:
                    updated.append(result)
                else:
                    not_updated.append(rec)
            except Exception as exc:
                # The platform has already reset the record for indexing; dropped
                # here, it would never be queued again.
                log_skipped_part(
                    self.logger, exc, f"reindex check failed for {rec.id}: {exc}; reindexing it as stored",
                )
                not_updated.append(rec)

        for rec, perms in updated:
            await self.data_entities_processor.on_record_content_update(rec)
            if perms:
                await self.data_entities_processor.on_updated_record_permissions(rec, perms)

        if not_updated:
            await self.data_entities_processor.reindex_existing_records(not_updated)

        self.logger.debug(
            f"Reindex done — updated: {len(updated)}, unchanged: {len(not_updated)}"
        )

    async def _check_updated(
        self, rec: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        if rec.record_type == RecordType.MESSAGE:
            return await self._check_updated_message(rec)
        if rec.record_type == RecordType.FILE:
            return await self._check_updated_file(rec)
        return None   # Links are derived; they don't change independently

    async def _check_updated_message(
        self, rec: MessageRecord
    ) -> Optional[tuple[Record, list[Permission]]]:
        ts = rec.external_record_id
        ch = rec.external_record_group_id
        if not ts or not ch:
            return None

        # Burst records and thread-burst records are synthetic aggregates.
        # They are updated via _check_channel_changes, not here.
        if rec.external_record_id and rec.external_record_id.startswith(("burst_", "thread_burst_")):
            return None

        await self.rate_limiter.acquire(Tier.T3)
        ds   = await self._fresh_datasource()
        resp = await ds.conversations_history(
            channel=ch, oldest=ts, latest=ts, inclusive=True, limit=1
        )

        md: Optional[dict[str, Any]] = None
        if resp and resp.success:
            msgs = resp.data.get("messages", [])
            if msgs:
                md = msgs[0]

        if not md:
            tid = getattr(rec, "thread_id", None)
            if tid and tid != ts:
                await self.rate_limiter.acquire(Tier.T3)
                r2 = await (await self._fresh_datasource()).conversations_replies(
                    channel=ch, ts=tid, oldest=ts, latest=ts, inclusive=True, limit=1
                )
                if r2 and r2.success:
                    msgs = r2.data.get("messages", [])
                    if msgs:
                        md = msgs[0]

        if not md:
            return None

        if not self._record_changed(md, rec):
            return None

        rg_id = getattr(rec, "record_group_id", None)
        ctx   = ProcessingContext(
            channel_id=ch,
            channel_groups_map={ch: rg_id} if rg_id else {},
            root_rg_id=await self._reindex_root_rg_id(rec, ch),
            root_resolved=True,
            user_id_to_email=dict(self.user_id_to_email_cache),
            user_id_to_name=dict(self.user_id_to_name_cache),
            channel_id_to_name=dict(self.channel_id_to_name_cache),
            rate_limiter=self.rate_limiter,
        )
        updated = await self._to_message_record(md, ctx)
        if not updated:
            return None

        updated.id      = rec.id
        updated.version = rec.version + 1
        return (updated, [])

    async def _check_updated_file(
        self, rec: FileRecord
    ) -> Optional[tuple[Record, list[Permission]]]:
        fid = rec.external_record_id
        if not fid:
            return None

        await self.rate_limiter.acquire(Tier.T4)
        ds   = await self._fresh_datasource()
        info = await ds.files_info(file=fid)
        if not info or not info.success:
            return None

        fd = info.data.get("file", {})
        if not fd:
            return None

        file_ts    = int(fd.get("created", 0)) * 1000
        existing_ts = rec.source_updated_at or rec.source_created_at
        if existing_ts and file_ts <= existing_ts:
            return None

        # Need the parent message to set parent_node_id correctly
        parent_ext_id = rec.parent_external_record_id
        ch            = rec.external_record_group_id
        if not parent_ext_id or not ch:
            return None

        try:
            parent = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id, external_record_id=parent_ext_id
            )
        except Exception:
            parent = None

        if not parent or not isinstance(parent, MessageRecord):
            return None

        rg_id = getattr(rec, "record_group_id", None)
        ctx   = ProcessingContext(
            channel_id=ch,
            channel_groups_map={ch: rg_id} if rg_id else {},
            root_rg_id=await self._reindex_root_rg_id(rec, ch),
            root_resolved=True,
            user_id_to_email=dict(self.user_id_to_email_cache),
            user_id_to_name=dict(self.user_id_to_name_cache),
            channel_id_to_name=dict(self.channel_id_to_name_cache),
            rate_limiter=self.rate_limiter,
        )
        updated = await self._process_file(fd, parent, ctx)
        if not updated:
            return None

        updated.id      = rec.id
        updated.version = rec.version + 1
        return (updated, [])

    # =========================================================================
    # 13.  Dynamic filter options
    # =========================================================================

    async def get_filter_options(
        self,
        filter_key: str,
        page:   int = 1,
        limit:  int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None,
    ) -> FilterOptionsResponse:
        if filter_key != "channel_ids":
            raise ValueError(f"Unknown filter key: {filter_key}")

        page  = max(1, page)
        limit = max(1, min(limit, 100))

        if not self.channel_filter_cache or not search or not search.strip():
            await self._populate_channel_filter_cache()

        channels = list(self.channel_filter_cache.values())
        channels.sort(key=lambda c: (c.get("label", "").lower(), c.get("id", "")))

        if search and search.strip():
            sl = search.strip().lower()
            channels = [
                c for c in channels
                if sl in c.get("label", "").lower() or sl in c.get("id", "").lower()
            ]

        # Frontend uses cursor-based "Load More"; page offset is the fallback
        # for the very first request when no cursor has been issued yet.
        if cursor:
            try:
                offset = max(0, int(cursor))
            except ValueError:
                offset = 0
        else:
            offset = (page - 1) * limit

        page_items = channels[offset : offset + limit]
        options = [
            FilterOption(id=item["id"], label=item["label"])
            for item in page_items
        ]

        next_offset = offset + len(page_items)
        has_more    = next_offset < len(channels)
        next_cursor = str(next_offset) if has_more else None

        return FilterOptionsResponse(
            success=True, options=options, page=page, limit=limit,
            has_more=has_more,
            cursor=next_cursor,
        )

    # =========================================================================
    # 14.  BaseConnector interface
    # =========================================================================

    async def test_connection_and_access(self) -> bool:
        """Check the token with auth.test and the scopes Slack says it was granted.

        Raises ConnectorInitError naming what is wrong: a refused token, or the
        scopes the connector needs and the token lacks.
        """
        try:
            ds   = await self._fresh_datasource()
            resp = await ds.check_token_scopes()
        except Exception as exc:
            self.logger.error(f"Connection test failed: {exc}", exc_info=True)
            raise ConnectorInitError(f"Could not reach Slack: {exc}") from exc
        if not resp or not resp.success:
            error = getattr(resp, "error", "no response")
            self.logger.error(f"Slack connection test failed: {error}")
            outage = source_outage(resp)
            if outage is not None:
                raise ConnectorInitError(
                    f"Slack did not answer the connection test (HTTP {outage.status_code}). Try again in a few minutes."
                ) from outage
            if error in SLACK_AUTH_ERRORS:
                raise ConnectorInitError(self._token_refused_message(error))
            raise ConnectorInitError(
                f"Slack did not accept the connection test ({error}): "
                f"{getattr(resp, 'message', None) or 'check the token and try again.'}"
            )
        granted = (resp.data or {}).get("scopes")
        if granted is None:
            # Slack sends the scopes in a header a proxy can drop; the sync then
            # reports any missing one on the call that needs it.
            self.logger.warning("Slack did not report the token's scopes; skipping the scope check")
            return True
        missing = [scope for scope in REQUIRED_BOT_SCOPES if scope not in granted]
        if missing:
            raise ConnectorInitError(
                f"The Slack token is missing these scopes: {', '.join(missing)}. Add them under "
                f"OAuth & Permissions → Bot Token Scopes in the Slack app, reinstall the app to "
                f"the workspace, and paste the new token."
            )
        for scope in ("channels:join", "usergroups:read"):
            if scope not in granted:
                self.logger.warning(
                    f"Slack token has no {scope} scope: "
                    + ("public channels the app is not in are skipped" if scope == "channels:join"
                       else "Slack user groups are not synced")
                )
        return True

    async def run_incremental_sync(self) -> None:
        await self.run_sync()

    async def cleanup(self) -> None:
        await self._release_thread_lease()
        self.logger.info("Slack connector cleanup complete")

    async def get_signed_url(self, record: Record) -> str | None:
        return None   # Slack files open only with the bot token; there is no signed URL

    async def handle_webhook_notification(self, notification: dict) -> None:
        self.logger.warning("Webhook notifications not yet implemented for Slack")

    # =========================================================================
    # 15.  Factory
    # =========================================================================

    @classmethod
    async def create_connector(
        cls,
        logger:               Logger,
        data_store_provider:  DataStoreProvider,
        config_service:       ConfigurationService,
        connector_id:         str,
        scope:                str,
        created_by:           str,
        data_entities_processor,
        **kwargs,
    ) -> "SlackConnector":
        return cls(logger, data_entities_processor, data_store_provider, config_service, connector_id, scope, created_by)
