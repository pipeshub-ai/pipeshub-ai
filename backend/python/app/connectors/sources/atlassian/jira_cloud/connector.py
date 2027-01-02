"""Jira Cloud Connector Implementation"""
import asyncio
import base64
import contextlib
import json
import logging
import random
import re
from array import array
from collections import Counter, defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime, timedelta, timezone, tzinfo
from html import escape as html_escape
from logging import Logger
from typing import (
    TYPE_CHECKING,
    Any,
    NamedTuple,
    Optional,
    cast,
)
from urllib.parse import quote
from uuid import uuid4

import httpx  # type: ignore
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AccessRule,
    AppGroups,
    CollectionNames,
    Connectors,
    ProgressStatus,
    RecordRelations,
    get_mime_type_for_extension,
    normalize_file_extension,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.attributes.kit import (
    AttributeKit,
    NotAList,
    NotObjects,
    finish_despite_cancel,
    read_definitions,
    source_field_id,
)
from app.connectors.core.attributes.type_gen_floor import type_gen_floor
from app.connectors.core.attributes.values_passes import (
    FetchPage,
    PassBudget,
    PassBudgetSpent,
    PassStopped,
    later_chunks,
    run_values_passes,
)
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
    IncompleteSyncError,
)
from app.connectors.core.base.connector.failure_notices import (
    ProductAccessLostError,
    ReconnectRequiredError,
    note_token_accepted,
    notify_init_failed,
    notify_reconnect,
    renew_access_token,
    switched_off_after_rejection,
)
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
)
from app.connectors.core.base.data_processor.commenter_backfill import (
    SETTLED,
    CommenterBackfill,
    CommentersRead,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
from app.connectors.core.constants import (
    CONNECTOR_EMAIL_IDENTITY_INFO,
    IconPaths,
)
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
    FilterOperatorType,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.run_context import note_unread_parts, unread_parts
from app.connectors.core.sync.sync_progress import report_throttled
from app.connectors.core.work_periods import is_work_period, stream_work_period
from app.connectors.sources.atlassian.core.adf_markdown import adf_to_markdown
from app.connectors.sources.atlassian.core.apps import JiraApp
from app.connectors.sources.atlassian.core.commenters import (
    comment_set_digest,
    jira_commenters,
)
from app.connectors.sources.atlassian.core.connection_test import (
    jira_connection_error,
)
from app.connectors.sources.atlassian.core.html_utils import (
    attachment_images_not_inlined,
    extract_attachment_ids,
    has_unknown_macro_placeholder,
    inline_images_as_base64,
    inline_images_as_markdown,
)
from app.connectors.sources.atlassian.core.oauth import (
    OAUTH_JIRA_CONFIG_PATH,
    AtlassianScope,
)
from app.connectors.sources.atlassian.core.people import (
    WITHDRAW_CONFIRMATIONS,
    absent_accounts_due,
    atlassian_person,
    holds_application_role,
    jira_user,
    product_access_needs_confirming,
    ticket_people,
)
from app.connectors.sources.atlassian.core.project_access import (
    with_stored_groups,
)
from app.connectors.sources.atlassian.core.read_outcome import (
    JiraReadError,
    StoredAccessReadError,
    is_inconclusive_status,
)
from app.connectors.sources.atlassian.jira import custom_attributes as jira_attributes
from app.connectors.sources.atlassian.jira.custom_attributes import (
    issue_attributes,
)
from app.connectors.sources.atlassian.jira.declaration import jira_declaration
from app.connectors.sources.atlassian.jira.work_fields import (
    WORK_SYSTEM_FIELDS,
    WorkFieldIds,
    stored_work_ticket,
    with_stored_work_fields,
    work_field_ids,
    work_fields_of,
)
from app.connectors.sources.atlassian.jira.work_periods import (
    SprintsSeen,
    save_project_work_periods,
    version_periods,
    versions_sync_point_key,
)
from app.connectors.utils.record_ids import new_record_id
from app.connectors.utils.value_mapper import ValueMapper, map_relationship_type
from app.core.org_context import spawn_in_request
from app.ee.permission_sync.jira_cloud import (
    ATLASSIAN_ADDONS_PROJECT_ROLE,
    JiraCloudPermissionsMixin,
)
from app.ee.permission_sync.jira_comment_access import (
    COMMENT_RECORD_PREFIX,
    attachments_only_in_restricted_comments,
    is_restricted_comment,
    public_comments,
)
from app.ee.permission_sync.jira_issue_security import (
    HOLDER_USER_FIELD,
    LEVEL_MEMBERS_UNREAD,
    ROLE_LIST_MAX_AGE_MS,
    IssueSecurityContext,
    SchemeKnowledge,
    apply_issue_access,
    apply_issue_access_settled,
    close_kept_issues,
    closed_level_groups,
    custom_field_ids_from_members,
    field_group_ids,
    group_members_digest,
    level_reads_alike,
    levels_after_walk,
    pre_walk_marker,
    read_security_level,
    shared_emails,
    unreadable_reason,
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
    AppRole,
    AppUser,
    Commenter,
    CommentRecord,
    FileRecord,
    MimeTypes,
    OriginTypes,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    SourcePerson,
    TicketRecord,
)
from app.models.permission import EntityType, Permission
from app.modules.attributes.values_pass import ChunkRead
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    in_connector_trash,
    is_live_record,
)
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.jira.jira import JiraClient
from app.sources.external.common.atlassian import (
    AtlassianMultiSiteError,
    atlassian_cloud_site_root,
)
from app.sources.external.jira.jira import JiraDataSource
from app.utils import error_class
from app.utils.api_call import ApiCallError
from app.utils.error_class import error_text, log_skipped_part
from app.utils.filename_utils import sanitize_filename_for_content_disposition
from app.utils.logging_fields import log_event
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import (
    datetime_to_epoch_ms,
    get_epoch_timestamp_in_ms,
    resolve_zone,
)

# API URLs
AUTHORIZE_URL = "https://auth.atlassian.com/authorize"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"

# Pagination/constants
DEFAULT_MAX_RESULTS: int = 50
# /search/jql returns at most 5000 issues a page and "may return fewer items per page where a large number of fields
# are requested" (100 in practice once fields other than id or key are asked for); asking for 100 halves the
# round-trips (and rate-limit pressure) of the 50 default. Only for issue search: project search stays at 50.
ISSUE_PAGE_SIZE: int = 100
# Issues a values pass page asks bulkfetch for: its documented cap when more than 100 fields are named, which a later
# chunk (up to 500 fields) always does.
VALUES_PASS_PAGE_SIZE: int = 100
# A values pass page whose issueErrors name some of its ids asks again once, for those ids alone.
VALUES_PASS_REASKS: int = 1
# The background values passes stop once the hourly quota left falls below this share of it, leaving the rest to the
# sync. Jira sets X-RateLimit-NearLimit below 20%, so this stops a little before that.
VALUES_PASS_QUOTA_SAFETY_SHARE: float = 0.25
# Rate-limit policies that are the hourly points quota (the burst policy, "jira-burst-based", is per second).
QUOTA_POLICY_SUFFIX: str = "-app-quota"
BATCH_PROCESSING_SIZE: int = 100
USER_PAGE_SIZE: int = 50
GROUP_MEMBER_PAGE_SIZE: int = 50
AUDIT_PAGE_SIZE: int = 500
# objectItem.typeName marking an issue deletion in the Cloud audit log (Data Center uses
# action names instead — see DC_AUDIT_ISSUE_DELETED_ACTIONS in the jira_data_center connector).
AUDIT_ISSUE_DELETE_TYPE: str = "ISSUE_DELETE"
# Jira answers 403 both when the account lacks the audit log permission and when every Jira
# product on the site is on a Free plan; only the body tells them apart ("... all of its Jira
# Cloud products are on Free plans").
AUDIT_FREE_PLAN_MARKER: str = "free plan"
# Persisted so the Free-plan notice reaches the admin once per connector, not once per sync.
AUDIT_FREE_PLAN_NOTICE_SYNC_KEY: str = "issues_audit_free_plan_notice"
# The hour. An OAuth app has 65,000 points an hour by default, and a read costs one for each issue it returns; whether an
# id alone costs less is not documented (https://developer.atlassian.com/cloud/jira/platform/rate-limiting/). Once they are
# used up, Jira refuses every read until the next hour. So what no change asks for ends at this many issues in a clock
# hour, and goes on in a later sync where it stopped: "late", the edits after the end date of a filter, and "compared",
# the stored issues Jira is asked about. Every sync reads the changes of all projects first.
OWN_READS_PER_HOUR: dict[str, int] = {"late": 20_000, "compared": 20_000}
OWN_READS_SYNC_KEY: str = "own_reads_of_the_hour"
# So many look-ups of stored issues without an answer, one after the other, and Jira is taken to be down.
LOOK_UPS_FAILED_AT_MOST: int = 3
# The most a page of /search/jql holds (Jira may send fewer).
ISSUE_ID_LISTING_PAGE_SIZE: int = 5000
ISSUE_COMPARISON_SYNC_KEY: str = "issue_id_comparison"
# The issues a comparison removed that are remembered, so that one Jira lists again is read again.
OUT_OF_VIEW_REMEMBERED: int = 5000
_JIRA_LIMITS_REQUESTS = (HttpStatusCode.TOO_MANY_REQUESTS.value, HttpStatusCode.SERVICE_UNAVAILABLE.value)
_JIRA_TAKES_NO_LOOK_UPS = (*_JIRA_LIMITS_REQUESTS, HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value)
# From when on each project is asked next for issues edited after the end date of the Modified filter.
PAST_END_DATE_SYNC_KEY: str = "issues_past_end_date"
# A custom field retyped or renumbered: every value stored under its old type reads as unknown, and an incremental read
# never reaches an issue that did not change. The token names that retype; a project whose checkpoint holds it was
# listed whole since.
ATTRIBUTES_REREAD_SYNC_KEY: str = "attributes_reread"
# How far that request looks back: Jira's search can show an edit late, and our clock can be ahead of Jira's.
PAST_END_DATE_LOOK_BACK_MS: int = 24 * 60 * 60 * 1000
RECORD_SCAN_PAGE_SIZE: int = 1000
# What was last reported about selected project keys (renamed / not found), so the admin is
# notified once, and again only when it changes.
SELECTED_PROJECTS_REPORT_SYNC_KEY: str = "selected_projects_report"
# Stored records of a removed project are deleted this many at a time.
RECORD_DELETE_CHUNK: int = 200
# GET /issue/{id}/comment returns at most 100 comments a page.
COMMENT_PAGE_SIZE: int = 100
# Sync point of the commenter backfill's cursor (``data_processor/commenter_backfill.py``).
COMMENTERS_BACKFILL_SYNC_KEY = "commenters_backfill"
# With no deletion checkpoint (first sync, or after a full resync) the audit log is read over
# this short window, so a Free-plan refusal is still seen and a checkpoint is set.
AUDIT_PROBE_WINDOW_MS: int = 60_000

# Atlassian's documented cap for POST /rest/api/3/issue/bulkfetch.
PLACEHOLDER_SWEEP_BATCH: int = 100
# More levels than Jira's hierarchy has (sub-task, story, epic, and the ones above it a site can add).
MAX_ISSUE_DEPTH: int = 10
# Jira's hierarchy tops out at ~5 levels (Sub-task → Story → Epic → Initiative → custom).
PLACEHOLDER_SWEEP_MAX_DEPTH: int = 10
# Namespaces a stub's revision so it can never equal the real issue's revision. _process_record
# only persists an existing record when the revision changes, so an unprefixed (or absent)
# revision would silently drop both the sweep's backfill and the later promotion to a real record.
PLACEHOLDER_REVISION_PREFIX: str = "placeholder:"
# Max size of an image inlined as base64 into the indexed markdown. Larger images (and any
# non-image media) are represented as child FILE records instead, so a big file can't bloat
# the block (base64 also inflates ~33%).
MAX_INLINE_IMAGE_BYTES: int = 5 * 1024 * 1024  # 5 MiB
# Cap the wait honored for a Jira 429, so a large Retry-After can't stall a sync; if still
# throttled after retries, the project fails this run and resumes from checkpoint next sync.
RATE_LIMIT_MAX_DELAY_SEC: float = 60.0
# Bounded concurrency for read-only metadata fan-outs (project roles, permission schemes,
# group members). Modest on purpose: these calls don't go through the 429 retry helper, so a
# large fan-out would amplify rate-limit pressure. The single write stays batched after each
# fan-out, so there is no write concurrency here.
METADATA_FETCH_CONCURRENCY: int = 5
# Gateway and availability errors are transient; Atlassian asks for a 503 to be handled like
# a rate limit (it may carry Retry-After). A 500 is not retried: it is usually deterministic.
RETRYABLE_SERVER_STATUSES: frozenset[int] = frozenset({502, 503, 504})
# A rate limit, or an availability answer Atlassian asks to be handled as one.
THROTTLED_STATUSES: frozenset[int] = frozenset({429, 503})
# A page of issues that keeps timing out is asked for again in halves, down to this size.
MIN_ISSUE_PAGE_SIZE: int = 10
# An incremental sync re-reads this much before its cursor. Jira's issue search is
# eventually consistent ("a few seconds to minutes" behind writes), so an issue indexed
# late would otherwise have an `updated` older than a cursor that already moved past it.
# Unchanged issues read again are skipped without a write.
INCREMENTAL_OVERLAP_MS: int = 2 * 60 * 1000
# Stored in a project's checkpoint once its issues are filed the way _extract_issue_data
# files them. A project without it was synced under another rule (every story under its
# epic, or none; every sub-task under its parent), and has every stored issue re-read once
# so they move.
# Changed when restricted comments became records of their own, so those stored before are written.
ISSUE_PLACEMENT: str = "issues-under-readable-parent+restricted-comment-records"
# Parents named in one ``parent in (...)`` clause when their children are re-read.
SUBTASK_REREAD_CHUNK: int = 50
# Accounts per JQL when re-reading the issues that name newly listed accounts.
PEOPLE_REREAD_CHUNK: int = 20  # kept small: a clause's argument limit is not published
# The connector's sync point holding newly listed accounts not yet handed to every project.
PEOPLE_REREAD_KEY: str = "people_reread"
# The linked accounts with a hidden email the directory held at the last sync that knew product access.
ADMITTED_WITHOUT_EMAIL_KEY: str = "admitted_without_email"
# An Atlassian account id ("557058:f58131cb-...", "5b10ac8d82e05b22cc7d4ef5"), safe to quote in JQL.
JIRA_ACCOUNT_ID = re.compile(r"[A-Za-z0-9:_-]{1,128}")
# What _files_under_parent needs to know about a parent, which Jira's `parent` field does
# not carry. Read in bulk, PLACEHOLDER_SWEEP_BATCH parents per call.
PARENT_LEVEL_FIELDS: list[str] = ["security", "project", "issuetype"]
# When the account's timezone is unknown, a JQL date written in UTC is read by Jira in that
# unknown zone. Lower bounds are moved this far back (UTC-12 is the furthest west) and upper
# bounds this far forward (UTC+14 the furthest east), so nothing is cut off.
UNKNOWN_TIMEZONE_LOWER_MARGIN: timedelta = timedelta(hours=12)
UNKNOWN_TIMEZONE_UPPER_MARGIN: timedelta = timedelta(hours=14)

if TYPE_CHECKING:
    from app.modules.record_index.catalog import AttributeDefinition

# JQL query constants
# ``comment`` is fetched so inline-image detection sees comment bodies at sync time. Without
# it a comment-embedded image gets a FileRecord here AND is inlined into the comment block at
# stream time — the same image indexed twice.
ISSUE_SEARCH_FIELDS: list[str] = [
    "summary", "description", "status", "priority",
    "creator", "reporter", "assignee", "created", "updated",
    "issuetype", "project", "parent", "attachment",
    "security",
    "issuelinks", "comment",
    # When the issue was resolved, and when it is due: shown with its status.
    "resolutiondate", "duedate",
    # State category, releases and areas (work_fields_of); the sprint and story point fields have
    # per-site ids and are added from _work_field_ids.
    *WORK_SYSTEM_FIELDS,
]

# Jira's ADF names an image or file shown in a description or comment by a media id only
# (measured on a real site); the attachment id is only in the rendered HTML. Without it,
# inline images were taken for standalone files and restricted comments' files went unseen.
ISSUE_SEARCH_EXPAND: str = "changelog,renderedFields"

# Deliberately narrower than ISSUE_SEARCH_FIELDS: an ancestor stub carries no content, so
# `description` and `attachment` would be fetched and thrown away, and `issuelinks` would
# spawn link placeholders for issues nobody asked us to sync.
ANCESTOR_STUB_FIELDS: list[str] = [
    "summary", "status", "priority", "issuetype",
    "project", "parent", "created", "updated",
    "creator", "reporter", "assignee", "resolutiondate", "duedate",
    # A stub of a leveled ancestor must not show its title to everyone who can browse.
    "security",
    # Tells a cancelled ancestor from a done one.
    "resolution",
]


def _is_unanswered_user_lookup(status: int, *, bulk_forbidden: bool) -> bool:
    """Whether a failed user lookup left the user unknown rather than absent.

    A 401/403 is the account's lasting answer when the bulk user list was refused too;
    when the bulk list was allowed, it means the token stopped working part-way. Other
    statuses follow ``is_inconclusive_status``: 400 and 404 mean "no such user", and
    anything else (408, 429, 5xx, ...) leaves the user unknown.
    """
    if status in (HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value):
        return not bulk_forbidden
    return is_inconclusive_status(status)


class ValuesPageUnreadable(Exception):
    """A values pass page Jira answered without a full issue list: the chunk is unfinished, never read as empty."""


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    return next((str(v) for k, v in headers.items() if str(k).lower() == wanted), None)


def _rate_limit_items(value: str | None) -> dict[str, dict[str, str]]:
    """``"global-app-quota";r=11000;t=600,"jira-burst-based";r=90;t=1`` → ``{policy: {param: value}}``."""
    out: dict[str, dict[str, str]] = {}
    for item in (value or "").split(","):
        name, *params = (part.strip() for part in item.split(";"))
        if name:
            out[name.strip('"')] = dict(p.split("=", 1) for p in params if "=" in p)
    return out


def throttle_reason(headers: object) -> str:
    """``quota`` when a refusal's ``RateLimit-Reason`` is an hourly quota (``jira-quota-global-based``,
    ``jira-quota-tenant-based``), which "denies all requests until the next hourly reset"; ``throttled`` otherwise."""
    reason = _header(headers, "RateLimit-Reason") if isinstance(headers, Mapping) else None
    return "quota" if (reason or "").strip().startswith("jira-quota-") else "throttled"


def quota_running_low(headers: object) -> bool:
    """Whether a Jira answer says the hourly points quota is below ``VALUES_PASS_QUOTA_SAFETY_SHARE``: either
    ``X-RateLimit-NearLimit: true`` ("less than 20% of capacity remains"; not used for the per-second limit), or a quota
    policy's remaining ``r`` under the share of its ``q`` in ``RateLimit``/``RateLimit-Policy`` or their informational
    ``Beta-`` forms. ``X-RateLimit-Remaining``/``-Limit`` are not read here: the docs define them as the per-second
    request rate on a normal answer. https://developer.atlassian.com/cloud/jira/platform/rate-limiting/"""
    if not isinstance(headers, Mapping):
        return False
    if (_header(headers, "X-RateLimit-NearLimit") or "").strip().lower() == "true":
        return True
    for prefix in ("", "Beta-"):
        totals = _rate_limit_items(_header(headers, f"{prefix}RateLimit-Policy"))
        for policy, params in _rate_limit_items(_header(headers, f"{prefix}RateLimit")).items():
            if not policy.endswith(QUOTA_POLICY_SUFFIX) or "r" not in params:
                continue
            try:
                remaining, total = float(params["r"]), float(totals.get(policy, {})["q"])
            except (KeyError, ValueError):
                continue
            if total > 0 and remaining < VALUES_PASS_QUOTA_SAFETY_SHARE * total:
                return True
    return False


class _ParentLevel(NamedTuple):
    """A parent issue as read this sync: its project, and its level (None for no level)."""

    project_id: str
    level_id: str | None


def _issue_type_of(fields: dict[str, Any]) -> dict[str, Any]:
    issue_type = fields.get("issuetype")
    return cast(dict[str, Any], issue_type) if isinstance(issue_type, dict) else {}


def _may_parent_an_issue(fields: dict[str, Any]) -> bool:
    """Any issue but a sub-task: an epic (or higher) parents stories, a story or task parents sub-tasks."""
    issue_type = _issue_type_of(fields)
    return not issue_type.get("subtask") and issue_type.get("hierarchyLevel") != -1


_RETRY_LIST_LOCKS: dict[str, asyncio.Lock] = {}


def _retry_list_lock(connector_id: str) -> asyncio.Lock:
    """Serializes the read-modify-write of a connector's project checkpoints in this process (as ``connector_sync_lock``),
    so a reindex's retry entry and a sync's write cannot overwrite each other."""
    return _RETRY_LIST_LOCKS.setdefault(connector_id, asyncio.Lock())


def _retry_requests(stored: object) -> dict[str, str]:
    """The issues a reindex queued for the next sync (a project checkpoint's ``reindex_retry``), each with its request."""
    try:
        found = json.loads(stored or "{}")
    except (TypeError, ValueError):
        return {}
    return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}


@ConnectorBuilder("Jira")\
    .in_group(AppGroups.ATLASSIAN.value)\
    .with_description("Sync issues from Jira Cloud")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_resilience_config(
        # The vendor's quota is the org's shared budget (app.services.rate_budget.families), which this policy
        # takes from; the rate is this process's own cap when that budget is unreachable. Retries stay the
        # connector's own (max_retries 0), as before.
        rate_limit=10,
        max_retries=0,
    )\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Jira",
            authorize_url=AUTHORIZE_URL,
            token_url=TOKEN_URL,
            redirect_uri="connectors/oauth/callback/Jira",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=AtlassianScope.get_jira_read_access(),
                agent=AtlassianScope.get_jira_read_access()
            ),
            fields=[
                AuthField(
                    name="clientId",
                    display_name="Application (Client) ID",
                    placeholder="Enter your Atlassian Cloud Application ID",
                    description="The Application (Client) ID from Atlassian Developer Console"
                ),
                AuthField(
                    name="clientSecret",
                    display_name="Client Secret",
                    placeholder="Enter your Atlassian Cloud Client Secret",
                    description="The Client Secret from Atlassian Developer Console",
                    field_type="PASSWORD",
                    is_secret=True
                ),
            ],
            icon_path=IconPaths.connector_icon(Connectors.JIRA.value),
            app_group="Atlassian",
            app_description="OAuth application for accessing Jira Cloud API and issue tracking services",
            app_categories=["Storage"]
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
        "Users with private email visibility on Jira are automatically resolved if they exist in your PipesHub directory or any other connected source. Setting email visibility to Public makes the initial sync faster."
        + "\n\n"
        + CONNECTOR_EMAIL_IDENTITY_INFO
    )\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.JIRA.value))
        .with_realtime_support(False)
        .add_documentation_link(DocumentationLink(
            "Jira Cloud API Setup",
            "https://developer.atlassian.com/cloud/jira/platform/rest/v3/intro/",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/jira/jira',
            'pipeshub'
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
        .add_filter_field(FilterField(
            name="project_keys",
            display_name="Project Keys",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            description="Filter issues by project keys (e.g., PROJ1, PROJ2)",
            option_source_type=OptionSourceType.DYNAMIC
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter issues by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter issues by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(FilterField(
            name="issues",
            display_name="Index Issues",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of issues",
            default_value=True
        ))
        .add_filter_field(FilterField(
            name="issue_attachments",
            display_name="Index Issue and comment Attachments",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of issue attachments",
            default_value=True
        ))
    )\
    .build_decorator()
class JiraConnector(JiraCloudPermissionsMixin, BaseConnector):
    """
    Jira connector for syncing projects, issues, groups, roles and users from Jira
    """

    # How long a sync that cannot read the application roles applies the last list read (``roles_for_levels``).
    ROLE_LIST_MAX_AGE_MS = ROLE_LIST_MAX_AGE_MS
    # A team connector applies issue security levels; a personal one shows its account's
    # issues to that account only, so it has no level to apply.
    _enforces_issue_security: bool = True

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
            JiraApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.external_client: Optional[JiraClient] = None
        self.data_source: Optional[JiraDataSource] = None
        self.site_url: Optional[str] = None
        self.connector_id = connector_id
        self.connector_name = Connectors.JIRA

        org_id = self.data_entities_processor.org_id

        self.issues_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider
        )

        self.sync_filters = None
        self.indexing_filters = None

        self.value_mapper = ValueMapper()
        # Project role ids by name, per project key, as last read, and group ids by name as this sync read them in
        # full: a restricted comment names its role by name, and may name its group by name alone.
        # A project managed by its team has roles of its own, so one name is another id in each such project.
        self._role_ids: dict[str, dict[str, str]] = {}
        # ("role" or "user_group", its id) -> whether it is stored (``_comment_readers_stored``), since the last group read.
        self._principals_stored: dict[tuple[str, str], bool] = {}
        self._group_ids_by_name: dict[str, str] = {}
        # True when /applicationrole returned 403 (sync user is not a Jira admin)
        self._app_roles_forbidden: bool = False
        # True when /applicationrole could not be read for a reason that may pass (401, 429,
        # 5xx, a network error, an unparseable body). Projects granted through an application
        # role then keep their stored access this sync instead of losing those groups.
        self._app_roles_unread: bool = False
        # True when a 200 list of readable roles came back, each granting product access only through its
        # groups: then the product groups' members are everyone with Jira product access.
        self._app_roles_read: bool = False
        # Keys of the projects whose scheme grants an application role the unread role list
        # could not map: their access list may be partial this sync.
        self._projects_naming_unread_roles: set[str] = set()
        # Per project, the connected account's grant that stands in for a refused role list.
        self._refused_role_grants: dict[str, Permission] = {}
        # Keys of the projects whose permission scheme Jira refused to share: their access is unknown this sync.
        self._projects_scheme_refused: set[str] = set()
        # The role list security levels apply: the one read this sync, or the last one kept (``roles_for_levels``).
        self._level_roles: dict[str, list[dict[str, Any]]] = {}
        # Members of each group (by id and name) and role (``<key>_<role id>``, ``<key>_projectLead``) read in full by the
        # last group and role read, so a level's members are known (``level_readers``). One not read then is unknown (None).
        self._group_members: dict[str, list[AppUser] | None] = {}
        # The last group read listed every group, so a group it did not list has no member (``groups_complete``) and a group
        # name that does not resolve names no group.
        self._groups_complete: bool = False
        # Level id -> the groups the group pickers of the issues this project sync wrote select (``_save_field_groups``).
        self._field_groups_seen: dict[str, set[str]] = {}
        # The record groups of picked groups (``picker_group_external_id``) this project sync wrote with grants, each with its
        # level and groups, and those an issue it wrote inherits (``_save_picker_groups``).
        self._picker_groups_written: dict[str, tuple[str, list[str]]] = {}
        self._picker_groups_used: set[str] = set()
        self._role_members: dict[str, list[AppUser]] = {}
        # True when the group list stopped on something other than 401/403 (rate limit, outage,
        # dropped connection): the groups are there and could not be read this time.
        self._group_fetch_interrupted: bool = False
        # True when /users/search returned 401/403 — bulk user listing is unavailable, so user
        # resolution degrades to the PipesHub-directory reverse lookup.
        self._user_bulk_forbidden: bool = False
        # True when this sync's user read stopped before the end for a reason that may not
        # repeat (a later page refused or unreadable, a failed email lookup). Users missing
        # from it may only be unread, so the writes that replace members or grants from it
        # are held back. A read refused from its first page is the account's lasting answer
        # and does not set this: the sync then fails closed.
        self._user_read_unfinished: bool = False
        # This sync's user listing, for the authenticator's link; None until _fetch_users builds one.
        self._user_listing: SourceUserListing | None = None
        # Members of the product groups this run, by account id; None when they could not be read.
        self._licensed_account_ids: set[str] | None = None
        # Set when this run's product access read was confirmed and drops more linked accounts than go at once.
        self._product_access_mass_drop: bool = False
        # Set when a first product access read left the connector's own account out and could not be confirmed: its
        # stored links stay, and no new one is made for it on that uncertain read.
        self._own_access_unconfirmed: bool = False
        # True when this sync kept stored groups, roles, a lead, a project or its issues after
        # a read that may pass on a later run (408, 429, 5xx, a transport error);
        # full_sync_coverage() then reports the read as incomplete.
        self._kept_unread_access: bool = False
        # Set when a sync left stored access in place of what it could not read: an access limit then stays.
        self.kept_unread_access: bool = False
        # Stored nodes this sync kept after a lasting refusal (403), as (entity, external id):
        # a user group or role; ("project_roles", key) or ("project_issues", key) for a project
        # whose role list or issue search was refused; ("projects", ""), ("user_groups", "") and
        # ("project_role_ids", "") for every project, stored group and project role when the
        # groups are unknown. They are noted as seen before run_sync returns, so a full
        # sync's unlink leaves them alone without the refusal making every full sync incomplete.
        self._kept_after_refusal: list[tuple[str, str]] = []
        # Roles this sync held back for a group whose members are not known: (project key, role, the members that were read,
        # the group). ``_sync_project_roles`` reports their projects as failed unless the unread bound closes them.
        self._roles_unread: list[tuple[str, AppRole, list[AppUser], str]] = []
        # This sync's users-and-roles reads, which the later steps of run_sync rely on:
        # the stored app users and deactivated accounts (_fetch_users) decide the withdraw,
        # and the application-role mapping is read once and reused for project access.
        # Cleared when run_sync ends, so a _fetch_projects call outside it reads the mapping itself.
        self._stored_app_users: list[AppUser] = []
        self._deactivated_account_ids: set[str] = set()
        self._shown_inactive_ids: set[str] = set()
        # True when this sync holds the withdrawal of many accounts missing from a complete user list.
        self._absence_held = False
        # A placeholder sweep's read of an ancestor failed (not "Jira has no such issue"), this sweep.
        self._ancestor_read_failed = False
        self._newly_listed_account_ids: list[str] = []
        # The people re-read: ``generation`` goes up with each sync that admits accounts, ``base`` is the generation the
        # queue was last emptied at, so the queue names every account admitted after it. A project saves the generation
        # it covered (``people_read``) once its pass and the stub sweep after it went through; those due this sync wait
        # in ``_people_read_due`` for the sweep.
        self._people_generation = 0
        self._people_base = 0
        self._people_read_due: list[str] = []
        # A project that owed the pass and did not finish it this sync: the queue and its base stay for it.
        self._people_unfinished = False
        self._listed_account_ids: set[str] = set()
        # Every account the user list showed, active or not.
        self._seen_account_ids: set[str] = set()
        # Projects this sync could not build, so their issues were not read: they still owe a re-read.
        self._skipped_project_keys: list[str] = []
        # The emails of the directory snapshot last filtered against (the map itself, then its emails).
        self._listed_emails: tuple[object, set[str]] = (None, set())
        self._app_roles_mapping: Optional[dict[str, list[dict[str, str]]]] = None
        # Selected project key -> the key Jira gives that project now, as of the last listing.
        self._renamed_project_keys: dict[str, str] = {}
        # Selected keys Jira gave no definite answer for; any of them may name a renamed project.
        self._unresolved_selected_keys: set[str] = set()
        # Selected keys Jira finds no live project for; their stored grants are not rewritten.
        self._missing_selected_keys: set[str] = set()
        # Keys of the projects this sync covers; None outside run_sync (a reindex keeps what is stored).
        self._synced_project_keys: set[str] | None = None
        # True when the bulk user list was refused on its first page: the account cannot
        # list users at all. That is lasting, so the sync fails closed, and a failed email
        # lookup afterwards does not turn it into an unfinished read.
        self._user_bulk_refused: bool = False
        # True ONLY when /group/bulk returned 403 (account genuinely lacks Browse users and
        # groups). A 401 is an auth/token failure, not a permission problem, so it stays False.
        self._group_bulk_forbidden: bool = False
        # Email + timezone from GET /rest/api/3/myself (cached in init). Jira reads
        # bare JQL datetimes in the account timezone (see _jql_datetime, C5).
        self._authenticated_jira_email: Optional[str] = None
        self._authenticated_jira_account_id: str | None = None
        self._jql_timezone: tzinfo = timezone.utc
        # False until GET /myself has told us the account's timezone at least once.
        self._jql_timezone_known: bool = False
        # Issue security, per project id for the current sync, and the member list of each
        # scheme (projects share schemes, so a scheme is read once per sync).
        self._issue_security: dict[str, IssueSecurityContext] = {}
        # Custom fields kept as record attributes this sync, by Jira field id (`_load_attribute_fields`), and
        # whether this sync read the site's field list at all.
        self._attribute_fields: dict[str, AttributeDefinition] = {}
        # The catalog's type generation the attribute pass read before this sync's issue searches
        # (``DefinitionsPass.read_gen``); every values write of the sync is stamped with it.
        self._attribute_read_gen = 0
        # Every custom field registered this sync, including those past the fetched window (their coverage).
        self._attribute_definitions: tuple[AttributeDefinition, ...] = ()
        # The keys whose values chunk the stored catalog gave them (``DefinitionsPass.carried``).
        self._attribute_chunks_carried: frozenset[str] = frozenset()
        self._attribute_fields_read = False
        # Whether this run's field list read finished registering the fields or restricting the stored ones.
        self._attribute_fields_settled = False
        # The catalog generation this run started over: it restricts only that one (``AttributeKit.restrict_stored``).
        self._attribute_scope_generation: str | None = None
        # A chunk-1 claim write failed this sync: its keys are not indexed yet (``_record_attribute_coverage``).
        self._claims_unwritten = False
        # Jira ids of the issues whose chunk 1 this sync wrote, while later chunks exist: the records their values
        # passes read (8 bytes an issue). The passes themselves run in ``_values_passes`` beside the sync's tail.
        self._values_pass_ids: array = array("q")
        self._values_passes: asyncio.Task | None = None
        self._scheme_members: dict[str, tuple[bool, dict[str, list[dict[str, Any]]]]] = {}
        # Project key -> its Browse holders that name people per issue; absent when unread.
        self._browse_issue_holders: dict[str, list[dict[str, Any]]] = {}
        # Project key -> why its issue security levels could not be applied this sync,
        # reported once per sync rather than once per project.
        self._unreadable_security: dict[str, str] = {}
        # Projects whose leveled issues are hidden meanwhile because they were stored open, and the
        # holders already reported this sync (once per level, not once per issue).
        self._never_tightened_security: set[str] = set()
        self._skipped_holders_logged: set[tuple[str, str | None, str]] = set()
        self._issue_build_failures = 0  # issues skipped because they failed to build
        self._issue_search_cut_short = False  # Jira may not have listed every issue of the project
        # issue external id -> the time of its read, stored once its comments and files are written (`_process_new_records`)
        self._settle_after_dependents: dict[str, int] = {}
        # This site's sprint and story point field ids, read again at the start of each run so
        # a field created since is picked up; a failed read keeps the last good ids. None
        # until a read succeeds: tickets then keep the sprints and points stored.
        self._work_field_ids: WorkFieldIds | None = None
        self._sprints_seen = SprintsSeen()
        # Parents of stories, by issue id, as read this sync: an epic read with its project's
        # issues, or asked for when a story names it. None: Jira gave no usable answer.
        self._parent_levels: dict[str, _ParentLevel | None] = {}
        # Parents whose read failed this sync. Their children keep where they were filed.
        self._parent_level_failures: set[str] = set()
        # Those parents in the project being synced, whose children the next sync reads again.
        self._parents_to_retry: set[str] = set()
        # Issues whose parent this sync removed, or an earlier one left behind, with the project each is filed in
        # (_file_parted_issues), and those parents: nothing is filed under one again in this sync.
        self._parted: dict[str, str] = {}
        self._gone_parents: set[str] = set()
        # What was read in this clock hour beside the changes, by kind (OWN_READS_PER_HOUR); and whether Jira refused more.
        self._own_reads: Counter[str] = Counter()
        self._own_reads_hour = 0
        self._own_reads_refused = False
        # Look-ups of stored issues Jira gave no answer to: how many in a row, and the issues this sync knows nothing of.
        self._look_ups_failed = 0
        self._issues_unanswered: set[str] = set()
        # The issues of each project this sync read in full: the filters leave out any other stored in it.
        self._read_in_full: dict[str, frozenset[str]] = {}
        # Ids of issues this sync could not write in full (a build that failed, or comments, their grants or files
        # not written); saved with the project checkpoint before the cursor passes them, and read first by the next sync.
        self._issues_to_retry: set[str] = set()
        # Those of them whose build failed: a full sync closes them before it keeps them (``_keep_stored_records``).
        self._issues_failed_to_build: set[str] = set()
        # External ids of attachments whose record could not be built: a full sync closes them before it keeps them.
        self._attachments_failed_to_build: set[str] = set()
        # The reindex requests this project's sync read (``_update_project_sync_checkpoint``): only those may leave the list.
        self._retry_read: dict[str, str] = {}
        # Sub-tasks among the issues just built, which have no children to read again.
        self._subtask_ids: set[str] = set()

    def _cache_authenticated_jira_profile(self, response: Any) -> None:
        """Cache the account email and timezone from GET /rest/api/3/myself.

        Jira reads bare JQL datetimes in the account timezone, so formatting date
        cuts in UTC skews every date filter and incremental window by the account's
        UTC offset (C5). Timezone falls back to UTC.
        """
        if not response:
            return
        try:
            if response.status != HttpStatusCode.OK.value:
                return
        except Exception as e:
            self.logger.debug("Could not read Jira /myself status: %s", e)
            return

        data = self._safe_json_parse(response, "GET /myself")
        if not data:
            return

        # Id and email from the same answer: an email this answer hides is hidden, not one left from an earlier read.
        email = data.get("emailAddress")
        self._authenticated_jira_email = email.strip() if isinstance(email, str) and email.strip() else None
        self._authenticated_jira_account_id = data.get("accountId")

        tz_name = data.get("timeZone")
        if tz_name:
            zone = resolve_zone(tz_name)
            if zone is not None:
                self._jql_timezone = zone
                self._jql_timezone_known = True
            else:
                # Unknown zone: JQL datetimes fall back to UTC and are widened, since a cut can be off by the
                # account's UTC offset. A slim image without the tz database is the usual cause: install 'tzdata'.
                log_event(
                    self.logger, "jira.account_time_zone_unavailable", level=logging.WARNING,
                    value_type=type(tz_name).__name__,
                )

    def _jql_datetime(self, epoch_ms: int, *, upper_bound: bool = False) -> str:
        """Render an epoch-ms cut as a JQL datetime string in the Jira account's
        timezone. Jira reads bare JQL datetimes in the authenticated user's zone,
        so the cut must be formatted there — not UTC — to mean the same instant.

        Where the written time could be read as a later instant than meant, the cut is
        widened so it can only include more: by the unknown-timezone margins when the
        account's zone was never read, and by an hour when the local time falls in the
        hour a clock change repeats.
        """
        dt = datetime.fromtimestamp(epoch_ms / 1000, tz=self._jql_timezone)
        if not self._jql_timezone_known:
            dt = dt + UNKNOWN_TIMEZONE_UPPER_MARGIN if upper_bound else dt - UNKNOWN_TIMEZONE_LOWER_MARGIN
        elif dt.replace(fold=0).utcoffset() != dt.replace(fold=1).utcoffset():
            dt = datetime.fromtimestamp(epoch_ms / 1000 + (3600 if upper_bound else -3600), tz=self._jql_timezone)
        return dt.strftime("%Y-%m-%d %H:%M")

    async def _refresh_account_profile(self) -> None:
        """Re-read the account's email and timezone. The timezone decides how Jira reads every
        JQL date, and an account can change it at any time."""
        try:
            response = await self._call_with_retry(lambda ds: ds.get_current_user(), ctx="reading the account profile")
            self._cache_authenticated_jira_profile(response)
        except Exception as e:
            self.logger.debug("Could not refresh the authenticated Jira profile: %s", e)
        if not self._jql_timezone_known:
            self.logger.warning(
                "The Jira account's timezone could not be read; JQL date bounds are widened by up to "
                "%s hours so no update is missed. Syncs re-read more than usual until it can be read.",
                int(UNKNOWN_TIMEZONE_UPPER_MARGIN.total_seconds() // 3600),
            )

    # ============================================================================
    # Initialization & Configuration
    # ============================================================================

    @classmethod
    def auth_save_problem(
        cls, auth_config: dict[str, Any], stored_auth_config: dict[str, Any] | None, *, public_only: bool = True
    ) -> str | None:
        """The site check ``init`` makes for a client that sends credentials to the site URL itself."""
        if str(auth_config.get("authType") or "").strip().upper() not in ("API_TOKEN", "BASIC_AUTH"):
            return None
        site = auth_config.get("baseUrl")
        if not isinstance(site, str) or not site.strip():
            return None
        try:
            atlassian_cloud_site_root(site)
        except ValueError as e:
            return str(e)
        return None

    async def _build_jira_client(self):
        """EE override point: swap to EE JiraClient for org-scoped OAuth inheritance."""
        return await JiraClient.build_from_services(
            logger=self.logger,
            config_service=self.config_service,
            connector_instance_id=self.connector_id,
            connector_type=self.connector_name.value,
            public_only=public_only_for_scope(self.scope),
        )

    async def init(self) -> bool:
        """Initialize Jira client and DataSource from connector auth config."""
        if self.scope == ConnectorScope.TEAM.value:
            await self._withdraw_org_team_edge()
        try:
            client = await self._build_jira_client()
            rest_client = client.get_client()
            # Email + API token goes straight to the configured URL (OAuth goes to api.atlassian.com).
            # So does a basic-auth or bare-token client, which only a rewritten authType builds here.
            if not rest_client.get_base_url().startswith("https://api.atlassian.com/"):
                rest_client.base_url = atlassian_cloud_site_root(rest_client.get_base_url())
                client.site_url = rest_client.base_url
            self.pace_http_client(rest_client)
            self.external_client = client
            self.data_source = JiraDataSource(client)
            # Site already resolved in build_from_services (multi-site OAuth rejected there)
            self.site_url = client.get_site_url()
            self.logger.info("✅ Jira client initialized (site: %s)", self.site_url or "unknown")

            try:
                myself_response = await self.data_source.get_current_user()
                self._cache_authenticated_jira_profile(myself_response)
            except Exception as e:
                self.logger.debug("Could not fetch authenticated Jira user during init: %s", e)

            return True

        except AtlassianMultiSiteError as e:
            # Notify + raise so the API returns the multi-site message, not a generic init error
            await self._notify_multi_site_ambiguity(e)
            raise ConnectorInitError(str(e)) from e
        except Exception as e:
            # Raise so the router can forward the real failure reason to the FE
            # (return False only yields a generic "check credentials" message).
            raise ConnectorInitError(str(e)) from e

    async def _withdraw_org_team_edge(self) -> None:
        """Earlier releases let the org's All team through the gate for projects open to anyone; nobody without a Jira
        account reads them. First in init and graph only, so an init that keeps failing cannot keep that edge; a failed
        withdrawal is logged, not raised, so init still reports what Jira answered, and every sync withdraws it again."""
        try:
            await self.data_entities_processor.withdraw_team_app_edge(self.connector_id)
        except Exception as e:
            self.logger.warning("Could not withdraw the org's All team from connector %s; the sync tries again: %s",
                                self.connector_id, e)

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        if isinstance(getattr(error, "__cause__", None), AtlassianMultiSiteError):
            return  # init already told them
        await notify_init_failed(self, "Jira", error)

    async def _notify_if_signed_out(self, error: Exception) -> bool:
        """Whether ``error`` ended the run because Jira no longer accepts the sign-in, after telling its owner."""
        if not isinstance(error, ReconnectRequiredError):
            return False
        # The token still works: counting it as rejected could switch the connector off.
        if isinstance(error, ProductAccessLostError) or not await switched_off_after_rejection(self, error):
            await notify_reconnect(self, str(error))
        return True

    async def _stop_if_signed_out(self) -> None:
        """Raise when Jira no longer accepts the sign-in: a dead token reads as an anonymous
        visitor, to whom projects and people look gone. An answer that does not say so is no reason to stop."""
        why = await self._rejected_sign_in()
        if why is None:
            return
        self.logger.debug(
            "Jira rejected the connector's credentials (HTTP 401) and they cannot be renewed (%s). The token was "
            "revoked, expired or is wrong, or its app was removed. The sync stops until the connector is reconnected.",
            why,
        )
        raise ReconnectRequiredError(
            f"Jira rejected this connector's sign-in ({why}). It may have been revoked or expired, or its app or "
            "account may have been removed. Syncing stopped and nothing was removed. Reconnect it, or replace its "
            "token, in the connector's settings."
        )

    async def _rejected_sign_in(self) -> str | None:
        if not await self._account_read_is_unauthorized():
            return None
        why = await renew_access_token(self)
        if why is not None:
            return why
        return "also after a token refresh" if await self._account_read_is_unauthorized() else None

    async def _account_read_is_unauthorized(self) -> bool:
        try:
            response = await self._call_with_retry(lambda ds: ds.get_current_user(), ctx="checking the sign-in")
            # A live token without the scope for this read also gets a 401.
            return response.status == HttpStatusCode.UNAUTHORIZED.value and "scope" not in response.text().lower()
        except Exception as e:
            self.logger.debug("Could not check the Jira sign-in: %s", e)
            return False

    async def _signed_in_to_jira(self) -> bool:
        """Whether Jira still recognises the account (``GET /myself`` answers 401 to an anonymous visitor)."""
        try:
            response = await self._call_with_retry(
                lambda ds: ds.get_current_user(), ctx="checking the Jira account"
            )
        except Exception as e:
            self.logger.warning("Could not ask Jira which account this connector uses: %s", type(e).__name__)
            return False
        if response.status != HttpStatusCode.OK.value:
            return False
        profile = self._safe_json_parse(response, "GET /myself")
        return isinstance(profile, dict) and bool(profile.get("accountId"))

    async def _notify_multi_site_ambiguity(self, error: AtlassianMultiSiteError) -> None:
        """Notify admin: account-level app reaches multiple sites — needs a new
        Resource-restricted OAuth app (grants cannot be changed on an existing app)."""
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR,
            severity=NotificationSeverity.ERROR,
            title=self._notification_title("requires a single-site OAuth app"),
            message=(
                "This OAuth app has access to multiple Jira sites. "
                "Create a single-site (resource-restricted) OAuth app in the "
                "Atlassian Developer Console, then reconnect."
            ),
            recipient_user_ids=[self.created_by],
        )

    def _notification_title(self, event: str) -> str:
        """Title like '{instance or Jira} connector {event}' for multi-instance clarity."""
        return f"{self.connector_instance_name or 'Jira'} connector {event}"

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A full sync that kept stored groups, roles, a lead, a project or its issues after a
        read that may pass next time (``_note_unread``) did not see them, and they cannot be
        told apart from what Jira removed, so nothing is unlinked after it. A lasting refusal
        (403) does not make every full sync incomplete: what it keeps is noted as seen
        instead, and a confirmed absence (400, 404) stays eligible for the unlink. A short
        user read on its own does not count either: what it holds back is noted as seen."""
        return FullSyncCoverage(complete=not self._kept_unread_access)

    def _note_unread(self, status: Optional[int], kept: Optional[tuple[str, str]] = None) -> None:
        """Record a read that failed and left stored access in place.

        ``status`` is the HTTP status, or None for a transport error or an exception. A 403
        is a lasting refusal: ``kept`` names what stays as stored, noted as seen later by
        ``_note_kept_after_refusal``. A 400 or 404 says the thing is not there, so nothing is
        kept. Anything else may pass on a later run, so the sync reports an incomplete read.
        """
        if status == HttpStatusCode.FORBIDDEN.value:
            if kept is not None:
                self._kept_after_refusal.append(kept)
        elif status is None or is_inconclusive_status(status):
            self._kept_unread_access = True

    async def _note_kept_after_refusal(self, projects: list[tuple[RecordGroup, Optional[list[Permission]]]]) -> None:
        """Note as seen the stored nodes kept after a lasting refusal, before run_sync returns.

        A project is noted through its record group, which also notes the groups and roles
        its stored grants come from. A project whose issue search was refused keeps its
        stored records. Each entry is handled once.
        """
        pending, self._kept_after_refusal = self._kept_after_refusal, []
        project_ids = {group.short_name: str(group.external_group_id) for group, _ in projects}
        for entity, external_id in pending:
            if entity == "projects":
                for project_id in project_ids.values():
                    await self._has_stored_access("record_group", project_id)
            elif entity == "project_roles":
                if external_id in project_ids:
                    await self._has_stored_access("record_group", project_ids[external_id])
                    await self._keep_scheme_roles(projects, {external_id})
            elif entity == "project_issues":
                if external_id in project_ids:
                    await self._keep_stored_records(project_ids[external_id])
            elif entity == "user_groups":
                await self._keep_stored_user_groups()
            elif entity == "project_role_ids":
                await self._keep_stored_project_roles(list(project_ids))
                await self._keep_scheme_roles(projects, set(project_ids))
            else:
                await self._has_stored_access(entity, external_id)

    async def _keep_scheme_roles(
        self, projects: list[tuple[RecordGroup, Optional[list[Permission]]]], project_keys: set[str]
    ) -> None:
        """Note the stored roles these projects' schemes grant on this sync as seen.

        Roles are not saved when their list was refused or the group list was, but the
        scheme is still saved, and it may grant a stored role its stored grants did not name.
        Unnoted, that role would lose its members and the new grant to the unlink. A scheme
        that could not be read, or the configuring-user grant after a refused one, names none.
        """
        for group, permissions in projects:
            if group.short_name not in project_keys:
                continue
            for permission in permissions or []:
                if permission.entity_type == EntityType.ROLE and permission.external_id:
                    await self._has_stored_access("role", str(permission.external_id))

    async def _keep_stored_project_roles(self, project_keys: list[str]) -> None:
        """Note each project's stored roles as seen by a full sync in progress, without saving them.

        The group list was refused, so roles are not synced (a role saved without its groups'
        members would lose them), but the role lists can still be read. A role a project grant
        does not name is kept this way too. A role list that fails in a way that may pass on a
        later run reports an incomplete read instead, so nothing is unlinked. A refused one
        (403) is lasting: the roles the project's stored grants name are kept through the
        project, and the others give no one access.
        """
        for project_key in project_keys:
            try:
                response = await self._call_with_retry(
                    lambda ds, key=project_key: ds.get_project_roles(projectIdOrKey=key),
                    ctx=f"roles for project {project_key}",
                )
                if response.status != HttpStatusCode.OK.value:
                    raise JiraReadError(response.status, f"HTTP {response.status}")
                roles = response.json()
                if not isinstance(roles, dict):
                    raise ValueError("the role list is not a mapping")
            except JiraReadError as e:
                self.logger.warning("⚠️ Could not read the roles of project %s to keep them: %s", project_key, e)
                self._note_unread(e.status)
                continue
            except Exception as e:
                self.logger.warning("⚠️ Could not read the roles of project %s to keep them: %s", project_key, e)
                self._kept_unread_access = True
                continue
            for role_name, role_url in roles.items():
                if role_name == ATLASSIAN_ADDONS_PROJECT_ROLE:
                    continue
                if not isinstance(role_url, str):
                    # A role that cannot be named cannot be kept, so nothing is unlinked.
                    self.logger.warning("⚠️ Role %s of project %s has no URL to keep it by", role_name, project_key)
                    self._kept_unread_access = True
                    continue
                role_id = role_url.rstrip("/").split("/")[-1]
                await self._has_stored_access("role", f"{project_key}_{role_id}")

    async def _keep_stored_user_groups(self) -> None:
        """Note every stored user group of this connector as seen by a full sync in progress.

        The group list could not be read in full, so which groups still exist is unknown,
        including ones no project grant names. If they cannot be listed, the run reports an
        incomplete read instead, so nothing is unlinked.
        """
        try:
            groups = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
        except Exception as e:
            self.logger.warning("⚠️ Could not list the stored groups to keep them: %s", e)
            self._kept_unread_access = True
            return
        self.data_entities_processor.note_kept_user_groups(self.connector_id, groups)

    async def _keep_stored_records(
        self, project_id: str, issue_ids: set[str] | None = None, close: AbstractSet[str] = frozenset(),
        close_files: AbstractSet[str] = frozenset(),
    ) -> None:
        """Note this project's stored records as seen by a full sync in progress: its issues
        could not be read, so they stay as stored and must survive the unlink after it. So does
        the project's record group, even with no grants of its own, for the records' links into it. Soft-deleted
        records too: a restored issue must come back with its edges. With ``issue_ids``, only those issues, the
        files and comments filed under them and the comments' files: their sub-tasks are written when still in Jira.
        Those in ``close`` (whose build failed) are first stored closed, as their access was not read again
        (``close_kept_issues``), on the whole-project keep too, and so are the attachments in ``close_files`` (whose
        record could not be built, wherever filed); one that cannot be closed is not kept, nor is anything under it,
        so the unlink takes their edges."""
        await self.data_entities_processor.note_kept_record_group(self.connector_id, project_id)
        filed_under = close if issue_ids is None else issue_ids
        page_size = 1000
        after_key: Optional[str] = None
        every_id: list[str] = []
        stored: list[Record] = []
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, project_id, page_size, after_key, visibility=RecordVisibility.ALL,
            )
            if issue_ids is None:
                every_id += [record.id for record in page]
            stored += [
                record for record in page
                if record.external_record_id in filed_under or record.external_record_id in close_files
                or (record.parent_external_record_id in filed_under
                    and record.record_type in (RecordType.FILE, RecordType.COMMENT))
            ]
            if len(page) < page_size:
                break
            after_key = page[-1].id
        unclosed = await close_kept_issues(
            self.data_entities_processor, stored, (close & filed_under) | close_files, self.logger,
        )
        unkept = [record for record in stored
                  if record.external_record_id in unclosed or record.parent_external_record_id in unclosed]
        if issue_ids is None:
            dropped = set(await self._with_their_files(
                [record for record in unkept if record.record_type == RecordType.COMMENT], RecordVisibility.ALL,
            )) | {record.id for record in unkept}
            self.data_entities_processor.note_kept_records(
                self.connector_id, [record_id for record_id in every_id if record_id not in dropped],
            )
            return
        kept = [record for record in stored
                if record.external_record_id not in unclosed and record.parent_external_record_id not in unclosed]
        unclosed_ids = {record.id for record in stored if record.external_record_id in unclosed}
        closed = (close & filed_under) - unclosed
        # What is filed under a closed issue reads through it, so nobody reads it either.
        for under_closed in (False, True):
            part = [record for record in kept if (record.parent_external_record_id in closed) is under_closed]
            comments = [record for record in part if record.record_type == RecordType.COMMENT]
            files = await self._with_their_files(comments, RecordVisibility.ALL) if comments else []
            self.data_entities_processor.note_kept_records(
                self.connector_id,
                [record.id for record in part] + [record_id for record_id in files if record_id not in unclosed_ids],
                access_read=under_closed,
            )

    def _project_access_may_be_partial(self, project_key: str) -> bool:
        """Whether this project's access list may be partial: the user list was not read in
        full, so a user it names, or a role or lead under a renamed key, may be missing; or it
        grants an application role that this sync's unread role list could not map to groups; or
        Jira refused to share who may open it."""
        return (
            self._user_read_unfinished
            or project_key in self._projects_naming_unread_roles
            or project_key in self._projects_scheme_refused
        )

    # ============================================================================
    # Authentication & Token Management
    # ============================================================================

    async def _get_fresh_datasource(self) -> JiraDataSource:
        """Return a DataSource; for OAuth, refresh the access token from config if it changed."""
        if not self.external_client:
            raise connector_not_ready(self.display_name)

        config_path = OAUTH_JIRA_CONFIG_PATH.format(connector_id=self.connector_id)
        config = await self.config_service.get_config(config_path)
        if not config:
            raise connector_not_ready(self.display_name)

        auth_config = config.get("auth", {}) or {}
        auth_type = auth_config.get("authType", "OAUTH")
        if auth_type == "API_TOKEN":
            return JiraDataSource(self.external_client)

        credentials_config = config.get("credentials", {}) or {}
        fresh_token = credentials_config.get("access_token", "")
        if not fresh_token:
            raise connector_not_ready(self.display_name)

        internal_client = self.external_client.get_client()
        if internal_client.get_token() != fresh_token:
            self.logger.debug("🔄 Updating client with refreshed access token")
            internal_client.set_token(fresh_token)

        return JiraDataSource(self.external_client)

    # ============================================================================
    # Sync Orchestration
    # ============================================================================

    async def run_sync(self) -> None:
        """Main sync flow: users → groups → projects/roles → issues → deletions."""
        self._attribute_fields_settled = False
        self._attribute_scope_generation = None
        try:
            await self._read_attribute_scope_generation()
            # First, with no source call: it can raise outside its own try, and must not skip the removal pass.
            self._user_listing = None
            await self.drop_authenticator_link_if_listed()
            if self.scope == ConnectorScope.TEAM.value:
                # Again here, raising: init only logs a failed withdrawal, so its error stays the one Jira caused.
                await self.data_entities_processor.withdraw_team_app_edge(self.connector_id)
            # 1. Init is done by event_service / setup before run_sync is scheduled
            if not self.data_source:
                init_error = RuntimeError(
                    f"Jira connector {self.connector_id} not initialized. Call init() first."
                )
                init_error._notification_sent = True
                raise init_error

            await self._stop_if_signed_out()

            # 2. Load latest sync/indexing filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service,
                "jira",
                self.connector_id,
                self.logger,
                required=True,
            )

            # 3. Require active PipesHub users (ACL targets). A failed read raises: read as none, the sync would stop
            # as if the org had no users, and nobody would be told.
            users = await self.data_entities_processor.get_all_active_users(raise_on_error=True)
            if not users:
                self.logger.info("ℹ️ No users found")
                return

            # 4. Sync Jira users and groups (reuse the active-user list from the guard above)
            self._kept_unread_access = False
            self.kept_unread_access = False
            self._kept_after_refusal = []
            jira_users = await self._fetch_users(active_pipeshub_users=users)
            if self._user_read_unfinished:
                # Access already stored is kept; what has none stored yet is saved from what
                # was read, since holding it back would leave it with no access at all.
                self.logger.warning(
                    "⚠️ The Jira user list could not be read in full: stored group members, roles, leads and "
                    "project access are kept, and anything with nothing stored is saved from what was read. "
                    "The next sync reads it again"
                )
            self._app_roles_mapping = await self._fetch_application_roles_to_groups_mapping()
            if self._app_roles_forbidden:
                note_unread_parts()  # access that depends on the refused list may be out of date: not a plain success
            licensed_users = await self._keep_licensed_users(jira_users, self._app_roles_mapping)
            unlicensed_ids = self._unlicensed_ids(jira_users, licensed_users)
            jira_users = licensed_users
            # Their issues were written without their own grants (or lost them when withdrawn).
            self._newly_listed_account_ids = await self._note_newly_listed(jira_users)
            if jira_users:
                await self._link_app_users(jira_users)
                self.logger.info(f"👥 Synced {len(jira_users)} Jira users")
            # An account missing from the list is gone only after a complete read; one it shows deactivated or
            # without product access is ineligible whatever the read.
            linked_before = len(self._stored_app_users)
            withdrawn = await self._withdraw_ineligible_app_users(
                jira_users, unlicensed_ids | (
                    self._deactivated_account_ids if self._directory_read_complete() else self._shown_inactive_ids)
            )
            await self._link_authenticated_account()
            await self._stop_if_account_unlicensed(withdrawn=len(withdrawn), linked=linked_before)
            await self._tell_mass_withdrawal(withdrawn=withdrawn, linked=linked_before)
            # After the licence check: it may read the roles again, and a sync that stops there saves no role list.
            await self._read_level_roles()
            # Saving a group replaces its members, so on an unfinished user read a group whose
            # members are stored keeps them.
            groups_members_map = await self._sync_user_groups(jira_users)

            # 5. Resolve project filter, then fetch projects
            projects, raw_projects = await self._fetch_filtered_projects(jira_users)
            self._synced_project_keys = {group.short_name for group, _ in projects if group.short_name}

            # 6. Sync roles, then record groups (projects + permissions)
            project_keys_for_roles = [proj.short_name for proj, _ in projects]
            if groups_members_map is None:
                # A role saved without a group's members would take their access away.
                self.logger.warning(
                    "Keeping the stored members of every project role: the group list could not be read in full"
                )
                self._role_ids = {}  # no role read this sync: a comment naming a role by name alone grants nobody
                self._role_members = {}
            else:
                await self._sync_project_roles(project_keys_for_roles, jira_users, groups_members_map)
            await self._sync_project_lead_roles(raw_projects, jira_users)
            await self._note_kept_after_refusal(projects)
            # Saving a project replaces its access list, so projects whose scheme could not
            # be read are left as stored; their issues are still synced below.
            for group, perms in projects:
                if perms is None:
                    self.logger.warning(
                        "Keeping the stored access of project %s: its permission scheme could not be read",
                        group.short_name,
                    )
                    # Noted as seen by a full sync in progress when it has stored grants, so
                    # the unlink after that sync does not take away the access kept here.
                    await self._has_stored_access("record_group", str(group.external_group_id))
            # Each is a project whose access may be out of date: the run is not a plain success.
            note_unread_parts(sum(
                perms is None or group.short_name in self._projects_scheme_refused for group, perms in projects))
            if self._projects_naming_unread_roles and not self._app_roles_forbidden:
                note_unread_parts()  # the role list, for the projects that name a role; a refused one is counted above
            readable_projects = await self._keep_stored_project_access(projects)
            await self.data_entities_processor.on_new_record_groups(readable_projects)
            # A project kept as stored may still be granted through roles under its old key.
            access_written_in_full = len(readable_projects) == len(projects)

            # 7. Sync issues (incremental via checkpoint), then deletions
            await self._load_attribute_fields()
            # The field list just read names the story point fields the declaration cites.
            await self.publish_declaration()
            await self._stamp_commenters_if_first_sync()
            last_sync_time = await self._get_issues_sync_checkpoint()
            sync_stats = await self._sync_all_project_issues(projects, jira_users, last_sync_time)
            failed_issue_projects = set(sync_stats.get("failed_project_keys") or [])
            complete = await self._record_attribute_coverage(projects, sync_stats)
            self._start_values_passes(complete=complete)
            await self._update_issues_sync_checkpoint(sync_stats, len(projects))
            read_projects = [group for group, _ in projects if group.short_name not in failed_issue_projects]
            await self._handle_issue_deletions(last_sync_time, read_projects)
            await self._file_parted_issues(read_projects, jira_users)

            # Projects this sync no longer covers, and roles left under a project key it no
            # longer has. Neither can fail the sync: a read that fails changes nothing.
            await self._remove_projects_no_longer_synced({group.external_group_id for group, _ in projects})
            if access_written_in_full:
                await self._remove_roles_of_other_projects({group.short_name for group, _ in projects if group.short_name})

            # 8. Backfill placeholder ancestors that out-of-scope sync filters left
            # unreconciled (metadata only; they remain non-indexed stubs).
            swept = await self._sweep_placeholder_records(
                synced_project_ids={p.external_group_id for p, _ in projects},
                # Projects whose leveled issues were all re-read get their stubs re-submitted
                # too, so stubs written open before issue security existed are corrected once.
                full_sync_project_ids=(sync_stats.get("full_sync_project_ids") or set())
                | (sync_stats.get("leveled_reread_project_ids") or set()),
            )
            self._read_in_full = {}  # the id of every issue: not held until the next sync
            await self._people_to_reread_handed_on(sync_stats, swept=swept)
            await self._join_values_passes()
            await self._commenter_backfill().run()

            # 9. Outcome: notify when any project failed issue sync (include keys)
            failed_keys = sync_stats.get("failed_project_keys") or []
            failed_statuses = sync_stats.get("failed_project_statuses") or {}
            # A read that may pass next time fails the run below, but must not hold back the whole full sync's unlink: the
            # project's stored issues are noted as seen, so only what a read in full shows gone is unlinked.
            transient = [k for k in failed_keys
                         if failed_statuses.get(k) is None or (failed_statuses[k] != HttpStatusCode.FORBIDDEN.value
                                                               and is_inconclusive_status(failed_statuses[k]))]
            for key in failed_keys:
                if key in transient:
                    self._kept_after_refusal.append(("project_issues", key))
                else:
                    # Issues not read would look gone to a full sync's unlink.
                    self._note_unread(failed_statuses.get(key), ("project_issues", key))
            await self._note_kept_after_refusal(projects)
            if failed_keys:
                preview = ", ".join(failed_keys[:10])
                if len(failed_keys) > 10:
                    preview = f"{preview}, and {len(failed_keys) - 10} more"
                self.logger.warning(
                    "⚠️ Jira sync: %s/%s project(s) failed to sync issues: %s",
                    len(failed_keys), len(projects), preview,
                )
                await self._stop_if_signed_out()
                await self.notify(
                    type=NotificationType.CONNECTOR_SYNC_ERROR,
                    severity=NotificationSeverity.ERROR,
                    title=self._notification_title("couldn't sync some projects"),
                    message=(
                        f"Couldn't sync issues for {len(failed_keys)} project(s): {preview}. "
                        "Retry sync; check Jira access if it keeps failing."
                    ),
                )

            # A refusal (403) or a missing project (400, 404) is the account's lasting answer, already notified and kept
            # as stored: failing every run for it would hide the others. A read that may pass next time leaves the graph
            # without that project's newest issues, so this run must not look like a success.
            if transient:
                incomplete = IncompleteSyncError(
                    f"Jira sync incomplete: {len(transient)} project(s) failed to sync issues: "
                    f"{', '.join(transient[:10])}{f', and {len(transient) - 10} more' if len(transient) > 10 else ''}"
                )
                incomplete._notification_sent = True  # the notification above already said it
                raise incomplete

            self.logger.info(
                f"✅ Jira sync {'finished in part' if unread_parts() else 'completed'}. Total: {sync_stats['total_synced']} issues "
                f"(New: {sync_stats['new_count']}, Updated: {sync_stats['updated_count']})"
            )

        except Exception as e:
            # Skip if init/multi-site already notified for this failure
            if await self._notify_if_signed_out(e):
                pass
            elif not isinstance(e, ConnectorInitError) and not getattr(e, "_notification_sent", False):
                await self.notify(
                    type=NotificationType.CONNECTOR_SYNC_ERROR,
                    severity=NotificationSeverity.ERROR,
                    title=self._notification_title("sync failed"),
                    message=(
                        f"The sync stopped due to an error: {str(e)[:200]}. Recent Jira changes "
                        "may not be reflected yet. Run the sync again; if it keeps failing, "
                        "check the connector's configuration."
                    ),
                )
            raise
        else:
            note_token_accepted(self)
        finally:
            try:
                if not self._attribute_fields_settled:
                    # Stopped before the field list was read and registered: Jira may have restricted a field since, and
                    # the values stored issues hold for it would keep reaching their readers under the old visibility.
                    # Drained even through a second cancel: its store write must end before the lease is released.
                    await finish_despite_cancel(self._restrict_unconfirmed_attribute_fields())
            finally:
                await self._stop_values_passes()
                self._app_roles_mapping = None
                self._synced_project_keys = None

    # ============================================================================
    # Placeholder Sweep
    # ============================================================================

    async def _sweep_placeholder_records(
        self,
        synced_project_ids: set[str],
        full_sync_project_ids: set[str] | None = None,
    ) -> bool:
        """Backfill the full ancestor breadcrumb for placeholder stubs left unreconciled.

        Time/created-time sync filters don't respect hierarchy: an in-scope child can be
        synced while its parent (and higher ancestors) are filtered out, leaving stubs
        keyed by the ancestors' issue ids with no name, status or weburl.

        This is an ancestor-closure walk over child->parent pointers, implemented as a
        frontier BFS with a ``visited`` set (dedup + cycle guard) and a boundary that stops
        at ancestors already materialized as real records:

          - seed the frontier from the stubs this sync left behind (one DB query);
          - fetch each frontier level from source in one bulk call per 100 stubs, refreshing
            metadata but keeping ``is_placeholder=True`` so out-of-scope ancestors are never
            indexed or searchable;
          - expand to each fetched issue's parent, skipping ones already visited or already
            real in the graph, until the frontier drains. A real one the filters leave out now
            gives way to a stub first: the end of the full sync would unlink it.

        Seeds are restricted to ticket stubs inside ``synced_project_ids``. A Jira parent is
        always in its child's project, so a stub outside that set is a cross-project *link*
        stub — fetching it would pull an issue the project filter deliberately excluded.

        Of those, only two kinds need work, so an incremental sync that changed nothing does
        no source calls and no writes:

          - never backfilled (``external_revision_id is None``, as minted by
            ``_create_placeholder_parent_record``) — it still carries the raw issue id as
            its name;
          - inside a project in ``full_sync_project_ids`` — a full sync deleted its
            BELONGS_TO / PARENT_CHILD edges, so it must be re-submitted to restore them.

        An already-backfilled stub is left alone, which means a rename at source is only
        picked up when its project is full-synced or the ancestor enters scope. That is the
        intended trade: a stub is a non-indexed breadcrumb, not worth a fetch every sync.

        Reconciliation is keyed by external id and idempotent, so an interrupted sweep is
        completed by the next sync's sweep. Returns False when it was skipped because the
        synced users could not be read, or an ancestor could not be read; True otherwise
        (nothing to do included).
        """
        if not synced_project_ids:
            return True

        full_sync_project_ids = full_sync_project_ids or set()
        visited: set[str] = set()
        frontier: list[Record] = []
        for stub in await self.data_entities_processor.get_placeholder_records(self.connector_id):
            if (
                stub.record_type != RecordType.TICKET
                or stub.external_record_group_id not in synced_project_ids
                or stub.external_record_id in visited
            ):
                continue
            needs_backfill = stub.external_revision_id is None
            needs_edge_restore = stub.external_record_group_id in full_sync_project_ids
            if not (needs_backfill or needs_edge_restore):
                continue
            visited.add(stub.external_record_id)
            frontier.append(stub)

        if not frontier:
            return True

        # Jira's issue payload omits emailAddress, so resolve creator/reporter/assignee
        # against the synced directory exactly as the reindex path does. An empty directory from a
        # failed read would take every stub's level grants away, so the sweep waits for the next sync.
        try:
            synced_users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        except Exception as e:
            self.logger.warning("Placeholder sweep skipped: the synced users could not be read: %s", e)
            return False
        user_by_account_id: dict[str, AppUser] = {
            u.source_user_id: u for u in synced_users if u.source_user_id
        }

        depth = 0
        self._ancestor_read_failed = False
        while frontier:
            depth += 1
            self.logger.debug(f"🧹 Placeholder sweep: backfilling {len(frontier)} ancestor stub(s)")
            issues = await self._bulk_fetch_ancestor_level(frontier)
            fetched = [issue for issue in issues if issue]
            self._remember_parent_levels(fetched)
            await self._learn_parent_levels(fetched)

            backfills: list[tuple[Record, list[Permission]]] = []
            parent_refs: list[str] = []
            for stub, issue in zip(frontier, issues):
                # A parent can live in another project (an epic over stories elsewhere). One in
                # a project this sync does not cover stays a bare stub: storing its title would
                # copy data from a project that was left out, possibly one its readers cannot see.
                in_scope = bool(issue) and str(
                    ((issue.get("fields") or {}).get("project") or {}).get("id") or ""
                ) in synced_project_ids
                if in_scope:
                    record = self._build_ancestor_stub(issue, stub, user_by_account_id)
                else:
                    # Source fetch failed (deleted/inaccessible). Re-submit the persisted stub
                    # anyway so its structural edges — record group (BELONGS_TO) and parent
                    # (PARENT_CHILD) — which a full sync deletes are still restored.
                    record = stub
                record.is_placeholder = True
                backfills.append((record, self._secure_ancestor_stub(record, issue, user_by_account_id)))
                if record.parent_external_record_id:
                    parent_refs.append(record.parent_external_record_id)

            await self._put_stubs_for_parents_left_out(set(parent_refs) - visited)
            # Creates/updates the stubs and, via _handle_parent_record, materializes the
            # next level's parent stubs so we can pick them up below.
            await self.data_entities_processor.on_new_records(backfills)

            next_frontier: list[Record] = []
            for parent_ext_id in parent_refs:
                if parent_ext_id in visited:
                    continue
                visited.add(parent_ext_id)
                parent_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=parent_ext_id,
                )
                if parent_record is None:
                    continue  # stub should exist after on_new_records; skip defensively
                if not parent_record.is_placeholder:
                    continue  # boundary: ancestor already synced in scope — nothing to backfill
                next_frontier.append(parent_record)

            if depth >= PLACEHOLDER_SWEEP_MAX_DEPTH and next_frontier:
                self.logger.error(
                    f"Placeholder sweep hit the depth cap ({PLACEHOLDER_SWEEP_MAX_DEPTH}) with "
                    f"{len(next_frontier)} stub(s) unresolved; aborting"
                )
                break
            frontier = next_frontier
        return not self._ancestor_read_failed

    async def _bulk_fetch_ancestor_level(
        self, frontier: list[Record]
    ) -> list[dict[str, Any] | None]:
        """Fetch one frontier level from source, returning results aligned with ``frontier``.

        One ``bulkfetch`` call per 100 stubs instead of a fetch per stub: a 500-stub level
        costs 5 requests rather than 500. Entries are ``None`` for ids Jira did not return
        (deleted, or not visible to the connector account).
        """
        chunks = [
            frontier[i:i + PLACEHOLDER_SWEEP_BATCH]
            for i in range(0, len(frontier), PLACEHOLDER_SWEEP_BATCH)
        ]

        async def fetch_chunk(chunk: list[Record]) -> dict[str, dict[str, Any]]:
            issue_ids = [stub.external_record_id for stub in chunk]
            ctx = f"bulk-fetching {len(issue_ids)} placeholder ancestor(s)"
            try:
                response = await self._call_with_retry(
                    lambda ds: ds.bulk_fetch_issues(
                        issueIdsOrKeys=issue_ids,
                        fields=ANCESTOR_STUB_FIELDS + sorted({
                            f for ctx in self._issue_security.values() for f in ctx.custom_field_ids
                        }),
                    ),
                    ctx=ctx,
                )
            except Exception as e:
                self.logger.warning(f"Placeholder sweep: {ctx} failed: {e}")
                self._ancestor_read_failed = True
                return {}

            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"Placeholder sweep: {ctx} returned HTTP {response.status}")
                self._ancestor_read_failed = True
                return {}

            payload = self._safe_json_parse(response, "placeholder ancestor bulk fetch")
            if not payload:
                self._ancestor_read_failed = True
                return {}
            if isinstance(payload.get("issueErrors"), list) and payload["issueErrors"]:
                # BulkIssueResults.issueErrors: "When Jira can't return an issue enumerated in a request due to a
                # retriable error or payload constraint, we'll return the respective issue ID with a corresponding
                # error message." Not an answer about those issues: the sweep is not complete.
                # (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/)
                self._ancestor_read_failed = True
            return {
                issue["id"]: issue
                for issue in payload.get("issues") or []
                if isinstance(issue, dict) and issue.get("id")
            }

        issue_by_id: dict[str, dict[str, Any]] = {}
        for chunk_result in await self._map_bounded(chunks, fetch_chunk):
            issue_by_id.update(chunk_result)

        return [issue_by_id.get(stub.external_record_id) for stub in frontier]

    def _secure_ancestor_stub(
        self, record: Record, issue: dict[str, Any] | None, user_by_account_id: dict[str, AppUser],
    ) -> list[Permission]:
        """Give a stub its issue's level, so browsing lists its title only to the level's holders. In its own
        project it takes its level's record group, as the issue would: the group's write moves it at once, and
        an incremental sync does not send an already backfilled stub through the sweep again."""
        fields = (issue or {}).get("fields") or {}
        project_id = (fields.get("project") or {}).get("id")
        context = self._issue_security.get(project_id)
        if context is None:
            return []
        issue_data = self._extract_issue_data(issue, user_by_account_id)
        permissions, _ = apply_issue_access(
            record,
            fields,
            is_subtask=bool((fields.get("issuetype") or {}).get("subtask")),
            project_key=(fields.get("project") or {}).get("key") or "",
            context=context,
            user_by_account_id=self._grant_directory(user_by_account_id),
            app_roles_mapping=self._level_roles,
            reporter_email=issue_data["reporter_email"],
            assignee_email=issue_data["assignee_email"],
            project_id=str(project_id) if project_id and str(project_id) == record.external_record_group_id else None,
        )
        return self._directory_grants(permissions, user_by_account_id)

    def _build_ancestor_stub(
        self,
        issue: dict[str, Any],
        stub: Record,
        user_by_account_id: dict[str, AppUser],
    ) -> Record:
        """Refresh a stub's metadata from source, keeping it a stub.

        Unlike Confluence — where contentless folder ancestors are backfilled as real
        records — every Jira ancestor is an issue with indexable content, so all of them
        stay ``is_placeholder=True``: name, status and hierarchy only, never searchable.

        The revision is namespaced with ``PLACEHOLDER_REVISION_PREFIX`` rather than left
        unset: ``_process_record`` writes an existing record only when the revision
        differs, so an unset revision matches the stored stub's and this backfill would
        never reach the graph. The prefix also guarantees the stub never collides with the
        real issue's revision, so promotion persists even when the ancestor enters scope
        without having changed at source (e.g. the user widens the modified-date filter).
        """
        issue_data = self._extract_issue_data(issue, user_by_account_id)
        fields = issue.get("fields") or {}
        project = fields.get("project") or {}
        parent_external_id = issue_data["parent_external_id"]
        if issue_data["parent_unread"] and stub.parent_external_record_id == issue_data["parent_unread"]:
            parent_external_id = issue_data["parent_unread"]
        if issue_data["subtask_unplaced"]:
            parent_external_id = stub.parent_external_record_id
        issue_key = issue_data["issue_key"]
        atlassian_domain = self.site_url or ""

        return TicketRecord(
            id=stub.id,
            org_id=self.data_entities_processor.org_id,
            priority=issue_data["priority"],
            status=issue_data["status"],
            source_status=issue_data.get("source_status"),
            resolved_at=issue_data.get("resolved_at"),
            due_date=issue_data.get("due_date"),
            state_category=issue_data["work_fields"]["state_category"],
            type=issue_data["issue_type"],
            creator_email=issue_data["creator_email"],
            creator_name=issue_data["creator_name"],
            reporter_email=issue_data["reporter_email"],
            reporter_name=issue_data["reporter_name"],
            assignee=issue_data["assignee_name"],
            assignee_email=issue_data["assignee_email"],
            **issue_data["ticket_people"],
            external_record_id=stub.external_record_id,
            external_revision_id=f"{PLACEHOLDER_REVISION_PREFIX}{issue_data['updated_at']}",
            record_name=issue_data["issue_name"],
            record_type=RecordType.TICKET,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            record_group_type=RecordGroupType.PROJECT,
            external_record_group_id=project.get("id") or stub.external_record_group_id,
            parent_external_record_id=parent_external_id,
            parent_record_type=RecordType.TICKET if parent_external_id else None,
            version=stub.version,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl=f"{atlassian_domain}/browse/{issue_key}" if atlassian_domain and issue_key else None,
            source_created_at=issue_data["created_at"],
            source_updated_at=issue_data["updated_at"],
            created_at=issue_data["created_at"],
            updated_at=issue_data["updated_at"],
            inherit_permissions=True,
            preview_renderable=False,
            is_dependent_node=False,
            parent_node_id=None,
            is_placeholder=True,
        )

    # ============================================================================
    # Filter Options
    # ============================================================================

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """
        Get dynamic filter options for Jira filters with pagination.
        """
        if filter_key == "project_keys":
            return await self._get_project_options(page, limit, search)
        else:
            raise ValueError(f"Unsupported filter key: {filter_key}")

    async def _get_project_options(
        self,
        page: int,
        limit: int,
        search: Optional[str]
    ) -> FilterOptionsResponse:
        """Fetch available Jira projects with pagination.

        Uses search_projects API with optional search term filtering.
        Jira uses startAt/maxResults pagination (not cursor-based).
        """
        # Get fresh datasource with refreshed OAuth token
        datasource = await self._get_fresh_datasource()

        # Calculate startAt for pagination (Jira uses 0-based startAt)
        start_at = (page - 1) * limit

        try:
            query = search

            # Fetch projects using the search_projects API.
            # No expand parameter needed - we only use 'key' and 'name' which are in default response.
            response = await datasource.search_projects(
                maxResults=limit,
                startAt=start_at,
                query=query
            )

            if not response or response.status != HttpStatusCode.OK.value:
                raise ApiCallError(
                    f"Failed to fetch projects: HTTP {response.status if response else 'No response'}",
                    status_code=response.status if response else None,
                )

            response_data = self._safe_json_parse(response, "project search")
            if response_data is None:
                raise RuntimeError("Failed to parse project search response")
            projects_list = response_data.get("values", [])

            # Use Jira's isLast flag as the source of truth for pagination.
            is_last = response_data.get("isLast", False)
            has_more = not is_last

            # Convert to FilterOption objects.
            options = [
                FilterOption(
                    id=project.get("key"),  # Use key as id since filter expects keys.
                    label=f"{project.get('name', '')} ({project.get('key', '')})"
                )
                for project in projects_list
                if project.get("key") and project.get("name")
            ]

            return FilterOptionsResponse(
                success=True,
                options=options,
                page=page,
                limit=limit,
                has_more=has_more,
                cursor=None  # Jira doesn't use cursor-based pagination.
            )
        except Exception as e:
            self.logger.error(f"❌ Error fetching projects: {e}")
            raise

    # ============================================================================
    # Sync Points & Checkpoints
    # ============================================================================

    async def _get_issues_sync_checkpoint(self) -> Optional[int]:
        """
        Get global sync checkpoint.
        """
        try:
            sync_point_data = await self.issues_sync_point.read_sync_point("issues_global")
            return sync_point_data.get("last_sync_time") if sync_point_data else None
        except Exception as e:
            self.logger.debug("Could not read global issues sync checkpoint (treating as no checkpoint): %s", e)
            return None

    async def _has_stored_access(self, entity: str, external_id: str) -> bool:
        """Whether this connector's ``entity`` (``record_group``, ``user_group`` or ``role``)
        ``external_id`` already has permission edges stored.

        Asked only when a write may be partial this sync: stored edges are access worth
        keeping, and with none there is nothing to keep, so what was read is saved. A node
        found stored is held back, so it is noted as seen by a full sync in progress and the
        unlink after that sync leaves its edges alone. A read that fails raises
        ``StoredAccessReadError``, which stops the sync before the write: a failed read is
        never taken for "nothing stored".
        """
        try:
            return await self.data_entities_processor.has_stored_permissions(
                entity, self.connector_id, external_id, keep=True
            )
        except Exception as e:
            raise StoredAccessReadError(
                f"Could not read the stored access of {entity} {external_id}: {e}"
            ) from e

    async def _keep_stored_project_access(
        self, projects: list[tuple[RecordGroup, list[Permission] | None]]
    ) -> list[tuple[RecordGroup, list[Permission]]]:
        """Leave out the projects whose access list may be partial this sync and that already
        have stored access, so their stored list is kept. The rest are saved as read, and so is one
        held back only by a refused role list (403), together with its stored groups. One whose access could not be
        read at all (None) is left out too. A project that left and returned keeps nothing: only what was read is saved."""
        kept: list[tuple[RecordGroup, list[Permission]]] = []
        for group, permissions in projects:
            if permissions is None:
                if await self._left_and_returned(group):
                    kept.append((group, []))
                continue
            if self._project_access_may_be_partial(group.short_name) and await self._has_stored_access(
                "record_group", str(group.external_group_id)
            ) and not await self._left_and_returned(group):
                # A user list not read in full can miss a person who still has access, so it keeps the whole list.
                # So does a refused permission scheme: nothing of that project's access was read.
                if (
                    self._app_roles_forbidden and self._directory_read_complete()
                    and group.short_name not in self._projects_scheme_refused
                ):
                    kept.append((group, await self._with_stored_groups(group, permissions)))
                    continue
                self.logger.warning(
                    "Keeping the stored access of project %s: its access list may be incomplete this sync",
                    group.short_name,
                )
                continue
            kept.append((group, permissions))
        return kept

    async def _left_and_returned(self, group: RecordGroup) -> bool:
        """Whether the project left the sync and is listed again: leaving marks the project itself as gone. Its records say
        nothing, since the issues of one still in the sync can all be deleted in Jira too. ``_delete_project`` drops the
        stored access first, so one whose removal stopped before the mark has none to keep; those removed by an earlier
        version may still hold theirs."""
        try:
            stored = await self.data_entities_processor.get_record_group_by_external_id(
                self.connector_id, str(group.external_group_id))
        except Exception as e:
            raise StoredAccessReadError(f"Could not read whether project {group.short_name} had left the sync: {e}") from e
        return stored is not None and stored.is_deleted_at_source

    async def _with_stored_groups(self, group: RecordGroup, permissions: list[Permission]) -> list[Permission]:
        """What was read of a project's access, plus every group already stored on it."""
        # The account keeps its grant also when Jira now hides its email: its stored link still holds the address.
        own_id = self._authenticated_jira_account_id
        own_emails = {(u.email or "").lower() for u in self._stored_app_users if own_id and u.source_user_id == own_id}
        permissions, unread = await with_stored_groups(
            self.data_entities_processor, self.connector_id, group, permissions,
            fallback=self._refused_role_grants.get(group.short_name),
            own_accounts=[(own_id, (own_emails | {(self._authenticated_jira_email or "").lower()}) - {""})],
        )
        if unread:
            self.kept_unread_access = True
            self.logger.info("Keeping %d stored group(s) of project %s that this sync could not confirm",
                             unread, group.short_name)
        return permissions

    async def _update_issues_sync_checkpoint(self, stats: dict[str, int], project_count: int) -> None:
        """
        Update global sync checkpoint.
        """
        if stats["total_synced"] > 0 or project_count > 0:
            current_time = get_epoch_timestamp_in_ms()
            sync_point_data = {
                "last_sync_time": current_time
            }
            await self.issues_sync_point.update_sync_point("issues_global", sync_point_data)

    async def _get_project_sync_checkpoint(self, project_key: str) -> dict[str, Any]:
        """
        Get project-specific sync checkpoint.

        Returns:
            Dict with last_sync_time and last_issue_updated
        """
        sync_point_key = f"project_{project_key}"
        return await self.issues_sync_point.read_sync_point(sync_point_key)

    async def _update_project_sync_checkpoint(
        self,
        project_key: str,
        last_sync_time: Optional[int] = None,
        last_issue_updated: Optional[int] = None,
        security_levels: str | None = None,
        issue_placement: str | None = None,
        subtask_parents: str | None = None,
        browse_holders: str | None = None,
        issues_to_retry: str | None = None,
        people_reread: str | None = None,
        people_read: int | None = None,
        level_field_groups: str | None = None,
        picker_groups: str | None = None,
        attributes_reread: str | None = None,
        *,
        add_retry: str | None = None,
        ack_retry: dict[str, str] | None = None,
    ) -> None:
        """
        Update project-specific sync checkpoint.

        Args:
            project_key: Project key (e.g., "PROJ")
            last_sync_time: Timestamp when checkpoint was updated (metadata only)
            last_issue_updated: Updated timestamp of last processed issue (used for resume AND next incremental sync)
        """
        sync_point_key = f"project_{project_key}"
        async with _retry_list_lock(self.connector_id):
            # Read existing to preserve values not being updated
            existing = await self._get_project_sync_checkpoint(project_key) or {}
            if last_issue_updated is not None and issues_to_retry is None:
                # The cursor never moves past an issue this sync could not write in full without that issue being saved,
                # in the same write, for the next sync to read first.
                issues_to_retry = json.dumps(sorted(self._issues_to_retry))
            # Issues a reindex queued, each with the request it was queued by: a sync removes one only for the request
            # its read covered, so a request made after that read stays.
            requests = _retry_requests(existing.get("reindex_retry"))
            if add_retry is not None:
                requests[add_retry] = uuid4().hex
            for issue_id, request in (ack_retry or {}).items():
                if requests.get(issue_id) == request:
                    del requests[issue_id]
            sync_point_data = {
                "last_sync_time": last_sync_time if last_sync_time is not None else existing.get("last_sync_time"),
                "last_issue_updated": last_issue_updated if last_issue_updated is not None else existing.get("last_issue_updated"),
                "security_levels": security_levels if security_levels is not None else existing.get("security_levels"),
                "issue_placement": issue_placement if issue_placement is not None else existing.get("issue_placement"),
                "subtask_parents": subtask_parents if subtask_parents is not None else existing.get("subtask_parents"),
                "browse_holders": browse_holders if browse_holders is not None else existing.get("browse_holders"),
                "issues_to_retry": issues_to_retry if issues_to_retry is not None else existing.get("issues_to_retry"),
                "people_reread": people_reread if people_reread is not None else existing.get("people_reread"),
                "people_read": people_read if people_read is not None else existing.get("people_read"),
                "level_field_groups": level_field_groups if level_field_groups is not None else existing.get("level_field_groups"),
                "picker_groups": picker_groups if picker_groups is not None else existing.get("picker_groups"),
                "attributes_reread": attributes_reread if attributes_reread is not None else existing.get("attributes_reread"),
                "reindex_retry": json.dumps(requests, sort_keys=True),
            }

            await self.issues_sync_point.update_sync_point(sync_point_key, sync_point_data)

    # ============================================================================
    # Deletion Handling
    # ============================================================================

    async def _handle_issue_deletions(
        self, global_last_sync_time: Optional[int], projects: list[RecordGroup] | None = None,
    ) -> None:
        """Detect and handle issue deletions via the audit log, then compare ``projects`` (those whose issues synced
        this run) with Jira.

        The log names deleted issues only, and a Free plan has none. An issue that moved to a project outside the
        sync, or that a security level now hides from the connector's account, is in neither the log nor a search
        result, and would keep the readers it had.
        """
        audit_sync_key = "issues_audit_deletions"

        try:
            audit_sync_point_data = await self.issues_sync_point.read_sync_point(audit_sync_key)
            audit_last_sync_time = audit_sync_point_data.get("last_sync_time") if audit_sync_point_data else None
        except Exception as e:
            self.logger.debug("Could not read deletion audit checkpoint (falling back to global sync time): %s", e)
            audit_last_sync_time = None

        deletion_check_time = audit_last_sync_time or global_last_sync_time
        if not deletion_check_time and projects:
            # A full resync clears every checkpoint but keeps the issue records, so the audit
            # log is still read, over a short window, and its answer handled as on any sync.
            deletion_check_time = get_epoch_timestamp_in_ms() - AUDIT_PROBE_WINDOW_MS

        if deletion_check_time:
            checkpoint_ms, success = await self._detect_and_handle_deletions(deletion_check_time)

            # Advance the checkpoint only on a clean run, and only to the window
            # actually queried — so a failed/partial run retries the same window next
            # sync and no deletion falls into an unqueried gap.
            if success:
                await self.issues_sync_point.update_sync_point(
                    audit_sync_key,
                    {"last_sync_time": checkpoint_ms}
                )
        if not projects:
            return
        if not await self._signed_in_to_jira():
            # Every issue looks gone to a visitor Jira does not know.
            self.logger.warning("Jira did not confirm this connector's account, so no issue is compared in this sync")
            return
        await self._remove_issues_gone_from_jira(projects)

    async def _stored_projects(self) -> list[tuple[str, str]]:
        """(Jira id, key) of each project this connector holds. A failed read raises: read as none, a project left out
        of the listing would not be seen."""
        groups = await self.data_entities_processor.get_nodes_by_filters(
            collection=CollectionNames.RECORD_GROUPS.value,
            filters={"connectorId": self.connector_id, "groupType": RecordGroupType.PROJECT.value},
            return_fields=["externalGroupId", "shortName", "isDeletedAtSource"],
            raise_on_error=True,
        )
        return [
            (str(group["externalGroupId"]), str(group["shortName"]))
            for group in groups or []
            # A group marked deleted at source is only kept for its records in the trash.
            if isinstance(group, dict)
            and group.get("externalGroupId")
            and group.get("shortName")
            and not group.get("isDeletedAtSource")
        ]

    async def _remove_projects_no_longer_synced(self, listed_project_ids: set[str]) -> None:
        """Remove each stored project this sync no longer covers, with its issues and files.

        A project drops out of the listing when it is archived, trashed or deleted in Jira,
        or when the connector's account loses access to it. Nothing else would ever touch its
        records, so they would stay searchable with the access they had on the last sync. Each
        such project is looked up in Jira by id first, and only a definite answer removes it; an
        empty listing (an account that sees no project at all) removes nothing. A project the
        project filter leaves out is not removed: the full sync a filter change runs unlinks it,
        and its records stay for when it is selected again.
        """
        if not listed_project_ids:
            return
        try:
            stored = await self._stored_projects()
        except Exception as e:
            self.logger.warning("Could not read the stored projects; no project removed: %s", e)
            return
        removed: list[str] = []
        for project_id, project_key in stored:
            if project_id in listed_project_ids or not self._project_still_selected({"key": project_key}):
                continue
            try:
                if await self._project_left_the_sync(project_id, project_key) and await self._delete_project(
                    project_id, project_key
                ):
                    removed.append(project_key)
            except Exception as e:
                self.logger.warning("Could not finish removing project %s; retrying next sync: %s", project_key, e)
        if not removed:
            return
        preview = ", ".join(removed[:10])
        if len(removed) > 10:
            preview = f"{preview}, and {len(removed) - 10} more"
        self.logger.debug("🧹 Removed %d project(s) this sync no longer covers: %s", len(removed), preview)
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.INFO,
            title=self._notification_title("removed projects it no longer syncs"),
            message=(
                f"Removed from PipesHub: {preview}. A project is removed when it is deleted, archived "
                "or trashed in Jira, or hidden from the connector's Jira account. It is synced again "
                "in full if it comes back."
            ),
        )

    async def _project_left_the_sync(self, project_id: str, project_key: str) -> bool:
        """Ask Jira about a stored project the listing did not return. Only a definite answer is yes:
        gone (404/410, which is also what an account that lost access gets), archived or trashed."""
        response = await self._call_with_retry(
            lambda ds: ds.get_project(projectIdOrKey=project_id), ctx=f"checking project {project_key}",
        )
        if response.status in (HttpStatusCode.NOT_FOUND.value, HttpStatusCode.GONE.value):
            return True
        if response.status != HttpStatusCode.OK.value:
            self.logger.info(
                "Project %s is not in Jira's project list, but Jira did not say it is gone (HTTP %s); "
                "it is kept and checked again next sync",
                project_key, response.status,
            )
            return False
        project = self._safe_json_parse(response, f"project {project_key}")
        if not isinstance(project, dict):
            return False
        return bool(project.get("archived") or project.get("deleted"))

    def _project_still_selected(self, project: dict[str, Any]) -> bool:
        """Whether the project filter, as loaded for this sync, admits this live project."""
        project_filter = self.sync_filters.get(SyncFilterKey.PROJECT_KEYS) if self.sync_filters else None
        selected = project_filter.get_value(default=[]) if project_filter else []
        if not selected:
            return True
        operator = project_filter.get_operator()
        excluded = (operator.value if hasattr(operator, "value") else str(operator)) == "not_in"
        key = project.get("key")
        if excluded:
            return key not in selected
        return key in selected or key in self._renamed_project_keys.values() or bool(self._unresolved_selected_keys)

    async def _delete_project(self, project_id: str, project_key: str) -> bool:
        """Delete a project's records (placeholders included) and the project; True when it is gone."""
        # The stored access goes before anything else: however far the removal gets, a project that comes back while Jira
        # does not share its access then has none left from before. A failure stops the removal, and the next sync retries.
        stored = await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, project_id)
        if stored is not None:
            await self.data_entities_processor.on_new_record_groups([(stored, [])])
        # Cleared before the records, so a project that comes back is read in full.
        await self.issues_sync_point.delete_sync_point(f"project_{project_key}")
        await self.issues_sync_point.delete_sync_point(versions_sync_point_key(project_id))
        record_ids: list[str] = []
        after_key: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, project_id, RECORD_SCAN_PAGE_SIZE, after_key,
            )
            record_ids.extend(r.id for r in page)
            if len(page) < RECORD_SCAN_PAGE_SIZE:
                break
            after_key = page[-1].id
        self.logger.debug(
            "Removing project %s and its %d record(s): this sync no longer covers it", project_key, len(record_ids)
        )
        deleted: set[str] = set()
        for start in range(0, len(record_ids), RECORD_DELETE_CHUNK):
            # A file already removed with its issue must not be passed again.
            chunk = [i for i in record_ids[start:start + RECORD_DELETE_CHUNK] if i not in deleted]
            if not chunk:
                continue
            # Every record of the project is in a chunk; following PARENT_CHILD would also take
            # stories in other, still-synced projects stored under one of its epics.
            result = await self.data_entities_processor.on_records_deleted_cascade(
                chunk, self.connector_id, cascade_children=False, include_trashed_roots=True,
            )
            if not isinstance(result, dict) or not result.get("success", True) or result.get("failed_count"):
                self.logger.warning("Could not delete the records of project %s; retrying next sync: %s", project_key, result)
                return False
            deleted.update(
                str(d["record_id"]) if isinstance(d, dict) else str(d) for d in result.get("deleted_records") or []
            )
        if not await self.data_entities_processor.on_record_group_deleted(project_id, self.connector_id):
            self.logger.warning("Could not delete project %s; retrying next sync", project_key)
            return False
        return True

    async def _remove_roles_of_other_projects(self, project_keys: set[str]) -> None:
        """Delete stored project roles whose project key this sync does not cover.

        A role is stored as ``<project key>_<role id>`` (and ``<project key>_projectLead``),
        so a project whose key changed, or that left the sync, leaves its roles behind under
        the old key. Roles of a project the project filter leaves out are kept, as the project is.
        """
        if not project_keys:
            return
        try:
            roles = await self.data_entities_processor.get_nodes_by_filters(
                collection=CollectionNames.ROLES.value,
                filters={"connectorId": self.connector_id},
                return_fields=["externalRoleId"],
            )
            stale = sorted(
                str(role["externalRoleId"]) for role in roles or []
                if isinstance(role, dict) and "_" in str(role.get("externalRoleId") or "")
                and str(role["externalRoleId"]).rsplit("_", 1)[0] not in project_keys
                and self._project_still_selected({"key": str(role["externalRoleId"]).rsplit("_", 1)[0]})
            )
            for external_role_id in stale:
                await self.data_entities_processor.on_app_role_deleted(external_role_id, self.connector_id)
            if stale:
                self.logger.debug("🧹 Removed %d project role(s) of projects this sync does not cover", len(stale))
        except Exception as e:
            self.logger.warning("Could not remove roles of projects that left the sync: %s", e)

    def _audit_time(self, epoch_ms: int) -> str:
        return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    async def _detect_and_handle_deletions(self, last_sync_time: int) -> tuple[int, bool]:
        """
        Detect and handle deleted issues using Jira Audit API.

        Returns (checkpoint_ms, success). ``checkpoint_ms`` is the exact upper bound
        that was queried — the caller stores it as the next window's start so there is
        no gap. ``success`` is False if the audit fetch was incomplete or any deletion
        failed to process, so the caller can leave the checkpoint where it is and retry
        the whole window next sync (deletion is idempotent, so re-processing is safe).
        """
        # One timestamp for BOTH the query upper bound and the stored checkpoint, so
        # consecutive windows are contiguous — nothing can be deleted in an unqueried gap.
        checkpoint_ms = get_epoch_timestamp_in_ms()
        try:
            self.logger.info("🔍 Checking for deleted issues via Audit API...")

            from_date = self._audit_time(last_sync_time)
            to_date = self._audit_time(checkpoint_ms)

            deleted_issue_keys, fetch_ok = await self._fetch_deleted_issues_from_audit(from_date, to_date)

            if not fetch_ok:
                # Window not fully read — don't advance past deletions we may have missed.
                return checkpoint_ms, False

            if not deleted_issue_keys:
                self.logger.debug("ℹ️ No deleted issues found in audit log")
                return checkpoint_ms, True

            all_handled = True
            issues_deleted = 0
            attachments_deleted = 0
            for issue_key in deleted_issue_keys:
                try:
                    issue_count, attachment_count = await self._handle_deleted_issue(issue_key)
                    issues_deleted += issue_count
                    attachments_deleted += attachment_count
                except Exception:
                    # _handle_deleted_issue already logged with a traceback; record the
                    # failure so the checkpoint holds and this window is retried.
                    all_handled = False

            self.logger.info(
                f"🗑️ Deleted {issues_deleted} issue(s) and {attachments_deleted} attachment(s) "
                f"(total: {issues_deleted + attachments_deleted})"
            )
            return checkpoint_ms, all_handled

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Error detecting deletions: {e}")
            return checkpoint_ms, False

    async def _fetch_deleted_issues_from_audit(
        self,
        from_date: str,
        to_date: str
    ) -> tuple[list[str], bool]:
        """
        Fetch deleted issue keys from Jira Audit API.

        Returns (issue_keys, ok). ``ok`` is False if any page failed to fetch, so the
        caller can avoid advancing the deletion checkpoint past a window whose
        deletions were not fully read.
        """
        deleted_issue_keys = []
        offset = 0
        limit = AUDIT_PAGE_SIZE
        ok = True

        while True:
            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_audit_records(
                    offset=offset,
                    limit=limit,
                    from_=from_date,
                    to=to_date
                )

                if response.status != HttpStatusCode.OK.value:
                    body = response.text()
                    self.logger.warning("Failed to fetch audit records: HTTP %s", response.status)
                    # Only a 403 is a refusal worth telling the admin about. A 401 is an auth/token
                    # failure (reported by the connection/sync-failed notification) and 5xx/429
                    # are transient.
                    if (
                        response.status == HttpStatusCode.FORBIDDEN.value
                        and AUDIT_FREE_PLAN_MARKER in str(body or "").lower()
                    ):
                        await self._notify_audit_log_needs_paid_plan()
                    elif response.status == HttpStatusCode.FORBIDDEN.value:
                        await self.notify(
                            type=NotificationType.CONNECTOR_WARNING,
                            severity=NotificationSeverity.WARNING,
                            title=self._notification_title("is missing the audit log permission"),
                            message=(
                                "The connector's Jira account lacks the Administrator permission "
                                "needed to read the audit log. PipesHub still finds deleted issues, by "
                                "comparing each synced project with Jira on every sync, but on large "
                                "projects a deleted issue can stay in search for a few syncs. Ask a Jira "
                                "admin to grant the permission to find them sooner."
                            ),
                            payload={
                                "redirect_link": None,
                            }
                        )
                    ok = False
                    break

                audit_data = response.json()
                records = audit_data.get("records", [])

                if not records:
                    break

                # Filter for issue deletion events
                for record in records:
                    object_item = record.get("objectItem", {})
                    type_name = object_item.get("typeName")

                    if type_name == AUDIT_ISSUE_DELETE_TYPE:
                        issue_key = object_item.get("name")
                        if issue_key:
                            deleted_issue_keys.append(issue_key)
                            self.logger.debug(f"Audit: Issue {issue_key} deleted at {record.get('created')}")

                # Check pagination
                total = audit_data.get("total", 0)
                if offset + len(records) >= total:
                    break

                offset += limit

            except Exception as e:
                log_skipped_part(self.logger, e, f"❌ Error fetching audit records at offset {offset}: {e}")
                ok = False
                break

        return deleted_issue_keys, ok

    async def _notify_audit_log_needs_paid_plan(self) -> None:
        """Tell the admin, once per connector, that deletions are found by comparison on Jira's Free plan."""
        try:
            notice = await self.issues_sync_point.read_sync_point(AUDIT_FREE_PLAN_NOTICE_SYNC_KEY)
        except Exception as e:
            self.logger.debug("Could not read the Free-plan notice marker: %s", e)
            notice = {}
        if notice and notice.get("sent"):
            self.logger.info(
                "ℹ️ Jira's audit log is not available on the Free plan; finding deleted issues by comparing ids"
            )
            return

        outcome = await self.notify_and_wait(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title("finds deleted issues more slowly on Jira's Free plan"),
            message=(
                "PipesHub usually finds deleted Jira issues through Jira's audit log, and Jira "
                "only provides that log when at least one Jira product on the site is on a paid "
                "plan. Every Jira product on this site is on a Free plan, so on each sync "
                "PipesHub now compares the issues in each synced project with the ones it holds "
                "and removes those Jira no longer has. This comparison is slower than the audit "
                "log, so syncs of large projects can take a little longer. No action is needed."
            ),
            payload={
                "redirect_link": None,
            }
        )
        if outcome is not NotificationOutcome.SENT:
            self.logger.info("Free-plan notice not delivered (%s); a later sync tries again", outcome.value)
            return
        try:
            await self.issues_sync_point.update_sync_point(
                AUDIT_FREE_PLAN_NOTICE_SYNC_KEY, {"sent": True}
            )
        except Exception as e:
            self.logger.warning("Could not record that the Free-plan notice was sent: %s", e)

    async def _remove_issues_past_end_date(self, projects: list[RecordGroup]) -> None:
        """Remove each stored issue edited after the end date of the Modified filter, as a full sync leaves it out.

        The search for changes ends at that date, so whoever loses the issue by such an edit (a level, a restricted
        comment, a move, another reporter) would keep it. Each project is asked only for the edits since a day before it
        was last asked, and an issue listed again costs a look-up in our store. They come oldest first and how far they
        were read is saved after each page, so where Jira stops answering, or this hour's part (``OWN_READS_PER_HOUR``)
        is used, a later sync goes on from there, with the project furthest behind first. For good, not to the trash: a
        story still inside the filter names it as its parent, and is to get a stub for it, as after a full sync.
        """
        modified = self.sync_filters.get(SyncFilterKey.MODIFIED) if self.sync_filters else None
        end = modified.get_value(default=(None, None))[1] if modified else None
        now = get_epoch_timestamp_in_ms()
        if not end or end >= now:
            return
        point = await self.issues_sync_point.read_sync_point(PAST_END_DATE_SYNC_KEY) or {}
        asked: dict[str, int] = json.loads(point.get("asked") or "{}")
        left_the_filter = self._jql_datetime(end, upper_bound=True)
        for project in sorted(projects, key=lambda p: asked.get(p.external_group_id, 0)):
            if not self._own_reads_left("late"):
                break
            project_id = project.external_group_id
            since = left_the_filter
            if project_id in asked:  # never before the end date: what was edited up to it is inside the filter
                since = max(since, self._jql_datetime(asked[project_id]))
            try:
                async for edits, reached in self._edits_since(project.short_name, since):
                    # What goes for good does not go on the search's word alone: its date is past the end too.
                    late = {issue_id for issue_id, at in edits.items() if at > end - end % 60_000}
                    for record in self._children_first(await self._stored_among(late)):
                        await self._delete_issue_record(record, record.external_record_id, for_good=True)
                    # JQL dates are to the minute, so a later sync reads the whole last one again.
                    asked[project_id] = now - PAST_END_DATE_LOOK_BACK_MS if reached is None else reached - 60_000
                    self._own_reads["late"] += len(edits)
                    if reached is None:
                        break
                    await self.issues_sync_point.update_sync_point(PAST_END_DATE_SYNC_KEY, {"asked": json.dumps(asked)})
                    await self._save_own_reads()
                    # Not before it got further, or a bulk edit larger than the limit would hold it there for good.
                    if not self._own_reads_left("late") and self._jql_datetime(asked[project_id]) > since:
                        break
            except Exception as e:
                self.logger.warning(
                    "Could not remove the issues of project %s edited after the filter's end date; retrying next sync: %s",
                    project.short_name, type(e).__name__,
                )
                self._own_reads_refused |= isinstance(e, JiraReadError) and e.status in _JIRA_LIMITS_REQUESTS
        await self.issues_sync_point.update_sync_point(PAST_END_DATE_SYNC_KEY, {"asked": json.dumps(asked)})

    async def _load_own_reads(self) -> None:
        point = await self.issues_sync_point.read_sync_point(OWN_READS_SYNC_KEY) or {}
        self._own_reads, self._own_reads_hour = Counter(json.loads(point.get("reads") or "{}")), point.get("hour") or 0
        self._own_reads_refused, self._look_ups_failed, self._issues_unanswered = False, 0, set()

    def _own_reads_left(self, kind: str) -> bool:
        """Whether one more page may be asked for in this clock hour without a change asking for it (``OWN_READS_PER_HOUR``)."""
        if self._own_reads_hour != (hour := get_epoch_timestamp_in_ms() // 3_600_000):
            self._own_reads, self._own_reads_hour = Counter(), hour
        return not self._own_reads_refused and self._own_reads[kind] < OWN_READS_PER_HOUR[kind]

    async def _save_own_reads(self) -> None:
        await self.issues_sync_point.update_sync_point(
            OWN_READS_SYNC_KEY, {"hour": self._own_reads_hour, "reads": json.dumps(self._own_reads)})

    async def _edits_since(self, project_key: str, since: str) -> AsyncGenerator[tuple[dict[str, int], int | None], None]:
        """The issues of the project edited after ``since``, oldest edit first: page by page the time of each one's last
        edit, and how far the page reaches (None: there is no more). Raises when no page can be read to go on."""
        jql = f'project = "{project_key}" AND updated > "{since}" ORDER BY updated ASC, id ASC'
        token: str | None = None
        used_tokens: set[str] = set()
        while True:
            response = await self._search_issues_with_retry(
                project_key=project_key, jql=jql, next_page_token=token,
                max_results=ISSUE_ID_LISTING_PAGE_SIZE, fields=["updated"],
            )
            data = self._safe_json_parse(response, "late edits") if response.status == HttpStatusCode.OK.value else None
            issues = data.get("issues") if isinstance(data, dict) else None
            if not isinstance(issues, list) or not all(isinstance(i, dict) and i.get("id") and i.get("fields") for i in issues):
                raise JiraReadError(response.status, "the edits could not be read")
            edits = {str(i["id"]): self._parse_jira_timestamp(i["fields"].get("updated")) for i in issues}
            token = data.get("nextPageToken")
            cut_short = bool(data.get("warnings"))  # Jira may have left out the newest: go on from what came
            if not cut_short and (data.get("isLast") is True or (not token and data.get("isLast") is not False)):
                yield edits, None
                return
            if edits:
                yield edits, max(edits.values())
            if cut_short or not edits or not token or token in used_tokens:
                raise JiraReadError(response.status, "the edits stopped early")
            used_tokens.add(token)

    async def _stored_among(self, issue_ids: set[str]) -> list[Record]:
        """This connector's live records of these issues, in whatever project, without placeholder ancestors."""
        stored: list[Record] = []
        ids = sorted(issue_ids)
        for start in range(0, len(ids), RECORD_SCAN_PAGE_SIZE):
            found = await self.data_entities_processor.get_records_by_external_ids(
                self.connector_id, ids[start:start + RECORD_SCAN_PAGE_SIZE],
            )
            stored.extend(
                r for r in found.values()
                if r.record_type == RecordType.TICKET and not r.is_placeholder and is_live_record(r)
            )
        return stored

    async def _put_stubs_for_parents_left_out(self, issue_ids: set[str]) -> None:
        """Remove the stored record of each of these issues, which others name as their parent, and of each one above it
        that a full read of its project did not return: the filters leave it out now, or it is archived. The end of the
        full sync unlinks what was not read, and what hangs below it with it. Read again, its children get a stub for
        it, as for a parent that was never stored."""
        up, asked = sorted(issue_ids), set()
        while up:
            issue_id = up.pop()
            if issue_id in asked:
                continue
            asked.add(issue_id)
            parent = await self.data_entities_processor.get_record_by_external_id(self.connector_id, issue_id)
            if parent is None or issue_id in self._read_in_full.get(parent.external_record_group_id or "", (issue_id,)):
                continue
            if parent.parent_external_record_id:
                up.append(parent.parent_external_record_id)
            if not parent.is_placeholder and (is_live_record(parent) or in_connector_trash(parent)):
                await self._delete_issue_record(parent, issue_id, for_good=True)

    async def _without_left_out(self, issues: list[Record]) -> list[Record]:
        """Those of the stored issues that have a place: not one that this sync's full read of its project did not return,
        nor one an earlier full sync unlinked. The filters leave it out, whatever becomes of its parent."""
        issues = [issue for issue in issues if issue.is_placeholder or issue.external_record_id in self._read_in_full.get(
            issue.external_record_group_id or "", (issue.external_record_id,))]
        if not issues:
            return []
        async with self.data_store_provider.transaction() as tx_store:
            linked = set(await tx_store.filter_linked_record_ids([issue.id for issue in issues]))
        return [issue for issue in issues if issue.id in linked]

    async def _remove_issues_gone_from_jira(self, projects: list[RecordGroup]) -> None:
        """Remove each stored issue this account no longer has in its project: deleted, moved away or hidden from it.

        Jira is asked for the stored issues only, whatever the date filters, a page of our store at a time. What a request
        without an answer named waits for the next round (``_remove_missing_issues``). One removed here that is in a synced
        project again is read again by the next sync: being let into its security level does not change its ``updated``,
        so no search for changes returns it.

        A large site is spread over several syncs: no page is begun once this hour's part (``OWN_READS_PER_HOUR``) is used,
        and the next sync goes on from the last page. The project whose round ended longest ago comes first and is asked
        about to its end, so no issue waits longer than it takes to ask about all of them. When Jira takes no more it is
        the same, and the admin is told whenever the comparison was not complete.
        """
        await self._load_own_reads()
        await self._remove_issues_past_end_date(projects)
        now = get_epoch_timestamp_in_ms()
        point = await self.issues_sync_point.read_sync_point(ISSUE_COMPARISON_SYNC_KEY) or {}
        turns: dict[str, int] = json.loads(point.get("turns") or "{}")
        places: dict[str, str] = json.loads(point.get("places") or "{}")
        out_of_view: list[str] = json.loads(point.get("out_of_view") or "[]")

        async def save() -> None:
            await self.issues_sync_point.update_sync_point(ISSUE_COMPARISON_SYNC_KEY, {
                "turns": json.dumps(turns), "places": json.dumps(places),
                "out_of_view": json.dumps(out_of_view[-OUT_OF_VIEW_REMEMBERED:]),
            })
            await self._save_own_reads()

        remembered = len(out_of_view)
        keys = {project.external_group_id: project.short_name for project in projects if project.external_group_id}
        for project_id in sorted(keys, key=lambda project_id: turns.get(project_id, 0)):
            try:
                while self._own_reads_left("compared"):
                    page = await self.data_entities_processor.get_records_in_record_group(
                        self.connector_id, project_id, RECORD_SCAN_PAGE_SIZE, places.get(project_id))
                    stored = [r for r in page if r.record_type == RecordType.TICKET and not r.is_placeholder]
                    self._own_reads["compared"] += len(stored)
                    await self._part_from_gone_parents(project_id, stored)
                    await self._remove_missing_issues(keys[project_id], stored, out_of_view)
                    if len(page) < RECORD_SCAN_PAGE_SIZE:
                        places.pop(project_id, None)
                        turns[project_id] = now
                        break
                    places[project_id] = page[-1].id
                    await save()
            except Exception as e:
                turns[project_id] = now  # behind the others, so it never holds them up
                self.logger.warning("Could not compare the issues of project %s with Jira; a later sync goes on from there: %s",
                                    keys[project_id], type(e).__name__)
                self._own_reads_refused |= isinstance(e, JiraReadError)
        if removed := len(out_of_view) - remembered:
            self.logger.info("🗑️ Removed %d issue(s) no longer in their project for this account", removed)
        if not self._own_reads_refused:
            out_of_view = await self._read_what_is_back(keys, out_of_view)
        await save()
        if self._own_reads_refused or self._issues_unanswered:
            note_unread_parts()
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("couldn't check every issue with Jira"),
                message=(
                    "Jira did not answer for some of the issues PipesHub holds, so the comparison in this sync was not "
                    "complete. Issues deleted, moved or hidden in Jira may still appear in search. The next syncs ask "
                    "again; check Jira if this message keeps coming."
                ),
            )

    async def _read_what_is_back(self, projects: dict[str, str], out_of_view: list[str]) -> list[str]:
        """Let the next sync read first which of the issues removed here are in one of these projects again. Returns those
        still out of view. All are asked for: one that is gone costs nothing beyond its hundredth of a request."""
        try:
            now_in, _unanswered = await self._projects_of_issues(out_of_view[-OUT_OF_VIEW_REMEMBERED:])
        except Exception as e:
            self.logger.warning("Could not ask Jira for the issues removed earlier: %s", type(e).__name__)
            self._own_reads_refused |= isinstance(e, JiraReadError)
            return out_of_view
        self._own_reads["compared"] += len(now_in)
        for project_id, project_key in projects.items():
            if back := {issue_id for issue_id, current in now_in.items() if current == project_id}:
                await self._read_first_in_next_sync(project_key, back)
        return [issue_id for issue_id in out_of_view if now_in.get(issue_id) not in projects]

    async def _part_from_gone_parents(self, project_id: str, stored: list[Record]) -> None:
        """Note those of these issues below a parent that is neither here nor in Jira: an earlier sync removed it and left
        them, and they are to be read again (``_file_parted_issues``)."""
        named = {r.parent_external_record_id for r in stored if r.parent_external_record_id}
        held = await self.data_entities_processor.get_records_by_external_ids(self.connector_id, sorted(named)) if named else {}
        for parent_id in sorted(p for p in named if p not in held or not is_live_record(held[p])):
            left = await self._without_left_out([r for r in stored if r.parent_external_record_id == parent_id])
            try:
                if left and await self._issue_gone_from_jira(parent_id, project_id):
                    self._gone_parents.add(parent_id)
                    self._parted.update((r.external_record_id, project_id) for r in left)
            except JiraReadError:  # Jira takes no more for now
                raise
            except Exception as e:
                self.logger.warning("Could not ask Jira for the parent %s of stored issues; a later sync asks again: %s",
                                    parent_id, type(e).__name__)

    async def _read_first_in_next_sync(self, project_key: str, issue_ids: set[str]) -> None:
        saved = (await self._get_project_sync_checkpoint(project_key) or {}).get("issues_to_retry")
        await self._update_project_sync_checkpoint(
            project_key, issues_to_retry=json.dumps(sorted(issue_ids.union(json.loads(saved or "[]")))))

    async def _file_parted_issues(self, projects: list[RecordGroup], users: list[AppUser]) -> None:
        """Read each issue whose parent is gone again and file it where Jira shows it now.

        Jira changes nothing about a story when its epic is deleted, hidden or moved away, so no search for changes
        returns it. ``_delete_issue_record`` gave it a place meanwhile. One that cannot be read now, or is not in one of
        ``projects`` (those this run read), is read first by the next sync.
        """
        if not self._parted:
            return
        stored_projects = await self._stored_projects()
        parted, self._parted = self._parted, {}
        # Without this run's read of a project's levels, a restricted issue would be written as an open one.
        readable = {project.external_group_id for project in projects}
        for project_id, project_key in stored_projects:
            issue_ids = sorted(i for i, filed_in in parted.items() if filed_in == project_id)
            unread = set(issue_ids)
            self._issues_to_retry = set()  # building and writing note there what they could not finish
            try:
                for start in range(0, len(issue_ids) if project_id in readable else 0, SUBTASK_REREAD_CHUNK):
                    chunk = issue_ids[start:start + SUBTASK_REREAD_CHUNK]
                    failures = self._issue_build_failures
                    async for batch, _more, _ts in self._fetch_issues_batched(
                        project_key, project_id, users, None, None, is_new_project=True, stored_only=True, issue_ids=chunk,
                    ):
                        if batch:
                            await self._process_new_records(batch, project_key, {"new_count": 0, "updated_count": 0})
                    if self._issue_build_failures == failures:
                        unread.difference_update(chunk)
            except Exception as e:
                self.logger.warning(
                    "Could not read the issues below a removed one in %s again; retrying next sync: %s",
                    project_key, type(e).__name__,
                )
            if unread := unread | self._issues_to_retry.intersection(issue_ids):
                await self._read_first_in_next_sync(project_key, unread)

    async def _remove_missing_issues(self, project_key: str, stored: list[Record], removed: list[str]) -> None:
        """Remove each of these stored issues that Jira confirms is gone for this account from the project it is stored
        under, and add its id to ``removed``. None that a request without an answer named, and one missing from an answer
        is asked for alone first: Jira also leaves out what it failed on. One that moved has other readers now, so it goes
        until the sync of its new project, if this connector syncs that one, files it there."""
        now_in, unanswered = await self._projects_of_issues([record.external_record_id for record in stored])
        there = {r.external_record_id for r in stored
                 if (current := now_in.get(r.external_record_id)) and current == (r.external_record_group_id or current)}
        for record in self._children_first([r for r in stored if r.external_record_id not in there | unanswered]):
            issue_id = record.external_record_id
            try:
                if issue_id in now_in or await self._issue_gone_from_jira(issue_id, record.external_record_group_id):
                    await self._delete_issue_record(record, issue_id, there=there)
                    removed.append(issue_id)
            except JiraReadError:  # Jira takes no more for now
                raise
            except Exception as e:
                self.logger.warning(
                    "Could not remove issue %s of project %s; retrying next sync: %s", issue_id, project_key, type(e).__name__,
                )

    @staticmethod
    def _children_first(records: list[Record]) -> list[Record]:
        """In the order to remove them: what is still there when its parent goes stays, and gets a place of its own."""
        above = {record.external_record_id: record.parent_external_record_id for record in records}

        def depth(issue_id: str | None) -> int:
            steps = 0
            while steps < MAX_ISSUE_DEPTH and (issue_id := above.get(issue_id)):
                steps += 1
            return steps
        return sorted(records, key=lambda record: depth(record.external_record_id), reverse=True)

    async def _projects_of_issues(self, issue_ids: list[str]) -> tuple[dict[str, str], set[str]]:
        """The id of the project each of these issues is in now, where Jira says so, and those it gave no answer for: a
        request that fails is asked again in smaller pieces, so one issue Jira fails on hides no other. One in neither is
        not known to be gone. Raises ``JiraReadError`` where asking on is of no use: Jira limits requests, refuses the
        account, or gave no answer to ``LOOK_UPS_FAILED_AT_MOST`` requests in a row."""
        async def ask(batch: list[str]) -> Any:  # noqa: ANN401
            try:
                return await self._call_with_retry(
                    lambda ds: ds.bulk_fetch_issues(issueIdsOrKeys=batch, fields=["project"]), ctx="looking up stored issues")
            except Exception as e:
                return e

        def pieces(ids: list[str], size: int) -> list[list[str]]:
            return [ids[i:i + size] for i in range(0, len(ids), size)]

        now_in: dict[str, str] = {}
        unanswered: set[str] = set()
        batches = pieces(issue_ids, PLACEHOLDER_SWEEP_BATCH)
        while batches:
            again: list[list[str]] = []
            failed = 0
            for batch, answer in zip(batches, await self._map_bounded(batches, ask)):
                status = getattr(answer, "status", None)
                if status in _JIRA_TAKES_NO_LOOK_UPS:
                    raise JiraReadError(status, "Jira takes no look-ups of stored issues")
                found = self._safe_json_parse(answer, "stored issues") if status == HttpStatusCode.OK.value else None
                if isinstance(found, dict) and isinstance(found.get("issues"), list):
                    self._look_ups_failed = 0
                    now_in.update({str(issue["id"]): project_id for issue in found["issues"]
                                   if isinstance(issue, dict) and issue.get("id") and (project_id := self._issue_project_id(issue))})
                    continue
                failed += 1
                self._look_ups_failed += 1
                if len(batch) == 1:
                    unanswered.update(batch)
                else:
                    again += pieces(batch, 10 if len(batch) > 10 else 1)
            if failed == len(batches) and self._look_ups_failed >= LOOK_UPS_FAILED_AT_MOST:
                raise JiraReadError(HttpStatusCode.BAD_GATEWAY.value, "Jira answers no look-up of stored issues")
            self._own_reads["compared"] += sum(map(len, again))
            batches = again
        self._issues_unanswered |= unanswered
        return now_in, unanswered

    @staticmethod
    def _raise_if_throttled(response: Any) -> None:  # noqa: ANN401
        """Jira still limits this account's requests after the waits it asked for: asking on only adds to them."""
        if response.status in _JIRA_LIMITS_REQUESTS:
            raise JiraReadError(response.status, f"Jira is limiting requests (HTTP {response.status})")

    @staticmethod
    def _issue_project_id(issue: Any) -> str:  # noqa: ANN401 - a parsed Jira issue, or anything else Jira sent
        """The id of the project the issue is in now, or '' when the answer does not say."""
        fields = issue.get("fields") if isinstance(issue, dict) else None
        project = fields.get("project") if isinstance(fields, dict) else None
        return str(project.get("id") or "") if isinstance(project, dict) else ""

    async def _stored_issues(self, project_id: str, *, with_placeholders: bool = False) -> list[Record]:
        """This connector's live issue records in the project, without placeholder ancestors unless asked."""
        stored: list[Record] = []
        after_key: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, project_id, RECORD_SCAN_PAGE_SIZE, after_key,
            )
            stored.extend(
                r for r in page
                if r.record_type == RecordType.TICKET and (with_placeholders or not r.is_placeholder)
            )
            if len(page) < RECORD_SCAN_PAGE_SIZE:
                return stored
            after_key = page[-1].id

    async def _issue_gone_from_jira(self, issue_ref: str, project_id: str | None = None) -> bool:
        """Whether Jira says the issue is gone (404/410), or is no longer in ``project_id``; False if it still exists.
        Raises on any other answer."""
        response = await self._get_issue_with_retry(issue_ref, fields=["project"])
        if response.status == HttpStatusCode.OK.value:
            now_in = self._issue_project_id(self._safe_json_parse(response, f"issue {issue_ref}"))
            if project_id and now_in and now_in != project_id:
                return True
            self.logger.warning(f"⚠️ Issue {issue_ref} still exists in Jira (not deleted, maybe moved?)")
            return False
        self._raise_if_throttled(response)
        if response.status not in (HttpStatusCode.NOT_FOUND.value, HttpStatusCode.GONE.value):
            raise Exception(
                f"Deletion of {issue_ref} unconfirmed: get_issue returned "
                f"{response.status} (expected a definitive 404/410) — retrying next sync"
            )
        return True

    async def _delete_issue_record(
        self, issue_record: Record, issue_ref: str, *, there: AbstractSet[str] | None = None, for_good: bool = False,
    ) -> int:
        """Delete a stored issue with its attachments, its comment records and their files; returns
        how many attachments went with it.

        Uses ``on_records_deleted_cascade(cascade_children=False)`` so only ATTACHMENT edges are
        traversed — the issue's FILE records are deleted together with it, but not the
        child tickets (stories under an epic, subtasks under a story). Those have their place
        and their readers through this record, so they are hung off what it hangs under
        first, and ``_file_parted_issues`` files them where Jira shows them now. ``there``:
        those Jira just confirmed. Any other may be gone too: it stays closed below it until then.
        ``for_good``: not to the trash, and the children may name it as their parent again.
        A child the filters leave out gets no place (``_without_left_out``).
        """
        issue_id = issue_record.external_record_id
        if not for_good:
            self._gone_parents.add(issue_id)
        self._parted.pop(issue_id, None)
        below = await self._without_left_out(await self.data_entities_processor.get_records_by_parent(
            self.connector_id, issue_id, RecordType.TICKET.value,
        ))
        self._parted.update((child.external_record_id, child.external_record_group_id) for child in below)
        if staying := [child.id for child in below
                       if there is None or child.is_placeholder or child.external_record_id in there]:
            await self.data_entities_processor.on_records_detached_from_parent(staying)
        below_comments = await self._with_their_files(await self._stored_comment_records(issue_record.external_record_id))
        result = await self.data_entities_processor.on_records_deleted_cascade(
            [issue_record.id, *below_comments], self.connector_id, cascade_children=False,
            **({"soft_delete": False, "include_trashed_roots": True} if for_good else {}),
        )
        if not result.get("success", True):
            # Answered, not raised: without this the caller takes the issue for gone and moves its checkpoint past it.
            raise RuntimeError(f"Issue {issue_ref} could not be deleted")

        # successfully_deleted counts only root IDs; deleted_records includes attachments.
        total_deleted = len(result.get("deleted_records") or [])
        attachment_count = max(total_deleted - 1 - len(below_comments), 0)
        self.logger.debug(
            f"🗑️ Deleted issue {issue_ref} and {attachment_count} attachment(s) "
            f"(total: {total_deleted})"
        )
        return attachment_count

    async def _handle_deleted_issue(self, issue_key: str) -> tuple[int, int]:
        """
        Delete a source-deleted issue and its owned attachments.

        Returns ``(issues_deleted, attachments_deleted)`` — ``(0, 0)`` when the
        issue is skipped (still in Jira or not in our DB).

        Jira logs a separate ISSUE_DELETE audit event for EVERY deleted issue —
        including each sub-task when a parent is deleted (verified) — so every
        deleted issue reaches this method on its own and no hierarchy cascade is
        needed. Levels that are not deleted (an epic's stories, a story's tasks)
        never appear in the audit; ``_delete_issue_record`` gives them a new place.
        """
        try:
            self.logger.debug(f"🗑️ Handling deletion of issue {issue_key}")

            if not await self._issue_gone_from_jira(issue_key):
                return 0, 0

            issue_record = await self.data_entities_processor.get_record_by_issue_key(
                connector_id=self.connector_id,
                issue_key=issue_key
            )

            if not issue_record:
                self.logger.warning(f"⚠️ Issue {issue_key} not found in database (already deleted or never synced?)")
                return 0, 0

            self.logger.debug(
                f"✅ Found issue {issue_key} with internal ID {issue_record.id}, "
                f"external ID {issue_record.external_record_id}"
            )

            return 1, await self._delete_issue_record(issue_record, issue_key)

        except Exception as e:
            self.logger.error(f"❌ Error handling deleted issue {issue_key}: {e}", exc_info=True)
            raise

    # ============================================================================
    # Users, Roles, Groups and Projects Management
    # ============================================================================

    # Bookkeeping a full sync reads at its end; a link pass must leave it as it found it.
    _SYNC_STATE = (
        "_kept_unread_access", "kept_unread_access", "_kept_after_refusal", "_user_read_unfinished", "_user_bulk_forbidden",
        "_group_bulk_forbidden", "_app_roles_unread", "_projects_naming_unread_roles", "_refused_role_grants",
        "_app_roles_mapping",
        "_licensed_account_ids", "_app_roles_read",
    )
    user_link_steps = ("_link_users_groups_and_roles",)
    # What a read of the application roles sets: a confirming read is adopted only when it agrees.
    _ROLE_READ_STATE = (
        "_app_roles_mapping", "_app_roles_forbidden", "_app_roles_unread", "_app_roles_read",
        "_projects_naming_unread_roles", "_refused_role_grants",
    )


    async def _link_users_groups_and_roles(self) -> None:
        """Sync steps 4-6 without the project grants and issues: users, groups, project and lead roles.

        Edges that come with issues (creator, reporter, assignee) and the project permission
        schemes are written by the next full sync.
        """
        if not self.data_source:
            return
        with self._keep_sync_state(*self._SYNC_STATE):
            self._kept_unread_access = False
            self._kept_after_refusal = []
            listed = await self._fetch_users()
            # Same licence filter as a full sync: an account without Jira product access is not linked.
            self._app_roles_mapping = await self._fetch_application_roles_to_groups_mapping()
            jira_users = await self._keep_licensed_users(listed, self._app_roles_mapping)
            # Linked here, they are no longer new to the next sync: its re-read of their issues is saved first.
            await self._note_newly_listed(jira_users)
            if jira_users:
                await self._link_app_users(jira_users)
            # As a full sync does: access Jira took away goes now, not at the next full sync.
            linked_before = len(self._stored_app_users)
            withdrawn = await self._withdraw_ineligible_app_users(
                jira_users, self._unlicensed_ids(listed, jira_users), full_sync=False)
            if self._own_account_unlicensed():
                await self._link_authenticated_account()
                try:
                    await self._stop_if_account_unlicensed(withdrawn=len(withdrawn), linked=linked_before)
                except ProductAccessLostError as e:
                    # No run_sync handler tells the owner here: the pass's caller only logs.
                    await self._notify_if_signed_out(e)
                    raise
            # Here too: the next full sync reads the stored accounts this pass already took out.
            await self._tell_mass_withdrawal(withdrawn=withdrawn, linked=linked_before)
            groups_members_map = await self._sync_user_groups(jira_users)
            # Only keys and leads are needed: skip the permission scheme read of every project.
            raw_projects = await self._list_projects_with_filter(*self._project_keys_filter())
            if groups_members_map is not None:
                await self._sync_project_roles([p["key"] for p in raw_projects if p.get("key")], jira_users, groups_members_map)
            else:
                self._role_ids = {}  # no role read this sync: a comment naming a role by name alone grants nobody
                self._role_members = {}
            await self._sync_project_lead_roles(raw_projects, jira_users)

    async def _fetch_users(
        self, active_pipeshub_users: Optional[list[AppUser]] = None
    ) -> list[AppUser]:
        """
        Fetch and resolve all active Jira users using a two-pass strategy:
        1. Bulk fetch from Jira (public-email users resolved directly)
        2. Reverse lookup for private-email users using PipesHub directory emails

        ``active_pipeshub_users`` lets the caller pass the active-user list it already
        loaded (run_sync fetches it for its own guard) so we don't read it twice per sync;
        falls back to a fresh fetch when called without it.
        """

        if not self.data_source:
            raise ValueError("DataSource not initialized")

        self._user_read_unfinished = False
        self._user_listing = None

        # ====================================================================
        # Phase 1: DB reads (0 API calls)
        # ====================================================================
        # A failed read raises: read as none, every listed account would look new, and none be kept while product
        # access is unknown.
        cached_app_users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        self._stored_app_users = cached_app_users
        pipeshub_users = (
            active_pipeshub_users
            if active_pipeshub_users is not None
            # A failed read raises, not "no one to look hidden-email accounts up by".
            else await self.data_entities_processor.get_all_active_users(raise_on_error=True)
        )

        cached_account_id_to_email: dict[str, str] = {
            u.source_user_id: u.email
            for u in cached_app_users
            if u.source_user_id and u.email
        }

        pipeshub_emails: set[str] = {
            u.email.lower() for u in pipeshub_users if u.email
        }

        # ====================================================================
        # Phase 2: Jira bulk fetch (1 paginated API call)
        # ====================================================================
        raw_jira_users = await self._fetch_all_jira_users_bulk()
        listed_active = {
            u["accountId"] for u in raw_jira_users
            if u.get("accountType") == "atlassian" and u.get("active", True) and u.get("accountId")
        }
        self._listed_account_ids = listed_active
        self._seen_account_ids = {u["accountId"] for u in raw_jira_users if u.get("accountId")}
        # GET /rest/api/3/users/search: "Returns a list of all users, including active users, inactive users and
        # previously deleted users that have an Atlassian account"; User.active: "Whether the user is active."
        # (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-users/)
        self._shown_inactive_ids = {
            u["accountId"] for u in raw_jira_users
            if u.get("accountType") == "atlassian" and not u.get("active", True) and u.get("accountId")
        }
        # Deactivated, or gone from the directory: neither can sign in. Absence is acted on only after a complete read.
        self._deactivated_account_ids = self._shown_inactive_ids | {
            u.source_user_id for u in cached_app_users if u.source_user_id and u.source_user_id not in listed_active}

        all_active_account_ids: set[str] = set()
        visible_email_map: dict[str, str] = {}  # email.lower() -> accountId
        account_id_to_display: dict[str, str] = {}

        for user in raw_jira_users:
            account_type = user.get("accountType", "")
            if account_type != "atlassian":
                continue
            if not user.get("active", True):
                continue

            account_id = user.get("accountId")
            if not account_id:
                continue

            all_active_account_ids.add(account_id)
            account_id_to_display[account_id] = user.get("displayName", "")

            email = user.get("emailAddress")
            if email:
                visible_email_map[email.lower()] = account_id

        self.logger.info(
            f"👥 Jira bulk: {len(all_active_account_ids)} active atlassian users, "
            f"{len(visible_email_map)} with visible email"
        )

        # ====================================================================
        # Phase 3: Merge into resolved set (in-memory, 0 API calls)
        # ====================================================================
        resolved: dict[str, AppUser] = {}  # accountId -> AppUser

        # 3A: Public-email users from bulk (freshest data)
        for email_lower, account_id in visible_email_map.items():
            resolved[account_id] = AppUser(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_id=account_id,
                org_id=self.data_entities_processor.org_id,
                email=email_lower,
                full_name=account_id_to_display.get(account_id, email_lower),
                is_active=True
            )

        # 3B: Valid cached users (prior syncs, still active in Jira)
        for account_id, email in cached_account_id_to_email.items():
            if account_id in all_active_account_ids and account_id not in resolved:
                resolved[account_id] = AppUser(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_user_id=account_id,
                    org_id=self.data_entities_processor.org_id,
                    email=email,
                    full_name=account_id_to_display.get(account_id, email),
                    is_active=True
                )

        # ====================================================================
        # Phase 4: Determine if reverse lookup is needed
        # ====================================================================
        unresolved_account_ids = all_active_account_ids - set(resolved.keys())
        unresolved_count = len(unresolved_account_ids)

        resolved_emails = {u.email.lower() for u in resolved.values()}
        candidate_emails = pipeshub_emails - resolved_emails
        candidate_count = len(candidate_emails)

        self.logger.info(
            f"👥 Resolution state: {len(resolved)} resolved, "
            f"{unresolved_count} unresolved Jira users, "
            f"{candidate_count} PipesHub candidate emails"
        )

        # Phase 5 — reverse lookup: fill gaps via per-email find_users, which is usually allowed
        # even when bulk enumeration is forbidden (then unresolved_count is 0 yet nobody was resolved).
        if (unresolved_count > 0 or self._user_bulk_forbidden) and candidate_count > 0:
            new_found = await self._resolve_private_email_users(
                candidate_emails, unresolved_account_ids, resolved
            )
            self.logger.info(
                f"👥 Reverse lookup resolved {new_found} additional users"
            )
        elif unresolved_count == 0 and not self._user_bulk_forbidden:
            self.logger.info("👥 All Jira users resolved, no reverse lookup needed")

        self.logger.info(f"👥 Total: {len(resolved)} Jira AppUsers resolved")
        if self._user_read_unfinished:
            self.logger.warning(
                "⚠️ The Jira user list could not be read in full; when an earlier sync left access to keep, "
                "every group's members and project role, and the lead and access of projects that name "
                "a missing user, are kept as stored this sync"
            )
        self._user_listing = self._listing_of(raw_jira_users, resolved)
        await self._settle_authenticator(self._user_listing)
        return list(resolved.values())

    def _listing_of(self, raw_jira_users: list[dict[str, Any]], resolved: dict[str, AppUser]) -> SourceUserListing:
        """The bulk read as a listing for the authenticator's link. /users/search lists inactive and deleted
        accounts too, and service desk customers; an account whose email neither the read nor the reverse
        lookup resolved is an unidentified row. A read that was refused or cut short proves no one absent."""
        listing = SourceUserListing(includes_inactive=True)
        for user in raw_jira_users:
            account_type = user.get("accountType")
            if account_type == "app":
                continue
            account_id = user.get("accountId")
            if account_type not in ("atlassian", "customer"):
                listing.row_failed(f"account {account_id} has the type {account_type}")
                continue
            email = user.get("emailAddress") if isinstance(user.get("emailAddress"), str) else None
            if not (email and email.strip()) and account_id in resolved:
                email = resolved[account_id].email
            listing.add_row(email, account_id)
        if self._user_read_unfinished:
            listing.cut("the user list was not read to its end")
        elif self._user_bulk_forbidden or self._user_bulk_refused:
            listing.cut("the user list was refused")
        else:
            listing.finish()
        return listing

    async def _settle_authenticator(self, listing: SourceUserListing) -> None:
        """When the read cannot tell, look the authenticator up by email: found, they are PRESENT. The user
        search lists active users only, so not finding them shows nothing about a deactivated account and
        leaves them UNKNOWN."""
        email = (await self.authenticator_email() or "").strip().lower()
        if not email or listing.presence(email) is not Presence.UNKNOWN:
            return
        rows = await self._find_atlassian_accounts(email)
        if rows is not None and self._names_email(rows, email):
            listing.settle(email, Presence.PRESENT)

    async def _find_atlassian_accounts(self, email: str) -> list[dict] | None:
        """The user accounts the user search returns for an email; None when it gives no answer."""
        try:
            response = await self._call_with_retry(
                lambda ds: ds.find_users(query=email, maxResults=50), ctx="looking up the authenticator",
            )
            if response.status != HttpStatusCode.OK.value:
                return None
            rows = self._safe_json_parse(response, "authenticator lookup")
        except Exception as e:
            self.logger.warning("Could not look up the authenticator among the Jira users: %s", e)
            return None
        if not isinstance(rows, list):
            return None
        return [r for r in rows if isinstance(r, dict) and r.get("accountType", "atlassian") != "app"]

    @staticmethod
    def _names_email(rows: list[dict], email: str) -> bool:
        return any((r.get("emailAddress") or "").strip().lower() == email for r in rows)

    async def _fetch_all_jira_users_bulk(self) -> list[dict[str, Any]]:
        """
        Paginated fetch of all Jira users via /rest/api/3/users/search.
        Returns raw user dicts (unfiltered).
        """
        users: list[dict[str, Any]] = []
        start_at = 0
        max_results_per_request = USER_PAGE_SIZE
        self._user_bulk_forbidden = False
        self._user_bulk_refused = False

        while True:
            response = await self._call_with_retry(
                lambda ds, start_at=start_at: ds.get_all_users(
                    query='',
                    maxResults=max_results_per_request,
                    startAt=start_at
                ),
                ctx="listing users",
            )

            if response.status != HttpStatusCode.OK.value:
                # Both 401/403 fall back to PipesHub reverse lookup; only 403 notifies
                # (missing Browse users and groups). 401 is auth failure, already reported.
                if response.status in (
                    HttpStatusCode.UNAUTHORIZED.value,
                    HttpStatusCode.FORBIDDEN.value,
                ):
                    self._user_bulk_forbidden = True
                    if users or start_at > 0:
                        # Earlier pages were allowed, so this is not "no users".
                        self._user_read_unfinished = True
                    else:
                        self._user_bulk_refused = True
                    self.logger.warning(
                        "⚠️ /users/search returned %s — user resolution degrades to the "
                        "PipesHub-directory reverse lookup (%s users collected so far)",
                        response.status, len(users),
                    )
                    if response.status == HttpStatusCode.FORBIDDEN.value:
                        await self.notify(
                            type=NotificationType.CONNECTOR_WARNING,
                            severity=NotificationSeverity.WARNING,
                            title=self._notification_title("couldn't list users"),
                            message=(
                                "Couldn't list users from Jira. The connector's Jira account "
                                "needs the Browse users and groups global permission."
                            ),
                        )
                    return users
                raise Exception(f"Failed to fetch users: HTTP {response.status}")

            users_batch = self._safe_json_parse(response, "users fetch")
            if users_batch is None:
                self.logger.warning("Failed to parse users response, stopping user fetch")
                self._user_read_unfinished = True
                break

            if isinstance(users_batch, list):
                batch_users = users_batch
            elif isinstance(users_batch, dict) and isinstance(users_batch.get("values"), list):
                batch_users = users_batch["values"]
            else:
                # Not a page of users: it says nothing about whether more follow.
                self.logger.warning("Users response is not a page of users, stopping user fetch")
                self._user_read_unfinished = True
                break

            if not batch_users:
                break

            users.extend(batch_users)
            # The response is a bare array with no end marker, maxResults "limited to 1000": nothing says a page is
            # full until the last one, so only an empty page ends the list, and the next starts after these rows.
            # (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-users/)
            start_at += len(batch_users)

        if any(u.get("accountId") == "unknown" or u.get("accountType") == "unknown" for u in users if isinstance(u, dict)):
            # User schema: "User record unavailable: This usually occurs due to an internal service outage. In this case,
            # all parameters have fallback values" ("accountId returns unknown" for a corrupted record). The list read
            # then is not the directory, so nobody is withdrawn for missing from it.
            self.logger.warning("/users/search returned fallback rows (an outage at Atlassian); the user list is not complete")
            self._user_read_unfinished = True
        return users

    async def _resolve_private_email_users(
        self,
        candidate_emails: set[str],
        unresolved_account_ids: set[str],
        resolved: dict[str, "AppUser"]
    ) -> int:
        """
        Reverse-lookup PipesHub emails against Jira to resolve private-email users.
        Uses bounded concurrency and early termination.
        Returns the number of newly resolved users.
        """
        unresolved_count = len(unresolved_account_ids)
        new_found = 0
        semaphore = asyncio.Semaphore(10)
        # Emails whose lookup failed without an answer, as opposed to "no such user".
        failed_lookups: list[str] = []

        async def try_resolve_email(email: str) -> Optional[tuple[str, str, str]]:
            """Returns (accountId, email, displayName) if found, else None."""
            async with semaphore:
                try:
                    response = await self._call_with_retry(
                        lambda ds: ds.find_users(query=email, maxResults=50), ctx="looking up a user by email",
                    )

                    if response.status != HttpStatusCode.OK.value:
                        if _is_unanswered_user_lookup(response.status, bulk_forbidden=self._user_bulk_forbidden):
                            failed_lookups.append(email)
                        return None

                    results = self._safe_json_parse(response, f"find_users({email})")
                    if results is None:
                        failed_lookups.append(email)
                        return None
                    if not results or not isinstance(results, list):
                        return None

                    # The search is a prefix match that also returns deactivated and app accounts.
                    user = next((
                        u for u in results
                        if isinstance(u, dict)
                        and u.get("accountType", "atlassian") == "atlassian"
                        and u.get("active", True)
                        and (u.get("emailAddress") or email).lower() == email.lower()
                    ), None)
                    if not user:
                        return None
                    account_id = user.get("accountId")
                    if not account_id:
                        return None
                    display_name = user.get("displayName") or email
                    return (account_id, email, display_name)
                except Exception as e:
                    self.logger.debug(f"⚠️ Reverse lookup of an address failed: {error_text(e)}")
                    failed_lookups.append(email)
                    return None

        # Process in batches to allow early termination
        batch_size = 20
        email_list = list(candidate_emails)
        # Bulk-forbidden leaves unresolved_count at 0; skip early-exit so we
        # still walk candidates and resolve via the per-email endpoint.
        skip_early_exit = self._user_bulk_forbidden

        for i in range(0, len(email_list), batch_size):
            if not skip_early_exit and new_found >= unresolved_count:
                break

            batch = email_list[i:i + batch_size]
            tasks = [try_resolve_email(email) for email in batch]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, Exception) or result is None:
                    continue
                account_id, email, display_name = result
                # With the bulk listing readable, only its active hidden-email accounts are candidates.
                if not self._user_bulk_forbidden and account_id not in unresolved_account_ids:
                    continue
                if account_id not in resolved:
                    resolved[account_id] = AppUser(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_user_id=account_id,
                        org_id=self.data_entities_processor.org_id,
                        email=email,
                        full_name=display_name,
                        is_active=True
                    )
                    new_found += 1

            if not skip_early_exit and new_found >= unresolved_count:
                break

        # A failed lookup matters unless the bulk list was complete and every user on it
        # is now resolved; then the failed email cannot belong to anyone missing.
        # After an outright refusal of the bulk list the sync fails closed, and a failed
        # lookup must not turn that into an unfinished read that keeps stored access.
        if (
            failed_lookups
            and not self._user_bulk_refused
            and (skip_early_exit or not unresolved_account_ids <= resolved.keys())
        ):
            self._user_read_unfinished = True
            self.logger.warning(
                "⚠️ %s Jira user lookup(s) by email failed; those users may be missing this sync",
                len(failed_lookups),
            )

        return new_found

    async def _fetch_application_roles_to_groups_mapping(self) -> dict[str, list[dict[str, str]]]:
        """
        Fetch all application roles and their associated groups.
        Always fetches fresh data from the API so that group membership
        changes in Jira are picked up on every sync.
        """
        # GET /rest/api/3/applicationrole: "Permissions required: Administer Jira global permission"; 403: "Returned if
        # the user is not an administrator". Any answer but a 200 list leaves product access unknown.
        # (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-application-roles/)
        mapping: dict[str, list[dict[str, str]]] = {}
        self._app_roles_forbidden = False
        self._app_roles_unread = False
        self._app_roles_read = False
        self._projects_naming_unread_roles = set()
        self._refused_role_grants = {}

        try:
            response = await self._call_with_retry(
                lambda ds: ds.get_all_application_roles(), ctx="reading application roles",
            )

            if response.status != HttpStatusCode.OK.value:
                if response.status == HttpStatusCode.FORBIDDEN.value:
                    self._app_roles_forbidden = True
                    self.logger.warning(
                        "⚠️ Jira refused the application role list (403): the connected account needs the "
                        "Administer Jira global permission. Projects that grant access through an application "
                        "role keep their stored groups; one with nothing stored is saved with the grants that "
                        "were read and, when its email is known, the connected account"
                    )
                    await self.notify(
                        type=NotificationType.CONNECTOR_WARNING,
                        severity=NotificationSeverity.WARNING,
                        title=self._notification_title("is missing the admin permission for application roles"),
                        message=(
                            "Jira refused to share its list of application roles, so the sync can finish only in "
                            "part. Projects that depend on that list stay open to every group that could open "
                            "them, even a group since taken off the project in Jira. A project synced for the first time may be "
                            "open to fewer people than in Jira. Ask a Jira admin to give the connector's Jira "
                            "account the \"Administer Jira\" global permission; the next sync then updates access."
                        ),
                        payload={
                            "redirect_link": None
                        }
                    )
                else:
                    # 400/404 answer the same way on every sync, so they map to nothing as before;
                    # anything else (401, 408, 429, 5xx, ...) leaves the mapping unknown.
                    self._app_roles_unread = is_inconclusive_status(response.status)
                    self.logger.warning(
                        "⚠️ Failed to fetch application roles (HTTP %s); projects granting Browse to "
                        "an application role keep their stored access this sync", response.status
                    )
                return {}

            roles_data = response.json()
            if not isinstance(roles_data, list):
                # A 200 of the wrong shape says nothing about which groups the roles hold.
                self.logger.warning(
                    "⚠️ Application roles response is a %s, not a list", type(roles_data).__name__
                )
                self._app_roles_unread = True
                return {}

            access_outside_groups = False
            for role in roles_data:
                role_key = role.get("key") if isinstance(role, dict) else None
                if not role_key:
                    # Unreadable, or no key: it may be a role a project grants, so the roles
                    # missing from this mapping are unknown, not "no groups".
                    self._app_roles_unread = True
                    continue
                group_details = role.get("groupDetails", [])
                role_outside_groups = False
                if not group_details and isinstance(role.get("userCount"), int) and role["userCount"] > 0:
                    # Users count against this role's licence, but no group grants it: who they are is not read here.
                    # ApplicationRole.userCount: "The number of users counting against your license."; groupDetails:
                    # "The groups associated with the application role." The docs name no other source of product
                    # access, so a role with users and no group leaves access unknown (fail closed).
                    # (https://dac-static.atlassian.com/cloud/jira/platform/swagger-v3.v3.json)
                    role_outside_groups = True
                named = role.get("groups") if isinstance(role.get("groups"), list) else []
                identified = [g for g in group_details if isinstance(g, dict) and g.get("groupId")]
                if len(identified) < max(len(named), len(group_details)):
                    # ApplicationRole.groups: "The groups associated with the application role. As a group's name can
                    # change, use of `groupDetails` is recommended to identify a groups." A group the role names but its
                    # groupDetails do not identify by id licenses people this read cannot name (fail closed).
                    role_outside_groups = True
                # Not mapped: a grant to it reads as unread (stored access kept), not as the groups that were read.
                access_outside_groups = access_outside_groups or role_outside_groups

                if role_key and group_details and not role_outside_groups:
                    mapping[role_key] = [
                        {"groupId": g.get("groupId"), "name": g.get("name")}
                        for g in group_details
                        if g.get("groupId")
                    ]
                    self.logger.debug(f"ApplicationRole '{role_key}' → {len(mapping[role_key])} groups")

            if self._app_roles_unread:
                self.logger.warning("⚠️ Application roles response has an entry that is not a readable role")
            self._app_roles_read = bool(roles_data) and not self._app_roles_unread and not access_outside_groups
            if access_outside_groups:
                # A role licenses people its groups do not show: a Browse grant to it is unread, not the groups read,
                # so the projects that name it keep their stored access.
                self._app_roles_unread = True
            self.logger.info(f"🔐 Fetched {len(mapping)} application roles with group mappings")

        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Error fetching application roles: {e}")
            # A network error or an unparseable body: the mapping is unknown, not empty.
            self._app_roles_unread = True
            return {}

        return mapping

    async def _keep_licensed_users(
        self,
        jira_users: list[AppUser],
        app_roles_mapping: dict[str, list[dict[str, str]]],
    ) -> list[AppUser]:
        """The users with access to a Jira product: members of a group of some application role.

        Jira treats any other account as anonymous, so its group, role and user grants never reach it. When
        product access can't be read in full (roles refused or unread, a role licensing users outside its
        groups, a product group's members unread), the accounts already linked and the connector's own keep
        the connector, and no other account is linked. Roles read in full with no group license nobody.
        """
        self._licensed_account_ids = None
        self._product_access_mass_drop = False
        self._own_access_unconfirmed = False
        licensed = await self._read_licensed_ids(app_roles_mapping)
        if licensed is not None:
            licensed = await self._confirmed_licensed_ids(licensed)
        if licensed is None:
            keep = {u.source_user_id for u in self._stored_app_users}
            if not self._own_access_unconfirmed:
                keep.add(self._authenticated_jira_account_id)
            self.logger.warning("⚠️ Jira product access could not be read; linking no new Jira user this sync")
            return [u for u in jira_users if u.source_user_id in keep]
        kept = [u for u in jira_users if u.source_user_id in licensed]
        self._licensed_account_ids = licensed
        if len(kept) < len(jira_users):
            self.logger.info(
                f"👥 {len(jira_users) - len(kept)} Jira user(s) without Jira product access left out"
            )
        return kept

    async def _confirmed_licensed_ids(self, licensed: set[str]) -> set[str] | None:
        """``licensed``, or None (unread) when it would take the connector's own account out, or many linked accounts at
        once, and this sync cannot confirm it. Jira answers an account without product access 200 with empty lists, so
        such a read is acted on at once, but only after ``/myself?expand=applicationRoles`` agrees on the connector's
        own account and a second read of the roles and their groups gives the same set. A held count across syncs is
        not used here: the read is per group with its own outcome, and waiting would keep access Jira took away."""
        linked = {u.source_user_id for u in self._stored_app_users if u.source_user_id}
        me = self._authenticated_jira_account_id
        if not product_access_needs_confirming(licensed, linked, me):
            return licensed
        self._product_access_mass_drop = me in licensed if me else False
        holds_role = await self._own_application_roles() if me else None
        again: set[str] | None = None
        first_read = {name: getattr(self, name) for name in self._ROLE_READ_STATE}
        if holds_role is not None and holds_role == (me in licensed):
            # Kept for the project grants too when it agrees: the same set can come from a role whose groups changed.
            self._app_roles_mapping = await self._fetch_application_roles_to_groups_mapping()
            again = await self._read_licensed_ids(self._app_roles_mapping)
        if again == licensed:
            return licensed
        # A confirming read that failed or disagreed decides nothing, project grants included: the first read stands.
        for name, value in first_read.items():
            setattr(self, name, value)
        self._own_access_unconfirmed = bool(me) and me not in licensed
        self._product_access_mass_drop = False
        self._kept_unread_access = True
        log_event(
            self.logger, "jira.product_access.read_disagrees", level=logging.WARNING,
            connector_id=self.connector_id, linked_count=len(linked), withdrawn_count=len(linked - licensed),
            licensed_count=len(licensed), second_read_count=None if again is None else len(again),
            own_account_role_read=holds_role is not None,
        )
        return None

    async def _own_application_roles(self) -> bool | None:
        """Whether Jira shows the connector's own account holding an application role; None when it does not say."""
        try:
            response = await self._call_with_retry(
                lambda ds: ds.get_current_user(expand="applicationRoles"), ctx="reading the account's product access",
            )
            if response.status != HttpStatusCode.OK.value:
                return None
            data = self._safe_json_parse(response, "GET /myself?expand=applicationRoles")
            if not isinstance(data, dict) or data.get("accountId") != self._authenticated_jira_account_id:
                return None
            return holds_application_role(data)
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not read the Jira account's product access")
            return None

    def _own_account_unlicensed(self) -> bool:
        me, licensed = self._authenticated_jira_account_id, self._licensed_account_ids
        return bool(me) and licensed is not None and me not in licensed

    async def _stop_if_account_unlicensed(self, *, withdrawn: int, linked: int) -> None:
        """Raise once Jira says, confirmed, that the connector's own account has no product access. Every later read
        would answer as for an anonymous visitor (no issue, no grant), and a removal pass would take that for content
        gone, so nothing after this runs. Access was already withdrawn by then; records stay."""
        if not self._own_account_unlicensed():
            return
        licensed = self._licensed_account_ids or set()
        log_event(
            self.logger, "jira.product_access.connector_account_unlicensed", level=logging.WARNING,
            connector_id=self.connector_id, linked_count=linked, withdrawn_count=withdrawn, licensed_count=len(licensed),
        )
        raise ProductAccessLostError(
            "Jira says the account this connector signs in as no longer has Jira product access, so it cannot read "
            "issues. Syncing stopped there, and nothing it could not read was removed. Give the account Jira access, "
            "or reconnect the connector with an account that has it."
        )

    async def _tell_mass_withdrawal(self, *, withdrawn: list[AppUser], linked: int) -> None:
        """One warning when a confirmed product access read took many linked accounts out at once. It counts only those
        that read left out: one withdrawn because the user list no longer shows it points to another cause."""
        licensed = self._licensed_account_ids or set()
        lost = sum(1 for u in withdrawn if u.source_user_id not in licensed)
        if not self._product_access_mass_drop or not lost:
            return
        log_event(
            self.logger, "jira.product_access.mass_withdrawal", level=logging.WARNING,
            connector_id=self.connector_id, linked_count=linked, withdrawn_count=lost,
            directory_withdrawn_count=len(withdrawn) - lost, licensed_count=len(licensed),
        )
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title("removed users without Jira access"),
            message=(
                f"{lost} of {linked} linked Jira users no longer have Jira product access, so they lost access to "
                "Jira in PipesHub. Jira was read twice and agreed. If this is not expected, check the site's product "
                "access in Atlassian Administration."
            ),
        )

    async def _read_licensed_ids(self, app_roles_mapping: dict[str, list[dict[str, str]]]) -> set[str] | None:
        """The account ids with Jira product access, or None when they can't be read in full."""
        if not self._app_roles_read:
            return None
        licensed: set[str] = set()
        # By id: GroupName.groupId "uniquely identifies the group across all Atlassian products" and its name is
        # optional (https://dac-static.atlassian.com/cloud/jira/platform/swagger-v3.v3.json); /group/member reads by id.
        role_groups = {g["groupId"]: g.get("name") or g["groupId"]
                       for groups in app_roles_mapping.values() for g in groups if g.get("groupId")}
        for group_id, name in role_groups.items():
            members, ok = await self._fetch_group_members(group_id, name)
            if not ok:
                self.logger.warning("⚠️ Could not read the members of product group %s", name)
                return None
            licensed.update(members)
        return licensed

    async def _link_app_users(self, jira_users: list[AppUser]) -> None:
        """Link the listed accounts. An address whose one stored link names another account than the one account
        listed with it was given to a new account (an account can be deleted and its email reassigned,
        https://support.atlassian.com/user-management/docs/delete-a-managed-account/). That user's grants were written
        for the old account, and an issue naming it is not read again when nothing on it changes, so they go first, by
        the user's node, and the old account stops counting as linked this run (on a user list not read in full,
        ``_linked_not_read`` would resolve an issue naming it to the address). A failed removal raises before anything
        is linked, and the next pass finds the old link and tries again. The link itself is written by
        ``on_new_app_users`` as before. Groups and roles are written again after this, and issues naming the new
        account are read again because it is newly listed (``_note_newly_listed``). A full sync writes projects again
        too; a link pass leaves permission schemes to the next full sync, so a project that names the new account
        directly is closed to the user until then. That window is accepted: it fails closed, and the old account's
        grant must not stand in for the new account's meanwhile.

        An account can also change its email, keeping its account id, which owns its content, access and permissions
        (https://support.atlassian.com/atlassian-cloud/kb/change-atlassian-account-email-addresses/). After a complete
        user read, an address listed with no account whose one stored link names an account stored nowhere else and
        listed at another address is one that account left: the user there holds nothing of it any more, so its grants
        and its link go (by node, raising like the above), and the account's issues are read again for its new
        address. Guests count as any stored user (the stored view includes them). The link goes too, since a link left
        naming the account would still resolve it to the old address."""
        listed: dict[str, list[AppUser]] = defaultdict(list)
        for user in jira_users:
            if user.email and user.source_user_id:
                listed[user.email.lower()].append(user)
        # Guests too: ``_stored_app_users`` lists org members only, and a link of a user with no org membership
        # (written as a guest by another connector) changes hands the same way. A failed read raises.
        links = await self.data_entities_processor.get_app_user_links(self.connector_id)
        stored: dict[str, list[Any]] = defaultdict(list)
        for link in links:
            if link.email and link.source_user_id and link.id:
                stored[link.email.lower()].append(link)
        # shortcut: an address held by two accounts on either side is left as it was, since the email upsert cannot
        # place two accounts on one address; revisit with links keyed by account.
        changes = [
            (stored[email][0], users[0]) for email, users in listed.items()
            if len(users) == 1 and len(stored.get(email, [])) == 1 and stored[email][0].source_user_id != users[0].source_user_id
        ]
        replaced = [old for old, _new in changes]
        moved: list[Any] = []
        if self._directory_read_complete():
            # Stored at one address only: listed elsewhere, its email was read from Jira, not filled from that link.
            stored_at = Counter(u.source_user_id for held in stored.values() for u in held)
            listed_at = Counter(u.source_user_id for users in listed.values() for u in users)
            moved = [
                held[0] for email, held in stored.items()
                if email not in listed and len(held) == 1
                and stored_at[held[0].source_user_id] == 1 and listed_at[held[0].source_user_id] == 1
            ]
        # A new holder already linked at another address is not newly listed, yet its issues granted that address:
        # queued for reread before anything is removed, so a pass that fails midway still reads them. So is an
        # account that moved, for the address it moved to.
        linked = {link.source_user_id for link in links}
        if again := ({new.source_user_id for _old, new in changes} & linked) | {u.source_user_id for u in moved}:
            self._newly_listed_account_ids = await self._note_people_to_reread(again)
        for old in replaced:
            await self.data_entities_processor.remove_user_node_access_to_connector(self.connector_id, old.id)
        for left in moved:
            await self.data_entities_processor.withdraw_user_from_connector(self.connector_id, left.id)
        gone = {old.source_user_id for old in replaced}
        left_ids = {left.id for left in moved}
        self._stored_app_users = [
            u for u in self._stored_app_users if u.source_user_id not in gone and u.id not in left_ids
        ]
        await self.data_entities_processor.on_new_app_users(jira_users)

    async def _withdraw_ineligible_app_users(
        self, jira_users: list[AppUser], ineligible_ids: set[str], *, full_sync: bool = True,
    ) -> list[AppUser]:
        """Take the connector away from stored users whose account Jira reports deactivated or
        without product access, unless another account with their email was kept this run (``_link_app_users``
        took the old account's grants when it linked that one). Returns those it took it from, as written. Outside a full sync
        (``full_sync`` False) the hold of missing accounts is neither read nor moved: it counts full syncs only."""
        kept_emails = {u.email.lower() for u in jira_users if u.email}
        gone = [
            u for u in self._stored_app_users
            if u.source_user_id in ineligible_ids and (u.email or "").lower() not in kept_emails
        ]
        # A row that shows the account deactivated, or product groups read in full without it, is evidence whatever
        # the count; an account missing from the list is held when many are, until later complete reads agree.
        licensed = self._licensed_account_ids
        absent = [u for u in gone if u.source_user_id not in self._seen_account_ids
                  and (licensed is None or u.source_user_id in licensed)]
        if not full_sync:
            gone = [u for u in gone if u not in absent]
            absent = []
        due, just_held = await absent_accounts_due(
            self.issues_sync_point, {u.source_user_id for u in absent}, len(self._stored_app_users),
            get_epoch_timestamp_in_ms(),
        ) if full_sync and self._directory_read_complete() else (True, False)
        if full_sync:
            self._absence_held = not due
        if not due:
            gone = [u for u in gone if u not in absent]
            self.logger.warning(
                "%s of %s linked Jira accounts are missing from the user list; held until %s complete reads agree",
                len(absent), len(self._stored_app_users), WITHDRAW_CONFIRMATIONS,
            )
        if just_held:
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("held back removing many users"),
                message=(
                    f"{len(absent)} of {len(self._stored_app_users)} linked Jira users are missing from the user list. "
                    f"They keep their access until {WITHDRAW_CONFIRMATIONS} syncs in a row agree: check the connector's "
                    "Jira account can browse users."
                ),
            )
        if gone:
            # Their own grants go too: the org's All team may still pass them through the gate.
            # Counted only when written: a skipped write (the permission write gate) withdrew nobody.
            if not await self.data_entities_processor.withdraw_app_user_access(
                    self.connector_id, gone, drop_grants=True):
                return []
            # No longer linked: the rest of this sync must not count them as linked accounts.
            self._stored_app_users = [u for u in self._stored_app_users if u not in gone]
        return gone

    async def _link_authenticated_account(self) -> None:
        """The user who configured the connector reads what its Jira account reads (``authenticatedAs``), and that link
        passes the connector gate, so it is written or removed by what this sync reads of the account itself, whether
        or not the account is still stored (``_authenticated_link``)."""
        decision = self._authenticated_link()
        if decision == "link":
            await self.register_authenticated_source_user(
                self._authenticated_jira_email, self._authenticated_jira_account_id, listing=self._user_listing,
            )
            return
        if decision == "unlink":
            try:
                await self.data_entities_processor.unlink_authenticator(self.connector_id)
            except Exception as e:
                if not self._own_account_unlicensed():
                    raise
                # The stop that follows still tells the owner; the next pass unlinks again.
                error_class.log_failure(
                    self.logger, "jira.product_access.authenticator_unlink_failed", e, connector_id=self.connector_id)
        # Never links: a listing that shows the authenticator records them listed and removes their link.
        await self.drop_authenticator_link_if_listed(self._user_listing)

    def _authenticated_link(self) -> str:
        """``link``, ``unlink`` or ``keep`` the configuring user's link to the connector's own Jira account, after the
        user and product-access reads. Account not read this process: keep. A row showing it deactivated: unlink. Product access read in
        full: link exactly when it includes the account (only active members of a product group count), whatever the
        user list shows. Product access unread: a complete user list showing the account active links it; one without
        it unlinks, unless that sync holds the withdrawal of many missing accounts (``absent_accounts_due``), which
        keeps the link as it is; a user list not read in full tells nothing, so the link goes (fail closed)."""
        me, licensed = self._authenticated_jira_account_id, self._licensed_account_ids
        if not me:
            # /myself was not read this process (init logs a failed read and goes on): no evidence the account
            # changed. A User answer names the account by accountId, "which uniquely identifies the user across all
            # Atlassian products" (User schema, https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-users/);
            # one without it is no answer either.
            return "keep"
        if me in self._shown_inactive_ids:
            return "unlink"  # the directory's own row, whatever the product access read
        if self._own_access_unconfirmed:
            return "keep"  # a read that left it out, unconfirmed: neither removes the link nor makes one
        if licensed is not None:
            return "link" if me in licensed else "unlink"
        if not self._directory_read_complete():
            return "unlink"
        if me in self._listed_account_ids:
            return "link"
        return "keep" if self._absence_held else "unlink"

    def _directory_read_complete(self) -> bool:
        """The user list was read in full: not cut short, not refused, and not empty when accounts were linked
        before. Only then may an account missing from it lose access."""
        if self._user_read_unfinished or self._user_bulk_forbidden or self._user_bulk_refused:
            return False
        return bool(self._listed_account_ids) or not self._stored_app_users

    def _linked_not_read(self) -> list[AppUser]:
        """On a user list not read in full, the linked accounts it did not show: they keep their last complete
        state. One it showed (deactivated, or without product access) does not."""
        if self._directory_read_complete():
            return []
        return [u for u in self._stored_app_users if u.source_user_id not in self._seen_account_ids]

    def _unlicensed_ids(self, jira_users: list[AppUser], licensed_users: list[AppUser]) -> set[str]:
        """The accounts without product access: those the directory read dropped, and every linked account outside the
        product groups, listed or not. Product access is read from the groups, not the user list, so a list cut short,
        empty, or hiding an email does not keep an account Jira took it from. None of the latter while it is unknown."""
        dropped = {u.source_user_id for u in jira_users} - {u.source_user_id for u in licensed_users}
        licensed = self._licensed_account_ids
        if licensed is None:
            return dropped
        return dropped | {u.source_user_id for u in self._stored_app_users
                          if u.source_user_id and u.source_user_id not in licensed}

    def _listed_without_email(self) -> list[AppUser]:
        """The linked accounts the user list shows active and with product access whose email is hidden: synced, yet
        left out of the directory a sync builds (it keeps a cached account only with an email), so held by account."""
        licensed = self._licensed_account_ids
        if licensed is None:
            return []  # product access unknown: no one is granted (``_keep_licensed_users``)
        return [u for u in self._stored_app_users
                if u.source_user_id and not u.email and u.source_user_id in self._listed_account_ids and u.source_user_id in licensed]

    def _directory_extra(self) -> list[AppUser]:
        """The linked accounts an issue's people also resolve against: on a user list not read in full, those it did not
        show (the last complete state); and those it listed whose email the directory does not hold."""
        return [*self._linked_not_read(), *self._listed_without_email()]

    def _grant_directory(self, user_by_account_id: dict[str, AppUser]) -> dict[str, AppUser]:
        """The accounts an issue's people resolve against: the synced directory and the linked accounts
        ``_directory_extra`` adds (as ``_directory_grants`` counts them)."""
        linked = self._directory_extra()
        return {**{u.source_user_id: u for u in linked if u.source_user_id}, **user_by_account_id} if linked else user_by_account_id

    def _directory_grants(self, permissions: list[Permission], user_by_account_id: dict[str, AppUser]) -> list[Permission]:
        """An issue's own grants (reporter, assignee, user fields, level members) name only accounts in the
        synced directory (``user_by_account_id``, never one widened with the issue's own people): Jira treats an
        account without product access, or a deactivated one, as anonymous. A directory not read in full is not
        the whole directory: the linked accounts it did not show (the last complete state) count too, but never
        one the issue payload alone names, such as an account withdrawn earlier."""
        if self._listed_emails[0] is not user_by_account_id:
            self._listed_emails = (user_by_account_id, {u.email.lower() for u in user_by_account_id.values() if u.email})
        listed = self._listed_emails[1]
        accounts = set(user_by_account_id)
        if linked := self._directory_extra():
            listed = listed | {u.email.lower() for u in linked if u.email}
            accounts |= {u.source_user_id for u in linked if u.source_user_id}
        # A grant by account (the directory holds no email for it) is kept when that account is listed.
        return [p for p in permissions if p.entity_type != EntityType.USER or (p.email or "").lower() in listed
                or (p.external_id and p.external_id in accounts)]

    async def _map_bounded(
        self,
        items: list[Any],
        worker: Callable[[Any], Awaitable[Any]],
        concurrency: int = METADATA_FETCH_CONCURRENCY,
    ) -> list[Any]:
        """Run ``worker`` over ``items`` with bounded concurrency, preserving input order.

        Read-only fan-out helper: use only where the per-item work merely *reads* (an API fetch)
        and the single write is batched by the caller afterwards — so there is no write concurrency
        and no shared-state race. Each worker owns its error handling and must not raise (a raise
        aborts the fan-out); results come back in ``items`` order.

        Runs a fixed pool of ``concurrency`` consumer coroutines pulling from a shared iterator, so
        only ``concurrency`` coroutines are ever live even for thousands of items (vs one task per
        item up front), while keeping full pipelining — a consumer grabs the next item the moment it
        frees up.
        """
        if not items:
            return []

        results: list[Any] = [None] * len(items)
        work = iter(enumerate(items))

        async def _consumer() -> None:
            # next() on the shared iterator is atomic under the single-threaded event loop, so no
            # two consumers ever pull the same item.
            for idx, item in work:
                results[idx] = await worker(item)

        pool_size = min(max(1, concurrency), len(items))
        await asyncio.gather(*[_consumer() for _ in range(pool_size)])
        return results

    async def _fetch_group_members(self, group_id: str, group_name: str, *, note: bool = True) -> tuple[list[str], bool]:
        """
        Fetch all members of a Jira group.

        Returns ``(account_ids, ok)``. ``ok`` is False when a page couldn't be read (429 after
        retries / 5xx / transport); the caller then keeps the group's stored members. ``ok`` is
        True on a clean read even if the group genuinely has no members, and when the group no
        longer exists (404). ``note`` False leaves a failure out of the sync's bookkeeping (``_note_unread``):
        a read outside a sync keeps nothing stored.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        member_account_ids: list[str] = []
        start_at = 0
        max_results = GROUP_MEMBER_PAGE_SIZE
        ok = True

        while True:
            try:
                # "As a group's name can change, use of groupId is recommended to identify a group."
                # (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-groups/)
                response = await self._call_with_retry(
                    lambda ds: ds.get_users_from_group(
                        groupId=group_id or None,
                        groupname=None if group_id else group_name,
                        includeInactiveUsers=False,
                        startAt=start_at,
                        maxResults=max_results,
                    ),
                    ctx=f"members of group {group_name}",
                )

                if response.status == HttpStatusCode.NOT_FOUND.value:
                    # The group no longer exists, so it has no members to keep (not even earlier pages).
                    self.logger.warning(f"Group {group_name} was not found while reading its members")
                    return [], True

                if response.status != HttpStatusCode.OK.value:
                    self.logger.warning(f"⚠️ Failed to fetch members for group {group_name}: HTTP {response.status}")
                    if note:
                        self._note_unread(response.status, ("user_group", group_id))
                    ok = False
                    break

                members_data = response.json()
                batch_members = members_data.get("values")
                if not isinstance(batch_members, list):
                    # Not an empty group: read as one, product access from it would withdraw every account.
                    self.logger.warning(f"Members of group {group_name} came back without a member list")
                    if note:
                        self._note_unread(None)
                    ok = False
                    break

                if not batch_members:
                    break

                for member in batch_members:
                    account_id = member.get("accountId")
                    if account_id:
                        member_account_ids.append(account_id)

                # isLast decides where the list ends; a short page is the end only without it.
                is_last = members_data.get("isLast")
                if is_last is True or (is_last is None and len(batch_members) < max_results):
                    break

                start_at += len(batch_members)

            except Exception as e:
                log_skipped_part(self.logger, e, f"❌ Error fetching members for group {group_name}: {e}")
                if note:
                    self._note_unread(None)
                ok = False
                break

        return member_account_ids, ok

    # ============================================================================
    # Project Management
    # ============================================================================

    async def _list_projects_with_filter(
        self,
        project_keys: Optional[list[str]] = None,
        project_keys_operator: Optional[FilterOperatorType] = None,
    ) -> list[dict[str, Any]]:
        """Paginate through ``search_projects`` and apply the project-key filter.

        Returns the raw project dicts as Jira sends them (``id``, ``key``,
        ``name``, ``description``, ``url`` …) — permission resolution / record
        group construction is the caller's responsibility.

        Filter semantics:
          * ``project_keys=None`` or ``[]``: fetch every visible project.
          * ``project_keys=[…]`` with ``IN`` (default): use the server-side
            ``keys=`` filter so we only round-trip the matching pages.
          * ``project_keys=[…]`` with ``NOT_IN``: server has no exclusion
            filter, so we fetch everything and exclude client-side.

        Extracted from ``_fetch_projects`` so the personal-scope subclass can
        reuse the listing without inheriting the application-role and
        permission-scheme calls that follow it in the workspace flow.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        is_exclude = bool(project_keys_operator) and (
            (
                project_keys_operator.value
                if hasattr(project_keys_operator, "value")
                else str(project_keys_operator)
            )
            == "not_in"
        )

        self._renamed_project_keys = {}
        self._unresolved_selected_keys = set()
        self._missing_selected_keys = set()
        if project_keys and not is_exclude:
            self.logger.info(f"📁 Fetching specific projects using keys filter: {project_keys}")
            projects = await self._paginate_project_search(keys=project_keys)
            return await self._add_projects_selected_by_former_keys(project_keys, projects)

        if project_keys and is_exclude:
            self.logger.info(f"📁 Fetching all projects, excluding: {project_keys}")
            excluded_keys_set = set(project_keys)
            return [
                project
                for project in await self._paginate_project_search()
                if project.get("key") and project.get("key") not in excluded_keys_set
            ]

        self.logger.info("📁 Fetching all projects")
        return await self._paginate_project_search()

    async def _add_projects_selected_by_former_keys(
        self, selected_keys: list[str], projects: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Follow selected keys the project search did not answer to, and report the rest.

        The project filter stores keys, and an admin can change a project's key. Jira's
        project search then no longer returns the project for the old key, while
        ``GET /project/{old key}`` still resolves it. Such a project keeps syncing under its
        new key. A key that names no live project (deleted, archived, trashed, hidden from
        the account) is reported, so a project never stops syncing without anyone being told.
        """
        found_keys = {p.get("key") for p in projects}
        found_ids = {str(p.get("id")) for p in projects}
        missing: list[str] = []
        for key in dict.fromkeys(k for k in selected_keys if k):
            if key in found_keys:
                continue
            response = await self._call_with_retry(
                lambda ds, key=key: ds.get_project(projectIdOrKey=key, expand="description,url,lead"),
                ctx=f"looking up project {key}",
            )
            project = (
                self._safe_json_parse(response, f"project {key}") if response.status == HttpStatusCode.OK.value else None
            )
            if response.status not in (HttpStatusCode.OK.value, HttpStatusCode.NOT_FOUND.value):
                # Unknown: not reported as missing, and not synced this time.
                self.logger.warning("Could not look up selected project %s (HTTP %s)", key, response.status)
                self._unresolved_selected_keys.add(key)
                continue
            live = (
                isinstance(project, dict) and project.get("id") and project.get("key")
                and project.get("key") != key and not project.get("archived") and not project.get("deleted")
            )
            if not live:
                missing.append(key)
                continue
            self._renamed_project_keys[key] = str(project["key"])
            if str(project["id"]) not in found_ids:
                found_ids.add(str(project["id"]))
                projects.append(project)
        self._missing_selected_keys = set(missing)
        await self._report_selected_projects(missing)
        return projects

    async def _report_selected_projects(self, missing_keys: list[str]) -> None:
        """Log every sync what happened to selected keys; notify only when that changes."""
        for old_key, new_key in self._renamed_project_keys.items():
            self.logger.warning(
                "Project key %s is now %s in Jira; syncing it under the new key. "
                "Reselect the project in the connector's filter to store the new key.",
                old_key, new_key,
            )
        if missing_keys:
            self.logger.warning(
                "⚠️ %s selected project(s) were not found in Jira and are not synced: %s",
                len(missing_keys), ", ".join(missing_keys[:10]),
            )
        report = json.dumps({"renamed": self._renamed_project_keys, "missing": sorted(missing_keys)}, sort_keys=True)
        try:
            reported = (await self.issues_sync_point.read_sync_point(SELECTED_PROJECTS_REPORT_SYNC_KEY) or {}).get("report")
        except Exception:
            reported = None
        if reported == report:
            return
        if self._renamed_project_keys:
            renamed = ", ".join(f"{old} → {new}" for old, new in self._renamed_project_keys.items())
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("found selected projects under new keys"),
                message=(
                    f"These selected project keys changed in Jira: {renamed}. They are still synced. "
                    "Reselect them in the connector's project filter to store the new keys."
                ),
            )
        if missing_keys:
            preview = ", ".join(missing_keys[:10])
            if len(missing_keys) > 10:
                preview = f"{preview}, and {len(missing_keys) - 10} more"
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("couldn't find some selected projects"),
                message=(
                    f"These selected projects were not found in Jira: {preview}. They may have been "
                    "deleted, archived, or hidden from the connector's Jira account. Their issues are "
                    "removed from PipesHub; update the connector's project filter."
                ),
            )
        await self.issues_sync_point.update_sync_point(SELECTED_PROJECTS_REPORT_SYNC_KEY, {"report": report})

    async def _paginate_project_search(
        self, keys: Optional[list[str]] = None
    ) -> list[dict[str, Any]]:
        """Page through ``search_projects``, returning every project (optionally
        server-side filtered to ``keys``). Single loop shared by all filter modes.
        """
        projects: list[dict[str, Any]] = []
        start_at = 0

        while True:
            search_kwargs: dict[str, Any] = {
                "maxResults": DEFAULT_MAX_RESULTS,
                "startAt": start_at,
                "expand": ["description", "url", "lead"],
            }
            if keys:
                search_kwargs["keys"] = keys
            # Retry transport errors + 429 (honoring Retry-After), same as issue search.
            response = await self._call_with_retry(
                lambda ds: ds.search_projects(**search_kwargs),
                ctx="fetching projects",
            )

            if response.status != HttpStatusCode.OK.value:
                raise Exception(f"Failed to fetch projects: HTTP {response.status}")

            projects_batch = self._safe_json_parse(response, "project search")
            if projects_batch is None:
                raise Exception("Failed to parse project search response")
            batch_projects = projects_batch.get("values", [])

            if not batch_projects:
                break

            projects.extend(batch_projects)
            start_at += len(batch_projects)

            total = projects_batch.get("total", 0)
            if projects_batch.get("isLast", False) or (total > 0 and start_at >= total):
                break

        return projects

    async def _build_project_record_group(
        self,
        project: dict[str, Any],
        app_roles_mapping: dict[str, Any],
        perm_user_by_account_id: dict[str, "AppUser"],
    ) -> Optional[tuple[RecordGroup, Optional[list[Permission]]]]:
        """Build a project's RecordGroup and fetch its BROWSE permissions (None when unreadable)."""
        try:
            project_id = project.get("id")
            project_name = project.get("name")
            project_key = project.get("key")

            record_group = RecordGroup(
                id=str(uuid4()),
                org_id=self.data_entities_processor.org_id,
                external_group_id=project_id,
                connector_id=self.connector_id,
                connector_name=self.connector_name,
                name=project_name,
                short_name=project_key,
                group_type=RecordGroupType.PROJECT,
                web_url=project.get("url"),
            )

            project_permissions = await self._fetch_project_permission_scheme(
                project_key, app_roles_mapping, perm_user_by_account_id
            )

            # None (a transient scheme failure) is passed on, not saved as an empty ACL: saving
            # replaces the stored ACL, which would hide the project from everyone until a later
            # sync succeeds. run_sync keeps the stored ACL and still syncs the project's issues.
            if project_permissions:
                self.logger.debug(f"🔐 Project {project_key}: {len(project_permissions)} permission grants from scheme")

            return (record_group, project_permissions)

        except Exception as e:
            log_skipped_part(
                self.logger, e, f"❌ Failed to build record group for project {project.get('key')}: {e}"
            )
            return None

    async def _fetch_filtered_projects(
        self,
        jira_users: list["AppUser"],
    ) -> tuple[list[tuple[RecordGroup, Optional[list[Permission]]]], list[dict[str, Any]]]:
        """Resolve the project-keys sync filter, then fetch matching projects."""
        allowed_keys, project_keys_operator = self._project_keys_filter()
        return await self._fetch_projects(allowed_keys, project_keys_operator, jira_users)

    def _project_keys_filter(self) -> tuple[list[str] | None, FilterOperatorType | None]:
        """The project-keys sync filter's keys and operator (None, None without one)."""
        allowed_keys = None
        project_keys_operator = None
        if self.sync_filters:
            project_keys_filter = self.sync_filters.get(SyncFilterKey.PROJECT_KEYS)
            if project_keys_filter:
                allowed_keys = project_keys_filter.get_value(default=[])
                project_keys_operator = project_keys_filter.get_operator()
                if allowed_keys:
                    operator_value = (
                        project_keys_operator.value
                        if hasattr(project_keys_operator, "value")
                        else str(project_keys_operator) if project_keys_operator else "in"
                    )
                    action = "Excluding" if operator_value == "not_in" else "Including"
                    self.logger.info(f"🔍 Project keys filter: {action} projects: {allowed_keys}")
                else:
                    self.logger.info("🔍 Project keys filter is empty, will fetch all projects")
        return allowed_keys, project_keys_operator

    async def _fetch_projects(
        self,
        project_keys: Optional[list[str]] = None,
        project_keys_operator: Optional[FilterOperatorType] = None,
        jira_users: Optional[list["AppUser"]] = None
    ) -> tuple[list[tuple[RecordGroup, Optional[list[Permission]]]], list[dict[str, Any]]]:
        """
        Fetch projects using DataSource. Returns (record_groups, raw_projects); a project's
        permissions are None when its permission scheme could not be read.

        Args:
            project_keys: Optional list of project keys to include/exclude
            project_keys_operator: Optional filter operator (IN or NOT_IN)
        """
        projects = await self._list_projects_with_filter(
            project_keys, project_keys_operator
        )

        # run_sync reads the mapping once per sync, before the users are filtered by it.
        app_roles_mapping = self._app_roles_mapping
        if app_roles_mapping is None:
            app_roles_mapping = await self._fetch_application_roles_to_groups_mapping()
        self._scheme_members = {}
        self._browse_issue_holders = {}
        self._projects_scheme_refused = set()

        # Build accountId -> AppUser lookup for permission scheme resolution
        perm_user_by_account_id: dict[str, AppUser] = {}
        if jira_users:
            perm_user_by_account_id = {
                u.source_user_id: u for u in jira_users if u.source_user_id
            }

        # Fetch each project's permission scheme concurrently (read-only); the single write
        # (on_new_record_groups) is done by the caller after this returns.
        rg_results = await self._map_bounded(
            projects,
            lambda p: self._build_project_record_group(p, app_roles_mapping, perm_user_by_account_id),
        )
        record_groups: list[tuple[RecordGroup, Optional[list[Permission]]]] = [r for r in rg_results if r is not None]

        # Surface any project skipped this sync (transient scheme failure or a bad RecordGroup) so
        # a persistently-failing project isn't silently and indefinitely excluded. Its existing
        # record group / ACL are preserved (on_new_record_groups only touches listed projects).
        built_keys = {rg.short_name for rg, _ in record_groups}
        skipped_keys = [p.get("key") for p in projects if p.get("key") and p.get("key") not in built_keys]
        self._skipped_project_keys = skipped_keys
        if skipped_keys:
            self._kept_unread_access = True
            preview = ", ".join(skipped_keys[:10])
            if len(skipped_keys) > 10:
                preview = f"{preview}, and {len(skipped_keys) - 10} more"
            self.logger.warning(
                "⚠️ Skipped %s/%s project(s) this sync (record group/permissions unavailable): %s",
                len(skipped_keys), len(projects), preview,
            )
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("couldn't sync some projects this run"),
                message=(
                    f"Couldn't refresh {len(skipped_keys)} project(s) this sync ({preview}), likely "
                    "due to Jira rate limiting or a temporary error. Their existing access is "
                    "preserved and they'll retry on the next sync."
                ),
            )

        return record_groups, projects

    # ============================================================================
    # Issue Sync
    # ============================================================================

    async def _sync_all_project_issues(
        self,
        projects: list[tuple[RecordGroup, Optional[list[Permission]]]],
        jira_users: list[AppUser],
        last_sync_time: Optional[int]
    ) -> dict[str, Any]:
        """Sync issues for all projects and return statistics."""
        await self._refresh_account_profile()
        total_synced = 0
        new_count = 0
        updated_count = 0
        failed_project_keys: list[str] = []
        # Projects whose pass skipped an issue or got a partial search: an issue may still hold its old access.
        incomplete_project_keys: list[str] = []
        # Project key -> the status its issue read failed with (None: transport or other error).
        failed_project_statuses: dict[str, Optional[int]] = {}
        full_sync_project_ids: set[str] = set()
        listed_whole_project_ids: set[str] = set()
        reread_covered_project_ids: set[str] = set()
        leveled_reread_project_ids: set[str] = set()
        self._people_read_due = []
        self._people_unfinished = False
        self._unreadable_security = {}
        self._never_tightened_security = set()
        self._skipped_holders_logged = set()
        self._parent_levels = {}
        self._parent_level_failures = set()
        self._gone_parents = set()
        self._read_in_full = {}
        self._sprints_seen.clear()
        self._claims_unwritten = False
        self._values_pass_ids = array("q")

        self.progress.set_units("project", 0, len(projects))
        for project, _ in projects:
            try:
                project_stats = await self._sync_project_issues(
                    project, jira_users, last_sync_time
                )
                total_synced += project_stats["total_synced"]
                new_count += project_stats["new_count"]
                updated_count += project_stats["updated_count"]
                if project_stats.get("is_new_project"):
                    full_sync_project_ids.add(project.external_group_id)
                if project_stats.get("listed_whole"):
                    listed_whole_project_ids.add(project.external_group_id)
                if project_stats.get("reread_covered"):
                    reread_covered_project_ids.add(project.external_group_id)
                if project_stats.get("leveled_reread"):
                    leveled_reread_project_ids.add(project.external_group_id)
                if self._issue_build_failures:
                    incomplete_project_keys.append(project.short_name)
            except Exception as e:
                # Per-project failures self-heal: the project checkpoint only advances on
                # success, so the next sync resumes it. run_sync notifies with the keys.
                failed_project_keys.append(project.short_name)
                failed_project_statuses[project.short_name] = getattr(e, "status", None)
                log_skipped_part(self.logger, e, f"❌ Error processing issues for project {project.short_name}: {e}")
            finally:
                self.progress.advance_units("project")
            await self._sync_project_work_periods(project)

        await self._warn_unreadable_security()

        return {
            "total_synced": total_synced,
            "new_count": new_count,
            "updated_count": updated_count,
            "failed_count": len(failed_project_keys),
            "failed_project_keys": failed_project_keys,
            "incomplete_project_keys": incomplete_project_keys,
            "failed_project_statuses": failed_project_statuses,
            "full_sync_project_ids": full_sync_project_ids,
            "listed_whole_project_ids": listed_whole_project_ids,
            "reread_covered_project_ids": reread_covered_project_ids,
            "leveled_reread_project_ids": leveled_reread_project_ids,
        }

    async def _read_project_versions(self, project: RecordGroup) -> list[Any] | None:
        """Every version of the project from one unpaged call; None when the read failed."""
        try:
            response = await self._call_with_retry(
                lambda ds: ds.get_project_versions(projectIdOrKey=project.external_group_id),
                ctx=f"reading the versions of {project.short_name}",
            )
        except Exception as e:
            self.logger.warning("Could not read the versions of project %s (%s)", project.short_name, type(e).__name__)
            return None
        if response.status != HttpStatusCode.OK.value:
            self.logger.warning(
                "Could not read the versions of project %s (HTTP %s)", project.short_name, response.status,
            )
            return None
        return self._safe_json_parse(response, "GET /project/{id}/versions")

    async def _sync_project_work_periods(self, project: RecordGroup) -> None:
        """The project's versions and the sprints its issues named this run, as records."""
        await save_project_work_periods(
            self.data_entities_processor, self.issues_sync_point, self.logger,
            connector_name=self.connector_name, connector_id=self.connector_id,
            project_id=project.external_group_id, project_key=project.short_name,
            versions=version_periods(
                await self._read_project_versions(project), project_key=project.short_name, site_url=self.site_url,
            ),
            sprints=self._sprints_seen.pop(project.external_group_id),
            indexing_off=bool(self.indexing_filters) and not self.indexing_filters.is_enabled(IndexingFilterKey.ISSUES),
        )

    async def _sync_project_issues(
        self,
        project: RecordGroup,
        jira_users: list[AppUser],
        global_last_sync_time: Optional[int]
    ) -> dict[str, int]:
        """
        Sync issues for a single project with project-level sync points.
        Processes in batches and updates sync point after each batch for fault tolerance.
        """
        project_key = project.short_name
        project_id = project.external_group_id

        # Read project sync point
        project_sync_data = await self._get_project_sync_checkpoint(project_key)

        # Check if this is a new project (no checkpoint exists)
        is_new_project = not project_sync_data or (
            not project_sync_data.get("last_issue_updated") and
            not project_sync_data.get("last_sync_time")
        )

        # A retype owes every issue: listed with no lower bound, unchanged ones included, until a listing completes.
        reread_token = await self._attributes_reread_token()
        listed_whole = is_new_project or bool(
            reread_token and (project_sync_data or {}).get("attributes_reread") != reread_token)
        retype_listing = listed_whole and not is_new_project

        # Use last_issue_updated if available (works for both resume and incremental sync)
        # For new projects, don't use any timestamp to fetch ALL issues
        # Fall back to project sync time, then global sync time (only for existing projects)
        resume_from_timestamp = None
        if not listed_whole:
            resume_from_timestamp = project_sync_data.get("last_issue_updated")
            if not resume_from_timestamp:
                resume_from_timestamp = project_sync_data.get("last_sync_time") or global_last_sync_time

        # Issue security. No issue's `updated` moves when a level gains or loses a member, so
        # the members of each level are fingerprinted in the checkpoint and only the issues
        # in a level whose members changed are re-read (after the normal incremental pass).
        security = await self._attach_browse_holders(
            await self._load_issue_security(project_key), project_key
        )
        self._issue_security[project_id] = security
        directory = self._grant_directory({u.source_user_id: u for u in jira_users if u.source_user_id})
        security.level_readers = self._level_readers(security, project_key, directory)
        security.shared_emails = shared_emails(directory)
        security.group_members, security.groups_complete = self._group_members, self._groups_complete
        self._field_groups_seen, self._picker_groups_written, self._picker_groups_used = {}, {}, set()
        self._issue_build_failures = 0
        self._issue_search_cut_short = False
        self._parents_to_retry = set()
        self._issues_to_retry = set()
        self._issues_failed_to_build = set()
        self._attachments_failed_to_build = set()
        self._retry_read = {}
        readable = security.knowledge == SchemeKnowledge.PRESENT and security.members_readable
        if (reason := unreadable_reason(security)) is not None:
            self._unreadable_security[project_key] = reason
        try:  # a sync point holds primitives only, so the digests are kept as a JSON string
            stored_levels = json.loads((project_sync_data or {}).get("security_levels"))
        except (TypeError, ValueError):
            stored_levels = None  # synced before level tracking existed
        if not isinstance(stored_levels, dict):
            stored_levels = None
        reread, changed_levels, levels_to_save = self._plan_level_reread(
            security, stored_levels, is_new_project=is_new_project
        )
        # A change of who the Browse holders name on each issue moves no issue's `updated`.
        stored_browse = (project_sync_data or {}).get("browse_holders") or ""
        if security.browse_holders is None and not stored_browse and not is_new_project:
            # Synced before the holders were tracked: nothing was granted this way, so nothing is lost. A project
            # with no checkpoint (never synced, or cleared by a full resync) may have stored issues they grant.
            security.browse_holders = []
        browse = security.browse_fingerprint()
        if not is_new_project and browse not in ("?", stored_browse):
            reread, changed_levels = "project", None
        field_levels = self._field_group_levels(security) if readable and not security.defer_checkpoint else []
        try:
            stored_field_groups = json.loads((project_sync_data or {}).get("level_field_groups") or "{}")
        except (TypeError, ValueError):
            stored_field_groups = {}
        if not isinstance(stored_field_groups, dict):
            stored_field_groups = {}
        # Who is in a group a group picker selects moves no issue's `updated` and no level digest: a level whose picked
        # groups gained or lost a member (or that no sync tracked yet) reads its issues again.
        moved = [lid for lid in field_levels if not isinstance(stored_field_groups.get(lid), dict) or any(
            digest != group_members_digest(self._group_members.get(gid, [] if self._groups_complete else None))
            for gid, digest in stored_field_groups[lid].items())]
        if moved and not is_new_project and reread in (None, "levels"):
            reread, changed_levels = "levels", sorted({*(changed_levels or []), *moved})
        browse_to_save = browse
        if browse == "?" and stored_browse != "?":
            # Saved before the walk, as the level marker is: issues written meanwhile keep their stored grants, and
            # only this marker makes the next sync that reads them re-read. On a project with no checkpoint too: an
            # issue that fails to build still moves the cursor, and the next sync must not read the holders as none.
            await self._update_project_sync_checkpoint(project_key, browse_holders="?")
            stored_browse = "?"
        if levels_to_save.get("*") == "held":
            self._never_tightened_security.add(project_key)  # hidden meanwhile, not kept as stored
        if readable and not security.defer_checkpoint:
            # Before any issue: a narrowed or removed level takes effect at once, and a new one exists
            # before an issue takes its access from it. Every sync, so a full sync keeps them.
            await self._write_level_groups(
                project_id, project_key, security,
                [*security.members_by_level, *closed_level_groups(stored_levels, levels_to_save)],
                # As an issue's own grants: the synced directory, and the linked accounts a list cut short did not show.
                self._grant_directory({user.source_user_id: user for user in jira_users if user.source_user_id}),
            )
        if stored_levels is not None and not security.defer_checkpoint:
            # A level whose members were not read writes its issues without the grants of those who read them alone. Saved before
            # the walk with the retry marker, as the markers below: a walk that fails leaves the next sync a pass over the leveled
            # issues, whether or not the members are read by then. The save after a clean walk clears the marker.
            unread = {lid: v for lid, v in levels_to_save.items() if v.endswith(":?") and stored_levels.get(lid) != v}
            if unread:
                await self._record_security_levels(project_key, pre_walk_marker({**stored_levels, **unread}), force=True)
        try:
            stored_pickers = [(str(lid), sorted(str(g) for g in gids)) for lid, gids in
                              json.loads((project_sync_data or {}).get("picker_groups") or "[]")]
        except (TypeError, ValueError):
            stored_pickers = []
        # Browse holders unread: no issue is moved to or from these groups now, so they keep what they hold.
        pickers_known = readable and not security.defer_checkpoint and security.browse_holders is not None
        if pickers_known:
            # Before any issue, as the level groups: a changed level's other holders reach the record groups of its picked
            # groups at once, and one of a level that no longer holds a group picker holder (or is gone, or a project whose
            # Browse no longer names people on each issue) is written with no grant, so an issue still inheriting it closes.
            await self._write_picker_groups(project_id, project_key, security, stored_pickers, self._grant_directory(
                {user.source_user_id: user for user in jira_users if user.source_user_id}))
        # A changed level's issues are read again even when its group's write holds the change: a sub-task holds a copy of
        # its level's holders, and an OPEN issue a grant to a user holder who reads it alone (``_reads_alone``).
        unreadable = not readable and security.knowledge != SchemeKnowledge.NONE
        if security.defer_checkpoint or (unreadable and reread):
            # Saved before the walk: a page that fails later leaves issues written with their
            # level unapplied behind the advanced cursor, and only this marker re-reads them.
            retry = pre_walk_marker(stored_levels)
            if retry != stored_levels:
                await self._record_security_levels(project_key, retry, force=True)

        # Set project_last_sync_time for fallback in _fetch_issues_batched
        project_last_sync_time = project_sync_data.get("last_sync_time") or global_last_sync_time if not listed_whole else None

        if is_new_project:
            self.logger.debug(f"🆕 New project detected: {project_key}. Fetching ALL issues (no timestamp filter).")
        elif listed_whole:
            log_event(self.logger, "jira.custom_fields.reread_started", connector_id=self.connector_id,
                      project_key=project_key)
        elif resume_from_timestamp:
            self.logger.debug(f"🔄 Starting sync for project {project_key} from timestamp {resume_from_timestamp}")

        # Fetch and process issues in batches
        total_issues_processed = 0
        batch_number = 0
        # Issues whose sub-tasks a failed sync did not read again; they are read first.
        try:
            unsettled_parents: list[str] = list(json.loads((project_sync_data or {}).get("subtask_parents") or "[]"))
        except (TypeError, ValueError):
            unsettled_parents = []
        last_issue_updated_in_batch = None
        stats = {"new_count": 0, "updated_count": 0}
        if unsettled_parents:
            unsettled_parents = await self._settle_subtasks(
                project_key, project_id, jira_users, stats, unsettled_parents, [])
        # Issues an earlier sync could not write in full: the cursor has passed them. One read again here leaves the
        # list only if it is written in full this time; one Jira no longer returns (deleted, moved) leaves it.
        try:
            retry_ids = [str(i) for i in json.loads((project_sync_data or {}).get("issues_to_retry") or "[]") if str(i).isdigit()]
        except (TypeError, ValueError):
            retry_ids = []
        sync_retry_ids = list(retry_ids)
        requested = _retry_requests((project_sync_data or {}).get("reindex_retry"))
        retry_ids = sorted({*retry_ids, *(i for i in requested if i.isdigit())})
        # Read on a new project too (its checkpoint cleared): the first walk may save no timestamp, and the requests wait.
        if retry_ids:
            returned: set[str] = set()
            failures_before = self._issue_build_failures
            for start in range(0, len(retry_ids), SUBTASK_REREAD_CHUNK):
                async for retry_batch, _more, _ts in self._fetch_issues_batched(
                    project_key, project_id, jira_users, None, None, issue_ids=retry_ids[start:start + SUBTASK_REREAD_CHUNK],
                    rebuild_unchanged=True,
                ):
                    returned |= {str(item[0].external_record_id) for item in retry_batch if isinstance(item[0], TicketRecord)}
                    if retry_batch:
                        # As in the walk below: a replayed issue's new level may be copied onto its sub-tasks without moving their `updated`.
                        replayed = [item[0].external_record_id for item in retry_batch
                                    if isinstance(item[0], TicketRecord) and item[0].external_record_id not in self._subtask_ids]
                        self._subtask_ids.clear()
                        await self._process_new_records(retry_batch, project_key, stats)
                        if replayed:
                            unsettled_parents = await self._settle_subtasks(
                                project_key, project_id, jira_users, stats, replayed, unsettled_parents)
            if self._issue_build_failures != failures_before:
                # A search cut short (a warning, pages that did not end) does not show an issue it left out is gone: keep it.
                unreturned = set(retry_ids) - returned
                self._issues_to_retry |= unreturned & set(sync_retry_ids)
                requested = {i: request for i, request in requested.items() if i not in unreturned}
            self._retry_read = requested
        saved_retry = await self._save_issues_to_retry(project_key, sync_retry_ids)

        read: set[str] = set()
        named: set[str] = set()
        async for issues_batch, _has_more, last_issue_timestamp in self._fetch_issues_batched(
            project_key,
            project_id,
            jira_users,
            project_last_sync_time,
            resume_from_timestamp,
            # A retype's listing reaches every stored issue, those the date filters now leave out included: each holds
            # values and access read before it, and nothing else reads them again.
            **({"rebuild_unchanged": True, "stored_only": True} if retype_listing else {"is_new_project": is_new_project}),
        ):
            batch_number += 1
            batch_size = len(issues_batch)
            if is_new_project:
                tickets = [item[0] for item in issues_batch if isinstance(item[0], TicketRecord)]
                read.update(ticket.external_record_id for ticket in tickets)
                named.update(ticket.parent_external_record_id for ticket in tickets if ticket.parent_external_record_id)

            # Track last issue updated timestamp for resume capability
            if last_issue_timestamp:
                last_issue_updated_in_batch = last_issue_timestamp

            # Skip processing if no actual changes (all issues filtered out as unchanged)
            if not issues_batch:
                # Update checkpoint for skipped batch to advance timestamp and prevent re-fetch
                # Safe because these issues were already in DB (just unchanged)
                if last_issue_updated_in_batch:
                    current_time = get_epoch_timestamp_in_ms()
                    await self._update_project_sync_checkpoint(
                        project_key,
                        last_sync_time=current_time,
                        last_issue_updated=last_issue_updated_in_batch
                    )
                continue

            self.logger.debug(f"📦 Processing batch {batch_number} for project {project_key}: {batch_size} records")
            # An issue read again may have a new level, which Jira copies onto its sub-tasks and
            # which decides whether its stories stay filed under it. A new project's read reaches every
            # child itself. Only the issue that is not itself a sub-task names its children, and only one
            # that changed: a retype's listing also passes unchanged issues, whose children were settled
            # when they were last read, and may have read a child before its parent changed.
            parents = [] if is_new_project else [
                item[0].external_record_id for item in issues_batch
                if isinstance(item[0], TicketRecord) and (not retype_listing or item[2])
                and item[0].external_record_id not in self._subtask_ids
            ]
            self._subtask_ids.clear()

            # Process this batch
            await self._process_new_records(issues_batch, project_key, stats)
            total_issues_processed += batch_size
            if parents:
                # Before the cursor passes these parents, which would not bring them back.
                unsettled_parents = await self._settle_subtasks(
                    project_key, project_id, jira_users, stats, parents, unsettled_parents)
            # Likewise before the cursor passes the stories of an epic that could not be read, and the
            # issues whose comments, grants or files could not be written.
            unsettled_parents = await self._save_parents_to_retry(project_key, unsettled_parents)

            # Update checkpoint AFTER successful processing
            if last_issue_updated_in_batch:
                current_time = get_epoch_timestamp_in_ms()
                await self._update_project_sync_checkpoint(
                    project_key,
                    last_sync_time=current_time,
                    last_issue_updated=last_issue_updated_in_batch
                )

        if is_new_project and not self._issue_search_cut_short:
            self._read_in_full[project_id] = frozenset(read | self._issues_to_retry | self._issues_failed_to_build)
            await self._put_stubs_for_parents_left_out(named - self._read_in_full[project_id])

        # Final checkpoint update if we processed any issues (ensures last_sync_time stays close to last_issue_updated)
        if last_issue_updated_in_batch:
            current_time = get_epoch_timestamp_in_ms()
            await self._update_project_sync_checkpoint(
                project_key,
                last_sync_time=current_time,
                last_issue_updated=last_issue_updated_in_batch
            )


        if reread:
            self.logger.info(
                f"🔐 Issue security of project {project_key} changed: re-reading "
                + {"levels": f"the stored issues in levels {changed_levels}",
                   "leveled": "every stored issue that has a level",
                   "project": "every stored issue"}[reread]
            )
            try:
                await self._reread_leveled_issues(
                    project_key, project_id, jira_users, stats, changed_levels, every_issue=reread == "project"
                )
            except JiraReadError as e:
                if e.status != HttpStatusCode.BAD_REQUEST.value or reread != "levels":
                    raise
                # The account cannot name some level in JQL; every leveled issue covers it.
                await self._reread_leveled_issues(project_key, project_id, jira_users, stats, None)
        if browse_to_save != stored_browse and not self._issue_build_failures:
            await self._update_project_sync_checkpoint(project_key, browse_holders=browse_to_save)
        levels_to_save = levels_after_walk(levels_to_save, self._issue_build_failures)
        if is_new_project or levels_to_save != stored_levels:
            await self._record_security_levels(
                project_key, levels_to_save, force=security.defer_checkpoint
            )
        people_reread = await self._reread_for_newly_listed(
            project_key, project_id, jira_users, stats, security, project_sync_data,
            covered=is_new_project or reread == "project",
        )
        placement_reread = False
        if (project_sync_data or {}).get("issue_placement") != ISSUE_PLACEMENT:
            failures_before = self._issue_build_failures
            if not is_new_project and reread != "project":
                self.logger.info(
                    f"Re-reading every stored issue of {project_key} once, to file each story and sub-task "
                    "under its parent where everyone who can read it can read the parent"
                )
                await self._reread_leveled_issues(project_key, project_id, jira_users, stats, None, every_issue=True)
                placement_reread = True
            if self._issue_build_failures == failures_before:
                await self._update_project_sync_checkpoint(project_key, issue_placement=ISSUE_PLACEMENT)
            else:
                # An issue the pass skipped may still be filed the old way; the next sync re-reads.
                self.logger.warning(
                    f"Some issues of {project_key} could not be read again; re-reading them next sync"
                )

        every_issue = is_new_project or reread in ("leveled", "project") or placement_reread
        reread_levels = set(changed_levels or []) if reread == "levels" else set()
        if readable and not security.defer_checkpoint:  # otherwise nothing was settled: the saved groups stay
            await self._save_field_groups(project_key, field_levels, stored_field_groups,
                                          every_issue=every_issue, reread_levels=reread_levels)
        if pickers_known:
            await self._save_picker_groups(project_key, stored_pickers, every_issue=every_issue, reread_levels=reread_levels)
        saved_retry = await self._save_issues_to_retry(project_key, saved_retry)
        reread_met = bool(reread_token) and (project_sync_data or {}).get("attributes_reread") == reread_token
        if listed_whole and reread_token and not self._issue_search_cut_short:
            # Only after the retry list is saved: an issue the listing could not write in full is read again from it.
            await self._update_project_sync_checkpoint(project_key, attributes_reread=reread_token)
            reread_met = True
            log_event(self.logger, "jira.custom_fields.reread_done", connector_id=self.connector_id,
                      project_key=project_key)
        if self.data_entities_processor.full_sync_running(self.connector_id) is True:
            if self._issue_search_cut_short:
                # The issues Jira did not list are unknown, so the whole project stays as stored;
                # those that failed to build are closed first.
                await self._keep_stored_records(
                    project_id, close=self._issues_failed_to_build, close_files=self._attachments_failed_to_build,
                )
            elif self._issues_to_retry:
                # Scanned rather than looked up where the write failed: that lookup is often what failed.
                await self._keep_stored_records(
                    project_id, self._issues_to_retry, close=self._issues_failed_to_build,
                    close_files=self._attachments_failed_to_build,
                )
        if self._parents_to_retry:
            # Their children kept where they were filed; the next sync reads them first.
            self.logger.warning(
                f"Could not read {len(self._parents_to_retry)} parent issue(s) of {project_key}; "
                "their stories are placed again next sync"
            )
            unsettled_parents = await self._save_parents_to_retry(project_key, unsettled_parents)

        if total_issues_processed == 0:
            self.logger.debug(f"ℹ️ No new/updated issues for project {project_key}")
        else:
            self.logger.info(f"✅ Synced {total_issues_processed} records for project {project_key}")

        return {
            "total_synced": total_issues_processed,
            "new_count": stats["new_count"],
            "updated_count": stats["updated_count"],
            "is_new_project": is_new_project,
            "listed_whole": listed_whole and not self._issue_search_cut_short,
            # Every issue written since the retype: listed whole in this run or an earlier one, nothing left to retry.
            "reread_covered": reread_met and not saved_retry,
            # Any second pass rewrote leveled issues, so their stubs are re-secured too.
            "leveled_reread": reread is not None or placement_reread or people_reread,
        }

    def _issue_scope_conditions(
        self, project_key: str, *, modified_after: int | None = None
    ) -> list[str]:
        """JQL conditions for the issues of a project the sync filters admit.

        ``modified_after`` replaces the modified filter's lower bound (the incremental
        cursor is always at or after it); without it the filter's own bound is used.
        """
        conditions = [f'project = "{project_key}"']

        modified_filter = self.sync_filters.get(SyncFilterKey.MODIFIED) if self.sync_filters else None
        filter_after, modified_before = modified_filter.get_value(default=(None, None)) if modified_filter else (None, None)
        created_filter = self.sync_filters.get(SyncFilterKey.CREATED) if self.sync_filters else None
        created_after, created_before = created_filter.get_value(default=(None, None)) if created_filter else (None, None)

        lower = modified_after if modified_after is not None else filter_after
        if lower:
            # Always use > to avoid reprocessing the last issue (works for both resume and incremental)
            conditions.append(f'updated > "{self._jql_datetime(lower)}"')
        if modified_before:
            conditions.append(f'updated <= "{self._jql_datetime(modified_before, upper_bound=True)}"')
        if created_after:
            conditions.append(f'created >= "{self._jql_datetime(created_after)}"')
        if created_before:
            conditions.append(f'created <= "{self._jql_datetime(created_before, upper_bound=True)}"')
        return conditions

    def _date_filters_admit(self, created_at: int | None, updated_at: int | None) -> bool:
        """Whether the sync's date filters let in an issue with these dates (``_issue_scope_conditions`` asks Jira)."""
        for key, at in ((SyncFilterKey.CREATED, created_at), (SyncFilterKey.MODIFIED, updated_at)):
            date_filter = self.sync_filters.get(key) if self.sync_filters else None
            after, before = date_filter.get_value(default=(None, None)) if date_filter else (None, None)
            if (after and (at or 0) < after) or (before and (at or 0) > before):
                return False
        return True

    async def _retry_in_next_sync(self, project_key: str, issue_id: str) -> None:
        """Add an issue written outside a sync to the project's retry list (``_save_issues_to_retry``): the next sync reads it first."""
        await self._update_project_sync_checkpoint(project_key, add_retry=issue_id)

    async def _save_issues_to_retry(self, project_key: str, saved: list[str]) -> list[str]:
        """Save the issues this sync could not finish (``_issues_to_retry``) in the project checkpoint, in place of
        ``saved``, the list it holds; the next sync reads them first. Returns what it holds now."""
        now = sorted(self._issues_to_retry)
        if now != sorted(saved) or self._retry_read:
            await self._update_project_sync_checkpoint(project_key, issues_to_retry=json.dumps(now), ack_retry=self._retry_read)
            self._retry_read = {}
        return now

    async def _save_parents_to_retry(self, project_key: str, unsettled: list[str]) -> list[str]:
        """Add the epics whose level could not be read to the parents saved in the checkpoint."""
        new = [parent_id for parent_id in sorted(self._parents_to_retry) if parent_id not in unsettled]
        if not new:
            return unsettled
        unsettled = [*unsettled, *new]
        await self._update_project_sync_checkpoint(project_key, subtask_parents=json.dumps(unsettled))
        return unsettled

    async def _settle_subtasks(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        parent_ids: list[str], unsettled: list[str],
    ) -> list[str]:
        """Read the children of ``parent_ids`` again and return the parents still unsettled.

        The parents are saved in the project checkpoint first, beside those an earlier
        read left unsettled, so a failed search or a skipped child is retried next sync.
        The saved list holds one batch and its failures, never a whole sync.
        """
        pending = list(dict.fromkeys([*unsettled, *parent_ids]))
        await self._update_project_sync_checkpoint(project_key, subtask_parents=json.dumps(pending))
        failures_before = self._issue_build_failures
        await self._reread_subtasks(project_key, project_id, users, stats, parent_ids)
        if self._issue_build_failures != failures_before:
            self.logger.warning(
                f"Some child issues of {project_key} could not be read again; re-reading them next sync"
            )
            return pending
        await self._update_project_sync_checkpoint(project_key, subtask_parents=json.dumps(unsettled))
        return unsettled

    async def _reread_subtasks(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        parent_ids: list[str],
    ) -> None:
        """Rebuild the stored children (stories, sub-tasks) of issues this sync wrote again.

        Jira copies a parent's security level onto its sub-tasks without moving their
        ``updated``, so an incremental read never sees a sub-task's level change with its
        parent's. Left alone, a sub-task would stay closed after its parent opened, and
        open after its parent closed. A story is filed under its epic only while the epic
        is read by everyone who reads the story, so an epic's new level moves its stories.
        """
        ids = list(dict.fromkeys(i for i in parent_ids if i and str(i).isdigit()))
        for start in range(0, len(ids), SUBTASK_REREAD_CHUNK):
            async for batch, _more, _ts in self._fetch_issues_batched(
                project_key, project_id, users, None, None, is_new_project=True,
                stored_only=True, parent_ids=ids[start:start + SUBTASK_REREAD_CHUNK],
            ):
                if batch:
                    await self._process_new_records(batch, project_key, stats)

    async def _reread_leveled_issues(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        level_ids: list[str] | None, *, every_issue: bool = False,
    ) -> None:
        """Rebuild the stored issues in ``level_ids``; when it is None, every stored issue
        with a level, or every stored issue with ``every_issue``. The children of one that
        was not stored before are filed under it."""
        async for batch, _more, _ts in self._fetch_issues_batched(
            project_key, project_id, users, None, None, is_new_project=True,
            level_ids=level_ids, leveled_only=level_ids is None and not every_issue, stored_only=True,
        ):
            if batch:
                await self._process_new_records(batch, project_key, stats)
                if arrived := [r.external_record_id for r, _, changed in batch
                               if changed and r.version == 0 and isinstance(r, TicketRecord)]:
                    await self._reread_subtasks(project_key, project_id, users, stats, arrived)

    async def _note_newly_listed(self, jira_users: list[AppUser]) -> list[str]:
        """``_note_people_to_reread`` for the listed accounts no stored link names yet, and for the linked accounts with a
        hidden email the directory now holds that it did not before (``_listed_without_email``: an issue written while
        product access was unknown, or before they were listed, left out their grants)."""
        linked_before = {u.source_user_id for u in self._stored_app_users}
        newly = {u.source_user_id for u in jira_users if u.source_user_id} - linked_before
        try:
            held = set(json.loads(
                ((await self.issues_sync_point.read_sync_point(ADMITTED_WITHOUT_EMAIL_KEY)) or {}).get("accounts") or "[]"))
        except (TypeError, ValueError):
            held = set()
        # Product access unknown: the directory holds none of them and issues written now leave their grants out, so
        # none is held and the next sync that knows reads them all again.
        admitted = {u.source_user_id for u in self._listed_without_email()}
        newly |= admitted - held
        pending = await self._note_people_to_reread(newly)
        if admitted != held:
            # After the accounts to re-read are saved: a sync that fails in between re-reads them, never forgets them.
            await self.issues_sync_point.update_sync_point(ADMITTED_WITHOUT_EMAIL_KEY, {"accounts": json.dumps(sorted(admitted))})
        return pending

    async def _note_people_to_reread(self, newly_listed: set[str]) -> list[str]:
        """The accounts whose issues need reading again: these, and those an earlier sync saved but did not
        hand to every project. Saved before the accounts are linked: once linked they are no longer new, so a
        sync that failed before the project passes would otherwise forget them."""
        try:
            point = (await self.issues_sync_point.read_sync_point(PEOPLE_REREAD_KEY)) or {}
            saved = set(json.loads(point.get("accounts") or "[]"))
            # A queue saved before generations were kept is owed to every project.
            generation = int(point.get("generation") or (1 if saved else 0))
            base = int(point.get("base") or 0)
        except (TypeError, ValueError):
            saved, generation, base = set(), 0, 0
        pending = sorted(saved | newly_listed)
        if newly_listed:
            # Each admission is new work, for an account still queued too: it may have lost its grants since.
            generation += 1
            await self.issues_sync_point.update_sync_point(
                PEOPLE_REREAD_KEY, {"accounts": json.dumps(pending), "generation": generation, "base": base})
        self._people_generation, self._people_base = generation, base
        return pending

    async def _people_to_reread_handed_on(self, sync_stats: dict[str, Any], *, swept: bool) -> None:
        """Clear the saved accounts once every project holds them in its own checkpoint, or did not need them: no
        project failed its issue pass, none was left out of it because it could not be built or its selected key
        could not be looked up, and the placeholder sweep that re-secures the re-read projects' stubs ran. Each project
        whose pass went through saves the generation it covered only then: one whose stubs the sweep could not
        re-secure is owed the pass and the sweep again."""
        if not swept:
            return
        failed = set(sync_stats.get("failed_project_keys") or [])
        for key in self._people_read_due:
            if key not in failed:  # a step after its pass failed: it was not reported re-read, so its stubs may be stale
                await self._update_project_sync_checkpoint(key, people_read=self._people_generation)
        if (self._newly_listed_account_ids and not sync_stats.get("failed_project_keys") and not self._people_unfinished
                and not self._skipped_project_keys and not self._unresolved_selected_keys):
            await self.issues_sync_point.update_sync_point(
                PEOPLE_REREAD_KEY, {"accounts": "[]", "generation": self._people_generation, "base": self._people_generation})

    async def _reread_for_newly_listed(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        security: IssueSecurityContext, checkpoint: dict[str, Any] | None, *, covered: bool,
    ) -> bool:
        """An issue's own grants name only listed accounts, and a withdrawn account loses them, so an
        account listed again (or for the first time) gets them back only when its issues are read again.
        The accounts are saved before the pass and cleared after it, so a pass that fails is repeated. A project is
        owed the pass while the generation it covered is below the connector's. When it covered the generation the
        queue was last emptied at, the queue names every account it missed and only their issues are read; one that
        missed an emptied queue (it was missing from the project list) has every stored issue read again.
        True when the pass ran, so the project's stubs are re-secured by the placeholder sweep."""
        try:
            own = set(json.loads((checkpoint or {}).get("people_reread") or "[]"))
        except (TypeError, ValueError):
            own = set()
        people_read = (checkpoint or {}).get("people_read")
        people_read = int(people_read) if str(people_read).isdigit() else 0
        pending = own | set(self._newly_listed_account_ids) if people_read < self._people_generation else own
        names_people = security.browse_holders is None or security.browse_holders or security.members_by_level
        if covered or not security.enforce or not names_people or not (pending or people_read < self._people_generation):
            if own:
                await self._update_project_sync_checkpoint(project_key, people_reread="[]")
            if not self._issue_build_failures and people_read != self._people_generation:
                self._people_read_due.append(project_key)
            self._people_unfinished |= bool(self._issue_build_failures) and people_read < self._people_generation
            return False
        if pending:
            await self._update_project_sync_checkpoint(project_key, people_reread=json.dumps(sorted(pending)))
        if security.browse_holders is None:
            self._people_unfinished = True
            return False  # holders unknown: an issue read now keeps its stored grants; the next sync that reads them re-reads
        failures_before = self._issue_build_failures
        if people_read < self._people_base or not pending:
            await self._reread_leveled_issues(project_key, project_id, users, stats, None, every_issue=True)
        else:
            await self._reread_issues_naming(project_key, project_id, users, stats, sorted(pending), security)
        if self._issue_build_failures == failures_before:
            await self._update_project_sync_checkpoint(project_key, people_reread="[]")
            self._people_read_due.append(project_key)
        else:
            self._people_unfinished = True
        return True

    async def _reread_issues_naming(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        account_ids: list[str], security: IssueSecurityContext,
    ) -> None:
        """Rebuild the stored issues that name these accounts where an issue's own grants come from: reporter,
        assignee, or a level that names them (JQL fields reference: Reporter and Assignee "You can search by the
        user's full name, ID, or email address"; Level "by work-level security name or work item level security
        ID", https://support.atlassian.com/jira-software-cloud/docs/jql-fields/). Searching a user-picker field by
        account id is not documented, an id that cannot be quoted safely is not searched, and a refused query (400)
        names nothing: then every stored issue of the project is read again instead."""
        ids = [a for a in account_ids if JIRA_ACCOUNT_ID.fullmatch(a)]
        user_fields = custom_field_ids_from_members(
            {**security.members_by_level, "browse": security.browse_holders or []}, kinds=(HOLDER_USER_FIELD,))
        if user_fields or len(ids) < len(account_ids):
            self.logger.info(
                "Reading every stored issue of %s again for newly listed accounts: %s", project_key,
                "a user field names people" if user_fields else "an account id that JQL cannot carry",
            )
            await self._reread_leveled_issues(project_key, project_id, users, stats, None, every_issue=True)
            return
        try:
            for start in range(0, len(ids), PEOPLE_REREAD_CHUNK):
                chunk = ids[start:start + PEOPLE_REREAD_CHUNK]
                quoted = ", ".join(f'"{a}"' for a in chunk)
                clauses = [f"{f} in ({quoted})" for f in ("reporter", "assignee")]
                levels = sorted(
                    lid for lid, holders in security.members_by_level.items() if str(lid).isdigit() and any(
                        isinstance(h, dict) and (h.get("parameter") in chunk or ((h.get("user") or {}).get("accountId") in chunk))
                        for h in holders
                    )
                )
                if levels:
                    clauses.append(f"level in ({', '.join(levels)})")
                async for batch, _more, _ts in self._fetch_issues_batched(
                    project_key, project_id, users, None, None, is_new_project=True, stored_only=True,
                    naming=" OR ".join(clauses),
                ):
                    if batch:
                        await self._process_new_records(batch, project_key, stats)
        except JiraReadError as e:
            if e.status != HttpStatusCode.BAD_REQUEST.value:
                raise
            self.logger.warning("Jira refused the search naming newly listed accounts in %s; reading every stored issue", project_key)
            await self._reread_leveled_issues(project_key, project_id, users, stats, None, every_issue=True)

    async def _fetch_issues_batched(
        self,
        project_key: str,
        project_id: str,
        users: list[AppUser],
        last_sync_time: Optional[int] = None,
        resume_from_timestamp: Optional[int] = None,
        is_new_project: bool = False,
        level_ids: list[str] | None = None,
        *,
        leveled_only: bool = False,
        stored_only: bool = False,
        parent_ids: list[str] | None = None,
        issue_ids: list[str] | None = None,
        naming: str | None = None,
        rebuild_unchanged: bool = False,
    ) -> AsyncGenerator[tuple[list[tuple[Record, list[Permission], bool]], bool, Optional[int]], None]:
        """
        Fetch issues for a project in batches, yielding processed records.
        Uses timestamp-based pagination for reliable resume capability.

        ``stored_only`` rebuilds the issues already stored as real records, with no date
        filter: the security pass must reach every stored issue, and the filters still
        decide what else is synced: another issue, such as one this account was let into,
        comes in only if they let it in (stubs are re-secured by the placeholder sweep).

        Yields:
            Tuple of (records_batch, has_more, last_issue_updated)
            - records_batch: List of (Record, permissions, content_changed) tuples for this batch
            - has_more: True if there are more batches, False if this is the last batch
            - last_issue_updated: Updated timestamp of last issue in this batch (for resume)
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        # Determine the lower `updated` bound from the checkpoint and/or the modified filter.
        # resume_from_timestamp can be from last_issue_updated (resume) or last_sync_time (incremental)
        modified_filter = self.sync_filters.get(SyncFilterKey.MODIFIED) if self.sync_filters else None
        modified_after = modified_filter.get_value(default=(None, None))[0] if modified_filter else None
        if resume_from_timestamp:
            # Use checkpoint timestamp (works for both resume and incremental sync), reading a
            # little before it for issues the search index returned late (INCREMENTAL_OVERLAP_MS).
            modified_after = max(resume_from_timestamp - INCREMENTAL_OVERLAP_MS, 1)
            self.logger.debug(f"🔄 Starting from timestamp: {resume_from_timestamp}")
        elif modified_after:
            if last_sync_time:
                modified_after = max(modified_after, last_sync_time)
        elif last_sync_time:
            modified_after = last_sync_time

        if stored_only or issue_ids:
            # The security pass must reach every stored issue, and a retry the issues it names (a reindex may have written
            # one the date window no longer returns), whatever the date filters.
            jql_conditions = [f'project = "{project_key}"']
        else:
            jql_conditions = self._issue_scope_conditions(project_key, modified_after=modified_after)
        if leveled_only:
            jql_conditions.append("level is not EMPTY")
        elif level_ids:
            # Only the issues in these security levels (ids are numeric, from the scheme).
            jql_conditions.append(f'level in ({", ".join(str(int(i)) for i in level_ids)})')
        if parent_ids:
            # Only the children of these issues (ids are numeric).
            jql_conditions.append(f'parent in ({", ".join(str(int(i)) for i in parent_ids)})')
        if issue_ids:
            # Only these issues (ids are numeric).
            jql_conditions.append(f'id in ({", ".join(str(int(i)) for i in issue_ids)})')
        if naming:
            jql_conditions.append(f"({naming})")

        # Build final JQL (ORDER BY required for consistent pagination)
        # Add id ASC as secondary sort for stable ordering when timestamps are equal
        jql = " AND ".join(jql_conditions) + " ORDER BY updated ASC, id ASC"
        self.logger.debug("JQL query for %s: %d characters", project_key, len(jql))

        page_count = 0
        next_page_token = None
        seen_page_tokens: set[str] = set()
        page_size = ISSUE_PAGE_SIZE
        # Track last issue updated timestamp for resume (starts with resume_from_timestamp if resuming)
        last_issue_updated = resume_from_timestamp

        while True:
            page_count += 1

            try:
                try:
                    response = await self._search_issues_with_retry(
                        project_key=project_key,
                        jql=jql,
                        next_page_token=next_page_token,
                        max_results=page_size,
                        fields=self._issue_search_fields(project_id),
                        expand=ISSUE_SEARCH_EXPAND,
                    )
                except (httpx.ReadTimeout, httpx.PoolTimeout, httpx.ReadError, httpx.RemoteProtocolError) as e:
                    # A page of large issues (long descriptions, comments, changelog) can take
                    # longer than the client waits. The same page would time out on every sync,
                    # so ask for it in smaller pieces for the rest of this project.
                    if page_size <= MIN_ISSUE_PAGE_SIZE:
                        raise
                    page_size = max(page_size // 2, MIN_ISSUE_PAGE_SIZE)
                    page_count -= 1
                    self.logger.warning(
                        f"⚠️ Issue page for {project_key} did not arrive ({type(e).__name__}); "
                        f"retrying with {page_size} issues per page"
                    )
                    continue

                if response.status != HttpStatusCode.OK.value:
                    raise JiraReadError(response.status, f"Failed to fetch issues: HTTP {response.status}")

                issues_batch_response = self._safe_json_parse(response, f"issues fetch for {project_key}")
                if issues_batch_response is None:
                    raise Exception(f"Failed to parse issues response for project {project_key}")

            except Exception as e:
                self.logger.debug(f"❌ Failed to fetch issues for project {project_key}: {e}")
                raise

            if isinstance(issues_batch_response.get("warnings"), list) and issues_batch_response["warnings"]:
                # SearchAndReconcileResults.warnings: "Warnings generated during the search, e.g. when a JQL clause
                # exceeded its argument limit or when the result set was truncated due to an ingestion limit." The
                # answer may be partial, so the pass counts as unfinished and is repeated.
                # (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/)
                self.logger.warning("Jira warned about the search for %s: %s", project_key, issues_batch_response["warnings"])
                self._issue_build_failures += 1
                self._issue_search_cut_short = True

            batch_issues = issues_batch_response.get("issues", [])
            new_page_token = issues_batch_response.get("nextPageToken")

            if not batch_issues:
                # An empty page that is not the last (isLast false, a new nextPageToken) can precede one with issues.
                if issues_batch_response.get("isLast") is not True and isinstance(new_page_token, str) and new_page_token:
                    if new_page_token not in seen_page_tokens:
                        seen_page_tokens.add(new_page_token)
                        next_page_token = new_page_token
                        continue
                    self.logger.warning("Jira repeated a page token for %s; the issue pass is repeated next sync", project_key)
                    self._issue_build_failures += 1
                    self._issue_search_cut_short = True
                elif issues_batch_response.get("isLast") is False:
                    self.logger.warning("Jira said %s has more issues but gave no page token; the pass is repeated next sync", project_key)
                    self._issue_build_failures += 1
                    self._issue_search_cut_short = True
                # No more issues - yield empty to signal completion
                yield [], False, last_issue_updated
                break

            # Get updated timestamp of last issue in this batch (for resume capability)
            if batch_issues:
                last_issue = batch_issues[-1]
                fields = last_issue.get("fields", {})
                updated_str = fields.get("updated")
                if updated_str:
                    last_issue_updated = self._parse_jira_timestamp(updated_str)

            # Build records for this batch
            records_batch, delete_ids = await self._build_issue_records(
                batch_issues, project_id, users,
                is_new_project=is_new_project,
                stored_only=stored_only or bool(issue_ids),  # searched without the date filters as well
                rebuild_unchanged=rebuild_unchanged,
            )

            # Hard-delete source-removed attachments (with Qdrant vector cleanup).
            # Attachment-only delete is safe: FILE records have no outgoing
            # PARENT_CHILD or ATTACHMENT edges, so only the files themselves are deleted.
            if delete_ids:
                result = await self.data_entities_processor.on_records_deleted_cascade(
                    delete_ids, self.connector_id, cascade_children=False, include_trashed_roots=True,
                )
                if not isinstance(result, dict) or not result.get("success", True) or result.get("failed_count"):
                    # A stale restricted comment left behind would still be read by its old audience: this batch is not
                    # written, so the project fails and its issues are read (and these records deleted) again.
                    raise RuntimeError(
                        f"{len(delete_ids)} record(s) the issues of {project_key} no longer hold could not be deleted: {result}"
                    )

            self.logger.debug(f"📦 Fetched batch {page_count}: {len(batch_issues)} issues -> {len(records_batch)} records (last updated: {last_issue_updated})")

            # Determine if there are more pages
            is_last = issues_batch_response.get("isLast") is True
            token_ok = isinstance(new_page_token, str) and bool(new_page_token)
            has_more = not is_last and token_ok and new_page_token not in seen_page_tokens
            if not has_more and not is_last and (
                    issues_batch_response.get("isLast") is False or (token_ok and new_page_token in seen_page_tokens)
                    or (not token_ok and new_page_token not in (None, ""))):
                # Jira said there is more (or repeated a token): stopping here leaves later issues with their old access.
                self.logger.warning("Jira gave no new page token for %s past a page that is not the last; the pass is "
                                    "repeated next sync", project_key)
                self._issue_build_failures += 1
                self._issue_search_cut_short = True
            if has_more:
                seen_page_tokens.add(new_page_token)

            # Yield this batch with resume info
            # But we store last_issue_updated timestamp for resume on next sync
            yield records_batch, has_more, last_issue_updated

            if not has_more:
                break

            # Use token for next page (valid during this sync session)
            next_page_token = new_page_token

    async def _load_attribute_fields(self) -> None:
        """Read the site's custom fields and register them in the attribute catalog: one call and one store write
        per sync. Once records store attribute values (``entities.writes_values``), every issue search
        also asks for the first ``MAX_FETCHED_ATTRIBUTES`` of them; until then it asks for none, since each one is
        a field in every issue of every page and nothing would keep it. A failure leaves the sync without
        attributes for this run, never failed. It does not keep their stored visibility either: Jira may have restricted
        a field since, and that change moves no issue, so every stored field is restricted until a read finishes."""
        self._attribute_fields = {}
        self._attribute_read_gen = 0
        self._attribute_definitions = ()
        self._attribute_chunks_carried = frozenset()
        self._attribute_fields_read = False
        if self._attribute_scope_generation is None:
            # The run-start read failed; the lease is still this run's, so the pass can read it before it may restrict.
            await self._read_attribute_scope_generation()
        try:
            response = await self._call_with_retry(lambda ds: ds.get_fields(), ctx="reading the field list")
            if response.status != HttpStatusCode.OK.value:
                self.logger.warning("Jira custom fields not read (HTTP %s): issues sync without attributes", response.status)
                await self._restrict_unconfirmed_attribute_fields()
                return
            try:
                payload = read_definitions([response.json()])
            except NotAList as e:
                self.logger.warning("Jira custom fields not read (a %s, not a list): issues sync without attributes",
                                    e.type_name)
                await self._restrict_unconfirmed_attribute_fields()
                return
            except NotObjects as e:
                self.logger.warning("Jira custom fields not read (%d of %d items are not objects): issues sync "
                                    "without attributes", e.malformed, e.total)
                await self._restrict_unconfirmed_attribute_fields()
                return
            # The one field list read of the run also names the sprint and story point fields.
            self._note_work_field_ids(payload)
            found = await self._attribute_kit().register(
                self.config_service, self.data_entities_processor.org_id, payload,
                max_definitions=jira_attributes.MAX_CATALOG_ATTRIBUTES_PER_CONNECTOR,
                max_fetched=jira_attributes.MAX_FETCHED_ATTRIBUTES,
                floor=type_gen_floor(self.data_entities_processor.data_store_provider, self.connector_id, self.data_entities_processor.org_id),
                before_retype=self._owe_retyped_values if entities.writes_claims(self.connector_name) else None,
            )
        except Exception as exc:
            self.logger.warning("Jira custom fields not registered (%s): issues sync without attributes", type(exc).__name__)
            await self._restrict_unconfirmed_attribute_fields()
            return
        self._attribute_fields_settled = True
        definitions, left_out = found.definitions, found.left_out
        if left_out:
            self.logger.warning("Jira custom fields: %d registered, %d left out past the catalog's bound",
                                len(definitions), left_out)
        if not entities.writes_values(self.connector_name):
            self.logger.debug("Jira custom fields: %d registered; values are not asked for yet", len(definitions))
            return
        fetched = list(found.fetched.values())
        self._attribute_read_gen = found.read_gen
        self._attribute_fields = dict(found.fetched)
        self._attribute_definitions = found.definitions
        self._attribute_chunks_carried = found.carried
        self._attribute_fields_read = True
        self.logger.info("Jira custom fields: %d registered, %d asked for with every issue",
                         len(definitions), len(fetched))

    async def _owe_retyped_values(self, keys: frozenset[str]) -> None:
        """Before a save retypes custom fields: every project is listed whole again. Jira Cloud does not change an
        existing custom field's type, so a retype is a catalog renumbered after its history was lost, which takes
        every field; nor does the field list say which projects hold a field. Stored before the save, so a run cut off
        after it still owes the listing; a write that fails fails the save."""
        await self.issues_sync_point.update_sync_point(ATTRIBUTES_REREAD_SYNC_KEY, {"token": uuid4().hex})
        log_event(self.logger, "jira.custom_fields.reread_owed", connector_id=self.connector_id, keys=len(keys))

    async def _attributes_reread_token(self) -> str:
        """The token of the last retype that owes every project a whole listing; empty when none was owed."""
        return str((await self.issues_sync_point.read_sync_point(ATTRIBUTES_REREAD_SYNC_KEY) or {}).get("token") or "")

    async def _read_attribute_scope_generation(self) -> None:
        try:
            self._attribute_scope_generation = await self._attribute_kit().scope_generation(
                self.config_service, self.data_entities_processor.org_id)
        except Exception as e:
            # Not a reason to stop the sync: only an unfinished field list read needs it, and then restricts nothing.
            error_class.log_failure(self.logger, "jira.custom_fields.generation_unread", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)

    async def _restrict_unconfirmed_attribute_fields(self) -> None:
        """Every stored custom field restricted, after a run that did not confirm what Jira shows its readers now."""
        if self._attribute_scope_generation is None:
            # Restricting over whatever is stored now could close the scope a run that took over has just confirmed.
            log_event(self.logger, "jira.custom_fields.restrict_skipped", level=logging.WARNING,
                      connector_id=self.connector_id)
            self._attribute_fields_settled = True
            return
        try:
            await self._attribute_kit().restrict_stored(self.config_service, self.data_entities_processor.org_id,
                                                        only_over=self._attribute_scope_generation,
                                                        floor=type_gen_floor(self.data_entities_processor.data_store_provider, self.connector_id, self.data_entities_processor.org_id))
        except Exception as e:
            # Issues still sync; the next run restricts again or registers what Jira shows.
            error_class.log_failure(self.logger, "jira.custom_fields.restrict_failed", e, level=logging.WARNING,
                                    include_error_text=False, connector_id=self.connector_id)
        # Reached by a save that returned or failed, never by a cancel: that leaves it to run_sync's finally. A failed
        # one is not repeated in this run; the next run restricts again.
        self._attribute_fields_settled = True

    def _writes_claims(self) -> bool:
        return entities.writes_claims(self.connector_name) and self._attribute_fields_read

    def _claims_follow_upsert(self, issue_record: TicketRecord) -> bool:
        """Whether this issue's values reach its claims only after its upsert (so the upsert must not store this read's
        time as settled)."""
        return self._writes_claims() and issue_record.source_attributes is not None

    async def _write_values_chunk_one(self, records: list[Record]) -> None:
        """Values chunk 1 of the issues just upserted: the fields the issue search asked for, merged into each issue's claims
        after its upsert committed, stamped with the Jira ``updated`` they were read at. Each such issue was stored as
        changed and takes this read's time only after this write (`_process_new_records`). A failed write leaves it
        changed and on the retry list, so the next sync reads it again, and keeps chunk 1 out of ``indexed``."""
        if not self._writes_claims():
            return
        tickets = [r for r in records if isinstance(r, TicketRecord) and r.source_attributes is not None]
        if not tickets:
            return
        reads = [ChunkRead(r.id, r.source_attributes, int(r.updated_at or r.source_updated_at or 0),
                           self._attribute_read_gen) for r in tickets]
        written = await self._attribute_kit().write_first_chunk(
            self.data_entities_processor.data_store_provider, self._attribute_fields.values(), reads, self.logger,
        )
        if not written:
            self._claims_unwritten = True
            for r in tickets:
                self._settle_after_dependents.pop(r.external_record_id, None)
                self._issues_to_retry.add(r.external_record_id)
        elif later_chunks(self._attribute_definitions):
            self._values_pass_ids.extend(int(r.external_record_id) for r in tickets if r.external_record_id.isdigit())

    async def _record_attribute_coverage(self, projects: list, sync_stats: dict[str, Any]) -> bool:
        """Chunk 1's keys are indexed once one sync read every project's issues in full with the values asked for and wrote
        every one of their chunk-1 claims, or once every project has been listed whole since the last retype with nothing left
        to retry; until then they are building, as every key past chunk 1 is until its values pass finishes. Answers
        whether this sync itself read every project in full, which the values passes need."""
        if not self._writes_claims():
            return False
        project_ids = {str(group.external_group_id) for group, _ in projects}
        # A project listed whole for a retype was read in full too, unchanged issues included.
        full = {str(p) for p in (*(sync_stats.get("full_sync_project_ids") or ()),
                                 *(sync_stats.get("listed_whole_project_ids") or ()))}
        # A retype's listings may end in different runs: a project that met the retype's token in an earlier one and
        # has nothing left to retry holds every chunk-1 value too. The values passes read only this run's issues, so
        # they still need every project listed in this run.
        covered = full | {str(p) for p in sync_stats.get("reread_covered_project_ids") or ()}
        # A pass with issue build failures or a partial search returns normally, and a new project's still counts
        # as full: its project is incomplete, so its skipped issues' claims were never read.
        whole = bool(project_ids and not sync_stats.get("failed_project_keys")
                     and not sync_stats.get("incomplete_project_keys") and not self._claims_unwritten
                     and not self._skipped_project_keys)
        await self._attribute_kit().record_coverage(
            self.config_service, self.data_entities_processor.org_id,
            self._attribute_definitions, self._attribute_fields.values(), complete=whole and project_ids <= covered,
            log=self.logger, carried=self._attribute_chunks_carried,
        )
        return whole and project_ids <= full

    def _start_values_passes(self, *, complete: bool) -> None:
        """Read the later values chunks of the issues this sync wrote chunk 1 for, in a task beside the rest of the
        sync: their first values are already written, so nothing waits for these. The task is the sync's: a stop or a
        lost lease cancels the sync and ``_stop_values_passes`` cancels it with it."""
        ids, self._values_pass_ids = self._values_pass_ids, array("q")
        if not ids or not self._writes_claims() or not later_chunks(self._attribute_definitions):
            return
        self._values_passes = spawn_in_request(run_values_passes(
            self.data_entities_processor.data_store_provider, self.config_service,
            self.data_entities_processor.org_id, self.connector_id, self._attribute_definitions,
            lambda chunk, defs, budget: self._values_page_fetcher(ids, defs, budget),
            complete=complete, log=self.logger, site=getattr(self, "site_url", None) or None,
        ), name="jira-values-passes")

    async def _join_values_passes(self) -> None:
        task, self._values_passes = self._values_passes, None
        if task is not None:
            # The passes log and swallow their own failures; anything else is a bug that must not fail the sync.
            with contextlib.suppress(Exception):
                await task

    async def _stop_values_passes(self) -> None:
        task, self._values_passes = self._values_passes, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _values_page_fetcher(
        self, ids: array, definitions: Sequence["AttributeDefinition"], budget: PassBudget,
    ) -> FetchPage:
        """One page of a values pass: up to ``VALUES_PASS_PAGE_SIZE`` of ``ids``, asked for only ``definitions``' fields
        and ``updated``, the version the values were read at (as chunk 1's). The cursor is the next place in ``ids``.

        The page is read with bulkfetch, not search: its answer accounts for every id asked. An issue is in ``issues``;
        one Jira could not return ("a retriable error or payload constraint") is in ``issueErrors``; one that "isn't
        found or that the user doesn't have permission to view" is in neither, its documented sign of being gone. So
        the page is done only when no id is left in ``issueErrors``. An id still there after ``VALUES_PASS_REASKS``
        (or when the quota ran low or the budget ran out first), and an issue stored here that Jira answers without
        ``updated`` (its values could not be stamped), are left unread: the page's other reads are still written and
        ``PassBudget.leave_unread`` keeps the chunk unfinished. So is an issue whose ``updated`` is newer than the
        version the sync stored: the sync has not read its access at that version. Each page is one HTTP call, never
        retried, so the budget counts every call made. Records are found and written through the data store.
        https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/#api-rest-api-3-issue-bulkfetch-post
        """
        by_field = {source_field_id(d): d for d in definitions}
        fields = [*by_field, "updated"]

        async def ask(asked: list[str]) -> tuple[dict[str, dict[str, Any]], set[str]]:
            budget.before_call(1 + len(asked))
            budget.attempt()
            response = await self._call_with_retry(
                lambda ds: ds.bulk_fetch_issues(issueIdsOrKeys=asked, fields=fields),
                ctx="reading a values pass page", max_attempts=1, retry_throttled=False,
            )
            if response.status in THROTTLED_STATUSES:
                budget.charge(1)
                raise PassStopped(throttle_reason(getattr(response, "headers", None)))
            if response.status != HttpStatusCode.OK.value:
                budget.charge(1)
                raise JiraReadError(response.status, f"values pass page: HTTP {response.status}")
            body = self._safe_json_parse(response, "values pass page")
            issues = body.get("issues") if isinstance(body, dict) else None
            errors = body.get("issueErrors", []) if isinstance(body, dict) else None
            if not isinstance(issues, list) or not isinstance(errors, list):
                budget.charge(1)
                raise ValuesPageUnreadable("values pass page: no issue list")
            budget.charge(1 + len(issues))
            if quota_running_low(getattr(response, "headers", None)):
                budget.stop("quota_low")
            wanted = set(asked)
            read = {str(i["id"]): i.get("fields") or {} for i in issues
                    if isinstance(i, dict) and str(i.get("id")) in wanted}
            unanswered = {str(e.get("id")) for e in errors if isinstance(e, dict)} & wanted
            if any(not isinstance(e, dict) or str(e.get("id")) not in wanted for e in errors):
                raise ValuesPageUnreadable("values pass page: an issue error names no asked id")
            return read, unanswered

        async def fetch(cursor: str | None) -> tuple[list[ChunkRead], str | None]:
            start = int(cursor or 0)
            page = ids[start:start + VALUES_PASS_PAGE_SIZE]
            nxt = start + len(page)
            following = str(nxt) if nxt < len(ids) else None
            if not page:
                return [], None
            read, unanswered = await ask([str(i) for i in page])
            for _ in range(VALUES_PASS_REASKS):
                if not unanswered or budget.stopped:
                    break
                try:
                    again, unanswered = await ask(sorted(unanswered, key=int))
                except PassBudgetSpent:
                    break
                except PassStopped as e:
                    # Raised before the stop reached the budget (a refused call): set it, so no page follows.
                    budget.stop(e.signal)
                    break
                except Exception as e:
                    # The first answer's reads are still written; the ids asked again stay unread.
                    error_class.log_failure(self.logger, "values_pass.reask_failed", e, level=logging.WARNING,
                                            include_error_text=False, connector_id=self.connector_id,
                                            issues=len(unanswered))
                    break
                read.update(again)
            stored = await self.data_entities_processor.get_records_by_external_ids(
                self.connector_id, list(read), RecordVisibility.LIVE)
            reads = []
            unread = len(unanswered)
            for external_id, issue_fields in read.items():
                record = stored.get(external_id)
                if record is None:
                    continue
                read_at = self._parse_jira_timestamp(issue_fields.get("updated"))
                held = getattr(record, "source_version", None) or getattr(record, "source_updated_at", None)
                if not read_at or (held and read_at > held):
                    # Changed since the sync read it: its grants may have changed too, so its newer values wait for
                    # the next sync to read the issue (and its access) first.
                    unread += 1
                    continue
                reads.append(ChunkRead(record.id, issue_attributes(issue_fields, by_field), read_at,
                                       self._attribute_read_gen))
            if unread:
                budget.leave_unread(unread)
            return reads, following

        return fetch

    def _attribute_kit(self) -> AttributeKit:
        return jira_attributes.attribute_kit_for(
            self.connector_id,
            self.connector_name.value if hasattr(self.connector_name, "value") else str(self.connector_name),
        )

    def _issue_search_fields(self, project_id: str) -> list[str]:
        """The fields an issue search asks for: the fixed ones, the sprint and story point fields, the ones issue
        security reads, and the catalog's."""
        return list(dict.fromkeys([
            *ISSUE_SEARCH_FIELDS, *self._work_custom_fields(), *self._issue_security_fields(project_id),
            *sorted(self._attribute_fields),
        ]))

    def _source_attributes(self, issue_data: dict[str, Any], existing: Record | None) -> dict[str, Any] | None:
        """The ticket's custom field values; empty clears what it holds. A sync that could not read the field list
        asked Jira for none of them, so it keeps what the ticket holds instead of clearing it."""
        if not self._attribute_fields_read:
            stored = getattr(existing, "source_attributes", None)
            return stored if isinstance(stored, dict) else None
        return dict(issue_data.get("source_attributes") or {})

    async def _discover_work_field_ids(self) -> None:
        """Find this site's sprint and story point fields: one GET /field per run, not per issue."""
        try:
            response = await self._call_with_retry(lambda ds: ds.get_fields(), ctx="reading the field list")
        except Exception as e:
            self.logger.warning("Could not read the Jira field list; sprints and story points use the last ids read: %s", e)
            return
        if response.status != HttpStatusCode.OK.value:
            self.logger.warning(
                "Could not read the Jira field list (HTTP %s); sprints and story points use the last ids read",
                response.status,
            )
            return
        fields_list = self._safe_json_parse(response, "GET /field")
        if isinstance(fields_list, list) and self._note_work_field_ids(fields_list):
            # A reindex reads the ids too and can rewrite points from them: the stored declaration must name the same fields.
            await self.publish_declaration()

    def connector_declaration(self) -> ConnectorDeclaration | None:
        return jira_declaration(self._work_field_ids)

    def _note_work_field_ids(self, fields_list: list[Any]) -> bool:
        """Keep the ids this field list names; False, keeping the last ids read, when it is malformed."""
        ids = work_field_ids(fields_list)
        if ids is None:
            self.logger.warning("Jira field list malformed; sprints and story points use the last ids read")
            return False
        self._work_field_ids = ids
        self.logger.debug(
            "Jira work fields: sprint %s, story points %s",
            list(self._work_field_ids.sprint) or "none", list(self._work_field_ids.story_points) or "none",
        )
        return True

    def _work_custom_fields(self) -> list[str]:
        return self._work_field_ids.custom_fields() if self._work_field_ids else []

    def _issue_security_fields(self, project_id: str) -> list[str]:
        """Custom fields named by level holders (reporter-like fields), which the grants read."""
        context = self._issue_security.get(project_id)
        return list(context.custom_field_ids) if context else []

    async def _process_new_records(
        self,
        records_with_permissions: list[tuple[Record, list[Permission], bool]],
        project_name: str,
        stats: dict[str, int]
    ) -> None:
        """
        Process records in batches, routing each to the processor method that matches what
        actually happened at source, so the indexer receives the right event type.

        - New / promoted-from-placeholder (version 0) → ``on_new_records`` → "newRecord".
        - Content changed at source (version > 0) → ``on_record_content_update`` →
          "updateRecord", which enables diff-based block reconciliation in the indexer.
        - Re-emitted only to rebuild edges (``content_changed=False``, which happens on a
          full sync where the unchanged-issue short-circuit is bypassed) → ``on_new_records``.
          Routing these to ``on_record_content_update`` would publish an "updateRecord" for
          every already-indexed issue — that method publishes unconditionally, whereas
          ``on_new_records`` skips records ``_process_record`` left COMPLETED. Their edges
          are still rebuilt either way, because both call ``_process_record``.
        """
        # Sort records: parentless issues (Initiative / Epic roots) before children
        sorted_records = sorted(
            records_with_permissions,
            key=lambda x: (x[0].parent_external_record_id is not None, x[0].parent_external_record_id or "")
        )
        # Files and comments are written after every issue, in batches of their own: they name their
        # issue's id, which writing the issue may change (to that of a stub another record left for it).
        # A file in a restricted comment is written after that comment.
        dependent = (FileRecord, CommentRecord)
        parents = {r.external_record_id: r for r, _, _ in sorted_records if not isinstance(r, FileRecord)}
        batch_size = BATCH_PROCESSING_SIZE
        batches: list[list[tuple[Record, list[Permission], bool]]] = []
        for kind in (lambda r: not isinstance(r, dependent), lambda r: isinstance(r, CommentRecord),
                     lambda r: isinstance(r, FileRecord)):
            group = [x for x in sorted_records if kind(x[0])]
            batches += [group[i:i + batch_size] for i in range(0, len(group), batch_size)]

        for batch_number, batch in enumerate(batches, 1):
            for record, _, _ in batch:
                if isinstance(record, dependent) and record.parent_external_record_id in parents:
                    record.parent_node_id = parents[record.parent_external_record_id].id

            # Single pass so the parent-before-child sort above survives into the batch
            # handed to on_new_records.
            to_upsert: list[tuple[Record, list[Permission]]] = []
            changed_records: list[tuple[Record, list[Permission], bool]] = []
            new_count = 0
            edge_rebuild_count = 0
            for record, record_permissions, content_changed in batch:
                keeps_grants = self._keeps_stored_grants(record)
                # Version 0 is also an issue unchanged since its first sync (content_changed False), which has
                # stored grants as much as any other: only a new issue or a promoted placeholder has none to keep.
                if record.version == 0 and (content_changed or not keeps_grants):
                    to_upsert.append((record, record_permissions))
                    new_count += 1
                elif content_changed or keeps_grants:
                    if keeps_grants:
                        self.kept_unread_access = True
                    # The second case is an issue whose grants are kept (holders unread): the
                    # content-update path leaves them alone, where a full sync's first write would replace them.
                    changed_records.append((record, record_permissions, content_changed))
                else:
                    to_upsert.append((record, record_permissions))
                    edge_rebuild_count += 1

            if to_upsert:
                await self.data_entities_processor.on_new_records(to_upsert)

            for record, record_permissions, content_changed in changed_records:
                # Grants only replace the stored ones when the record is flagged to rewrite
                # them (an issue under a security scheme); other records pass none. An unchanged issue is here
                # only to keep its grants, so it asks for no reindex.
                if getattr(record, "rewrite_permissions", False):
                    await self.data_entities_processor.on_record_content_update(
                        record, record_permissions, content_changed=content_changed)
                else:
                    await self.data_entities_processor.on_record_content_update(record, content_changed=content_changed)

            await self._write_values_chunk_one([r for r, _, _ in batch])

            stats["new_count"] += new_count
            stats["updated_count"] += len(changed_records)

            issues_count = sum(1 for r, _, _ in batch if isinstance(r, TicketRecord))
            files_count = sum(1 for r, _, _ in batch if isinstance(r, FileRecord))
            self.logger.debug(
                f"📦 Batch {batch_number}: {issues_count} issues, "
                f"{files_count} attachments ({new_count} new, "
                f"{len(changed_records)} updated, {edge_rebuild_count} edge-rebuild)"
            )

        # Every comment and file of these issues is written: each issue takes the time of its read now. A batch
        # that raised above leaves them stored as changed, so the next sync reads them again.
        for record, _, _ in sorted_records:
            settled = self._settle_after_dependents.pop(record.external_record_id, None) if isinstance(record, TicketRecord) else None
            if settled is not None:
                record.source_updated_at = settled
                await self.data_entities_processor.on_record_metadata_update(record)

    # ============================================================================
    # Issue Processing
    # ============================================================================

    def _related_records(
        self, issue: dict[str, Any], shown_comments: list[dict[str, Any]] | tuple[()] = (),
    ) -> list[RelatedExternalRecord]:
        """Issue links, then the addresses and issue keys in the summary, the
        description and the bodies of ``shown_comments``, which join the issue to those records in
        any connector. ``shown_comments`` is ``_comments_the_text_shows``'s answer and nothing else:
        a link edge is seen by everyone who can open the issue, so a restricted comment names no target."""
        fields = (issue or {}).get("fields") or {}
        return self._parse_issue_links(issue) + mentions_in(
            fields.get("summary"), fields.get("description"), *(c.get("body") for c in shown_comments))

    def _parse_issue_links(self, issue: dict[str, Any]) -> list[RelatedExternalRecord]:
        """
        Parse issue links from Jira API response and convert to RelatedExternalRecord objects.

        Only processes OUTWARD links to avoid creating duplicate edges.
        When Issue A has a link to Issue B:
        - Issue A has outwardIssue: B (we create A → B edge here)
        - Issue B has inwardIssue: A (we skip this to avoid duplicate)

        Relation types mapped:
        - "blocks" → BLOCKS
        - "duplicates" → DUPLICATES
        - "clones" → CLONES
        - "depends on" → DEPENDS_ON
        - "causes" → CAUSES
        - "relates to" → RELATED
        - Unknown types → RELATED (fallback)

        This ensures exactly one edge is created per link relationship.
        """
        related_records: list[RelatedExternalRecord] = []

        # Handle edge case where issue might be None or not a dict
        if not issue or not isinstance(issue, dict):
            return related_records

        fields = issue.get("fields", {})
        if not fields or not isinstance(fields, dict):
            return related_records

        issue_links = fields.get("issuelinks", [])

        # Handle edge case where issuelinks might not be a list
        if not issue_links or not isinstance(issue_links, list):
            return related_records

        for link in issue_links:
            # Skip if link is not a dict
            if not isinstance(link, dict):
                continue
            try:
                # Get link type information
                link_type = link.get("type", {})
                if not link_type:
                    continue

                # Only process outward links to create a single edge per relationship
                # Skip inward links to avoid creating duplicate edges
                if "outwardIssue" not in link:
                    continue

                linked_issue = link.get("outwardIssue")
                if not linked_issue:
                    continue

                linked_issue_id = linked_issue.get("id")
                if not linked_issue_id:
                    continue

                # Use outward description for relation type mapping
                raw_tag = link_type.get("outward", link_type.get("name", ""))

                # Map Jira link type description to standard RecordRelations enum
                mapped_relation_type = map_relationship_type(raw_tag)

                # Use mapped type if valid enum, otherwise use RELATED as fallback
                if isinstance(mapped_relation_type, RecordRelations):
                    relation_type = mapped_relation_type
                else:
                    # Fallback to RELATED for unmapped/custom link types
                    relation_type = RecordRelations.RELATED

                related_record = RelatedExternalRecord(
                    external_record_id=linked_issue_id,
                    record_type=RecordType.TICKET,
                    relation_type=relation_type,
                )
                related_records.append(related_record)

            except Exception as e:
                self.logger.warning(f"Failed to parse issue link: {e}")
                continue

        return related_records

    def _parent_outside_synced_projects(self, fields: dict[str, Any]) -> bool:
        """Whether the issue's parent is in another project that this sync does not cover."""
        if self._synced_project_keys is None:
            return False
        parent_key = str((fields.get("parent") or {}).get("key") or "")
        project_key = str((fields.get("project") or {}).get("key") or "")
        parent_project = parent_key.rsplit("-", 1)[0] if "-" in parent_key else ""
        return bool(parent_project) and parent_project != project_key and parent_project not in self._synced_project_keys

    def _remember_parent_levels(self, issues: list[dict[str, Any]]) -> None:
        """Note the level of each issue read that may parent another, for placing its children under it."""
        for issue in issues:
            fields = (issue or {}).get("fields") if isinstance(issue, dict) else None
            if not isinstance(fields, dict) or not issue.get("id") or not _may_parent_an_issue(fields):
                continue
            present, level_id = read_security_level(fields)
            project_id = self._issue_project_id(issue)
            # A level Jira sent without an id is not "no level"; nor is a missing field.
            usable = present and bool(project_id) and (fields.get("security") is None or level_id is not None)
            self._parent_levels[str(issue["id"])] = _ParentLevel(project_id, level_id) if usable else None
            self._parent_level_failures.discard(str(issue["id"]))

    async def _learn_parent_levels(
        self, issues: list[dict[str, Any]], *, refresh: bool = False, security: IssueSecurityContext | None = None,
    ) -> None:
        """Read the level of each story's or sub-task's parent this sync has not read yet.

        Jira's ``parent`` field does not carry it. Only a parent in the issue's own project
        can hold the issue, so others are not asked for. ``refresh`` asks again for parents
        already read: the reindex path runs between syncs. A sub-task's parent is read only
        where levels are enforced, the one place its placement weighs it; ``security`` is that
        project's context when this sync has not loaded it (a reindex). A parent Jira does not return is
        unknown; one whose read failed is noted in ``_parent_level_failures``.
        """
        wanted: dict[str, None] = {}
        for issue in issues:
            fields = (issue or {}).get("fields") if isinstance(issue, dict) else None
            if not isinstance(fields, dict):
                continue
            parent = fields.get("parent")
            if not isinstance(parent, dict):
                continue
            issue_type = _issue_type_of(fields)
            if issue_type.get("subtask") or issue_type.get("hierarchyLevel") == -1:
                context = security or self._issue_security.get(self._issue_project_id(issue))
                if context is None or not context.enforce:
                    continue
            parent_id = str(parent.get("id") or "")
            parent_key = str(parent.get("key") or "")
            project = fields.get("project")
            project_key = str(project.get("key") or "") if isinstance(project, dict) else ""
            if not parent_id or (parent_key and project_key and parent_key.rsplit("-", 1)[0] != project_key):
                continue
            if refresh or parent_id not in self._parent_levels:
                wanted[parent_id] = None
        if not wanted:
            return

        ids = list(wanted)
        chunks = [ids[i:i + PLACEHOLDER_SWEEP_BATCH] for i in range(0, len(ids), PLACEHOLDER_SWEEP_BATCH)]

        async def fetch_chunk(chunk: list[str]) -> tuple[list[str], list[dict[str, Any]] | None]:
            ctx = f"reading the level of {len(chunk)} parent issue(s)"
            try:
                response = await self._call_with_retry(
                    lambda ds: ds.bulk_fetch_issues(issueIdsOrKeys=chunk, fields=PARENT_LEVEL_FIELDS),
                    ctx=ctx,
                )
            except Exception as e:
                self.logger.warning(f"Failed {ctx}: {e}")
                return chunk, None
            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"Failed {ctx}: HTTP {response.status}")
                return chunk, None
            payload = self._safe_json_parse(response, "epic level bulk fetch")
            if not isinstance(payload, dict):
                return chunk, None
            return chunk, [issue for issue in payload.get("issues") or [] if isinstance(issue, dict)]

        for chunk, found in await self._map_bounded(chunks, fetch_chunk):
            if found is None:
                self._parent_level_failures.update(chunk)
                continue
            for parent_id in chunk:
                # Not returned: deleted, or hidden from the connector's account.
                self._parent_levels[parent_id] = None
                self._parent_level_failures.discard(parent_id)
            self._remember_parent_levels(found)

    def _files_under_parent(
        self, fields: dict[str, Any], parent_id: str, security: IssueSecurityContext | None,
    ) -> bool | None:
        """Whether a story (any issue but a sub-task) is filed under its parent issue.

        A record inherits the record it is filed under, so a story under its epic needs
        the epic's readers too. Jira does not copy an epic's level onto its stories, so
        that holds only when everyone who reads the story reads the epic: the epic is in
        the story's project and has no level, or the story has the same level as the epic
        and that level grants the same people on every issue (``level_reads_alike``).
        None when the parent could not be read this time.
        """
        if parent_id in self._parent_level_failures:
            return None
        parent = self._parent_levels.get(parent_id)
        if parent is None:
            return False
        project_id = self._issue_project_id({"fields": fields})
        if not project_id or parent.project_id != project_id:
            return False
        if security is not None and security.browse_holders is None:
            return None  # whether its reporter or assignee reads it alone is unknown: keep it where it was filed
        if security is not None and security.browse_holders:
            # Its reporter or assignee may read it without reading the epic.
            return False
        if parent.level_id is None:
            return True
        present, level_id = read_security_level(fields)
        return present and level_id == parent.level_id and security is not None and level_reads_alike(
            security, parent.level_id
        )

    def _subtask_files_under_parent(
        self, fields: dict[str, Any], parent_id: str, security: IssueSecurityContext | None,
    ) -> bool | None:
        """``_files_under_parent`` for a sub-task, which Jira gives its parent's level.

        A holder naming people on each issue (reporter, assignee, a user field), in the level or
        in the project's Browse holders, grants the sub-task's own people, who need not read the
        parent: such a sub-task hangs off its project. One read with no level, or whose level cannot
        be applied, stays under its parent. Otherwise it stays only under a parent read with the same
        level, one that grants the same people on every issue. None when that is not known this time.
        """
        if security is None or not security.enforce:
            return True
        if security.browse_holders is None:
            return None
        if security.browse_holders:
            return False
        present, level_id = read_security_level(fields)
        if not present or level_id is None or not security.members_readable:
            # No level read means a payload behind its parent's (Jira gives a sub-task the
            # parent's level), and an unreadable level closes it anywhere: under the parent
            # it is never read wider than Jira shows it.
            return True
        if not level_reads_alike(security, level_id):
            return False
        if parent_id in self._parent_level_failures:
            return None
        parent = self._parent_levels.get(parent_id)
        return parent is not None and parent.level_id == level_id and parent.project_id == self._issue_project_id(
            {"fields": fields}
        )

    def _extract_issue_data(
        self,
        issue: dict[str, Any],
        user_by_account_id: dict[str, AppUser],
        *,
        security: IssueSecurityContext | None = None,
    ) -> dict[str, Any]:
        """
        Extract and process issue data from raw Jira issue dictionary.

        ``security`` is the issue's project context; without it, the one this sync read.
        ``parent_unread`` names a parent whose level could not be read: the caller keeps
        the issue where it was filed when that was under this parent.
        """
        issue_id = issue.get("id")
        issue_key = issue.get("key")
        fields = issue.get("fields", {})
        issue_summary = fields.get("summary") or f"Issue {issue_key}"

        issue_type_obj = fields.get("issuetype", {})
        raw_issue_type = issue_type_obj.get("name") if issue_type_obj else None
        issue_type = self.value_mapper.map_type(raw_issue_type)

        parent_obj = fields.get("parent")
        parent_external_id = parent_obj.get("id") if parent_obj else None
        if str(parent_external_id) in self._gone_parents:
            parent_external_id = None
        parent_unread = None
        parent_retry = False
        is_subtask = bool(issue_type_obj.get("subtask")) or issue_type_obj.get("hierarchyLevel") == -1
        subtask_unplaced = False
        if parent_external_id:
            if security is None:
                security = self._issue_security.get(self._issue_project_id(issue))
            filed = (
                self._subtask_files_under_parent(fields, str(parent_external_id), security) if is_subtask
                else self._files_under_parent(fields, str(parent_external_id), security)
            )
            if filed is None and is_subtask:
                # Not known: a new sub-task stays under its parent, the narrower place; a stored one stays put.
                subtask_unplaced = True
            elif filed is None:
                parent_unread = str(parent_external_id)
                # Unlicensed, the Browse holders are not read by design: kept where it was filed, retried only when
                # the epic itself could not be read.
                parent_retry = (security is None or not security.unlicensed
                                or parent_unread in self._parent_level_failures)
            if filed is False or (filed is None and not is_subtask):
                parent_external_id = None
        if parent_external_id and self._parent_outside_synced_projects(fields):
            # A parent that never syncs stays a placeholder, which hides the issue under it;
            # Jira shows the issue to its own project's audience, so it hangs off its project.
            parent_external_id = None

        # Build record name with issue key in square brackets at start for better searchability
        issue_name = f"[{issue_key}] {issue_summary}" if issue_key else issue_summary

        # Extract and map status to standardized value
        status_obj = fields.get("status", {})
        raw_status = status_obj.get("name") if status_obj else None
        status = self.value_mapper.map_status(raw_status)

        # Extract and map priority to standardized value
        priority_obj = fields.get("priority", {})
        raw_priority = priority_obj.get("name") if priority_obj else None
        priority = self.value_mapper.map_priority(raw_priority)

        # The issue payload rarely carries emailAddress; the synced directory fills it.
        creator = jira_user(fields.get("creator"), user_by_account_id)
        reporter = jira_user(fields.get("reporter"), user_by_account_id)
        assignee = jira_user(fields.get("assignee"), user_by_account_id)

        created_at = self._parse_jira_timestamp(fields.get("created"))
        updated_at = self._parse_jira_timestamp(fields.get("updated"))
        # Set when the issue is resolved and cleared when it is reopened.
        resolved_at = self._parse_jira_timestamp(fields.get("resolutiondate")) or None
        # A calendar date ("2026-06-10"), stored as midnight UTC.
        due_date = datetime_to_epoch_ms(fields.get("duedate"), "%Y-%m-%d")

        return {
            "issue_id": issue_id,
            "issue_key": issue_key,
            "issue_name": issue_name,
            "issue_type": issue_type,
            "parent_external_id": parent_external_id,
            "parent_unread": parent_unread,
            "parent_retry": parent_retry,
            "subtask_unplaced": subtask_unplaced,
            "is_subtask": is_subtask,
            "status": status,
            # Jira's own name ("Backlog"); `status` is the normalised value (NEW).
            "source_status": raw_status,
            "priority": priority,
            "creator_email": creator.email if creator else None,
            "creator_name": creator.display_name if creator else None,
            "reporter_email": reporter.email if reporter else None,
            "reporter_name": reporter.display_name if reporter else None,
            "assignee_email": assignee.email if assignee else None,
            "assignee_name": assignee.display_name if assignee else None,
            "ticket_people": ticket_people(creator, reporter, assignee),
            "created_at": created_at,
            "updated_at": updated_at,
            "resolved_at": resolved_at,
            "due_date": due_date,
            "source_attributes": issue_attributes(fields, self._attribute_fields),
            "work_fields": work_fields_of(fields, self._work_field_ids),
        }

    async def _build_issue_records(
        self,
        issues: list[dict[str, Any]],
        project_id: str,
        users: list[AppUser],
        is_new_project: bool = False,
        *,
        stored_only: bool = False,
        rebuild_unchanged: bool = False,
    ) -> tuple[list[tuple[Record, list[Permission], bool]], list[str]]:
        """
        Build issue records with permissions from raw issue data, respecting Jira hierarchy.

        When is_new_project is True (full sync wiped sync points), the "skip unchanged
        issues" short-circuit is bypassed so every issue flows through _process_record
        and its BELONGS_TO / NODE_RELATIONS / PERMISSION / ENTITY_RELATIONS edges are
        recreated after full-sync edge deletion. Those re-emitted records carry
        ``content_changed=False`` so the caller rebuilds their edges without re-indexing them.

        Returns ``(records, delete_ids)`` where each record tuple is
        ``(record, permissions, content_changed)``; ``delete_ids`` are the internal ids of
        attachment records removed at source (detected via changelog), which the caller
        deletes through the processor after this read transaction.
        """
        all_records: list[tuple[Record, list[Permission], bool]] = []
        deferred_delete_ids: list[str] = []
        skipped_unchanged_count = 0

        # Use the user-facing site URL for weburl construction
        atlassian_domain = self.site_url if self.site_url else ""

        # Create accountId -> AppUser lookup for matching issue creators/assignees. A user list not read in full
        # leaves out linked accounts, whose grants (a level holder named by account id alone) would be dropped.
        user_by_account_id = {u.source_user_id: u for u in [*self._linked_not_read(), *users] if u.source_user_id}
        if (security := self._issue_security.get(project_id)) is not None:
            # Once per batch, from the directory its issues resolve against (``_reads_alone``).
            security.shared_emails = shared_emails(self._grant_directory(user_by_account_id))

        # A story's place depends on its epic's level, which the story does not carry.
        self._remember_parent_levels(issues)
        await self._learn_parent_levels(issues)

        for issue in issues:
            self._sprints_seen.note(project_id, issue.get("fields") if isinstance(issue, dict) else None,
                                    self._work_field_ids)
            # Isolate per-issue failures: a single malformed issue must not abort the whole
            # page. Aborting rolls back the batch, and because the project checkpoint only
            # advances on success, the same page would be re-fetched and re-fail every sync,
            # wedging the project (and starving every issue with a newer `updated`).
            try:
                issue_records, issue_delete_ids, skipped = await self._build_records_for_issue(
                    issue, project_id, user_by_account_id, atlassian_domain, is_new_project,
                    stored_only=stored_only, rebuild_unchanged=rebuild_unchanged,
                )
            except Exception as e:
                log_skipped_part(
                    self.logger, e, f"❌ Skipping issue {issue.get('key') or issue.get('id')} — failed to build record: {e}",
                )
                self._issue_build_failures += 1
                if str(issue.get("id") or "").isdigit():      # the cursor moves past it: the next sync reads it first
                    self._issues_to_retry.add(str(issue["id"]))
                    self._issues_failed_to_build.add(str(issue["id"]))
                continue

            self._issues_failed_to_build.discard(str(issue.get("id") or ""))
            deferred_delete_ids.extend(issue_delete_ids)
            all_records.extend(issue_records)
            if skipped:
                skipped_unchanged_count += 1

        # Log summary only if there were skipped issues
        if skipped_unchanged_count > 0:
            self.logger.debug(f"⏭️ Skipped {skipped_unchanged_count} unchanged issue(s)")

        return all_records, deferred_delete_ids

    async def _build_records_for_issue(
        self,
        issue: dict[str, Any],
        project_id: str,
        user_by_account_id: dict[str, AppUser],
        atlassian_domain: str,
        is_new_project: bool,
        *,
        stored_only: bool = False,
        rebuild_unchanged: bool = False,
    ) -> tuple[list[tuple[Record, list[Permission], bool]], list[str], bool]:
        """Build the records for a single issue — its TicketRecord plus attachment
        FileRecords — and collect the ids of attachments removed at source (via changelog)
        for the caller to delete.

        Returns ``(records, delete_ids, skipped_unchanged)``, where each record tuple is
        ``(record, permissions, content_changed)``. Raising propagates to
        ``_build_issue_records``, which isolates the failure and skips just this issue so a
        single malformed record can't abort (and wedge) the whole project's sync.
        """
        records: list[tuple[Record, list[Permission], bool]] = []
        delete_ids: list[str] = []

        # Extract and process issue data
        issue_data = self._extract_issue_data(issue, user_by_account_id)

        issue_id = issue_data["issue_id"]
        issue_key = issue_data["issue_key"]
        issue_name = issue_data["issue_name"]
        issue_type = issue_data["issue_type"]
        parent_external_id = issue_data["parent_external_id"]
        status = issue_data["status"]
        priority = issue_data["priority"]
        creator_email = issue_data["creator_email"]
        creator_name = issue_data["creator_name"]
        reporter_email = issue_data["reporter_email"]
        reporter_name = issue_data["reporter_name"]
        assignee_email = issue_data["assignee_email"]
        assignee_name = issue_data["assignee_name"]
        created_at = issue_data["created_at"]
        updated_at = issue_data["updated_at"]

        # Permissions: empty list - records inherit project-level permissions via inherit_permissions=True
        permissions = []

        # Get fields for attachments (needed by _fetch_issue_attachments)
        fields = issue.get("fields", {})

        # Collect attachments removed at source (via changelog) for deletion
        delete_ids.extend(
            await self._handle_attachment_deletions_from_changelog(issue)
        )

        # Check for existing record (works for both Epics and regular issues)
        existing_record = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id,
            external_record_id=issue_id,
        )

        # One that went to the trash with its project is not stored: read again now that the project is back, it is
        # written as new, with the grants read here. An access pass searches without the date filters: they are asked here.
        is_new = existing_record is None or in_connector_trash(existing_record)

        if (stored_only and (is_new or existing_record.is_placeholder)
                and not self._date_filters_admit(created_at, updated_at)):
            return records, delete_ids, True

        record_id = existing_record.id if existing_record else str(uuid4())

        # A placeholder is a stub created by _handle_parent_record when a child arrives
        # before its parent, or refreshed by the sweep. Promoting one to a real record is
        # semantically "new", not "updated" — keep version 0 so the record is routed
        # through on_new_records and the indexer sees a newRecord event.
        is_placeholder = existing_record is not None and existing_record.is_placeholder

        is_issue_changed = False
        if is_new or is_placeholder:
            version = 0
            is_issue_changed = True
            self.logger.debug(f"🆕 New issue found: {issue_key} (external_id: {issue_id})")
        elif hasattr(existing_record, 'source_updated_at') and existing_record.source_updated_at != updated_at:
            version = existing_record.version + 1
            is_issue_changed = True
            self.logger.debug(f"📝 Issue {issue_key} updated, incrementing version to {version}")
        else:
            version = existing_record.version if existing_record else 0

        # Skip processing if issue is unchanged, unless this is a full sync
        # (is_new_project=True means sync points were wiped, so edges need to be
        # recreated even for unchanged issues; _process_record is idempotent).
        # Nor on a retry: the issue is listed because its last write was not whole, which a build that failed during a
        # whole listing leaves with the version Jira still reports.
        if not is_issue_changed and not is_new_project and not rebuild_unchanged:
            return records, delete_ids, True

        if issue_data["parent_unread"]:
            # Kept where the last sync filed it until its epic is read again.
            if issue_data["parent_retry"]:
                self._parents_to_retry.add(issue_data["parent_unread"])
            if existing_record is not None and existing_record.parent_external_record_id == issue_data["parent_unread"]:
                parent_external_id = issue_data["parent_unread"]
        if issue_data["subtask_unplaced"] and existing_record is not None:
            # Kept where the last sync filed it until the project's Browse holders are read again.
            parent_external_id = existing_record.parent_external_record_id

        # Record group is always the project. The parent ticket link follows Jira's parent
        # field where _extract_issue_data files the issue under its parent.
        external_record_group_id = project_id
        record_group_type = RecordGroupType.PROJECT
        parent_record_id = parent_external_id
        parent_record_type = RecordType.TICKET if parent_external_id else None

        stored_ticket = await stored_work_ticket(
            self.data_entities_processor, self.connector_id, existing_record, issue_data["work_fields"],
        )

        # Every comment is read before the record is built: its commenters and its revision come from the same
        # comments the text shows. A failed read is handled with the attachments below.
        comments_unread: Exception | None = None
        try:
            fields = await self._with_every_comment(issue_id, fields)
        except Exception as e:
            comments_unread = e
        revision = self._issue_revision(updated_at, fields, existing_record,
                                        comments_read=comments_unread is None and isinstance(fields.get("comment"), dict))
        held_revision = self._stored_revision(existing_record)
        if not is_issue_changed and held_revision is not None and revision != held_revision:
            # The comments its text shows changed without its `updated` moving (one deleted or restricted): the text
            # is indexed again, so it and the commenters written here stay one read apart at most.
            version = existing_record.version + 1
            is_issue_changed = True
        commenters, commenters_unlinked = (
            self._commenters_shown(fields) if comments_unread is None else (None, 0)
        )

        # Every ticket is a root node
        issue_record = TicketRecord(
            id=record_id,
            org_id=self.data_entities_processor.org_id,
            priority=priority,
            status=status,
            source_status=issue_data.get("source_status"),
            resolved_at=issue_data.get("resolved_at"),
            due_date=issue_data.get("due_date"),
            source_attributes=self._source_attributes(issue_data, existing_record),
            **with_stored_work_fields(issue_data["work_fields"], stored_ticket),
            type=issue_type,
            creator_email=creator_email,
            creator_name=creator_name,
            reporter_email=reporter_email,
            reporter_name=reporter_name,
            assignee=assignee_name,
            assignee_email=assignee_email,
            **issue_data["ticket_people"],
            external_record_id=issue_id,
            external_revision_id=revision,
            commenters=commenters,
            commenters_unlinked=commenters_unlinked,
            record_name=issue_name,
            record_type=RecordType.TICKET,
            origin=OriginTypes.CONNECTOR,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            record_group_type=record_group_type,
            external_record_group_id=external_record_group_id,
            parent_external_record_id=parent_record_id,
            parent_record_type=parent_record_type,
            version=version,
            mime_type=MimeTypes.BLOCKS.value,
            weburl=f"{atlassian_domain}/browse/{issue_key}" if atlassian_domain else None,
            source_created_at=created_at,
            source_updated_at=updated_at,
            # Chunk reads stamp the issue's `updated`; source_updated_at may be held back below (_leave_changed).
            source_version=updated_at,
            created_at=created_at,
            updated_at=updated_at,
            inherit_permissions=True,
            preview_renderable=False,
            is_dependent_node=False,  # Tickets are not dependent
            parent_node_id=None,  # Tickets have no parent node
        )

        # Set indexing status based on filters
        if self.indexing_filters and not self.indexing_filters.is_enabled(IndexingFilterKey.ISSUES):
            issue_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        # Parse issue links and set related_external_records for creating LINKED_TO edges
        related_external_records = self._related_records(issue)
        if related_external_records:
            issue_record.related_external_records = related_external_records
            self.logger.debug(f"🔗 Issue {issue_key} has {len(related_external_records)} linked issues")

        # Issue security: a leveled issue is RESTRICTED and granted to its level's members;
        # an issue with no level inherits the project, as before.
        project_key = (fields.get("project") or {}).get("key") or issue_key.rsplit("-", 1)[0]
        security = self._issue_security.get(project_id)
        if security is not None:
            permissions, skipped_holders = apply_issue_access(
                issue_record,
                fields,
                is_subtask=bool((fields.get("issuetype") or {}).get("subtask")),
                project_key=project_key,
                context=security,
                user_by_account_id=self._grant_directory(user_by_account_id),
                app_roles_mapping=self._level_roles,
                reporter_email=reporter_email,
                assignee_email=assignee_email,
                project_id=project_id,
                unchanged_stored_rule=None if is_issue_changed or existing_record is None else next(
                    (r for r in AccessRule if r.value == getattr(existing_record.access_rule, "value",
                                                                 existing_record.access_rule)), None),
            )
            permissions = self._directory_grants(permissions, user_by_account_id)
            level_id = read_security_level(fields)[1]
            if security.browse_holders and level_id:
                self._field_groups_seen.setdefault(level_id, set()).update(
                    field_group_ids(security.members_by_level.get(level_id, []), fields)[0])
                await self._ensure_picker_group(issue_record, project_id, project_key, security, fields,
                                                self._grant_directory(user_by_account_id))
            if skipped_holders and (logged := (project_id, read_security_level(fields)[1], ",".join(skipped_holders))) \
                    not in self._skipped_holders_logged:
                self._skipped_holders_logged.add(logged)
                self.logger.warning(
                    f"Issue {issue_key} and the others in its security level: holders of type {skipped_holders} were not granted"
                )

        records.append((issue_record, permissions, is_issue_changed))
        if issue_data["is_subtask"] and not is_new_project:  # only an incremental batch names parents
            self._subtask_ids.add(str(issue_id))
        rendered_fields = issue.get("renderedFields") if isinstance(issue.get("renderedFields"), dict) else None

        # A file attached in a restricted comment is shown only to those who can read the comment:
        # it is filed under that comment's record. One that several restricted comments show gets
        # no record, and one stored before goes.
        try:
            if comments_unread is not None:
                raise comments_unread
            hidden_attachment_ids = await self._attachment_ids_hidden_by_comments(issue_id, fields, rendered_fields)
        except Exception as e:
            # Unknown, so the attachments stay as stored. A stored restricted comment may now name
            # another role or group, so it is removed until the issue is read again.
            # shortcut: it stays out until the issue changes or a full sync reads it; retry the read when that matters.
            self.logger.warning(
                "Could not read the comments of issue %s, so its attachments are left as they are and its "
                "restricted comments are removed until it is read again: %s", issue_key, e
            )
            if existing_record is not None:
                delete_ids.extend(await self._with_their_files(await self._stored_comment_records(issue_id)))
                # The links its comments name are unknown: the stored ones stay until the retry reads them.
                issue_record.related_external_records = None
            self._leave_changed(issue_record, existing_record, retry=True)
            return records, delete_ids, False
        shown_comments = self._comments_the_text_shows(fields)
        if shown_comments is not None:
            issue_record.related_external_records = self._related_records(issue, shown_comments)
        elif existing_record is not None:
            issue_record.related_external_records = None
        # Not returned: the stored comment records stay. A personal connector's one reader is the
        # account the comments were read as, so it has no restricted comment to write.
        comment_records: dict[str, Record] = {}
        if self._enforces_issue_security and isinstance(fields.get("comment"), dict):
            built_comments, stale_ids, unresolved = await self._restricted_comment_records(
                issue_record, fields["comment"].get("comments") or [], project_key, issue_key,
                stored=existing_record is not None,
            )
            if unresolved:
                self._leave_changed(issue_record, existing_record, retry=True)
                note_unread_parts()  # the connector page then says this sync was not complete
            records.extend(built_comments)
            delete_ids.extend(stale_ids)
            comment_records = {r.external_record_id: r for r, _, _ in built_comments}
        # Attachment id -> the record of the one restricted comment that shows it.
        owner_of = {
            attachment_id: comment_records[f"{COMMENT_RECORD_PREFIX}{next(iter(shown_in))}"]
            for attachment_id, shown_in in hidden_attachment_ids.items()
            if len(shown_in) == 1 and f"{COMMENT_RECORD_PREFIX}{next(iter(shown_in))}" in comment_records
        }
        if hidden_attachment_ids:
            for attachment_id in sorted(set(hidden_attachment_ids) - set(owner_of)):
                stored_attachment = await self._find_attachment_record_by_id(attachment_id)
                if stored_attachment:
                    delete_ids.append(stored_attachment.id)
            fields = {**fields, "attachment": [
                a for a in fields.get("attachment") or []
                if not (isinstance(a, dict) and str(a.get("id")) in hidden_attachment_ids)
                or str(a.get("id")) in owner_of
            ]}

        # Fetch attachments and create FileRecords
        try:
            failed_attachments: list[str] = []
            attachment_records = await self._fetch_issue_attachments(
                issue_id,
                issue_key,
                fields,
                permissions,
                external_record_group_id,
                record_group_type,
                parent_node_id=issue_record.id,
                rendered_fields=rendered_fields,
                failed=failed_attachments,
            )
            if self._attachments_failed_to_build:  # built on a later read of the issue: no longer closed
                self._attachments_failed_to_build.difference_update(r.external_record_id for r, _, _ in attachment_records)
            if failed_attachments:
                # A file left out keeps its stored place until the issue is read again: it stays changed and is retried.
                # Its access was not read (a restricted comment may show it now), so a full sync closes it before it keeps it.
                self._leave_changed(issue_record, existing_record, retry=True)
                self._attachments_failed_to_build.update(f"attachment_{a}" for a in failed_attachments)
            for attachment_record, _, _ in attachment_records if owner_of else []:
                owner = owner_of.get(attachment_record.external_record_id.removeprefix("attachment_"))
                if owner is not None:
                    attachment_record.parent_external_record_id = owner.external_record_id
                    attachment_record.parent_record_type = RecordType.COMMENT
                    attachment_record.parent_node_id = owner.id
            if attachment_records:
                records.extend(attachment_records)
        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to fetch attachments for issue {issue_key}: {e}")
            self._leave_changed(issue_record, existing_record, retry=True)

        if (len(records) > 1 or self._claims_follow_upsert(issue_record)) and issue_record.source_updated_at == updated_at:
            # Its comments, files and chunk-1 claims are written after it: it is stored as changed and takes this
            # read's time only once they are (`_process_new_records`), so a write that fails is read again.
            self._leave_changed(issue_record, existing_record)
            self._settle_after_dependents[issue_record.external_record_id] = updated_at
        if entities.writes_claims(self.connector_name) and not self._attribute_fields_read:
            # This sync asked Jira for no values, so no chunk-1 claims follow the upsert. Stored at this read's time the
            # issue would be skipped as unchanged until it changes again; the retry list has the next sync read it first.
            self._leave_changed(issue_record, existing_record, retry=True)
        return records, delete_ids, False

    def _leave_changed(self, issue_record: TicketRecord, existing_record: Record | None, *, retry: bool = False) -> None:
        """Store the issue with the time of the last read that completed, not this read's (0 for a new issue, or when that
        time is this read's: a full sync of an unchanged issue): a later read takes it as changed and reads it, its
        comments, their grants and its files again. ``retry``: a dependent read or grant failed, so the next sync reads it
        first whatever its `updated` (the cursor moves past it)."""
        self._settle_after_dependents.pop(issue_record.external_record_id, None)
        if retry:
            self._issues_to_retry.add(issue_record.external_record_id)
        stored = existing_record.source_updated_at if existing_record is not None else None
        issue_record.source_updated_at = stored if stored and stored != issue_record.updated_at else 0

    # ============================================================================
    # Attachments
    # ============================================================================

    def _collect_adf_media_filenames(self, node: Any) -> set[str]:
        """Collect media ``alt`` filenames (and wiki ``!file!`` refs) from an ADF tree."""
        filenames: set[str] = set()
        if isinstance(node, dict):
            if node.get("type") in ("media", "mediaInline"):
                alt = (node.get("attrs") or {}).get("alt")
                if isinstance(alt, str) and alt.strip():
                    filenames.add(alt.strip().lower())
            for value in node.values():
                if isinstance(value, (dict, list)):
                    filenames |= self._collect_adf_media_filenames(value)
                elif isinstance(value, str):
                    filenames |= self._extract_attachment_filenames_from_wiki(value)
        elif isinstance(node, list):
            for item in node:
                filenames |= self._collect_adf_media_filenames(item)
        return filenames

    def _collect_attachment_ids_from_strings(self, node: Any) -> set[str]:
        """Collect attachment ids embedded in HTML/URL strings inside ADF or free text."""
        ids: set[str] = set()
        if isinstance(node, dict):
            for value in node.values():
                if isinstance(value, str):
                    ids |= extract_attachment_ids(value)
                elif isinstance(value, (dict, list)):
                    ids |= self._collect_attachment_ids_from_strings(value)
        elif isinstance(node, list):
            for item in node:
                ids |= self._collect_attachment_ids_from_strings(item)
        return ids

    def _inline_refs_from_body(self, body: Any) -> tuple[set[str], set[str]]:
        """Return ``(filenames_lower, attachment_ids)`` referenced as inline media in a body."""
        filenames: set[str] = set()
        attachment_ids: set[str] = set()
        if isinstance(body, dict):
            filenames |= self._collect_adf_media_filenames(body)
            attachment_ids |= self._collect_attachment_ids_from_strings(body)
        elif isinstance(body, str):
            filenames |= self._extract_attachment_filenames_from_wiki(body)
            attachment_ids |= extract_attachment_ids(body)
        return filenames, attachment_ids

    async def _with_every_comment(self, issue_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """``fields`` with every comment of the issue: a search or GET issue embeds only the latest ones."""
        comment_field = fields.get("comment")
        if not isinstance(comment_field, dict):
            return fields
        total = comment_field.get("total")
        if isinstance(total, int) and not isinstance(total, bool) and total > len(comment_field.get("comments") or []):
            comments = await self._read_issue_comments(issue_id)
            return {**fields, "comment": {"comments": comments, "total": len(comments)}}
        return fields

    @staticmethod
    def _comments_the_text_shows(fields: dict[str, Any]) -> list[dict[str, Any]] | None:
        """The comments the issue's text shows: those every reader of the issue can see, from ``fields`` holding
        every comment (``_with_every_comment``). The text builder, the commenters and the comment links all take
        this list and nothing else, so an edge never names someone or something the text does not. None when
        ``fields`` carries no comment list, which is not the same as one with no comments."""
        comment_field = fields.get("comment")
        if not isinstance(comment_field, dict):
            return None
        return public_comments(comment_field.get("comments") or [])

    def _commenters_shown(self, fields: dict[str, Any]) -> tuple[list[Commenter] | None, int]:
        """``(commenters, unlinked)`` of the issue; None when ``fields`` carries no comment list."""
        shown = self._comments_the_text_shows(fields)
        if shown is None:
            return None, 0
        return jira_commenters(shown, self._parse_jira_timestamp)

    @staticmethod
    def _stored_revision(stored: Record | None) -> str | None:
        held = getattr(stored, "external_revision_id", None)
        return held if isinstance(held, str) else None

    def _issue_revision(
        self, updated_at: int | None, fields: dict[str, Any], stored: Record | None, *, comments_read: bool,
    ) -> str | None:
        """The issue's ``external_revision_id``: its `updated`, and which comments its text shows, since deleting or
        restricting a comment need not move `updated`. A record stored with `updated` alone keeps it while `updated`
        does not move, so turning this on indexes no unchanged issue again. Comments not read keep the stored part."""
        if not updated_at:
            return None
        base = str(updated_at)
        held = self._stored_revision(stored)
        if held == base:
            return base
        if not comments_read:
            return held if held and held.startswith(f"{base}:") else base
        return f"{base}:{comment_set_digest(self._comments_the_text_shows(fields) or [])}"

    async def _stamp_commenters_if_first_sync(self) -> None:
        """A connector with nothing stored yet owes no commenter backfill. A failed check only leaves the stamp for
        the backfill to set; it never fails the sync."""
        try:
            await self._commenter_backfill().stamp_if_nothing_stored()
        except Exception as e:
            error_class.log_failure(self.logger, "commenter_backfill.first_sync_check_failed", e, level=logging.INFO,
                                    include_error_text=False, connector_id=self.connector_id)

    def _commenter_backfill(self) -> CommenterBackfill:
        return CommenterBackfill(
            self.data_entities_processor, self.connector_id, self.connector_name, (RecordType.TICKET.value,),
            self._read_backfill_commenters,
            lambda: self.issues_sync_point.read_sync_point(COMMENTERS_BACKFILL_SYNC_KEY),
            lambda point: self.issues_sync_point.update_sync_point(COMMENTERS_BACKFILL_SYNC_KEY, point),
            self.logger,
        )

    async def _read_backfill_commenters(self, records: list[Record]) -> dict[str, CommentersRead | str]:
        """The commenters of stored issues, for the commenter backfill: one bulkfetch for the page (``comment`` and
        ``updated`` only), and the extra comment pages of an issue with more than it embeds. The backfill asks only for
        issues with no stored count. One whose `updated` differs from the stored one is the next sync's, which reads its
        commenters with its text. One Jira leaves out of both lists is gone; one it lists in ``issueErrors`` is left
        unread, so the pass is not stamped. https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issues/
        #api-rest-api-3-issue-bulkfetch-post"""
        answers: dict[str, CommentersRead | str] = {}
        if not records:
            return answers
        ids = [str(r.external_record_id) for r in records]
        response = await self._call_with_retry(
            lambda ds: ds.bulk_fetch_issues(issueIdsOrKeys=ids, fields=["comment", "updated"]),
            ctx="reading commenters for the commenter backfill",
        )
        if response.status != HttpStatusCode.OK.value:
            return answers
        body = self._safe_json_parse(response, "commenter backfill page")
        issues = body.get("issues") if isinstance(body, dict) else None
        errors = body.get("issueErrors") if isinstance(body, dict) else None
        if not isinstance(issues, list) or not isinstance(errors, list):
            return answers
        read = {str(i.get("id")): i.get("fields") or {} for i in issues if isinstance(i, dict)}
        unanswered = {str(e.get("id")) for e in errors if isinstance(e, dict)}
        for record in records:
            external_id = str(record.external_record_id)
            fields = read.get(external_id)
            if fields is None:
                if external_id not in unanswered:
                    answers[record.id] = SETTLED
                continue
            updated = self._parse_jira_timestamp(fields.get("updated"))
            if not updated or updated != record.source_updated_at:
                answers[record.id] = SETTLED
                continue
            try:
                fields = await self._with_every_comment(external_id, fields)
            except Exception as e:
                error_class.log_failure(self.logger, "commenter_backfill.comments_unread", e, level=logging.INFO,
                            include_error_text=False, connector_id=self.connector_id, record_id=record.id)
                continue
            commenters, unlinked = self._commenters_shown(fields)
            if commenters is not None:
                answers[record.id] = CommentersRead(commenters, unlinked)
        return answers

    async def _stored_comment_records(self, issue_id: str) -> list[Record]:
        return await self.data_entities_processor.get_records_by_parent(
            self.connector_id, issue_id, RecordType.COMMENT.value,
        )

    async def _with_their_files(
        self, comments: list[Record], visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[str]:
        """Ids of these comment records and of the files filed under them, which go with them:
        a file left behind would no longer be held to its comment's readers. ``visibility``: which of the files."""
        ids: list[str] = []
        for comment in comments:
            files = await self.data_entities_processor.get_records_by_parent(
                self.connector_id, comment.external_record_id, RecordType.FILE.value, visibility=visibility,
            )
            ids += [comment.id, *(f.id for f in files)]
        return ids

    async def _read_issue_comments(self, issue_id: str) -> list[dict[str, Any]]:
        """Every comment of the issue with its rendered HTML, read page by page.

        Raises when a page cannot be read, so an unread comment is never taken for a public one.
        """
        comments: list[dict[str, Any]] = []
        while True:
            start_at = len(comments)
            response = await self._call_with_retry(
                lambda ds, start_at=start_at: ds.get_comments(
                    issueIdOrKey=issue_id, startAt=start_at, maxResults=COMMENT_PAGE_SIZE, expand="renderedBody",
                ),
                ctx=f"reading the comments of issue {issue_id}",
            )
            if response.status != HttpStatusCode.OK.value:
                raise Exception(f"comment listing of issue {issue_id} returned HTTP {response.status}")
            data = self._safe_json_parse(response, f"comments of issue {issue_id}")
            page = data.get("comments") if isinstance(data, dict) else None
            if not isinstance(page, list) or not all(isinstance(c, dict) for c in page):
                raise Exception(f"comment listing of issue {issue_id} is not a list of comments")
            comments.extend(page)
            total = data.get("total")
            if not page or not isinstance(total, int) or len(comments) >= total:
                return comments

    async def _rendered_description(self, issue_id: str) -> str:
        response = await self._get_issue_with_retry(issue_id, fields=["description"], expand=["renderedFields"])
        if response.status != HttpStatusCode.OK.value:
            raise Exception(f"rendered description of issue {issue_id} returned HTTP {response.status}")
        issue = self._safe_json_parse(response, f"rendered description of issue {issue_id}")
        rendered = issue.get("renderedFields") if isinstance(issue, dict) else None
        return str((rendered or {}).get("description") or "")

    def _shown_attachments(self, body: Any, rendered_html: Any) -> tuple[set[str], set[str]]:  # noqa: ANN401
        """``(filenames_lower, attachment_ids)`` a description or comment shows.

        Jira's ADF names a file only by its media id; the attachment id is in the rendered
        HTML, so both are read.
        """
        filenames, attachment_ids = self._inline_refs_from_body(body)
        if isinstance(rendered_html, str):
            attachment_ids |= extract_attachment_ids(rendered_html)
        return filenames, attachment_ids

    async def _attachment_ids_hidden_by_comments(
        self, issue_id: str, issue_fields: dict[str, Any], rendered_fields: dict[str, Any] | None = None,
    ) -> dict[str, set[str]]:
        """The issue's attachments that only a restricted comment shows, each with the ids of those comments.

        ``rendered_fields`` is the issue's ``renderedFields`` when the caller already has
        it (GET issue). A search result has neither it nor every comment (Jira embeds the
        latest 20, 100 in GET issue, and says how many there are in ``total``), so the
        comments are read in full when one of them is restricted or some are missing.
        Raises when they cannot be read.
        """
        attachments = issue_fields.get("attachment") or []
        if not attachments:
            return {}
        comment_field = issue_fields.get("comment")
        comment_field = comment_field if isinstance(comment_field, dict) else {}
        comments = [c for c in comment_field.get("comments") or [] if isinstance(c, dict)]
        total = comment_field.get("total")
        all_embedded = not isinstance(total, int) or isinstance(total, bool) or total <= len(comments)
        if all_embedded and len(public_comments(comments)) == len(comments):
            return {}

        if all_embedded and rendered_fields is not None:
            rendered = (rendered_fields.get("comment") or {}).get("comments") or []
            rendered_by_id = {str(c.get("id")): c.get("body") for c in rendered if isinstance(c, dict)}
            comments = [{**c, "renderedBody": c.get("renderedBody") or rendered_by_id.get(str(c.get("id")))} for c in comments]
        elif not all_embedded or not all("renderedBody" in c for c in comments):  # not already read in full
            comments = await self._read_issue_comments(issue_id)
            if len(public_comments(comments)) == len(comments):
                return {}
        rendered_description = (
            rendered_fields.get("description") if rendered_fields is not None
            else await self._rendered_description(issue_id)
        )
        return attachments_only_in_restricted_comments(
            attachments,
            self._shown_attachments(issue_fields.get("description"), rendered_description),
            comments,
            lambda comment: self._shown_attachments(comment.get("body"), comment.get("renderedBody")),
        )

    def _resolve_inline_image_attachment_ids(
        self,
        issue_fields: dict[str, Any],
        rendered_fields: dict[str, Any] | None = None,
    ) -> set[str]:
        """Image attachment ids embedded in description/comment (ADF/wiki/HTML).

        Uses fields already on the issue search payload — no extra Jira API calls.
        Comment bodies are parsed only when ``comment`` is present on ``issue_fields``.
        """
        filenames: set[str] = set()
        referenced_ids: set[str] = set()

        desc_names, desc_ids = self._inline_refs_from_body(issue_fields.get("description"))
        filenames |= desc_names
        referenced_ids |= desc_ids
        if rendered_fields:
            referenced_ids |= extract_attachment_ids(str(rendered_fields.get("description") or ""))
            for comment in (rendered_fields.get("comment") or {}).get("comments") or []:
                if isinstance(comment, dict):
                    referenced_ids |= extract_attachment_ids(str(comment.get("body") or ""))

        comment_field = issue_fields.get("comment")
        if isinstance(comment_field, dict):
            for comment in comment_field.get("comments") or []:
                if not isinstance(comment, dict) or comment.get("visibility"):
                    continue
                c_names, c_ids = self._inline_refs_from_body(comment.get("body"))
                filenames |= c_names
                referenced_ids |= c_ids

        if not filenames and not referenced_ids:
            return set()

        inline_ids: set[str] = set()
        for attachment in issue_fields.get("attachment") or []:
            if not isinstance(attachment, dict):
                continue
            attachment_id = attachment.get("id")
            if attachment_id is None:
                continue
            mime = (attachment.get("mimeType") or "").lower()
            if not mime.startswith("image/"):
                continue
            # Only images small enough to actually be inlined are suppressed. An oversized
            # one is dropped to alt text at stream time, so without this it would end up
            # with neither a FileRecord nor indexed content.
            size_bytes = int(attachment.get("size") or 0)
            if size_bytes > MAX_INLINE_IMAGE_BYTES:
                continue
            filename = (attachment.get("filename") or "").strip().lower()
            att_id = str(attachment_id)
            if att_id in referenced_ids or (filename and filename in filenames):
                inline_ids.add(att_id)
        return inline_ids

    async def _fetch_issue_attachments(
        self,
        issue_id: str,
        issue_key: str,
        issue_fields: dict[str, Any],
        parent_permissions: list[Permission],
        parent_record_group_id: str,
        parent_record_group_type: RecordGroupType,
        parent_node_id: Optional[str] = None,
        rendered_fields: dict[str, Any] | None = None,
        failed: list[str] | None = None,
    ) -> list[tuple[FileRecord, list[Permission], bool]]:
        """
        Fetch attachments for an issue from issue fields. An attachment whose record could not be built is
        left out and its id appended to ``failed``; a failure for the whole issue raises.
        All attachments have the issue as their parent.

        New inline image attachments (referenced in description/comment) are not
        created as FileRecords — they are base64-inlined at index time. FileRecords
        already created by earlier syncs are left untouched and still updated.

        Each tuple carries ``content_changed``: True when the attachment is new or was
        replaced at source (its ``created`` moved), False when it is being re-emitted
        only to rebuild edges during a full sync. See ``_process_new_records``.
        """
        attachment_records: list[tuple[FileRecord, list[Permission], bool]] = []

        try:
            # Get attachments from issue fields (already fetched in ISSUE_SEARCH_FIELDS)
            attachments = issue_fields.get("attachment", [])

            if not attachments:
                return []

            inline_image_ids = self._resolve_inline_image_attachment_ids(issue_fields, rendered_fields)

            # Construct web URL for attachments - use issue browse URL
            weburl = None
            if self.site_url and issue_key:
                weburl = f"{self.site_url}/browse/{issue_key}"

            for attachment in attachments:
                attachment_id = attachment.get("id")
                if not attachment_id:
                    continue

                # Isolate per-attachment failures so one malformed attachment doesn't drop
                # every attachment on the issue (the outer handler returns []).
                try:
                    # Check for existing attachment record
                    existing_record = await self.data_entities_processor.get_record_by_external_id(
                        connector_id=self.connector_id,
                        external_record_id=f"attachment_{attachment_id}",
                    )

                    # Forward-only: skip creating new FileRecords for inline images.
                    # Previously synced ones remain and continue through the update path.
                    if str(attachment_id) in inline_image_ids and existing_record is None:
                        self.logger.debug(
                            "Skipping new inline image attachment %s on issue %s",
                            attachment_id,
                            issue_key,
                        )
                        continue

                    filename, mime_type, file_size, created_at = self._parse_attachment_metadata(attachment)

                    # Determine version (increment if file was updated)
                    record_id = existing_record.id if existing_record else None
                    is_new = existing_record is None

                    if is_new:
                        version = 0
                        content_changed = True
                    elif hasattr(existing_record, 'source_updated_at') and existing_record.source_updated_at != created_at:
                        version = existing_record.version + 1
                        content_changed = True
                    else:
                        version = existing_record.version if existing_record else 0
                        content_changed = False

                    # Create FileRecord using helper method
                    attachment_record = self._create_attachment_file_record(
                        attachment_id=str(attachment_id),
                        filename=filename,
                        mime_type=mime_type,
                        file_size=file_size,
                        created_at=created_at,
                        parent_issue_id=issue_id,
                        parent_node_id=parent_node_id,
                        project_id=parent_record_group_id,
                        weburl=weburl,
                        record_id=record_id,
                        version=version,
                        authored_by=atlassian_person(attachment.get("author")),
                    )

                    # Attachments inherit permissions from parent issue
                    attachment_permissions = []

                    attachment_records.append(
                        (attachment_record, attachment_permissions, content_changed)
                    )
                except Exception as e:
                    log_skipped_part(
                        self.logger, e, f"❌ Skipping attachment {attachment_id} on issue {issue_key} — failed to build record: {e}",
                    )
                    if failed is not None:
                        failed.append(str(attachment_id))
                    continue

            self.logger.debug(f"📎 Returning {len(attachment_records)} attachment records for issue {issue_key}")
            return attachment_records

        except Exception as e:
            self.logger.debug(f"Failed to fetch attachments for issue {issue_key}: {e}", exc_info=True)
            raise

    def _extract_attachment_filenames_from_wiki(self, text: str) -> set[str]:
        """
        Extract attachment filenames from Jira wiki markup.
        Pattern: !filename.ext|...!
        """
        filenames = set()
        for match in re.finditer(r"!([^!]+)!", text):
            inner = match.group(1)
            filename_part = inner.split("|", 1)[0].strip()
            if filename_part:
                filenames.add(filename_part.lower())
        return filenames

    async def _find_attachment_record_by_id(
        self,
        attachment_id: str,
    ) -> Optional[Record]:
        """Find attachment FileRecord by Jira attachment id."""
        return await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id,
            external_record_id=f"attachment_{attachment_id}",
        )


    async def _handle_attachment_deletions_from_changelog(
        self,
        issue: dict[str, Any],
    ) -> list[str]:
        """
        Detect attachments removed from an issue (via its changelog) and return the
        internal ids of the matching FileRecords for hard-deletion by the caller.

        Description wiki unlinks alone do not delete attachments that are still on
        the issue — only Attachment-field removals or graph orphans missing from
        ``fields.attachment`` are deleted.
        """
        delete_ids: list[str] = []
        try:
            changelog = issue.get("changelog")
            if not changelog:
                return delete_ids

            histories = changelog.get("histories", [])
            if not histories:
                return delete_ids

            issue_key = issue.get("key")
            issue_id = issue.get("id")
            if not issue_id:
                return delete_ids

            # Get current attachments once (used in multiple places)
            fields = issue.get("fields", {}) or {}
            attachments = fields.get("attachment", []) or []

            current_attachment_ids: set[str] = set()
            current_filenames: set[str] = set()

            for att in attachments:
                att_id = att.get("id")
                filename = att.get("filename")
                if att_id:
                    current_attachment_ids.add(str(att_id))
                if filename:
                    current_filenames.add(str(filename).lower())

            # Collect unique deleted attachment IDs from changelog
            deleted_attachment_ids: set[str] = set()
            unmatched_removed_filenames: set[str] = set()
            has_description_change = False

            # Parse changelog to find deleted attachments
            for history in histories:
                items = history.get("items", [])
                for item in items:
                    field = item.get("field")
                    field_id = item.get("fieldId")

                    # Description wiki unlink ≠ attachment deletion. Only queue
                    # filenames that are no longer among current attachments.
                    if field_id == "description" or field in ("description", "Description"):
                        has_description_change = True
                        from_str = item.get("fromString") or ""
                        to_str = item.get("toString") or ""

                        from_filenames = self._extract_attachment_filenames_from_wiki(from_str)
                        to_filenames = self._extract_attachment_filenames_from_wiki(to_str)
                        removed_filenames = from_filenames - to_filenames

                        for filename_key in removed_filenames:
                            if filename_key in current_filenames:
                                continue
                            unmatched_removed_filenames.add(filename_key)

                    # Explicit attachment deletion events
                    if field in ("Attachment", "attachment") or field_id == "attachment":
                        from_id = item.get("from")
                        to_id = item.get("to")
                        if from_id and (to_id is None or to_id == ""):
                            attachment_id = str(from_id)
                            # Still present at source (e.g. stale changelog) — keep it
                            if attachment_id not in current_attachment_ids:
                                deleted_attachment_ids.add(attachment_id)

            # Case 1: Delete attachments with explicit IDs from changelog
            deleted_count = 0
            for attachment_id in deleted_attachment_ids:
                record = await self._find_attachment_record_by_id(attachment_id)
                if not record:
                    self.logger.debug(
                        f"Attachment attachment_{attachment_id} referenced in changelog for issue {issue_key} "
                        "but no matching FileRecord found"
                    )
                    continue

                delete_ids.append(record.id)
                deleted_count += 1

            # Search embeds only the latest 40 changelog entries (GET issue 100). When some are
            # missing, a removal may be among them, so the stored files are compared by id.
            changelog_truncated = int(changelog.get("total") or 0) > len(histories)

            # Early return if no unmatched filenames / description reconciliation needed
            if not unmatched_removed_filenames and not has_description_change and not changelog_truncated:
                if deleted_count > 0:
                    self.logger.debug(
                        f"🗑️ Deleting {deleted_count} attachment(s) for issue {issue_key} based on changelog events"
                    )
                return delete_ids

            # Case 2: filename match for removed-but-gone files + orphan ID diff
            existing_records = list(await self.data_entities_processor.get_records_by_parent(
                connector_id=self.connector_id,
                parent_external_record_id=issue_id,
                record_type=RecordType.FILE.value
            ))
            # And the files filed under the issue's restricted comments.
            for comment in await self._stored_comment_records(str(issue_id)):
                existing_records += await self.data_entities_processor.get_records_by_parent(
                    connector_id=self.connector_id,
                    parent_external_record_id=comment.external_record_id,
                    record_type=RecordType.FILE.value,
                )

            deleted_by_filename = 0
            for record in existing_records:
                if record.id in delete_ids:  # already found through the changelog
                    continue
                record_filename_lower = record.record_name.lower() if record.record_name else ""
                if unmatched_removed_filenames and record_filename_lower in unmatched_removed_filenames:
                    delete_ids.append(record.id)
                    deleted_count += 1
                    deleted_by_filename += 1
                    continue

                # Extract attachment ID from external_record_id (handles both "attachment_<id>" and legacy formats)
                external_id = record.external_record_id
                attachment_id = external_id.replace("attachment_", "") if external_id.startswith("attachment_") else external_id
                if attachment_id in current_attachment_ids:
                    continue

                # Attachment no longer exists at source -> delete
                delete_ids.append(record.id)
                deleted_count += 1

            if deleted_count > 0:
                if deleted_by_filename > 0:
                    self.logger.debug(
                        f"🗑️ Deleting {deleted_count} attachment(s) for issue {issue_key} "
                        f"({deleted_by_filename} by filename match, {deleted_count - deleted_by_filename} by ID diff)"
                    )
                else:
                    self.logger.debug(
                        f"🗑️ Deleting {deleted_count} attachment(s) for issue {issue_key} that were removed from Jira"
                    )

            return delete_ids

        except Exception as e:
            issue_key = issue.get("key", "unknown")
            log_skipped_part(
                self.logger, e, f"❌ Error handling attachment deletions from changelog for issue {issue_key}: {e}",
            )
            return delete_ids

    # ============================================================================
    # BlockGroups & Blocks Parsing
    # ============================================================================

    def _organize_issue_comments_to_threads(
        self,
        comments_data: list[dict[str, Any]]
    ) -> list[list[dict[str, Any]]]:
        """Return all comments as a single flat thread sorted by created timestamp.

        Jira Cloud's REST API does not expose parent-child relationships for
        comments (replies appear as independent top-level objects). Until
        Atlassian adds threading support to the API, all comments are grouped
        into one thread ordered chronologically.
        """
        valid = [c for c in comments_data if c.get("id")]
        if not valid:
            return []

        valid.sort(
            key=lambda c: self._parse_jira_timestamp(c.get("created", "")) or 0
        )
        return [valid]

    def _markdown_from_raw_body(
        self, raw_body: object, inlined_html: str, image_names: list[str] | None = None,
    ) -> str | None:
        """Rebuild a description or comment body as markdown from its raw field value.

        Used when Jira's rendered HTML dropped text (see ``has_unknown_macro_placeholder``).
        ``raw_body`` is the field as the REST API returns it: an ADF document (API v3) or a
        wiki-markup string. Images already inlined into the rendered HTML are appended, since
        ADF media nodes carry no fetchable URL. ``image_names`` are the file names of images
        that could not be inlined; any not already in the text are appended, so the name stays
        indexed even for a media node without ``alt``. Returns ``None`` when the raw value has
        no text, so the caller keeps the rendered HTML.
        """
        if isinstance(raw_body, dict):
            text = adf_to_markdown(raw_body)
        elif isinstance(raw_body, str):
            text = raw_body.strip()
        else:
            text = ""
        if not text:
            return None
        missing_names = [name for name in (image_names or []) if name not in text]
        if missing_names:
            text = f"{text}\n\n" + "\n\n".join(missing_names)
        images = inline_images_as_markdown(inlined_html)
        if images:
            text = f"{text}\n\n" + "\n\n".join(images)
        return text

    async def _build_description_block_group(
        self,
        issue_id: str,
        issue_key: str,
        issue_name: str,
        weburl: str,
        rendered_fields: dict[str, Any],
        attachments_by_id: dict[str, dict[str, Any]],
        is_image: Callable[[str], bool],
        fetch_base64: Callable[[dict[str, Any]], Awaitable[Optional[str]]],
        raw_description: object = None,
    ) -> tuple[BlockGroup, set[str]]:
        """Build the description BlockGroup (index 0) and return referenced attachment IDs.

        Uses the rendered HTML, unless Jira's renderer replaced part of it with an
        unknown-macro placeholder; then the raw description is indexed as markdown instead.
        """
        raw_description_html = rendered_fields.get("description") or ""
        desc_referenced = extract_attachment_ids(raw_description_html)
        description_html, desc_inlined = await inline_images_as_base64(
            raw_description_html, attachments_by_id, is_image, fetch_base64
        )
        heading = f"<h1>{html_escape(issue_name)}</h1>"
        description_data = f"{heading}\n{description_html}" if description_html else heading
        description_format = DataFormat.HTML

        if has_unknown_macro_placeholder(raw_description_html):
            fallback = self._markdown_from_raw_body(
                raw_description,
                description_html,
                attachment_images_not_inlined(raw_description_html, desc_inlined, attachments_by_id),
            )
            if fallback is not None:
                self.logger.debug(
                    "Jira issue %s: rendered description lost text to an unknown-macro "
                    "placeholder; indexing the raw description instead",
                    issue_key or issue_id,
                )
                description_data = f"# {issue_name}\n\n{fallback}"
                description_format = DataFormat.MARKDOWN

        description_block_group = BlockGroup(
            id=str(uuid4()),
            index=0,
            name=issue_name,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description=f"Description for issue {issue_key}" if issue_key else "Issue description",
            source_group_id=f"{issue_id}_description",
            data=description_data,
            format=description_format,
            weburl=weburl,
            requires_processing=True,
        )
        return description_block_group, desc_referenced

    async def _build_comment_block_groups(
        self,
        issue_id: str,
        issue_key: str,
        weburl: str,
        comments_data: list[dict[str, Any]],
        rendered_body_by_id: dict[str, str],
        attachments_by_id: dict[str, dict[str, Any]],
        children_map: dict[str, ChildRecord],
        is_image: Callable[[str], bool],
        fetch_base64: Callable[[dict[str, Any]], Awaitable[Optional[str]]],
        start_index: int,
    ) -> tuple[list[BlockGroup], set[str], int]:
        """Build comment thread + comment BlockGroups.

        Returns ``(block_groups, comment_referenced_ids, next_index)``.
        """
        block_groups: list[BlockGroup] = []
        block_group_index = start_index
        comment_referenced_ids: set[str] = set()

        for thread_comments in self._organize_issue_comments_to_threads(comments_data):
            if not thread_comments:
                continue

            thread_block_group_index = block_group_index
            thread_block_group = BlockGroup(
                id=str(uuid4()),
                index=thread_block_group_index,
                parent_index=0,
                name="Comments",
                type=GroupType.TEXT_SECTION,
                sub_type=GroupSubType.COMMENT_THREAD,
                description=f"Comments for issue {issue_key}" if issue_key else "Comments",
                source_group_id=f"{issue_id}_comments",
                weburl=weburl,
                requires_processing=False,
            )
            block_groups.append(thread_block_group)
            block_group_index += 1

            for comment in thread_comments:
                comment_id = str(comment.get("id", ""))
                raw_comment_html = comment.get("renderedBody") or rendered_body_by_id.get(comment_id, "")
                if not raw_comment_html:
                    continue

                c_referenced = extract_attachment_ids(raw_comment_html)
                comment_referenced_ids |= c_referenced
                comment_html, comment_inlined = await inline_images_as_base64(
                    raw_comment_html, attachments_by_id, is_image, fetch_base64
                )
                comment_data = comment_html
                comment_format = DataFormat.HTML
                if has_unknown_macro_placeholder(raw_comment_html):
                    fallback = self._markdown_from_raw_body(
                        comment.get("body"),
                        comment_html,
                        attachment_images_not_inlined(raw_comment_html, comment_inlined, attachments_by_id),
                    )
                    if fallback is not None:
                        self.logger.debug(
                            "Jira issue %s: rendered comment %s lost text to an unknown-macro "
                            "placeholder; indexing the raw comment instead",
                            issue_key or issue_id, comment_id,
                        )
                        comment_data = fallback
                        comment_format = DataFormat.MARKDOWN
                comment_children = [
                    children_map[i]
                    for i in children_map
                    if i in c_referenced and not is_image(i)
                ]

                if self.site_url and issue_key and comment_id:
                    comment_weburl = f"{self.site_url}/browse/{issue_key}?focusedCommentId={comment_id}"
                else:
                    comment_weburl = weburl

                author = comment.get("author", {})
                author_name = author.get("displayName", "Unknown")

                comment_block_group = BlockGroup(
                    id=str(uuid4()),
                    index=block_group_index,
                    parent_index=thread_block_group_index,
                    type=GroupType.TEXT_SECTION,
                    sub_type=GroupSubType.COMMENT,
                    name=f"Comment by {author_name}",
                    description=f"Comment by {author_name}",
                    source_group_id=comment_id,
                    data=comment_data,
                    format=comment_format,
                    weburl=comment_weburl,
                    requires_processing=True,
                    children_records=comment_children or None,
                )
                block_groups.append(comment_block_group)
                block_group_index += 1

        return block_groups, comment_referenced_ids, block_group_index

    async def _parse_issue_to_blocks(
        self,
        issue_data: dict[str, Any],
        issue_key: str,
        weburl: Optional[str],
        rendered_fields: dict[str, Any],
        comments_data: list[dict[str, Any]],
        attachment_children_map: Optional[dict[str, ChildRecord]] = None,
        *,
        restricted: bool = False,
    ) -> BlocksContainer:
        """Parse a Jira issue into a BlocksContainer from Jira's *rendered* HTML.

        Structure:
        - Description BlockGroup (index 0): the issue's rendered-HTML description with image
          attachments inlined as base64. children_records = non-image files linked in the
          description (not owned by a comment) plus any standalone attachments (attached to the
          issue but referenced nowhere).
        - One thread BlockGroup per comment thread (parent_index 0).
        - One comment BlockGroup per comment (sub_type COMMENT). children_records = non-image
          files linked in that comment; inline images are base64'd into the comment HTML.

        Routing rule (Jira renders image = ``<img>``, file = ``<a>``):
        - image → base64-inlined into the HTML it appears in; never a child.
        - non-image linked in a comment → child of that comment.
        - non-image linked only in the description → description child.
        - attachment referenced nowhere → description child.

        Fallback: Jira's renderer reads plain text containing ``{`` (a pasted JSON payload, for
        example) as a wiki macro and replaces it with an "Unknown macro" error, so that text is
        missing from the rendered HTML. When the description or a comment shows that
        placeholder, it is indexed as markdown converted from the raw ADF field instead.
        """
        if not weburl:
            raise ValueError("weburl is required when creating BlockGroup for issues")

        issue_id = issue_data.get("id", "")
        fields = issue_data.get("fields", {})
        issue_attachments = fields.get("attachment", []) or []
        resolved_issue_key = issue_key or issue_data.get("key", "") or ""
        issue_summary = fields.get("summary") or f"Issue {resolved_issue_key or issue_id}"
        issue_name = (
            f"[{resolved_issue_key}] {issue_summary}" if resolved_issue_key else issue_summary
        )
        children_map = attachment_children_map or {}

        attachments_by_id = {
            str(a.get("id")): a for a in issue_attachments if a.get("id") is not None
        }
        mime_by_id = {
            str(a.get("id")): str(a.get("mimeType", "")) for a in issue_attachments if a.get("id") is not None
        }

        def is_image(att_id: str) -> bool:
            return mime_by_id.get(att_id, "").startswith("image/")

        base64_cache: dict[str, Optional[str]] = {}

        async def fetch_base64(attachment: dict[str, Any]) -> Optional[str]:
            return await self._fetch_attachment_as_base64(attachment, base64_cache)

        # 1. Description BlockGroup (index 0). Children are assigned after comments are parsed,
        #    so a file linked in both a comment and the description is owned by the comment.
        description_block_group, desc_referenced = await self._build_description_block_group(
            issue_id, resolved_issue_key, issue_name, weburl,
            rendered_fields, attachments_by_id, is_image, fetch_base64,
            raw_description=fields.get("description"),
        )
        block_groups: list[BlockGroup] = [description_block_group]

        # 2. Comment thread + comment BlockGroups
        rendered_body_by_id = {
            str(c.get("id")): (c.get("body") or "")
            for c in ((rendered_fields.get("comment") or {}).get("comments") or [])
            if c.get("id") is not None
        }
        comment_referenced_ids: set[str] = set()
        # A comment restricted to a role or group would reach everyone who can open the issue,
        # unless this is that comment's own record (``restricted``).
        comments_data = [c for c in comments_data or [] if restricted or not c.get("visibility")]

        if comments_data:
            comment_bgs, comment_referenced_ids, _ = await self._build_comment_block_groups(
                issue_id, resolved_issue_key, weburl, comments_data,
                rendered_body_by_id, attachments_by_id, children_map,
                is_image, fetch_base64, start_index=1,
            )
            block_groups.extend(comment_bgs)

        # 3. Description children: non-image files linked only in the description (a comment,
        #    if it also links the file, owns it) plus standalone attachments referenced nowhere.
        all_referenced = desc_referenced | comment_referenced_ids
        description_child_ids: set[str] = set()
        for att_id in desc_referenced:
            if att_id in children_map and not is_image(att_id) and att_id not in comment_referenced_ids:
                description_child_ids.add(att_id)
        for att_id in children_map:
            if att_id not in all_referenced:
                description_child_ids.add(att_id)

        description_children = [children_map[i] for i in children_map if i in description_child_ids]
        if description_children:
            description_block_group.children_records = description_children

        # Wire BlockGroup parent/child indices
        blockgroup_children_map: dict[int, list[int]] = defaultdict(list)
        for bg in block_groups:
            if bg.parent_index is not None:
                blockgroup_children_map[bg.parent_index].append(bg.index)

        for bg in block_groups:
            child_bg_indices = sorted(blockgroup_children_map.get(bg.index, []))
            if child_bg_indices:
                bg.children = BlockGroupChildren.from_indices(
                    block_indices=[],
                    block_group_indices=child_bg_indices,
                )

        return BlocksContainer(blocks=[], block_groups=block_groups)

    async def _process_issue_attachments_for_children(
        self,
        attachments_data: list[dict[str, Any]],
        issue_id: str,
        issue_node_id: str,
        project_id: str,
        issue_weburl: Optional[str],
        issue_fields: Optional[dict[str, Any]] = None,
        rendered_fields: dict[str, Any] | None = None,
    ) -> dict[str, ChildRecord]:
        """
        Process issue attachments and create ChildRecords for TableRowMetadata.
        Creates FileRecords if they don't exist (for new attachments added after sync).

        New inline image attachments are not created as FileRecords (same rule as sync).
        Previously created FileRecords remain and are still mapped for children_records.

        Returns a MAP of attachment_id -> ChildRecord for proper mapping to description/comments.

        Args:
            attachments_data: List of attachment data from Jira API
            issue_id: Issue external ID
            issue_node_id: Internal record ID of issue
            project_id: Project ID for external_record_group_id
            issue_weburl: Issue web URL (used as weburl for FileRecords)
            issue_fields: Issue ``fields`` (description/comment/attachment) for inline detection

        Returns:
            Dict mapping attachment_id -> ChildRecord for proper location assignment
        """
        attachment_children_map: dict[str, ChildRecord] = {}
        new_file_records: list[tuple[FileRecord, list[Permission]]] = []

        resolve_fields = issue_fields if issue_fields is not None else {"attachment": attachments_data}
        inline_image_ids = self._resolve_inline_image_attachment_ids(resolve_fields, rendered_fields)

        for attachment in attachments_data:
            try:
                attachment_id = attachment.get("id", "")
                if not attachment_id:
                    continue

                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=f"attachment_{attachment_id}",
                )

                # Forward-only: do not create FileRecords for new inline images.
                if not existing_record and str(attachment_id) in inline_image_ids:
                    self.logger.debug(
                        "Skipping new inline image attachment %s on issue %s (stream)",
                        attachment_id,
                        issue_id,
                    )
                    continue

                # Create FileRecord if it doesn't exist (new attachment added after sync)
                if not existing_record:
                    filename, mime_type, file_size, created_at = self._parse_attachment_metadata(attachment)

                    # Create FileRecord using helper method
                    file_record = self._create_attachment_file_record(
                        attachment_id=str(attachment_id),
                        filename=filename,
                        mime_type=mime_type,
                        file_size=file_size,
                        created_at=created_at,
                        parent_issue_id=issue_id,
                        parent_node_id=issue_node_id,
                        project_id=project_id,
                        weburl=issue_weburl,
                        authored_by=atlassian_person(attachment.get("author")),
                    )

                    new_file_records.append((file_record, []))
                    existing_record = file_record

                if existing_record:
                    attachment_children_map[str(attachment_id)] = ChildRecord(
                        child_type=ChildType.RECORD,
                        child_id=existing_record.id,
                        child_name=existing_record.record_name
                    )

            except Exception as e:
                attachment_id = attachment.get("id", "unknown")
                log_skipped_part(self.logger, e, f"❌ Error processing issue attachment {attachment_id} for children_records: {e}")
                continue

        # Save any new FileRecords
        if new_file_records:
            await self.data_entities_processor.on_new_records(new_file_records)
            self.logger.debug(f"📎 Created {len(new_file_records)} new FileRecords for attachments added after sync")

        return attachment_children_map

    def _rate_limit_delay(self, response: Any, attempt: int) -> float:
        """Seconds to wait before retrying a Jira 429. Honor ``Retry-After`` (Jira Cloud returns
        seconds) as a FLOOR when present — never wait less than Jira asked — otherwise use
        exponential backoff from a 2s base (jittered). Capped at ``RATE_LIMIT_MAX_DELAY_SEC`` so a
        very large Retry-After can't stall the sync (the call then fails this run and resumes /
        skip-preserves next sync). Ref: https://developer.atlassian.com/cloud/jira/platform/rate-limiting/
        """
        headers = getattr(response, "headers", None) or {}
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if retry_after is not None:
            try:
                # Honor Retry-After exactly (as a floor); do not jitter it below what Jira asked.
                return min(float(retry_after), RATE_LIMIT_MAX_DELAY_SEC)
            except (ValueError, TypeError):
                pass
        base = 2.0 * (2 ** attempt)  # exponential backoff, 2s base, doubling per attempt
        return min(base * random.uniform(0.7, 1.3), RATE_LIMIT_MAX_DELAY_SEC)

    async def _call_with_retry(
        self,
        call: Callable[[JiraDataSource], Awaitable[Any]],
        ctx: str,
        max_attempts: int = 4,
        *,
        retry_throttled: bool = True,
    ) -> Any:
        """Invoke a read-only Jira datasource call, retrying transient transport errors AND HTTP
        429 (honoring Retry-After via :meth:`_rate_limit_delay`). ``call`` receives a fresh
        datasource and returns the response coroutine; it MUST be an idempotent read — a GET, or
        a read-only POST such as ``bulkfetch`` — so replay is safe. Returns the final response
        (which may still be non-OK — e.g. a 429 that survived all attempts, for the caller to
        handle); raises only when every attempt hit a transport error. With ``retry_throttled`` false a 429 or 503
        is returned at once: a background read must not wait out, or add to, a quota the sync needs.
        """
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                datasource = await self._get_fresh_datasource()
                response = await call(datasource)
            except (
                httpx.RemoteProtocolError,
                httpx.ReadError,
                httpx.WriteError,
                httpx.ConnectError,
                httpx.PoolTimeout,
                httpx.ReadTimeout,
            ) as e:
                last_exc = e
                if attempt == max_attempts - 1:
                    break
                backoff = 0.5 * (2 ** attempt)  # 0.5s, 1.0s, ...
                self.logger.warning(
                    # The type too: httpx timeouts usually carry no text.
                    "Transient transport error (%s, attempt %s/%s): %s: %s — retrying in %.1fs",
                    ctx, attempt + 1, max_attempts, type(e).__name__, e, backoff,
                )
                await asyncio.sleep(backoff)
                continue

            retryable = (
                response.status == HttpStatusCode.TOO_MANY_REQUESTS.value
                or response.status in RETRYABLE_SERVER_STATUSES
            ) and (retry_throttled or response.status not in THROTTLED_STATUSES)
            if retryable and attempt < max_attempts - 1:
                delay = self._rate_limit_delay(response, attempt)
                self.logger.warning(
                    "Jira answered %s (%s, attempt %s/%s): waiting %.1fs",
                    response.status, ctx, attempt + 1, max_attempts, delay,
                )
                if response.status == HttpStatusCode.TOO_MANY_REQUESTS.value:
                    report_throttled(delay)
                await asyncio.sleep(delay)
                continue

            return response

        # Re-raised bare: to_stream_error reads the status/timeout off the SDK
        # exception itself and does not walk __cause__, so wrapping it here would
        # turn a 504-worthy ReadTimeout into a generic 500.
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Failed {ctx} after {max_attempts} attempts")

    async def _search_issues_with_retry(
        self,
        *,
        project_key: str,
        jql: str,
        next_page_token: str | None,
        max_results: int,
        fields: list[str],
        expand: str | None = None,
        max_attempts: int = 4,
    ) -> Any:
        """Search Jira issues with transport + 429 retry (see :meth:`_call_with_retry`)."""
        return await self._call_with_retry(
            lambda ds: ds.search_and_reconsile_issues_using_jql_post(
                jql=jql,
                maxResults=max_results,
                nextPageToken=next_page_token,
                fields=fields,
                expand=expand,
            ),
            ctx=f"searching issues for project {project_key}",
            max_attempts=max_attempts,
        )

    async def _get_issue_with_retry(
        self,
        issue_id: str,
        fields: list[str],
        expand: list[str] | None = None,
        max_attempts: int = 4,
    ) -> Any:
        """Fetch a Jira issue with transport + 429 retry (see :meth:`_call_with_retry`)."""
        return await self._call_with_retry(
            lambda ds: ds.get_issue(issueIdOrKey=issue_id, fields=fields, expand=expand),
            ctx=f"fetching issue {issue_id}",
            max_attempts=max_attempts,
        )

    def _refuse_if_moved(self, record: Record, issue_id: str, issue_data: dict[str, Any]) -> None:
        """The record still carries the readers of the project it was synced from. Once the
        issue has moved, its content is not theirs to read until a sync has re-filed it."""
        current_project_id = self._issue_project_id(issue_data)
        stored_project_id = str(record.external_record_group_id or "")
        if current_project_id and stored_project_id and current_project_id != stored_project_id:
            self.logger.warning(
                "Issue %s moved from project %s to project %s since it was synced; not serving it",
                issue_id, stored_project_id, current_project_id,
            )
            raise not_found_at_source(self.display_name)

    async def _process_comment_blockgroups_for_streaming(self, record: Record) -> bytes:
        """A restricted comment's own content: its issue's title, then the comment."""
        issue_id = str(record.parent_external_record_id or "")
        comment_id = record.external_record_id.removeprefix(COMMENT_RECORD_PREFIX)
        response = await self._get_issue_with_retry(
            issue_id=issue_id, fields=["summary", "attachment", "project", "comment", "description"])
        if response.status == HttpStatusCode.NOT_FOUND.value:
            raise not_found_at_source(self.display_name)
        if response.status != HttpStatusCode.OK.value:
            raise map_source_status(response.status, connector=self.display_name)
        issue_data = response.json()
        if not issue_data:
            raise not_found_at_source(self.display_name)
        self._refuse_if_moved(record, issue_id, issue_data)

        response = await self._call_with_retry(
            lambda ds: ds.get_comment(issueIdOrKey=issue_id, id=comment_id, expand="renderedBody"),
            ctx=f"reading comment {comment_id} of issue {issue_id}",
        )
        if response.status == HttpStatusCode.NOT_FOUND.value:
            raise not_found_at_source(self.display_name)
        if response.status != HttpStatusCode.OK.value:
            raise map_source_status(response.status, connector=self.display_name)
        comment = self._safe_json_parse(response, f"comment {comment_id} of issue {issue_id}")
        if not isinstance(comment, dict) or str(comment.get("id")) != comment_id:
            raise not_found_at_source(self.display_name)

        # A file attached in a restricted comment takes that comment's restriction ("If attachments are added in private
        # comments, the comment-level restriction will be applied", GET /rest/api/3/attachment/content/{id},
        # https://dac-static.atlassian.com/cloud/jira/platform/swagger-v3.v3.json). One that another restricted comment
        # shows, alone or with this one, may be restricted to other people, so it is not shown here (its record is left
        # out the same way); a failure to read the comments fails the request.
        fields = await self._with_every_comment(issue_id, issue_data.get("fields") or {})
        hidden = await self._attachment_ids_hidden_by_comments(issue_id, fields)
        fields = {k: v for k, v in fields.items() if k in ("summary", "attachment", "project")}
        fields["attachment"] = [
            a for a in fields.get("attachment") or []
            if not (isinstance(a, dict) and str(a.get("id")) in hidden) or hidden[str(a.get("id"))] == {comment_id}
        ]
        issue_data = {**issue_data, "fields": fields}

        issue_key = issue_data.get("key", "")
        weburl = f"{self.site_url}/browse/{issue_key}" if self.site_url and issue_key else record.weburl
        blocks = await self._parse_issue_to_blocks(
            issue_data=issue_data, issue_key=issue_key, weburl=weburl, rendered_fields={},
            comments_data=[comment], restricted=True,
        )
        return blocks.model_dump_json(indent=2).encode("utf-8")

    async def _process_issue_blockgroups_for_streaming(self, record: Record) -> bytes:
        """
        Process issue BlockGroups for streaming by creating BlocksContainer on-demand.

        This function:
        1. Fetches issue data from Jira API (including comments, attachments)
        2. Fetches related FileRecords from database (for ChildRecords)
        3. Creates new FileRecords if any new attachments/files added since sync
        4. Parses issue to BlocksContainer with Description and Thread BlockGroups
        5. Serializes BlocksContainer to JSON bytes for streaming

        Args:
            record: TicketRecord to stream

        Returns:
            bytes: Serialized BlocksContainer as JSON bytes

        Raises:
            Exception: If issue data cannot be fetched or processed
        """
        issue_id = record.external_record_id

        # Fetch issue with comments. The httpx pool occasionally hands out a
        # keep-alive socket that the LB/proxy has already half-closed, raising
        # ``RemoteProtocolError`` ("Server disconnected without sending a response")
        # before any HTTP response is received. Retry via ``_get_issue_with_retry``.
        response = await self._get_issue_with_retry(
            issue_id=issue_id,
            fields=["summary", "description", "attachment", "comment", "project"],
            expand=["renderedFields"],
        )

        if response.status == HttpStatusCode.NOT_FOUND.value:
            # Streamed after the source issue was deleted. Return a clean 404, not a 500.
            self.logger.warning(
                f"Issue {issue_id} not found at source (record {record.external_record_id}) "
                "— likely deleted in Jira"
            )
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"Issue {issue_id} no longer exists in Jira (deleted)",
            )

        if response.status != HttpStatusCode.OK.value:
            self.logger.warning(
                "Failed to fetch issue %s for streaming: HTTP %s",
                issue_id, response.status,
            )
            raise map_source_status(response.status, connector=self.display_name)

        issue_data = response.json()
        if not issue_data:
            raise not_found_at_source(self.display_name)

        fields = issue_data.get("fields", {})

        self._refuse_if_moved(record, issue_id, issue_data)

        # Get issue key from API response
        issue_key = issue_data.get("key", "")

        # Build issue weburl
        if self.site_url and issue_key:
            issue_weburl = f"{self.site_url}/browse/{issue_key}"
        else:
            issue_weburl = record.weburl

        # Get attachments and comments from issue data
        attachments_data = fields.get("attachment", [])

        fields = await self._with_every_comment(issue_id, fields)

        # The content is served to everyone who can open the issue, so a comment only some
        # of them may read is left out, and so is a file attached in one. A failure to read
        # the comments fails the request rather than serving what may be restricted.
        hidden_attachment_ids = await self._attachment_ids_hidden_by_comments(
            issue_id, fields, issue_data.get("renderedFields") or {},
        )
        if hidden_attachment_ids:
            attachments_data = [
                a for a in attachments_data
                if not (isinstance(a, dict) and str(a.get("id")) in hidden_attachment_ids)
            ]
        comments_data = self._comments_the_text_shows(fields) or []

        # Resolve project for new attachment FileRecords (see DC streaming path).
        project_id = record.external_record_group_id or ""
        if not project_id:
            project = fields.get("project") or {}
            project_id = project.get("id") or ""

        # Fetch child records from database - get map of attachment_id -> ChildRecord.
        # Also creates FileRecords for any attachments added since the last sync.
        attachment_children_map: dict[str, ChildRecord] = {}
        if attachments_data:
            attachment_children_map = await self._process_issue_attachments_for_children(
                attachments_data=attachments_data,
                issue_id=issue_id,
                issue_node_id=record.id,
                project_id=project_id,
                issue_weburl=issue_weburl,
                issue_fields=fields,
                rendered_fields=issue_data.get("renderedFields") or {},
            )

        # Parse issue to BlocksContainer from Jira's rendered HTML (renderedFields).
        rendered_fields = issue_data.get("renderedFields") or {}
        blocks_container = await self._parse_issue_to_blocks(
            issue_data=issue_data,
            issue_key=issue_key,
            weburl=issue_weburl,
            rendered_fields=rendered_fields,
            comments_data=comments_data,
            attachment_children_map=attachment_children_map if attachment_children_map else None,
        )

        # Serialize BlocksContainer to JSON bytes
        blocks_json = blocks_container.model_dump_json(indent=2)
        return blocks_json.encode('utf-8')

    # ============================================================================
    # Media & Streaming
    # ============================================================================

    async def _fetch_attachment_as_base64(
        self,
        attachment: dict[str, Any],
        cache: dict[str, Optional[str]],
    ) -> Optional[str]:
        """Fetch an image attachment and return it as a base64 ``data:`` URI (or ``None``).

        The rendered HTML gives us the exact numeric attachment id, so no filename matching is
        needed — ``attachment`` is the resolved metadata dict from ``fields.attachment``. Only
        images are inlined (for multimodal indexing); non-image files are represented as child
        FILE records instead. Oversized images (metadata size or actual bytes over
        ``MAX_INLINE_IMAGE_BYTES``) and fetch failures return ``None`` so the caller keeps the
        alt text rather than a data URI. ``cache`` memoises per-issue results (including
        ``None``) so an image reused across the description and comments is fetched once.
        """
        att_id = str(attachment.get("id", ""))
        if att_id in cache:
            return cache[att_id]

        result: Optional[str] = None
        try:
            mime_type = str(attachment.get("mimeType", ""))
            if not mime_type.startswith("image/"):
                cache[att_id] = None
                return None

            size_bytes = int(attachment.get("size") or 0)
            if size_bytes and size_bytes > MAX_INLINE_IMAGE_BYTES:
                self.logger.debug(f"Skipping large inline image {att_id} ({size_bytes} bytes) — not inlined")
                cache[att_id] = None
                return None

            datasource = await self._get_fresh_datasource()
            content_response = await datasource.get_attachment_content(id=attachment.get("id"), redirect=False)
            if content_response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"⚠️ Failed to fetch attachment content {att_id}: {content_response.status}")
                cache[att_id] = None
                return None

            content_bytes = content_response.bytes()
            if len(content_bytes) > MAX_INLINE_IMAGE_BYTES:
                self.logger.debug(f"Skipping large inline image {att_id} ({len(content_bytes)} bytes) — not inlined")
                cache[att_id] = None
                return None

            result = f"data:{mime_type};base64,{base64.b64encode(content_bytes).decode('utf-8')}"
        except Exception as e:
            self.logger.warning(f"⚠️ Error fetching inline image attachment {att_id}: {e}")
            result = None

        cache[att_id] = result
        return result

    def _parse_attachment_metadata(self, attachment: dict[str, Any]) -> tuple[str, str, int, int]:
        """Extract ``(filename, mime_type, file_size, created_at_ms)`` from a Jira attachment dict."""
        created_str = attachment.get("created")
        return (
            attachment.get("filename", "unknown"),
            attachment.get("mimeType", MimeTypes.UNKNOWN.value),
            attachment.get("size", 0),
            self._parse_jira_timestamp(created_str) if created_str else 0,
        )

    def _create_attachment_file_record(
        self,
        attachment_id: str,
        filename: str,
        mime_type: str,
        file_size: int,
        created_at: int,
        parent_issue_id: str,
        parent_node_id: Optional[str],
        project_id: str,
        weburl: Optional[str],
        record_id: Optional[str] = None,
        version: int = 0,
        external_id_prefix: str = "attachment_",
        skip_filter_check: bool = False,
        authored_by: SourcePerson | None = None,
    ) -> FileRecord:
        """
        Create a FileRecord for an attachment with consistent settings.

        This helper consolidates FileRecord creation logic to avoid duplication
        and ensure consistency across sync, streaming, and reindexing flows.

        Args:
            skip_filter_check: If True, skip filter checks (used during reindexing).
                              If False, apply indexing filter checks (default for sync/streaming).

        Returns:
            FileRecord with consistent field settings
        """
        # Extract extension from filename and resolve MIME type
        extension = normalize_file_extension(
            filename.rsplit(".", 1)[-1] if "." in filename else None
        )
        resolved_mime_type = get_mime_type_for_extension(
            extension,
            fallback=mime_type or MimeTypes.UNKNOWN.value,
        )

        # Build external_record_id
        external_record_id = f"{external_id_prefix}{attachment_id}"

        file_record = FileRecord(
            id=record_id or new_record_id(self.connector_id, external_record_id),
            org_id=self.data_entities_processor.org_id,
            record_name=filename,
            record_type=RecordType.FILE,
            external_record_id=external_record_id,
            external_revision_id=str(created_at) if created_at else None,
            parent_external_record_id=parent_issue_id,
            parent_record_type=RecordType.TICKET,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            origin=OriginTypes.CONNECTOR,
            version=version,
            mime_type=resolved_mime_type,
            extension=extension or None,
            size_in_bytes=file_size,
            record_group_type=RecordGroupType.PROJECT,
            external_record_group_id=project_id,
            created_at=created_at or get_epoch_timestamp_in_ms(),
            updated_at=created_at or get_epoch_timestamp_in_ms(),
            source_created_at=created_at,
            source_updated_at=created_at,
            weburl=weburl,
            inherit_permissions=True,
            is_file=True,
            is_dependent_node=True,
            parent_node_id=parent_node_id,
            authored_by=authored_by,
        )

        # Set indexing status based on filters (if loaded and not skipping filter check)
        # Skip filter check during reindexing to allow reindexing regardless of filter settings
        if not skip_filter_check and self.indexing_filters and not self.indexing_filters.is_enabled(IndexingFilterKey.ISSUE_ATTACHMENTS):
            file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

        return file_record

    # ============================================================================
    # Utility Methods
    # ============================================================================

    def _parse_jira_timestamp(self, timestamp_str: Optional[str]) -> int:
        """
        Parse Jira timestamp to epoch milliseconds.

        Supports multiple Jira timestamp formats:
        - With milliseconds: 2024-01-15T10:30:45.123+0000
        - Without milliseconds: 2024-01-15T10:30:45+0000
        - ISO format with colon in timezone: 2024-01-15T10:30:45.123+00:00
        - Z suffix: 2024-01-15T10:30:45.123Z
        """
        if not timestamp_str:
            return 0

        # Normalize to ISO format that fromisoformat() can handle
        # Replace Z with +00:00, and +0000/-0000 with +00:00/-00:00
        normalized = timestamp_str.replace('Z', '+00:00')
        # Convert +0000 or -0000 format to +00:00 or -00:00 (fromisoformat requires colon)
        normalized = re.sub(r'([+-])(\d{2})(\d{2})$', r'\1\2:\3', normalized)

        try:
            dt = datetime.fromisoformat(normalized)
            return int(dt.timestamp() * 1000)
        except (ValueError, AttributeError):
            # Fallback to strptime for edge cases (requires +0000 format, not +00:00)
            normalized_strptime = re.sub(r'([+-])(\d{2}):(\d{2})$', r'\1\2\3', normalized)
            for fmt in ["%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"]:
                try:
                    dt = datetime.strptime(normalized_strptime, fmt)
                    return int(dt.timestamp() * 1000)
                except ValueError:
                    continue

        self.logger.warning(f"⚠️ Failed to parse timestamp '{timestamp_str}'")
        return 0

    def _safe_json_parse(self, response, context: str = "API response") -> Optional[dict[str, Any]]:
        """
        Safely parse JSON response with error handling.

        Args:
            response: HTTP response object with .json() method
            context: Description of what we're parsing for error messages

        Returns:
            Parsed JSON as dict, or None if parsing fails
        """
        try:
            return response.json()
        except Exception as e:
            log_skipped_part(self.logger, e, f"❌ Failed to parse JSON from {context}: {e}")
            return None

    async def handle_webhook_notification(self, notification: dict) -> None:
        pass

    # ============================================================================
    # Public API Methods
    # ============================================================================

    async def get_signed_url(self, record: Record) -> str:
        """Create a signed URL for a specific record"""
        return ""

    async def test_connection_and_access(self) -> bool:
        """Test connection and access to Jira using DataSource.

        Used only on the sync HTTP setup path, which shows the text of a ConnectorInitError and maps False → FE error.
        No inbox notification here (avoids duplicate alerts with the API response).
        """
        try:
            # init() always runs (and must succeed) before this in the connector setup
            # flow, so the client/datasource are already built — fail fast if not,
            # rather than re-initializing (mirrors the Confluence connector).
            if not self.data_source:
                self.logger.error("Jira connector not initialized")
                return False

            # Test by fetching user info (simple API call)
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_current_user()
            if response.status != HttpStatusCode.OK.value:
                raise jira_connection_error(response.status, self.site_url, "Check the email and API token, or reconnect the OAuth app.")
            return True
        except ConnectorInitError:
            raise  # it says why; the caller logs it
        except Exception as e:
            if is_source_outage(e):
                raise
            self.logger.error(f"❌ Connection test failed: {e}")
            return False

    async def run_incremental_sync(self) -> None:
        """Run incremental sync - calls run_sync which handles incremental logic"""
        await self.run_sync()

    async def cleanup(self) -> None:
        """Cleanup resources - close HTTP client connections properly"""
        try:
            self.logger.info("Cleaning up Jira connector resources")

            # Close HTTP client properly BEFORE event loop closes
            # This prevents Windows asyncio "Event loop is closed" errors
            if self.external_client:
                try:
                    internal_client = self.external_client.get_client()
                    if internal_client and hasattr(internal_client, 'close'):
                        await internal_client.close()
                        self.logger.debug("Closed Jira HTTP client connection")
                except Exception as e:
                    # Swallow errors during shutdown - client may already be closed
                    self.logger.debug(f"Error closing Jira client (may be expected during shutdown): {e}")
                finally:
                    self.external_client = None

            # Clear data source reference
            self.data_source = None

            self.logger.info("Jira connector cleanup completed")
        except Exception as e:
            self.logger.warning(f"Error during cleanup: {e}")

    async def _stream_attachment_content(
        self, attachment_id: str, external_record_id: str
    ) -> AsyncGenerator[bytes, None]:
        """Stream a Jira attachment's bytes in chunks (large-file safe) rather than buffering
        the whole file in memory. Delegates to the datasource's streaming download.

        A non-success source status surfaces as ``httpx.HTTPStatusError`` on the first
        chunk, which the caller primes before returning the response — so the mapped
        status still reaches the client rather than truncating a committed 200.
        """
        try:
            datasource = await self._get_fresh_datasource()
            async for chunk in datasource.download_attachment_content(attachment_id=attachment_id):
                yield chunk
        except HTTPException:
            raise
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == HttpStatusCode.NOT_FOUND.value:
                self.logger.warning(
                    f"Attachment {attachment_id} not found at source "
                    f"(record {external_record_id}) — likely deleted in Jira"
                )
            raise map_source_status(status, connector=self.display_name) from e
        except Exception as e:
            self.logger.error(
                f"Error streaming attachment {attachment_id} (record {external_record_id}): {e}"
            )
            raise to_stream_error(e, connector=self.display_name) from e

    async def stream_record(self, record: Record) -> StreamingResponse:
        """
        Stream record content (issue, comment, or attachment).
        """
        if record.is_placeholder:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=(
                    f"Cannot stream placeholder record {record.external_record_id}: "
                    "it is a stub for an out-of-scope ancestor and has no content"
                ),
            )
        try:
            if is_work_period(record):
                return await stream_work_period(self.data_entities_processor, record)

            if not self.data_source:
                await self.init()

            if record.record_type in (RecordType.TICKET, RecordType.COMMENT):
                # Stream BlocksContainer as JSON
                content_bytes = await (
                    self._process_issue_blockgroups_for_streaming(record) if record.record_type == RecordType.TICKET
                    else self._process_comment_blockgroups_for_streaming(record)
                )

                return StreamingResponse(
                    iter([content_bytes]),
                    media_type=MimeTypes.BLOCKS.value,
                    headers={
                        "Content-Disposition": f'inline; filename="{record.external_record_id}.json"'
                    }
                )

            elif record.record_type == RecordType.FILE:
                # Stream attachment content in chunks — never buffer the whole file in memory.
                attachment_id = record.external_record_id.replace("attachment_", "")

                # Determine filename from record name
                filename = record.record_name if hasattr(record, 'record_name') else f"attachment_{attachment_id}"

                # Replace non-ASCII characters to avoid latin-1 encoding errors
                safe_filename = sanitize_filename_for_content_disposition(
                    filename,
                    fallback=f"attachment_{attachment_id}"
                )
                encoded_filename = quote(filename)

                # Jira requires UTF-8 encoded filename in addition to the safe filename
                additional_headers = {
                    "Content-Disposition": f'attachment; filename="{safe_filename}"; filename*=UTF-8\'\'{encoded_filename}'
                }

                # Prime the first chunk so a source-404 (deleted attachment) surfaces as a
                # clean 404 here — once the stream starts, 200 headers are already sent and
                # the status can no longer change (which is why a mid-stream raise tracebacks).
                attachment_stream = self._stream_attachment_content(attachment_id, record.external_record_id)
                try:
                    first_chunk = await attachment_stream.__anext__()
                except StopAsyncIteration:
                    first_chunk = b""

                async def _attachment_body() -> AsyncGenerator[bytes, None]:
                    yield first_chunk
                    async for chunk in attachment_stream:
                        yield chunk

                return create_stream_record_response(
                    _attachment_body(),
                    filename=filename,
                    mime_type=record.mime_type if hasattr(record, 'mime_type') else MimeTypes.UNKNOWN.value,
                    fallback_filename=f"attachment_{attachment_id}",
                    additional_headers=additional_headers
                )

            else:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=f"Unsupported record type for streaming: {record.record_type}",
                )

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(
                f"Error streaming record {record.external_record_id} ({record.record_type}): {e}"
            )
            raise to_stream_error(e, connector=self.display_name) from e

    # ============================================================================
    # Reindexing
    # ============================================================================

    async def reindex_records(self, record_results: list[Record]) -> None:
        """Reindex a list of Jira records.

        This method:
        1. For each record, checks if it has been updated at the source
        2. If updated, upserts the record in DB
        3. Publishes reindex events for all records via data_entities_processor
        4. Skips reindex for records that are not properly typed (base Record class)"""
        try:
            if not record_results:
                return

            self.logger.debug(f"Starting reindex for {len(record_results)} Jira records")

            # Ensure external clients are initialized
            if not self.data_source:
                raise Exception("DataSource not initialized. Call init() first.")
            await self._discover_work_field_ids()

            # Resolve emails against the synced user directory once. Jira's issue GET usually
            # omits emailAddress, so without this the reindex path would null out already-resolved
            # creator/reporter/assignee emails (and degrade the ticket-user edges). A failed read raises:
            # an empty directory would take every issue's own grants away.
            synced_users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
            synced_user_by_account_id: dict[str, AppUser] = {
                u.source_user_id: u for u in synced_users if u.source_user_id
            }

            # Check records at source for updates
            updated_records = []
            non_updated_records = []
            # Each project's issue security is read once per reindex, not once per issue.
            security_by_project: dict[str, IssueSecurityContext] = {}

            for record in record_results:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(
                        record, synced_user_by_account_id, security_by_project
                    )
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue

            # Update DB only for records that changed at source
            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records)
                self.logger.debug(f"Updated {len(updated_records)} records in DB that changed at source")

            # Publish reindex events for non updated records
            if non_updated_records:
                reindexable_records = []
                skipped_count = 0

                for record in non_updated_records:
                    # Only reindex properly typed records (TicketRecord, FileRecord)
                    # Check if it's a subclass of Record but not the base Record class itself
                    record_class_name = type(record).__name__
                    if record_class_name != 'Record':
                        reindexable_records.append(record)
                    else:
                        self.logger.warning(
                            f"Record {record.id} ({record.record_type}) is base Record class "
                            f"(not properly typed), skipping reindex"
                        )
                        skipped_count += 1

                if reindexable_records:
                    try:
                        await self.data_entities_processor.reindex_existing_records(reindexable_records)
                        self.logger.debug(f"Published reindex events for {len(reindexable_records)} records")
                    except NotImplementedError as e:
                        self.logger.warning(
                            f"Cannot reindex records - to_kafka_record not implemented: {e}"
                        )

                if skipped_count > 0:
                    self.logger.warning(f"Skipped reindex for {skipped_count} records that are not properly typed")

        except Exception as e:
            self.logger.error(f"Error during Jira reindex: {e}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self,
        record: Record,
        synced_user_by_account_id: Optional[dict[str, "AppUser"]] = None,
        security_by_project: Optional[dict[str, IssueSecurityContext]] = None,
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch record from source and return data for reindexing.

        Only a restricted comment is a record of its own; the others are Blocks within the
        issue's BlocksContainer. A comment record is re-indexed as stored: its issue's sync keeps
        it current, and the issue's reindex leaves an issue with restricted comments to that sync.
        """
        try:
            if record.record_type == RecordType.COMMENT:
                return None
            if record.record_type == RecordType.TICKET:
                return await self._check_and_fetch_updated_issue(
                    record, synced_user_by_account_id, security_by_project
                )
            elif record.record_type == RecordType.FILE:
                return await self._check_and_fetch_updated_attachment(record)
            elif is_work_period(record):
                # Refreshed by every sync from the versions and issues it reads; its content is what is stored.
                return None
            else:
                self.logger.warning(f"Unsupported record type for reindex: {record.record_type}")
                return None

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
            return None

    async def _check_and_fetch_updated_issue(
        self,
        record: Record,
        synced_user_by_account_id: Optional[dict[str, "AppUser"]] = None,
        security_by_project: Optional[dict[str, IssueSecurityContext]] = None,
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch issue from source for reindexing."""
        try:
            # Load indexing filters if not already loaded (needed for reindexing context)
            if self.indexing_filters is None:
                _, self.indexing_filters = await load_connector_filters(
                    self.config_service,
                    "jira",
                    self.connector_id,
                    self.logger
                )

            issue_id = record.external_record_id

            # Fetch issue from source
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_issue(
                issueIdOrKey=issue_id,
                expand=[]
            )

            if response.status in (
                HttpStatusCode.NOT_FOUND.value,
                HttpStatusCode.GONE.value,
                HttpStatusCode.BAD_REQUEST.value,
            ):
                self.logger.warning(f"Issue {issue_id} not found at source, may have been deleted")
                return None

            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"Failed to fetch issue {issue_id}: HTTP {response.status}")
                return None

            issue = response.json()
            fields = issue.get("fields", {})

            # A reindex keeps the record under its stored project. An issue that has moved
            # is left to the sync, which re-files it or removes it.
            current_project_id = self._issue_project_id(issue)
            stored_project_id = str(getattr(record, "external_record_group_id", None) or "")
            if current_project_id and stored_project_id and current_project_id != stored_project_id:
                self.logger.debug(
                    "Issue %s moved to project %s since it was synced; left for the next sync", issue_id, current_project_id
                )
                return None

            # Check if updated timestamp changed
            current_updated_at = self._parse_jira_timestamp(fields.get("updated")) if fields.get("updated") else 0

            # Compare with stored timestamp
            if hasattr(record, 'source_updated_at') and record.source_updated_at == current_updated_at:
                self.logger.debug(f"Issue {issue_id} has not changed at source")
                return None

            self.logger.debug(f"Issue {issue_id} has changed at source (timestamp: {record.source_updated_at if hasattr(record, 'source_updated_at') else 'N/A'} -> {current_updated_at})")

            # A reindex does not rebuild comment records (it has not read the roles, groups and product
            # access a sync reads): an issue that has or had a restricted comment leaves them to the next
            # sync. Its own access (a level set or cleared, its holders) is applied now, so no one the source
            # just removed keeps reading it; it keeps its stored timestamp so that sync still reads it as
            # changed and writes the comment records. Those inherit from the issue, so they close with it.
            comments_wait = False
            comments_read = isinstance(fields.get("comment"), dict)
            try:
                fields = await self._with_every_comment(issue_id, fields)
            except Exception as e:
                if self._enforces_issue_security:
                    raise
                comments_read = False
                error_class.log_failure(self.logger, "jira.reindex.comments_unread", e, level=logging.INFO,
                                        include_error_text=False, connector_id=self.connector_id, record_id=record.id)
            shown_comments = self._comments_the_text_shows(fields) if comments_read else None
            commenters, commenters_unlinked = self._commenters_shown(fields) if comments_read else (None, 0)
            if self._enforces_issue_security:
                comment_field = fields.get("comment")
                comments = comment_field.get("comments") or [] if isinstance(comment_field, dict) else []
                comments_wait = any(is_restricted_comment(c) for c in comments if isinstance(c, dict)) or \
                    bool(await self._stored_comment_records(issue_id))

            # Resolve creator/reporter/assignee emails from the synced user directory first
            # (Jira's issue GET usually omits emailAddress); an inline emailAddress, when present,
            # overrides. A shallow copy so inline overrides don't mutate the shared map.
            user_by_account_id: dict[str, AppUser] = dict(synced_user_by_account_id or {})
            for user_field in ["creator", "reporter", "assignee"]:
                user_obj = fields.get(user_field) or {}
                account_id = user_obj.get("accountId")
                email = user_obj.get("emailAddress")
                if account_id and email:
                    user_by_account_id[account_id] = AppUser(
                        id="",
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        email=email,
                        full_name=user_obj.get("displayName") or email,
                        source_user_id=account_id
                    )

            # Get project info
            project = fields.get("project") or {}
            project_id = project.get("id", "")

            # Increment version
            version = record.version + 1 if hasattr(record, 'version') else 1
            # A level set since the last sync arrives only with the issue, and the next sync
            # skips an issue whose timestamp this write already stored.
            project_ref = project.get("key") or project_id
            security = (security_by_project or {}).get(project_ref)
            if security is None:
                security = await self._attach_browse_holders(
                    await self._load_issue_security(project_ref, cached=False),
                    project_ref, fresh=True,
                )
                if security_by_project is not None:
                    security_by_project[project_ref] = security
            picked_groups: set[str] = set()
            if not (fields.get("issuetype") or {}).get("subtask"):  # a sub-task's level readers are never used (``grouped``)
                picked_groups = await self._reindex_level_readers(
                    security, project.get("key") or project_ref, synced_user_by_account_id or {}, read_security_level(fields)[1],
                    fields)

            # The epic's level may have changed since the last sync read it.
            await self._learn_parent_levels([issue], refresh=True, security=security)
            issue_data = self._extract_issue_data(issue, user_by_account_id, security=security)

            parent_external_id = issue_data.get("parent_external_id")
            if issue_data["parent_unread"] and getattr(record, "parent_external_record_id", None) == issue_data["parent_unread"]:
                parent_external_id = issue_data["parent_unread"]
            if issue_data["subtask_unplaced"]:
                parent_external_id = getattr(record, "parent_external_record_id", None)
            parent_key = str((fields.get("parent") or {}).get("key") or "")
            if (
                parent_external_id and not getattr(record, "parent_external_record_id", None)
                and "-" in parent_key and parent_key.rsplit("-", 1)[0] != str(project.get("key") or "")
            ):
                # The sync left this parent out (its project is not synced); keep it that way.
                parent_external_id = None

            # Create updated TicketRecord preserving record ID and existing relationships
            issue_record = TicketRecord(
                id=record.id,
                org_id=self.data_entities_processor.org_id,
                priority=issue_data["priority"],
                status=issue_data["status"],
                source_status=issue_data.get("source_status"),
                resolved_at=issue_data.get("resolved_at"),
                due_date=issue_data.get("due_date"),
                # A refresh asks Jira for fewer fields than a sync; what it did not read stays as stored.
                source_attributes=issue_data.get("source_attributes") or getattr(record, "source_attributes", None),
                **with_stored_work_fields(issue_data["work_fields"], record),
                type=issue_data.get("issue_type"),
                creator_email=issue_data["creator_email"],
                creator_name=issue_data["creator_name"],
                reporter_email=issue_data["reporter_email"],
                reporter_name=issue_data["reporter_name"],
                assignee=issue_data["assignee_name"],
                assignee_email=issue_data["assignee_email"],
                **issue_data["ticket_people"],
                external_record_id=issue_id,
                external_revision_id=self._issue_revision(current_updated_at, fields, record, comments_read=comments_read),
                commenters=commenters,
                commenters_unlinked=commenters_unlinked,
                record_name=issue_data["issue_name"],
                record_type=RecordType.TICKET,
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                record_group_type=record.record_group_type if hasattr(record, 'record_group_type') else RecordGroupType.PROJECT,
                external_record_group_id=record.external_record_group_id if hasattr(record, 'external_record_group_id') else project_id,
                parent_external_record_id=parent_external_id,
                parent_record_type=RecordType.TICKET if parent_external_id else None,
                version=version,
                mime_type=MimeTypes.BLOCKS.value,  # Use BLOCKS for blockgroups/blocks streaming
                weburl=record.weburl if hasattr(record, 'weburl') else None,
                source_created_at=issue_data["created_at"],
                source_updated_at=current_updated_at,
                source_version=current_updated_at,
                created_at=issue_data["created_at"],
                updated_at=current_updated_at,
                preview_renderable=False,
                is_dependent_node=False,  # Tickets are not dependent
                parent_node_id=None,  # Tickets have no parent node
            )

            # Refresh issue links: _process_record deletes-and-recreates ALL link edges from
            # related_external_records, so omitting this on reindex wipes the ticket's links.
            # The links its comments name are read with them; comments not read keep the stored links.
            issue_record.related_external_records = (
                self._related_records(issue, shown_comments) if shown_comments is not None else None)

            permissions, skipped_holders, settled = apply_issue_access_settled(
                issue_record,
                fields,
                is_subtask=bool((fields.get("issuetype") or {}).get("subtask")),
                project_key=project.get("key") or str(issue.get("key") or "").rsplit("-", 1)[0],
                context=security,
                # The synced directory, not the copy widened with the issue's own creator, reporter and assignee.
                user_by_account_id=self._grant_directory(synced_user_by_account_id or {}),
                app_roles_mapping=self._level_roles,
                reporter_email=issue_data["reporter_email"],
                assignee_email=issue_data["assignee_email"],
                # The record stays filed where the sync put it; a level of another project waits for the sync.
                project_id=project_id if project_id and project_id == issue_record.external_record_group_id else None,
            )
            permissions = self._directory_grants(permissions, synced_user_by_account_id or {})
            # The level's members are not known in this process yet (no sync since it started): written without a grant
            # through them, never wider, and read again by the next sync.
            # Or its group pickers select groups the next sync must track (``_save_field_groups``): a later change of who is
            # in them moves neither its `updated` nor a level digest.
            members_pending = LEVEL_MEMBERS_UNREAD in skipped_holders or bool(picked_groups)
            skipped_holders = [h for h in skipped_holders if h != LEVEL_MEMBERS_UNREAD]
            if settled and not skipped_holders and issue_record.access_group_external_id:
                skipped_holders = await self._ensure_level_group(
                    project_id, project.get("key") or project_ref,
                    security, read_security_level(fields)[1], self._grant_directory(synced_user_by_account_id or {}),
                )
                if not skipped_holders:
                    await self._ensure_picker_group(
                        issue_record, project_id, project.get("key") or project_ref, security, fields,
                        self._grant_directory(synced_user_by_account_id or {}), once=False)
            if not settled or skipped_holders:
                # The level could not be read in full (a null level always can), or a holder
                # did not resolve (application roles are read by the sync): writing would
                # replace the stored audience with a partial one. A level read in full that
                # grants nobody is settled and is written. The stored record stays as it is.
                self.logger.debug(
                    f"Issue {issue_id}: its security level cannot be applied outside a sync; "
                    "leaving the stored record for the next sync"
                )
                return None

            if members_pending:
                # Its `updated` and the level digests do not move, so only the project's retry list brings it back.
                await self._retry_in_next_sync(project.get("key") or project_ref, str(issue_id))
            # A reindex writes no claims: storing this read's time would stamp the claims stale and let the next sync
            # skip the issue, so it keeps the stored time and that sync reads it and writes them. Whatever the map holds:
            # it is empty until the first claim write lands, and stays empty when that write fails.
            claims_wait = entities.writes_claims(self.connector_name)
            if claims_wait and not members_pending and current_updated_at != (getattr(record, "source_updated_at", None) or 0):
                # The next sync's JQL keeps its date window, which this `updated` may fall outside; the retry list does not.
                await self._retry_in_next_sync(project.get("key") or project_ref, str(issue_id))
            if comments_wait or members_pending or claims_wait:
                self.logger.debug(
                    f"Issue {issue_id}: its access is written now and its restricted comments, level members or "
                    "values by the next sync"
                )
                issue_record.source_updated_at = getattr(record, "source_updated_at", None) or 0
            return (issue_record, permissions)

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching issue {record.external_record_id}: {e}")
            return None

    async def _check_and_fetch_updated_attachment(
        self, record: Record
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch attachment from source for reindexing."""
        try:
            # Load indexing filters if not already loaded (needed for reindexing context)
            if self.indexing_filters is None:
                _, self.indexing_filters = await load_connector_filters(
                    self.config_service,
                    "jira",
                    self.connector_id,
                    self.logger
                )

            # Extract attachment ID (remove "attachment_" prefix)
            external_id = record.external_record_id
            if external_id.startswith("attachment_"):
                attachment_id = external_id.replace("attachment_", "")
            else:
                attachment_id = external_id

            # Get parent issue ID (external)
            issue_id = record.parent_external_record_id if hasattr(record, 'parent_external_record_id') else None
            if not issue_id:
                self.logger.warning(f"Attachment {attachment_id} missing parent issue ID")
                return None

            parent_ticket_record = await self.data_entities_processor.get_record_by_external_id(
                connector_id=self.connector_id,
                external_record_id=issue_id,
            )
            parent_node_id = parent_ticket_record.id if parent_ticket_record else None

            # Fetch issue to get attachment metadata
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_issue(
                issueIdOrKey=issue_id,
                expand=[]
            )

            if response.status in (
                HttpStatusCode.NOT_FOUND.value,
                HttpStatusCode.GONE.value,
                HttpStatusCode.BAD_REQUEST.value,
            ):
                self.logger.warning(f"Parent issue {issue_id} not found at source, may have been deleted")
                return None

            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"Failed to fetch parent issue {issue_id}: HTTP {response.status}")
                return None

            issue_data = response.json()
            # Get issue key from the response (it's at the top level, not in fields)
            issue_key = issue_data.get("key")  # Fallback to None if key not found
            fields = issue_data.get("fields", {})
            attachments = fields.get("attachment", [])

            # Find the specific attachment
            attachment_data = None
            for att in attachments:
                if str(att.get("id")) == str(attachment_id):
                    attachment_data = att
                    break

            if not attachment_data:
                self.logger.warning(f"Attachment {attachment_id} not found in issue {issue_id}, may have been deleted")
                return None

            # Attachments have no 'updated' field — 'created' changes when the file is replaced.
            filename, mime_type, file_size, current_created_at = self._parse_attachment_metadata(attachment_data)

            # Compare with stored timestamp
            if hasattr(record, 'source_updated_at') and record.source_updated_at == current_created_at:
                self.logger.debug(f"Attachment {attachment_id} has not changed at source")
                return None

            self.logger.debug(f"🔄 Attachment {attachment_id} has changed at source")

            # Increment version
            version = record.version + 1 if hasattr(record, 'version') else 1

            # Construct web URL for attachment - use issue browse URL since attachments are visible there
            weburl = None
            if self.site_url and issue_key:
                weburl = f"{self.site_url}/browse/{issue_key}"

            # Get project ID from existing record
            project_id = record.external_record_group_id if hasattr(record, 'external_record_group_id') else ""

            # Create updated FileRecord using helper method (preserving record ID)
            # Skip filter check during reindexing to allow reindexing regardless of filter settings
            attachment_record = self._create_attachment_file_record(
                attachment_id=attachment_id,
                filename=filename,
                mime_type=mime_type,
                file_size=file_size,
                created_at=current_created_at,
                parent_issue_id=issue_id,
                parent_node_id=parent_node_id,
                project_id=project_id,
                weburl=weburl,
                record_id=record.id,
                version=version,
                skip_filter_check=True,
                authored_by=atlassian_person(attachment_data.get("author")),
            )

            # Permissions: empty list - records inherit project-level permissions via inherit_permissions=True
            permissions = []

            return (attachment_record, permissions)

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching attachment {record.external_record_id}: {e}")
            return None

    # ============================================================================
    # Factory Method
    # ============================================================================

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
    ) -> "BaseConnector":
        """Factory method to create JiraConnector instance"""
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
