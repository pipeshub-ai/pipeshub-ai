"""Jira Data Center connector — sync stack aligned with Jira Cloud;
"""

import asyncio
import base64
import json
import re
from collections import ChainMap, defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable
from collections.abc import Set as AbstractSet
from datetime import datetime, timezone
from logging import Logger
from typing import Any, NamedTuple, Optional
from urllib.parse import parse_qs, quote, urlparse
from uuid import uuid4

import httpx  # type: ignore
from bs4 import BeautifulSoup
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AccessRule,
    AppGroups,
    Connectors,
    ProgressStatus,
    RecordRelations,
    get_mime_type_for_extension,
    normalize_file_extension,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
)
from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    notify_init_failed,
    notify_reconnect,
    switched_off_after_rejection,
)
from app.connectors.core.base.connector.source_user_listing import (
    Presence,
    SourceUserListing,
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
    not_downloadable,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import SyncDataPointType, SyncPoint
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
from app.connectors.sources.atlassian.core.apps import JiraDataCenterApp
from app.connectors.sources.atlassian.core.html_utils import (
    has_unknown_macro_placeholder,
    inline_images_as_markdown,
)
from app.connectors.sources.atlassian.core.jira_issue_security import (
    BROWSE_ISSUE_HOLDER_TYPES,
    HOLDER_USER,
    ROLE_LIST_MAX_AGE_MS,
    UNREADABLE_REASONS,
    IssueSecurityContext,
    SchemeKnowledge,
    apply_issue_access,
    apply_issue_access_settled,
    browse_issue_holders,
    classify_scheme_response,
    close_kept_issues,
    close_stored_issue,
    collect_paged_values,
    custom_field_ids_from_members,
    http_status_is_transient,
    index_members,
    level_reads_alike,
    levels_after_walk,
    plan_level_reread,
    pre_walk_marker,
    read_security_level,
    refuses_a_scope,
    roles_for_levels,
    scheme_has_no_levels,
    unreadable_reason,
    unreadable_security_notices,
)
from app.connectors.sources.atlassian.core.oauth import OAUTH_JIRA_CONFIG_PATH
from app.connectors.sources.atlassian.core.people import (
    WITHDRAW_CONFIRMATIONS,
    absent_accounts_due,
    atlassian_person,
    jira_user,
    ticket_people,
)
from app.connectors.sources.atlassian.core.read_outcome import (
    JiraReadError,
    StoredAccessReadError,
    is_inconclusive_status,
)
from app.connectors.sources.atlassian.jira_cloud.comment_access import (
    COMMENT_RECORD_PREFIX,
    is_restricted_comment,
)
from app.connectors.utils.record_ids import new_record_id
from app.connectors.utils.value_mapper import ValueMapper, map_relationship_type
from app.models.blocks import (
    Block,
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
    AppUserGroup,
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
    get_epoch_timestamp_in_ms,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.notification.types import (
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.http.http_response import HTTPResponse
from app.sources.client.http.http_retry import call_with_retry
from app.sources.client.jira.jira import JiraClient
from app.sources.external.jira.jira import JiraDataSource
from app.utils.api_call import ApiCallError
from app.utils.filename_utils import sanitize_filename_for_content_disposition
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import datetime_to_epoch_ms

# Pagination/constants
DEFAULT_MAX_RESULTS: int = 50
BATCH_PROCESSING_SIZE: int = 100
# How many runs an issue that fails to process holds its project's checkpoint
# before it is given up on, so one broken issue can't stop a project for good.
MAX_FAILED_ISSUE_ATTEMPTS: int = 5
# A given-up issue is remembered while the search can still return it: the search
# re-reads about a minute before the checkpoint, so a day is ample.
GIVEN_UP_ISSUE_MEMORY_MS: int = 24 * 60 * 60 * 1000


def _stored_map(value: object) -> dict[str, Any]:
    """A map kept in a sync point as JSON text (graph stores such as Neo4j can't hold nested maps)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _browse_holders_of(answer: object) -> list[dict[str, Any]] | None:
    """The per-issue Browse holders of a permission grants answer; None unless ``permissions`` is a list of grants,
    since a malformed answer is not "no holders" (an empty list is, and drops their grants)."""
    grants = answer.get("permissions") if isinstance(answer, dict) else None
    if not isinstance(grants, list) or not all(isinstance(grant, dict) for grant in grants):
        return None
    return browse_issue_holders(grants)


USER_PAGE_SIZE: int = 50
# /user/list supports up to 2000; use a moderate page to cut round-trips vs USER_PAGE_SIZE.
USER_LIST_PAGE_SIZE: int = 100
GROUP_MEMBER_PAGE_SIZE: int = 50
GROUPS_PICKER_MAX: int = 1000  # maxResults for GET /rest/api/2/groups/picker
AUDIT_PAGE_SIZE: int = 500  # page size for GET /rest/auditing/1.0/events
DC_AUDIT_ISSUE_DELETED_ACTIONS: str = "Issue deleted,Sub-task deleted"
DC_AUDIT_ISSUE_CATEGORY: str = "issue"

# JQL query constants
ISSUE_SEARCH_FIELDS: list[str] = [
    "summary", "description", "status", "priority",
    "creator", "reporter", "assignee", "created", "updated",
    "issuetype", "project", "parent", "attachment", "security",
    "issuelinks", "comment",
    # When the issue was resolved, and when it is due: shown with its status.
    "resolutiondate", "duedate",
]

DC_EPIC_LINK_FIELD_NAME = "Epic Link"
DC_EPIC_LINK_SCHEMA_CUSTOM = "com.pyxis.greenhopper.jira:gh-epic-link"
DC_PARENT_LINK_FIELD_NAME = "Parent Link"
DC_PARENT_LINK_SCHEMA_CUSTOM = "com.atlassian.jpo:jpo-custom-field-parent"

# Placeholder ancestor sweep (mirrors Jira Cloud; DC fetches via JQL id in (...))
PLACEHOLDER_SWEEP_BATCH: int = 50
PLACEHOLDER_SWEEP_MAX_DEPTH: int = 10
PLACEHOLDER_REVISION_PREFIX: str = "placeholder:"
ANCESTOR_STUB_FIELDS: list[str] = [
    "summary", "status", "priority", "issuetype",
    "project", "parent", "created", "updated",
    "creator", "reporter", "assignee", "resolutiondate", "duedate", "security",
]
# Fields read from a story's parent to decide whether the story may be filed under it.
PARENT_LEVEL_FIELDS: list[str] = ["security", "project"]
# Parents named in one JQL clause when their children are read again.
CHILD_REREAD_CHUNK: int = 50
# Usernames per JQL clause when the issues naming newly linked accounts are read again.
HOLDER_REREAD_CHUNK: int = 200


class GroupPickerPage(NamedTuple):
    """One ``/groups/picker`` answer. ``cut_off`` when Jira matched more groups than it returned."""

    groups: list[dict[str, Any]]
    cut_off: bool = False


# The Jira Data Center releases Atlassian supports, as of 2026-11-14: 10.2 to 11.3 (Atlassian Support End of Life
# Policy, https://confluence.atlassian.com/support/atlassian-support-end-of-life-policy-201851003.html). Each one's
# REST API was checked against its own specification (developer.atlassian.com/server/jira/platform/rest/v<NNNNN>/).
DC_SUPPORTED_VERSIONS: tuple[tuple[int, int], tuple[int, int]] = ((10, 2), (11, 3))


class DcRestProfile(NamedTuple):
    """Where the documented REST APIs of the supported Jira Data Center versions differ. Everything else the connector
    reads (applicationrole, group/member, the permission scheme and issue security routes, GET issue's 404) reads the
    same in the specifications of 10.2 to 11.3."""

    supported: bool
    # GET /rest/api/2/user/list is in the 10.3 specification (from 10.3.13, JRASERVER-78660) and in 11.0 to 11.3,
    # and not in 10.2 or 10.4 to 10.7, where /user/search is the only listing.
    user_list: bool


def dc_rest_profile(version: tuple[int, ...] | None) -> DcRestProfile:
    """The profile of a Data Center version (``serverInfo``'s ``versionNumbers``). An unknown version is not supported:
    the sync then keeps the stored links and links no one new, and tries the user list as before."""
    if not version or len(version) < 2:
        return DcRestProfile(supported=False, user_list=True)
    release, patch = tuple(version[:2]), tuple((*version[:3], 0, 0)[:3])
    return DcRestProfile(
        supported=DC_SUPPORTED_VERSIONS[0] <= release <= DC_SUPPORTED_VERSIONS[1],
        user_list=(10, 3, 13) <= patch < (10, 4, 0) or release >= (11, 0),
    )


class GroupMemberships(NamedTuple):
    """Group name -> members for role resolution. None marks a group whose members are unknown.

    ``cut_off`` when the group list stopped at the picker limit: a group missing from
    ``members`` may then exist past it, so its members are unknown too.
    """

    members: dict[str, Optional[list[AppUser]]]
    cut_off: bool = False


def _normalize_jira_dc_group_row(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize a DC groups/picker row to ``{name, groupId}``, both the group's name. Data Center has no other group id:
    GroupSuggestionBean holds ``name``, ``html`` and ``labels``, GET group/member takes "groupname: The group name", and
    level and permission holders name a group by name (10.2, 10.7 and 11.3 specifications,
    https://dac-static.atlassian.com/server/jira/platform/jira_software_dc_11003_swagger.v3.json). An id in a row would be a
    second key space, in which one group's id can be another group's name."""
    name = raw.get("name")
    if not name:
        return None
    return {"name": str(name), "groupId": str(name)}


def _application_role_groups_from_dc_role(role: dict[str, Any]) -> list[dict[str, str]]:
    """Map DC ``GET /rest/api/2/applicationrole`` ``groups`` strings to ``{name, groupId}``."""
    normalized: list[dict[str, str]] = []
    for group_name in role.get("groups") or []:
        if not isinstance(group_name, str) or not group_name.strip():
            continue
        name = group_name.strip()
        normalized.append({"groupId": name, "name": name})
    return normalized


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


def _parse_jira_dc_user_list_page(payload: Any) -> tuple[list[dict[str, Any]], str | None] | None:
    """Parse ``GET /rest/api/2/user/list`` JSON into ``(users, next_cursor)``.

    Returns None when the payload is not a page of users (a scalar, or an object with no
    list of ``values`` or ``users``): that says nothing about whether more pages follow.
    A row that is not a user is dropped and the page still read; ``_non_user_rows`` counts
    them, since such a row may be anyone, the authenticator too.
    """
    if isinstance(payload, list):
        return [u for u in payload if isinstance(u, dict)], None
    if not isinstance(payload, dict):
        return None

    raw_users = payload.get("values")
    if raw_users is None:
        raw_users = payload.get("users")
    if not isinstance(raw_users, list):
        return None
    users = [u for u in raw_users if isinstance(u, dict)]

    next_cursor = payload.get("nextCursor")
    if not next_cursor and isinstance(payload.get("nextPage"), str):
        next_page = payload["nextPage"]
        if "cursor=" in next_page:
            qs = parse_qs(urlparse(next_page).query)
            cursor_vals = qs.get("cursor") or []
            next_cursor = cursor_vals[0] if cursor_vals else None
        elif next_page and not next_page.startswith("http"):
            next_cursor = next_page

    if payload.get("isLast") is True:
        next_cursor = None

    return users, next_cursor if isinstance(next_cursor, str) and next_cursor else None


def _non_user_rows(payload: object) -> int:
    """How many rows of a /user/list page are not users (the parser drops them)."""
    rows = payload if isinstance(payload, list) else None
    if isinstance(payload, dict):
        rows = payload.get("values") if payload.get("values") is not None else payload.get("users")
    return sum(1 for u in rows if not isinstance(u, dict)) if isinstance(rows, list) else 0


# The connector's sync point holding newly listed accounts not yet handed to every project.
PEOPLE_REREAD_KEY: str = "people_reread"
# The linked accounts with a hidden email the grant directory held at the last sync.
ADMITTED_WITHOUT_EMAIL_KEY: str = "admitted_without_email"
# Stored in a project's checkpoint once every stored issue was read with ``level IS EMPTY`` naming
# the ones with no level. A project with a scheme synced before that has them stored closed.
NO_LEVEL_READ: str = "level-is-empty"


@(
    ConnectorBuilder("Jira Data Center")
    .in_group(AppGroups.ATLASSIAN.value)
    .with_description("Sync issues from Jira Data Center")
    .with_categories(["IT Service Management", "Storage"])
    .with_scopes([ConnectorScope.TEAM.value])
    .with_auth(
        [
            AuthBuilder.type(AuthType.API_TOKEN).fields(
                [
                    AuthField(
                        name="baseUrl",
                        display_name="Base URL",
                        placeholder="https://jira.company.com",
                        description="Root URL of your Jira Data Center instance",
                        field_type="URL",
                        required=True,
                        max_length=2000,
                        is_secret=False,
                    ),
                    AuthField(
                        name="apiToken",
                        display_name="Personal Access Token",
                        placeholder="your-personal-access-token",
                        description="Personal access token for your Jira Data Center instance.",
                        field_type="PASSWORD",
                        required=True,
                        max_length=2000,
                        is_secret=True,
                    ),
                ]
            ),
            AuthBuilder.type(AuthType.BASIC_AUTH).fields(
                [
                    AuthField(
                        name="baseUrl",
                        display_name="Base URL",
                        placeholder="https://jira.company.com",
                        description="Root URL of your Jira Server or Data Center instance",
                        field_type="URL",
                        required=True,
                        max_length=2000,
                        is_secret=False,
                    ),
                    AuthField(
                        name="username",
                        display_name="Username",
                        placeholder="svc-jira-sync",
                        description="Username for HTTP basic authentication to Jira",
                        field_type="TEXT",
                        required=True,
                        max_length=500,
                        is_secret=False,
                    ),
                    AuthField(
                        name="password",
                        display_name="Password",
                        placeholder="password or app-password",
                        description="Password for HTTP basic authentication to Jira",
                        field_type="PASSWORD",
                        required=True,
                        max_length=2000,
                        is_secret=True,
                    ),
                ]
            ),
        ]
    )
    .with_info(
        "Users with private email visibility on Jira Data Center are automatically resolved "
        "if they exist in your PipesHub directory or any other connected source. "
        "Setting email visibility to Public makes the initial sync faster."
        + "\n\n"
        + CONNECTOR_EMAIL_IDENTITY_INFO
    )
    .configure(
        lambda builder: builder.with_icon(IconPaths.connector_icon(Connectors.JIRA_DATA_CENTER.value))
        .with_realtime_support(False)
        .add_documentation_link(
            DocumentationLink(
                "Jira Server/DC — Personal access tokens (platform)",
                "https://developer.atlassian.com/server/jira/platform/personal-access-token",
                "setup",
            )
        )
        .add_documentation_link(
            DocumentationLink(
                "Jira Server/DC — Basic authentication (REST)",
                "https://developer.atlassian.com/server/jira/platform/basic-authentication/",
                "setup",
            )
        )
        .add_documentation_link(
            DocumentationLink(
                "Pipeshub Documentation",
                "https://docs.pipeshub.com/connectors/jira/jira-data-center",
                "pipeshub",
            )
        )
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(False)
        .add_filter_field(
            FilterField(
                name="project_keys",
                display_name="Project keys",
                filter_type=FilterType.LIST,
                category=FilterCategory.SYNC,
                description="Optional: limit sync to these Jira project keys (comma-separated in UI values).",
                option_source_type=OptionSourceType.DYNAMIC,
            )
        )
        .add_filter_field(CommonFields.modified_date_filter("Filter issues by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter issues by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(
            FilterField(
                name="issues",
                display_name="Index issues",
                filter_type=FilterType.BOOLEAN,
                category=FilterCategory.INDEXING,
                description="Enable indexing of issues",
                default_value=True,
            )
        )
        .add_filter_field(
            FilterField(
                name="issue_attachments",
                display_name="Index issue and comment attachments",
                filter_type=FilterType.BOOLEAN,
                category=FilterCategory.INDEXING,
                description="Enable indexing of issue attachments",
                default_value=True,
            )
        )
    )
    .build_decorator()
)
class JiraDataCenterConnector(BaseConnector):
    """Jira Data Center connector: sync orchestration aligned with Jira Cloud"""

    # How long a sync that cannot read the application roles applies the last list read (``roles_for_levels``).
    ROLE_LIST_MAX_AGE_MS = ROLE_LIST_MAX_AGE_MS

    # A team connector applies issue security levels; a personal one shows its account's
    # issues to that account only, so it has no level to apply.
    _enforces_issue_security: bool = True

    user_link_steps = ("_link_users_and_groups",)
    _SYNC_STATE = (
        "_kept_unread_access", "_kept_after_refusal", "_user_read_unfinished", "_user_bulk_forbidden",
        "_dc_name_to_source_id", "_app_roles_forbidden", "_app_roles_unread", "_projects_naming_unread_roles",
        "_app_roles_mapping", "_licensed_keys", "_app_roles_read",
    )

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
            JiraDataCenterApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.external_client: JiraClient | None = None
        self.data_source: JiraDataSource | None = None
        self.site_url: str | None = None

        org_id = self.data_entities_processor.org_id
        self.issues_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=data_store_provider,
        )
        self.sync_filters = None
        self.indexing_filters = None
        self.value_mapper = ValueMapper()
        self._issue_attachments_cache: dict[str, list[dict[str, Any]]] = {}

        self._app_roles_forbidden: bool = False  # GET /applicationrole returned 403
        # True when /applicationrole could not be read for a reason that may pass (401, 429,
        # 5xx, a network error, an unparseable body). Projects granted through an application
        # role then keep their stored access this sync instead of losing those groups.
        self._app_roles_unread: bool = False
        self._app_roles_read: bool = False  # a 200 list of readable roles came back
        # Keys of the projects whose scheme grants an application role the unread role list
        # could not map: their access list may be partial this sync.
        self._projects_naming_unread_roles: set[str] = set()
        self._user_bulk_forbidden: bool = False  # bulk user list/search returned 401/403
        # True when bulk fell back to /user/search (may be incomplete on Jira 10+) —
        # reverse lookup must sweep all PipesHub candidates, not only bulk gaps.
        self._user_bulk_incomplete: bool = False
        # True when this sync's user read stopped before the end for a reason that may not
        # repeat (a later page refused or unreadable, a failed email lookup). Users missing
        # from it may only be unread, so the writes that replace members or grants from it
        # are held back. A read refused from its first page is the account's lasting answer
        # and does not set this: the sync then fails closed.
        self._user_read_unfinished: bool = False
        # /user/list ended with a page that neither said it was the last nor pointed further.
        self._user_list_end_unsaid: bool = False
        # Rows of /user/list that were not users and were dropped: whoever they were is unknown.
        self._user_list_rows_dropped: int = 0
        # This sync's user listing, for the authenticator's link; None until _fetch_users builds one.
        self._user_listing: SourceUserListing | None = None
        self._stored_app_users: list[AppUser] = []
        self._listed_user_keys: set[str] = set()
        # Every account the user list showed, active or not.
        self._seen_user_keys: set[str] = set()
        self._newly_listed_user_keys: set[str] = set()
        # The people re-read: ``generation`` goes up with each sync that admits accounts, ``base`` is the generation the
        # queue was last emptied at, so the queue names every account admitted after it. A project saves the generation
        # it covered (``people_read``) once its walk and the stub sweep after it went through; those due this sync wait
        # in ``_people_read_due`` for the sweep.
        self._people_generation = 0
        self._people_base = 0
        # The queued accounts the project being synced owes a re-read of its per-issue Browse holders.
        self._accounts_to_hand: set[str] = set()
        self._people_read_due: list[str] = []
        # A walk for a generation the project has not covered retries the issues given up on, once.
        self._retry_given_up = False
        # True when this sync kept stored groups, roles, a lead, a project or its issues after
        # a read that may pass on a later run (408, 429, 5xx, a transport error);
        # full_sync_coverage() then reports the read as incomplete.
        self._kept_unread_access: bool = False
        # Stored nodes this sync kept after a lasting refusal (403), as (entity, external id):
        # a user group or role; ("project_roles", key) or ("project_issues", key) for a project
        # whose role list or issue search was refused; ("projects", "") for every project when
        # the groups are unknown, with ("user_groups", "") and ("project_role_ids", "") for every
        # stored group and project role when the group list is refused, or ("scheme_groups", "")
        # for the stored groups this sync's schemes grant when it is cut off. They are noted as seen before run_sync returns, so a full
        # sync's unlink leaves them alone without the refusal making every full sync incomplete.
        self._kept_after_refusal: list[tuple[str, str]] = []
        # True when the bulk user list was refused on its first page: the account cannot
        # list users at all. That is lasting, so the sync fails closed, and a failed email
        # lookup afterwards does not turn it into an unfinished read.
        self._user_bulk_refused: bool = False
        # DC username (``name``) -> source_user_id (``key``); built during _fetch_users
        self._dc_name_to_source_id: dict[str, str] = {}
        # Project role name -> id, from the roles this sync read: a restricted comment names its role by name.
        self._role_ids: dict[str, str] = {}
        # Issues whose restricted comments could not be written in full (the project checkpoint's ``comment_retry``),
        # and the read time each issue with comment records takes once they are written.
        self._comment_retry: set[str] = set()
        self._comment_retry_written: set[str] = set()  # read in full this sync: leave the list once written
        self._issues_seen: set[str] | None = None  # ids a comment retry search returned
        # (entity, external id) of a group or role -> whether it is stored: written this sync, or kept from an earlier
        # one. A grant to one that is not is dropped by the write, so its comment is read again.
        self._principals_stored: dict[tuple[str, str], bool] = {}
        self._settle_after_comments: dict[str, int] = {}
        self._stored_app_users: list[AppUser] = []  # read by _fetch_users
        self._newly_listed_user_keys: set[str] = set()
        self._own_key: str | None = None  # the account the connector authenticates as
        # The server's version (GET serverInfo) and what its REST API documents; read once per sync.
        self._dc_version: tuple[int, ...] | None = None
        self._dc_profile: DcRestProfile = dc_rest_profile(None)
        # Keys of the active members of the application roles' groups (Jira product access);
        # None when they could not all be read.
        self._licensed_keys: set[str] | None = None
        # Hierarchy link field ids: None = before init, "" = not found, else customfield id
        self._epic_link_field_id: str | None = None
        self._parent_link_field_id: str | None = None
        # Issue key -> numeric id; cleared at start of each project sync
        self._issue_key_to_id_cache: dict[str, str] = {}
        # The same cache the other way round, so a parent's key is found without scanning it.
        self._issue_id_to_key_cache: dict[str, str] = {}
        # Issues that failed to process in the project being synced: attempts so far
        # (from the checkpoint) and the ones this run holds, id -> (attempts, updated ms).
        self._failed_issue_attempts_before: dict[str, int] = {}
        self._held_issues: dict[str, tuple[int, int | None]] = {}
        # This project's issues whose record or files this pass could not write: a full sync keeps them as stored.
        self._issues_not_written: set[str] = set()
        # Those of them whose build failed: a full sync closes them before it keeps them (``_keep_stored_records``).
        self._issues_failed_to_build: set[str] = set()
        # Issues given up on, id -> the ``updated`` value seen then; skipped until it changes.
        self._given_up_issues: dict[str, str] = {}
        # Issue security per project id for the current sync, the level members of each scheme
        # read this sync, and project key -> why its levels could not be applied.
        self._issue_security: dict[str, IssueSecurityContext] = {}
        self._scheme_members: dict[str, tuple[bool, dict[str, list[dict[str, Any]]]]] = {}
        # Project key -> its Browse holders that name people per issue; absent when unread.
        self._browse_issue_holders: dict[str, list[dict[str, Any]]] = {}
        self._unreadable_security: dict[str, str] = {}
        self._never_tightened_security: set[str] = set()
        self._skipped_holders_logged: set[tuple[str, str | None, str]] = set()
        self._app_roles_mapping: dict[str, list[dict[str, Any]]] = {}
        # The role list security levels apply: the one read this sync, or the last one kept (``roles_for_levels``).
        self._level_roles: dict[str, list[dict[str, Any]]] = {}
        # Issues of the project being synced that failed to build, this run.
        self._issue_build_failures: int = 0
        # A level's user holder went ungranted while the user list was cut short, this project (the marker is saved).
        self._holders_unresolved: bool = False
        # A placeholder sweep's read of an ancestor failed (not "Jira has no such issue"), this sweep.
        self._ancestor_read_failed = False
        # Issue id -> (project id, level id) of a parent issue read this sync; None when it is gone
        # or hidden from the account.
        self._parent_levels: dict[str, tuple[str, str | None] | None] = {}
        # Issues of the batch just built that may have children: id -> key, for epics.
        self._batch_parents: dict[str, str | None] = {}
        # Set when the JQL that names a parent's children is refused, so every stored issue is read.
        self._reread_whole_project: bool = False
        # Set while the stored issues of a level are read again, so their parents are noted.
        self._collect_parents: bool = False
        # Set while the children of a parent are read again; their level follows the parent's.
        self._rereading_children: bool = False

    def _notification_title(self, event: str) -> str:
        return f"{self.connector_instance_name or 'Jira Data Center'} connector {event}"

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
            elif entity == "scheme_groups":
                await self._keep_stored_user_groups({
                    str(permission.external_id)
                    for _, permissions in projects
                    for permission in permissions or []
                    if permission.entity_type == EntityType.GROUP and permission.external_id
                })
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
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_project_roles_v2(projectIdOrKey=project_key)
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
                if role_name == "atlassian-addons-project-access":
                    continue
                if not isinstance(role_url, str):
                    # A role that cannot be named cannot be kept, so nothing is unlinked.
                    self.logger.warning("⚠️ Role %s of project %s has no URL to keep it by", role_name, project_key)
                    self._kept_unread_access = True
                    continue
                role_id = role_url.rstrip("/").split("/")[-1]
                await self._has_stored_access("role", f"{project_key}_{role_id}")

    async def _keep_stored_user_groups(self, only: Optional[set[str]] = None) -> None:
        """Note stored user groups of this connector as seen by a full sync in progress:
        every one, or only those whose external ids are in ``only``.

        The group list could not be read in full, so which groups still exist is unknown,
        including ones no project grant names. If they cannot be listed, the run reports an
        incomplete read instead, so nothing is unlinked.
        """
        if only is not None and not only:
            return
        try:
            groups = await self.data_entities_processor.get_all_user_groups(self.connector_id, raise_on_error=True)
        except Exception as e:
            self.logger.warning("⚠️ Could not list the stored groups to keep them: %s", e)
            self._kept_unread_access = True
            return
        if only is not None:
            groups = [group for group in groups if group.source_user_group_id in only]
        self.data_entities_processor.note_kept_user_groups(self.connector_id, groups)

    async def _keep_stored_records(
        self, project_id: str, issue_ids: set[str] | None = None, close: AbstractSet[str] = frozenset(),
    ) -> None:
        """Note this project's stored records as seen by a full sync in progress: its issues
        could not be read, so they stay as stored and must survive the unlink after it. So does
        the project's record group, even with no grants of its own, for the records' links into it.
        With ``issue_ids``, only those issues and the files and restricted comments filed under them, soft-deleted ones
        too (a restored issue must come back with its edges): their sub-tasks are written when still in Jira. Those of
        them in ``close`` (whose build failed) are first stored closed, as their access was not read again
        (``close_kept_issues``); one that cannot be closed is not kept, nor is anything under it, so the unlink takes
        their edges. A kept comment reads through its closed issue (``PARENT_AND_GRANT``), so no one reads it either."""
        await self.data_entities_processor.note_kept_record_group(self.connector_id, project_id)
        page_size = 1000
        after_key: Optional[str] = None
        stored: list[Record] = []
        while True:
            if issue_ids is None:
                page = await self.data_entities_processor.get_records_in_record_group(
                    self.connector_id, project_id, page_size, after_key,
                )
                self.data_entities_processor.note_kept_records(self.connector_id, [record.id for record in page])
            else:
                page = await self.data_entities_processor.get_records_in_record_group(
                    self.connector_id, project_id, page_size, after_key, visibility=RecordVisibility.ALL,
                )
                stored += [
                    record for record in page
                    if record.external_record_id in issue_ids
                    or (record.parent_external_record_id in issue_ids
                        and record.record_type in (RecordType.FILE, RecordType.COMMENT))
                ]
            if len(page) < page_size:
                break
            after_key = page[-1].id
        if issue_ids is None:
            return
        unclosed = await close_kept_issues(self.data_entities_processor, stored, close & issue_ids, self.logger)
        self.data_entities_processor.note_kept_records(self.connector_id, [
            record.id for record in stored
            if record.external_record_id not in unclosed and record.parent_external_record_id not in unclosed
        ])

    def _project_access_may_be_partial(self, project_key: str) -> bool:
        """Whether this project's access list may be partial: the user list was not read in
        full, so a user it names, or a role or lead under a renamed key, may be missing; or it
        grants an application role that this sync's unread role list could not map to groups."""
        return self._user_read_unfinished or project_key in self._projects_naming_unread_roles

    async def init(self) -> bool:
        try:
            config_path = OAUTH_JIRA_CONFIG_PATH.format(connector_id=self.connector_id)
            config = await self.config_service.get_config(config_path)
            auth_config = (config or {}).get("auth", {}) or {}
            # ``authType`` must be explicit. Default-to-API_TOKEN diverges from
            # ``JiraClient.build_from_services`` (which defaults to BEARER_TOKEN, only
            # valid for Cloud) and would cause client construction to raise after init
            # silently succeeded.
            raw_auth_type = auth_config.get("authType")
            if not raw_auth_type:
                raise ConnectorInitError(
                    f"{self.connector_instance_name or 'Jira Data Center'} connector: authType is required "
                    "in connector auth config (expected API_TOKEN or BASIC_AUTH)"
                )
            auth_type = str(raw_auth_type).strip().upper()
            if auth_type not in {"API_TOKEN", "BASIC_AUTH"}:
                raise ConnectorInitError(
                    f"{self.connector_instance_name or 'Jira Data Center'} connector: unsupported authType "
                    f"{auth_type} (expected API_TOKEN or BASIC_AUTH)"
                )

            base_url = (auth_config.get("baseUrl") or "").strip().rstrip("/")
            if not base_url:
                raise ConnectorInitError(
                    f"{self.connector_instance_name or 'Jira Data Center'} connector: baseUrl is required "
                    "in connector auth config"
                )
            self.site_url = base_url

            client = await JiraClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
            )
            self.external_client = client
            self.data_source = JiraDataSource(client)
            self.logger.info(
                "Jira Data Center connector %s initialized (authType=%s)",
                self.connector_id,
                auth_type,
            )

            if self.created_by:
                try:
                    creator = await self.data_entities_processor.get_user_by_user_id(self.created_by)
                    if creator and getattr(creator, "email", None):
                        self.creator_email = creator.email
                except Exception as e:
                    self.logger.warning("Could not resolve creator email for created_by %s: %s", self.created_by, e)

            await self._discover_hierarchy_link_field_ids()

            return True
        except ConnectorInitError:
            raise
        except Exception as e:
            self.logger.error("Failed to initialize Jira Data Center connector: %s", e, exc_info=True)
            raise ConnectorInitError(str(e)) from e
    # -------------------------------------------------------------------------
    # HTTP client & datasource (no OAuth refresh — credentials from connector config)
    # -------------------------------------------------------------------------

    async def _get_fresh_datasource(self) -> JiraDataSource:
        """Return a ``JiraDataSource`` for this connector's ``JiraClient``.

        Auth may be **PAT** (``API_TOKEN`` without email): ``Authorization: Bearer <PAT>`` against
        the configured instance ``baseUrl`` (no Atlassian Cloud ``ex/jira`` proxy). **Basic** auth
        (``BASIC_AUTH``) uses ``Authorization: Basic`` with the configured username and password.
        There is no OAuth refresh path for this connector; if credentials or ``baseUrl`` change,
        run ``init()`` again to rebuild the client.
        """
        if not self.external_client:
            raise connector_not_ready(self.display_name)
        return JiraDataSource(self.external_client)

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

        Supports:
        - project_keys: All available Jira projects

        Args:
            filter_key: Filter field name
            page: Page number (1-indexed)
            limit: Items per page
            search: Search text to filter project names/keys
            cursor: Not used (Jira uses startAt-based pagination)

        Returns:
            FilterOptionsResponse with options and pagination metadata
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
        """Populate project-key filter options using Data Center REST.

        Uses ``GET /rest/api/2/project`` (lists projects visible to the user). Unlike Cloud's
        ``GET /rest/api/3/project/search``, DC returns a **JSON array** with no embedded pagination
        or ``query`` parameter — search and paging are applied in-process.

        Reference: `Jira Data Center REST — project resource
        <https://developer.atlassian.com/server/jira/platform/rest/v11003/api-group-project/#api-rest-api-2-project-get>`_.
        """
        datasource = await self._get_fresh_datasource()

        start_at = (page - 1) * limit

        try:
            response = await datasource.list_projects_get_v2()

            if not response or response.status != HttpStatusCode.OK.value:
                raise ApiCallError(
                    f"Failed to fetch projects: HTTP {response.status if response else 'No response'}",
                    status_code=response.status if response else None,
                )

            raw = self._safe_json_parse(response, "project list DC")
            if raw is None:
                raise RuntimeError("Failed to parse project list response")
            if not isinstance(raw, list):
                raise RuntimeError(
                    f"Unexpected project list shape from /rest/api/2/project: {type(raw).__name__}"
                )

            projects_all: list[dict[str, Any]] = [p for p in raw if isinstance(p, dict)]

            needle = (search or "").strip().lower()
            if needle:

                def _matches(proj: dict[str, Any]) -> bool:
                    key = str(proj.get("key") or "").lower()
                    name = str(proj.get("name") or "").lower()
                    return needle in key or needle in name

                projects_filtered = [p for p in projects_all if _matches(p)]
            else:
                projects_filtered = projects_all

            page_slice = projects_filtered[start_at : start_at + limit]
            has_more = start_at + len(page_slice) < len(projects_filtered)

            options = [
                FilterOption(
                    id=str(project.get("key", "")),
                    label=f"{project.get('name', '')} ({project.get('key', '')})",
                )
                for project in page_slice
                if project.get("key") and project.get("name")
            ]

            return FilterOptionsResponse(
                success=True,
                options=options,
                page=page,
                limit=limit,
                has_more=has_more,
                cursor=None,
            )
        except Exception as e:
            self.logger.error(f"❌ Error fetching projects: {e}")
            raise

    # ============================================================================
    # Sync Orchestration
    # ============================================================================

    async def _read_own_account(self) -> tuple[str | None, str | None]:
        """The email and key of the account this connector is authenticated as, so a creator whose PipesHub
        email differs still resolves that account's permissions. Sets ``_own_key``, which the user sync keeps
        eligible; (None, None) when it cannot be read."""
        if not self.data_source:
            return None, None
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_current_user_v2()
            if not response or response.status != HttpStatusCode.OK.value:
                return None, None
            data = self._safe_json_parse(response, "GET /rest/api/2/myself") or {}
        except Exception as e:
            self.logger.debug("Could not read the authenticated Jira account: %s", e)
            return None, None
        email = data.get("emailAddress")
        self._own_key = data.get("accountId") or data.get("key") or data.get("name")
        return (email.strip() if isinstance(email, str) else None), self._own_key

    async def _read_server_version(self) -> None:
        """Read the server's version once per sync. GET /rest/api/2/serverInfo's ServerInfoBean has no documented
        fields in the 10.2 to 11.3 specifications; Data Center answers ``versionNumbers`` (as Atlassian's own server,
        jira.atlassian.com, does: ``"versionNumbers": [10, 3, 26]``), with ``version`` as text. Anything else leaves
        the version unknown, which takes the unsupported path."""
        version: tuple[int, ...] | None = None
        try:
            response = await (await self._get_fresh_datasource()).get_server_info_v2()
            data = self._safe_json_parse(response, "GET /rest/api/2/serverInfo") \
                if response and response.status == HttpStatusCode.OK.value else None
            numbers = (data or {}).get("versionNumbers")
            text = (data or {}).get("version")
            if isinstance(numbers, list) and len(numbers) >= 2 and all(type(n) is int for n in numbers):
                version = tuple(numbers)
            elif isinstance(text, str) and re.fullmatch(r"\d+(\.\d+)+", text.strip()):
                version = tuple(int(n) for n in text.strip().split("."))
        except Exception as e:
            self.logger.warning("Could not read the Jira Data Center version: %s", e)
        self._dc_version, self._dc_profile = version, dc_rest_profile(version)
        if not self._dc_profile.supported:
            shown = ".".join(map(str, version)) if version else "unknown"
            low, high = (".".join(map(str, v)) for v in DC_SUPPORTED_VERSIONS)
            self.logger.warning(
                "Jira Data Center version %s is not one the connector supports (%s to %s): accounts already linked "
                "keep their access and no new account is linked", shown, low, high,
            )

    async def on_background_init_failed(self, error: Optional[Exception]) -> None:
        await notify_init_failed(self, "Jira", error)

    async def _notify_if_signed_out(self, error: Exception) -> bool:
        """Whether ``error`` ended the run because Jira no longer accepts the sign-in, after telling its owner."""
        if not isinstance(error, ReconnectRequiredError):
            return False
        if not await switched_off_after_rejection(self, error):
            await notify_reconnect(self, str(error))
        return True

    async def _stop_if_signed_out(self) -> bool:
        """Raise when Jira no longer accepts the token or password. Jira Data Center also answers 401 for a
        permission the account lacks, so only a refused read of the account itself counts. Returns whether
        Jira confirmed the sign-in; False when the check could not tell."""
        try:
            response = await self.data_source.get_current_user_v2()
        except Exception as e:
            self.logger.debug("Could not check the Jira sign-in: %s", e)
            return False
        if response.status != HttpStatusCode.UNAUTHORIZED.value:
            return response.status == HttpStatusCode.SUCCESS.value
        why = "its token or password is not renewed automatically"
        self.logger.error(
            "Jira rejected the connector's credentials (HTTP 401) and they cannot be renewed (%s). The token was "
            "revoked, expired or is wrong, or its app was removed. The sync stops until the connector is reconnected.",
            why,
        )
        raise ReconnectRequiredError(
            f"Jira rejected this connector's sign-in ({why}). It may have been revoked or expired, or its app or "
            "account may have been removed. Syncing stopped and nothing was removed. Reconnect it, or replace its "
            "token, in the connector's settings."
        )

    async def run_sync(self) -> None:
        """
        Run sync of Jira projects and issues - only new/updated tickets
        """
        try:
            # Reset so a value left by an earlier run never counts as this run's listing. The removal
            # pass needs no client, so a run whose init fails still removes a link it should not keep.
            self._user_listing = None
            await self.drop_authenticator_link_if_listed()

            if not self.data_source:
                # ``init()`` returns False (rather than raising) on missing /
                # invalid auth config. Without this check we would proceed
                # against a None ``self.data_source`` and the first datasource
                # call would surface a ``ValueError("DataSource not
                # initialized")``, which is harder to diagnose than a clear
                # "init failed" at the top of the orchestration.
                if not await self.init():
                    raise RuntimeError(
                        f"Jira Data Center connector {self.connector_id} init failed; "
                        "check auth configuration (authType / baseUrl / credentials)"
                    )

            await self._stop_if_signed_out()
            own_email, own_key = await self._read_own_account()
            await self._read_server_version()

            # Load sync and indexing filters (loaded in run_sync to ensure latest values)
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service,
                "jira",
                self.connector_id,
                self.logger
            )

            # A failed read raises: read as none, the sync would stop as if the org had no users, and nobody be told.
            users = await self.data_entities_processor.get_all_active_users(raise_on_error=True)

            if not users:
                self.logger.info("ℹ️ No users found")
                return

            # Fetch and sync users
            self._kept_unread_access = False
            self._kept_after_refusal = []
            self._role_ids = {}  # no role list read this sync: a comment restricted to a role grants nobody
            self._principals_stored = {}
            async with self.removing_listed_authenticator_link_on_failure():
                jira_users = await self._fetch_users()
                if self._user_read_unfinished:
                    # Access already stored is kept; what has none stored yet is saved from what
                    # was read, since holding it back would leave it with no access at all.
                    self.logger.warning(
                        "⚠️ The Jira user list could not be read in full: stored group members, roles, leads and "
                        "project access are kept, and anything with nothing stored is saved from what was read. "
                        "The next sync reads it again"
                    )
                jira_users = await self._eligible_users(jira_users)
                self._newly_listed_user_keys = await self._note_newly_listed(jira_users)
                if jira_users:
                    await self.data_entities_processor.on_new_app_users(jira_users)
                    self.logger.info(f"👥 Synced {len(jira_users)} Jira users")
                await self._withdraw_unlisted_app_users(jira_users)
            await self.register_authenticated_source_user(
                own_email, own_key, listing=self._user_listing,
            )

            # Fetch and sync user groups (returns mapping for role resolution). Saving a
            # group replaces its members, so on an unfinished user read a group whose
            # members are stored keeps them.
            group_memberships = await self._sync_user_groups(jira_users)
            if group_memberships is not None and group_memberships.cut_off:
                # Groups past the picker limit are never read, on any sync: lasting, like a
                # refusal, so every project's stored grants and the groups they name are kept,
                # and so are the stored groups this sync's schemes grant, including for the
                # first time. A stored group past the limit that no grant names is not kept:
                # it gives no one access, and it may be one Jira removed.
                self._kept_after_refusal.append(("projects", ""))
                self._kept_after_refusal.append(("scheme_groups", ""))

            app_roles_mapping = self._app_roles_mapping
            await self._read_level_roles()

            # Get project_keys filter if configured (to fetch only those projects)
            allowed_keys = None
            project_keys_operator = None
            if self.sync_filters:
                project_keys_filter = self.sync_filters.get(SyncFilterKey.PROJECT_KEYS)
                if project_keys_filter:
                    allowed_keys = project_keys_filter.get_value(default=[])
                    project_keys_operator = project_keys_filter.get_operator()
                    if allowed_keys:
                        # Extract operator value string (handles both enum and string)
                        operator_value = project_keys_operator.value if hasattr(project_keys_operator, 'value') else str(project_keys_operator) if project_keys_operator else "in"
                        action = "Excluding" if operator_value == "not_in" else "Including"
                        self.logger.info(f"🔍 Project keys filter: {action} projects: {allowed_keys}")
                    else:
                        # Empty list = no restriction (same as Cloud); sync all visible projects
                        allowed_keys = None
                        self.logger.info("🔍 Project keys filter is empty — syncing all visible projects (DC)")
            # Fetch projects
            projects, raw_projects = await self._fetch_projects(
                allowed_keys, project_keys_operator, jira_users,
                app_roles_mapping=app_roles_mapping,
            )

            # Sync project roles BEFORE RecordGroups
            project_keys_for_roles = [proj.short_name for proj, _ in projects]
            if group_memberships is None:
                # A role saved without a group's members would take their access away.
                self.logger.warning(
                    "Keeping the stored members of every project role: the group list could not be read in full"
                )
            else:
                await self._sync_project_roles(
                    project_keys_for_roles,
                    jira_users,
                    group_memberships.members,
                    groups_cut_off=group_memberships.cut_off,
                )

            # Sync project lead roles
            await self._sync_project_lead_roles(raw_projects, jira_users)
            await self._note_kept_after_refusal(projects)

            # Saving a project replaces its access list, so projects whose scheme could not
            # be read are left as stored; their issues are still synced below.
            readable_projects = [(group, perms) for group, perms in projects if perms is not None]
            for group, perms in projects:
                if perms is None:
                    self.logger.warning(
                        "Keeping the stored access of project %s: its permission scheme could not be read",
                        group.short_name,
                    )
                    # Noted as seen by a full sync in progress when it has stored grants, so
                    # the unlink after that sync does not take away the access kept here.
                    await self._has_stored_access("record_group", str(group.external_group_id))
            readable_projects = await self._keep_stored_project_access(readable_projects)
            await self.data_entities_processor.on_new_record_groups(readable_projects)

            # Sync issues for all projects
            last_sync_time = await self._get_issues_sync_checkpoint()
            sync_stats = await self._sync_all_project_issues(projects, jira_users, last_sync_time)

            await self._update_issues_sync_checkpoint(sync_stats, len(projects))

            await self._handle_issue_deletions(last_sync_time)

            placeholders_backfilled = await self._sweep_placeholder_records(
                synced_project_ids={p.external_group_id for p, _ in projects},
                # Projects whose leveled issues were all read again get their stubs submitted
                # too, so stubs written open before issue security was applied are corrected once.
                full_sync_project_ids=(sync_stats.get("full_sync_project_ids") or set())
                | (sync_stats.get("leveled_reread_project_ids") or set()),
            )
            if self._newly_listed_user_keys and not sync_stats.get("failed_project_keys") and placeholders_backfilled is not None:
                # Every project read re-read their leveled issues (the retry marker, saved before its walk), and the
                # sweep re-secured those projects' stubs. A project this sync did not read (a project-key filter, or
                # missing from the project list) keeps its older generation and is read when next synced.
                await self.issues_sync_point.update_sync_point(
                    PEOPLE_REREAD_KEY, {"accounts": "[]", "generation": self._people_generation,
                                        "base": self._people_generation})
            if placeholders_backfilled is not None:
                # Only now: a project whose stubs the sweep could not re-secure is owed the walk and sweep again.
                for key in self._people_read_due:
                    await self._update_project_sync_checkpoint(key, people_read=self._people_generation)

            failed_keys = sync_stats.get("failed_project_keys") or []
            failed_statuses = sync_stats.get("failed_project_statuses") or {}
            for key in failed_keys:
                # Issues not read would look gone to a full sync's unlink.
                self._note_unread(failed_statuses.get(key), ("project_issues", key))
            await self._note_kept_after_refusal(projects)
            if failed_keys:
                preview = ", ".join(failed_keys[:10])
                if len(failed_keys) > 10:
                    preview = f"{preview}, and {len(failed_keys) - 10} more"
                self.logger.warning(
                    "⚠️ Jira DC sync: %s/%s project(s) failed to sync issues: %s",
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

            self.logger.info(
                f"✅ Jira sync completed. Total: {sync_stats['total_synced']} issues "
                f"(New: {sync_stats['new_count']}, Updated: {sync_stats['updated_count']}); "
                f"placeholders backfilled: {placeholders_backfilled}"
            )

        except Exception as e:
            self.logger.error(f"❌ Error during Jira sync: {e}", exc_info=True)
            if not await self._notify_if_signed_out(e):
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
        except Exception:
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
        self, projects: list[tuple[RecordGroup, list[Permission]]]
    ) -> list[tuple[RecordGroup, list[Permission]]]:
        """Leave out the projects whose access list may be partial this sync and that already
        have stored access, so their stored list is kept. The rest are saved as read."""
        kept: list[tuple[RecordGroup, list[Permission]]] = []
        for group, permissions in projects:
            if self._project_access_may_be_partial(group.short_name) and await self._has_stored_access(
                "record_group", str(group.external_group_id)
            ):
                self.logger.warning(
                    "Keeping the stored access of project %s: its access list may be incomplete this sync",
                    group.short_name,
                )
                continue
            kept.append((group, permissions))
        return kept

    async def _without_stored_members(
        self, entity: str, items: list[tuple[Any, list[AppUser]]]
    ) -> list[tuple[Any, list[AppUser]]]:
        """On an unfinished user read, leave out the groups or roles (``entity`` is
        ``user_group`` or ``role``) whose members are stored, so they keep them. One with
        no members stored is saved with the members that were read."""
        kept: list[tuple[Any, list[AppUser]]] = []
        for item, members in items:
            external_id = item.source_user_group_id if entity == "user_group" else item.source_role_id
            if await self._has_stored_access(entity, external_id):
                self.logger.warning(
                    "Keeping the stored members of %s: the Jira user list could not be read in full", item.name
                )
                continue
            kept.append((item, members))
        return kept

    async def _without_unresolved_stored_leads(
        self,
        lead_roles: list[tuple[AppRole, list[AppUser]]],
        unresolved_leads: dict[str, tuple[str, Optional[str]]],
    ) -> list[tuple[AppRole, list[AppUser]]]:
        """Leave out the lead roles whose lead the short user list did not have, when that
        lead role or its project has stored access. A renamed project's saved lead role is
        under the old key, so its project's stored access keeps an empty lead role under the
        new key from being saved."""
        kept: list[tuple[AppRole, list[AppUser]]] = []
        for role, members in lead_roles:
            unresolved = unresolved_leads.get(role.source_role_id)
            if unresolved is not None:
                project_key, project_id = unresolved
                if await self._has_stored_access("role", role.source_role_id) or (
                    project_id and await self._has_stored_access("record_group", str(project_id))
                ):
                    self.logger.warning(
                        "Keeping the stored lead of project %s: the lead was not in the Jira user list, "
                        "which could not be read in full",
                        project_key,
                    )
                    continue
            kept.append((role, members))
        return kept

    async def _update_issues_sync_checkpoint(self, stats: dict[str, Any], project_count: int) -> None:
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
        failed_issue_attempts: dict[str, int] | None = None,
        given_up_issues: dict[str, str] | None = None,
        security_levels: str | None = None,
        child_parents: str | None = None,
        browse_holders: str | None = None,
        no_level_read: str | None = None,
        people_read: int | None = None,
        given_up_retried: int | None = None,
        comment_retry: str | None = None,
    ) -> None:
        """
        Update project-specific sync checkpoint.

        Args:
            project_key: Project key (e.g., "PROJ")
            last_sync_time: Timestamp when checkpoint was updated (metadata only)
            last_issue_updated: Updated timestamp of last processed issue (used for resume AND next incremental sync)
            failed_issue_attempts: Issue id -> runs it has failed to process, for issues holding the checkpoint
            given_up_issues: Issue id -> updated value when it was given up on, for issues skipped until they change
            security_levels: JSON map of level id -> digest of its holders (``"*"`` marks a read to repeat)
            child_parents: JSON map of parent issue id -> epic key whose children are still to be read again
            browse_holders: Digest of the Browse holders that name people per issue ("?" when unread)
            no_level_read: ``NO_LEVEL_READ`` once every stored issue was read with ``level IS EMPTY``
            people_read: the people re-read generation the project's last clean walk and stub sweep covered
            given_up_retried: the people re-read generation whose walk retried the issues given up on
            comment_retry: JSON list of issue ids whose restricted comments are to be written again
        """
        sync_point_key = f"project_{project_key}"

        # Read existing to preserve values not being updated
        existing = await self._get_project_sync_checkpoint(project_key)

        sync_point_data = {
            "last_sync_time": last_sync_time if last_sync_time is not None else existing.get("last_sync_time"),
            "last_issue_updated": last_issue_updated if last_issue_updated is not None else existing.get("last_issue_updated")
        }
        # Written even when empty: Neo4j merges sync point fields, so an omitted field would keep its old value.
        for field, value in (("failed_issue_attempts", failed_issue_attempts), ("given_up_issues", given_up_issues)):
            stored = value if value is not None else _stored_map(existing.get(field))
            if stored or existing.get(field):
                sync_point_data[field] = json.dumps(stored, sort_keys=True)
        # Kept as JSON text: a sync point holds primitives only.
        for field, text in (
            ("security_levels", security_levels), ("child_parents", child_parents), ("browse_holders", browse_holders),
            ("no_level_read", no_level_read), ("people_read", people_read), ("given_up_retried", given_up_retried),
            ("comment_retry", comment_retry),
        ):
            stored_text = text if text is not None else existing.get(field)
            if stored_text is not None:
                sync_point_data[field] = stored_text

        await self.issues_sync_point.update_sync_point(sync_point_key, sync_point_data)

    async def _handle_issue_deletions(self, global_last_sync_time: Optional[int]) -> None:
        """Reconcile deleted issues via ``GET /rest/auditing/1.0/events`` (separate sync checkpoint)."""
        audit_sync_key = "issues_audit_deletions"

        try:
            audit_sync_point_data = await self.issues_sync_point.read_sync_point(audit_sync_key)
            audit_last_sync_time = audit_sync_point_data.get("last_sync_time") if audit_sync_point_data else None
        except Exception:
            audit_last_sync_time = None

        deletion_check_time = audit_last_sync_time or global_last_sync_time
        if not deletion_check_time:
            return

        try:
            deleted_count = await self._detect_and_handle_deletions(deletion_check_time)
        except Exception as e:
            self.logger.error(
                "❌ Audit deletion pass failed (window from %s): %s",
                deletion_check_time, e,
                exc_info=True,
            )
            return

        if deleted_count is None:
            self.logger.warning(
                "Keeping the audit deletion checkpoint (window from %s): the audit log could not "
                "be read in full, so the next sync reads this window again",
                deletion_check_time,
            )
            return

        try:
            await self.issues_sync_point.update_sync_point(
                audit_sync_key,
                {"last_sync_time": get_epoch_timestamp_in_ms()},
            )
        except Exception as e:
            self.logger.warning(
                "⚠️ Failed to advance audit deletion checkpoint: %s", e
            )

    # ============================================================================
    # Deletion Handling (DC audit log)
    # ============================================================================

    @staticmethod
    def _issue_key_from_auditing_event(entity: dict[str, Any]) -> str | None:
        """Extract an issue key from a ``/rest/auditing/1.0/events`` row."""
        for obj in entity.get("affectedObjects") or []:
            if not isinstance(obj, dict):
                continue
            if (obj.get("type") or "").upper() == "ISSUE":
                name = obj.get("name")
                if name:
                    return str(name)
        return None

    async def _detect_and_handle_deletions(self, last_sync_time: int) -> Optional[int]:
        """Fetch deleted issue keys from the audit log and delete each one flat.

        Returns None when the audit log could not be read, or an issue could not be
        deleted, so the caller keeps its checkpoint.
        """
        self.logger.info("🔍 Checking for deleted issues via Jira DC audit log...")

        deleted_issue_keys = await self._fetch_deleted_issues_from_audit(last_sync_time)
        if deleted_issue_keys is None:
            return None
        if not deleted_issue_keys:
            self.logger.info("ℹ️ No deleted issues found in DC audit log")
            return 0

        deleted_count = 0
        failed_keys: list[str] = []
        for issue_key in deleted_issue_keys:
            try:
                await self._handle_deleted_issue(issue_key)
                deleted_count += 1
            except Exception as e:
                failed_keys.append(issue_key)
                self.logger.error("❌ Error handling deleted issue %s: %s", issue_key, e)

        if failed_keys:
            # Kept checkpoint: the next sync retries them, and a delete that already
            # committed is a no-op then (the issue is no longer found).
            self.logger.warning(
                "Could not delete %d issue(s) the audit log reports deleted (%s)",
                len(failed_keys), ", ".join(failed_keys),
            )
            return None
        return deleted_count

    async def _fetch_deleted_issues_from_audit(self, last_sync_time: int) -> Optional[list[str]]:
        """Return issue keys deleted since ``last_sync_time`` (admin-only auditing API).

        Returns None when a page of the audit log could not be read.
        """
        from_date = datetime.fromtimestamp(
            last_sync_time / 1000, tz=timezone.utc,
        ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        to_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

        deleted_issue_keys: list[str] = []
        offset = 0
        limit = AUDIT_PAGE_SIZE

        while True:
            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_auditing_events_v1(
                    offset=offset,
                    limit=limit,
                    from_=from_date,
                    to=to_date,
                    actions=DC_AUDIT_ISSUE_DELETED_ACTIONS,
                    categories=DC_AUDIT_ISSUE_CATEGORY,
                )

                if response.status in (
                    HttpStatusCode.UNAUTHORIZED.value,
                    HttpStatusCode.FORBIDDEN.value,
                ):
                    self.logger.warning(
                        "⚠️ DC /rest/auditing/1.0/events returned %s — configuring "
                        "user lacks Jira System Administrator. Skipping deletion "
                        "reconciliation.",
                        response.status,
                    )
                    if response.status == HttpStatusCode.FORBIDDEN.value:
                        await self.notify(
                            type=NotificationType.CONNECTOR_WARNING,
                            severity=NotificationSeverity.WARNING,
                            title=self._notification_title("is missing the audit log permission"),
                            message=(
                                "The connector's Jira account lacks the System Administrator "
                                "permission needed to read the audit log, so issues deleted in "
                                "Jira may still appear in search. Ask a Jira admin to grant it "
                                "to enable deletion detection."
                            ),
                        )
                    # Deletions in this window are applied once access is granted.
                    return None

                if response.status == HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(
                        "⚠️ DC /rest/auditing/1.0/events unavailable (404). "
                        "Skipping deletion reconciliation."
                    )
                    return []

                if response.status != HttpStatusCode.OK.value:
                    self.logger.warning(
                        "⚠️ Failed to fetch DC auditing events (HTTP %s): %s",
                        response.status, response.text(),
                    )
                    return None

                audit_data = response.json() or {}
                entities = audit_data.get("entities") or []
                if not entities:
                    break

                for entity in entities:
                    issue_key = self._issue_key_from_auditing_event(entity)
                    if issue_key:
                        deleted_issue_keys.append(issue_key)
                        self.logger.debug(
                            "Audit: Issue %s deleted at %s",
                            issue_key, entity.get("timestamp"),
                        )

                paging = audit_data.get("pagingInfo") or {}
                if paging.get("lastPage", True):
                    break

                next_offset = paging.get("nextPageOffset")
                if next_offset is not None:
                    offset = int(next_offset)
                else:
                    offset += len(entities)

            except Exception as e:
                self.logger.error(
                    "❌ Error fetching DC auditing events at offset %s: %s",
                    offset, e,
                )
                return None

        return list(dict.fromkeys(deleted_issue_keys))

    async def _handle_deleted_issue(self, issue_key: str) -> None:
        """Delete local records for one issue confirmed gone in Jira (flat)."""
        try:
            self.logger.info(f"🗑️ Handling deletion of issue {issue_key}")

            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_issue_v2(issueIdOrKey=issue_key)
                if response.status == HttpStatusCode.OK.value:
                    self.logger.warning(
                        "⚠️ Issue %s still exists in Jira (audit row was a "
                        "move/rename, not a deletion) — skipping",
                        issue_key,
                    )
                    return
            except Exception:
                pass

            issue_record = await self.data_entities_processor.get_record_by_issue_key(
                connector_id=self.connector_id,
                issue_key=issue_key,
            )

            if not issue_record:
                self.logger.warning(
                    "⚠️ Issue %s not found in database "
                    "(already deleted or never synced?)",
                    issue_key,
                )
                return

            self.logger.info(
                "✅ Found issue %s internal=%s external=%s",
                issue_key, issue_record.id, issue_record.external_record_id,
            )

            # Attachments hang off the issue by ATTACHMENT edges and go with it, and so do its comment records;
            # sub-tasks survive and are re-pointed at what the issue hung under.
            comments = await self._stored_comment_records(issue_record.external_record_id)
            result = await self.data_entities_processor.on_records_deleted_cascade(
                [issue_record.id, *(c.id for c in comments)], self.connector_id, cascade_children=False,
                include_trashed_roots=True,
            )
            if not (result or {}).get("success", False):
                # Raised so the audit checkpoint is kept and the next sync retries it.
                raise RuntimeError(f"delete failed: {(result or {}).get('reason')}")

            self.logger.info(
                "🗑️ %s issue %s (%s direct attachments and comment records)",
                "Moved to the trash" if result.get("softDeleted") else "Deleted",
                issue_key, max(len(result.get("deleted_records") or []) - 1, 0),
            )

        except Exception as e:
            self.logger.error(
                "❌ Error handling deleted issue %s: %s", issue_key, e, exc_info=True,
            )
            raise

    # ============================================================================
    # User & Group Management
    # ============================================================================

    async def _link_users_and_groups(self) -> None:
        """The sync's user and group steps. Project roles, grants and issue edges wait for the next full sync."""
        if not self.data_source:
            return
        with self._keep_sync_state(*self._SYNC_STATE):
            self._kept_unread_access = False
            self._kept_after_refusal = []
            await self._read_server_version()
            jira_users = await self._eligible_users(await self._fetch_users())
            # Linked here, they are no longer new to the next sync: its re-read of their issues is saved first.
            await self._note_newly_listed(jira_users)
            if jira_users:
                await self.data_entities_processor.on_new_app_users(jira_users)
            await self._sync_user_groups(jira_users)

    async def _fetch_users(self) -> list[AppUser]:
        """
        Fetch and resolve active Jira DC users:

        1. Bulk enumerate via ``/user/list`` (preferred) or ``/user/search`` fallback
        2. Resolve visible-email + cached users in memory
        3. Reverse-lookup remaining PipesHub emails when bulk left gaps
           (hidden emails, incomplete search, or bulk forbidden)

        Identifier is ``key`` (immutable), falling back to ``accountId`` / ``name``.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        self._dc_name_to_source_id = {}
        self._user_read_unfinished = False
        self._user_listing = None

        # A failed read raises: read as no links, it would link no one while product access is unknown.
        cached_app_users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        self._stored_app_users = cached_app_users
        # A failed read raises, not "no one to look hidden-email accounts up by": those accounts would go unlinked.
        pipeshub_users = await self.data_entities_processor.get_all_active_users(raise_on_error=True)

        cached_key_to_email: dict[str, str] = {
            u.source_user_id: u.email
            for u in cached_app_users
            if u.source_user_id and u.email
        }
        pipeshub_emails: set[str] = {
            u.email.lower() for u in pipeshub_users if u.email
        }

        raw_jira_users = await self._fetch_all_jira_users_bulk()

        all_active_user_keys: set[str] = set()
        # Keyed by account: two accounts may share an email, and only one of them may have product access.
        visible_email_map: dict[str, str] = {}
        key_to_display: dict[str, str] = {}

        self._seen_user_keys = set()
        for user in raw_jira_users:
            user_key = user.get("accountId") or user.get("key") or user.get("name")
            if not user_key:
                continue
            self._seen_user_keys.add(user_key)
            if not user.get("active", True):
                continue

            all_active_user_keys.add(user_key)
            key_to_display[user_key] = user.get("displayName", "")
            username = user.get("name")
            if username:
                self._dc_name_to_source_id[username.lower()] = user_key
            email = user.get("emailAddress")
            if email:
                visible_email_map[user_key] = email.lower()

        self.logger.info(
            f"👥 Jira DC bulk: {len(all_active_user_keys)} active users, "
            f"{len(visible_email_map)} with visible email"
        )
        self._listed_user_keys = all_active_user_keys

        resolved: dict[str, AppUser] = {}
        org_id = self.data_entities_processor.org_id

        for user_key, email_lower in visible_email_map.items():
            resolved[user_key] = AppUser(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_id=user_key,
                org_id=org_id,
                email=email_lower,
                full_name=key_to_display.get(user_key, email_lower),
                is_active=True,
            )

        for user_key, email in cached_key_to_email.items():
            if user_key in all_active_user_keys and user_key not in resolved:
                resolved[user_key] = AppUser(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_user_id=user_key,
                    org_id=org_id,
                    email=email,
                    full_name=key_to_display.get(user_key, email),
                    is_active=True,
                )

        unresolved_user_keys = all_active_user_keys - resolved.keys()
        unresolved_count = len(unresolved_user_keys)
        candidate_emails = pipeshub_emails - {u.email.lower() for u in resolved.values()}
        candidate_count = len(candidate_emails)

        self.logger.info(
            f"👥 Resolution state: {len(resolved)} resolved, "
            f"{unresolved_count} unresolved Jira users, "
            f"{candidate_count} PipesHub candidate emails"
        )

        needs_reverse = (
            unresolved_count > 0
            or self._user_bulk_forbidden
            or self._user_bulk_incomplete
        )
        if needs_reverse and candidate_count > 0:
            new_found = await self._resolve_private_email_users(
                candidate_emails, unresolved_user_keys, resolved
            )
            self.logger.info(f"👥 Reverse lookup resolved {new_found} additional users")
        elif not needs_reverse:
            self.logger.info("👥 All Jira DC users resolved, no reverse lookup needed")

        self.logger.info(f"👥 Total: {len(resolved)} Jira DC AppUsers resolved")
        if self._user_read_unfinished:
            self.logger.warning(
                "⚠️ The Jira user list could not be read in full; when an earlier sync left access to keep, "
                "every group's members and project role, and the lead and access of projects that name "
                "a missing user, are kept as stored this sync"
            )
        self._user_listing = self._listing_of(raw_jira_users, resolved)
        await self._settle_authenticator(self._user_listing)
        return list(resolved.values())

    def _note_rows_read(self, rows: list[dict[str, Any]]) -> None:
        """Add a page's rows, as it arrives, to this read's listing, which stays unfinished until the read ends: it
        can show a row's user PRESENT, never anyone ABSENT. A later page that fails then still lets the failure path
        (``removing_listed_authenticator_link_on_failure``) remove the link of an authenticator an earlier page named.
        The whole read's listing (``_listing_of``) replaces it once every page is in."""
        if self._user_listing is None:
            self._user_listing = SourceUserListing(includes_inactive=True)
        for user in rows:
            email = user.get("emailAddress") if isinstance(user, dict) else None
            key = (user.get("accountId") or user.get("key") or user.get("name")) if isinstance(user, dict) else None
            self._user_listing.add_row(email if isinstance(email, str) and email.strip() else None, key)

    def _listing_of(self, raw_jira_users: list[dict[str, Any]], resolved: dict[str, AppUser]) -> SourceUserListing:
        """The user read as a listing for the authenticator's link. /user/list lists every account, active or
        not; the search fallback (a release without /user/list) or a refused read may leave anyone out, so
        only the authenticator's own lookup can show them absent. An account whose email neither the read
        nor the reverse lookup resolved is an unidentified row."""
        listing = SourceUserListing(includes_inactive=not (self._user_bulk_incomplete or self._user_bulk_forbidden))
        for user in raw_jira_users:
            user_key = user.get("accountId") or user.get("key") or user.get("name")
            email = user.get("emailAddress") if isinstance(user.get("emailAddress"), str) else None
            if not (email and email.strip()) and user_key in resolved:
                email = resolved[user_key].email
            listing.add_row(email, user_key)
        if self._user_list_rows_dropped:
            listing.row_failed(f"{self._user_list_rows_dropped} user list row(s) were not users")
        if self._user_read_unfinished:
            listing.cut("the user list was not read to its end")
        elif self._user_list_end_unsaid:
            listing.cut("the user list did not say it ended")
        else:
            listing.finish()
        return listing

    async def _settle_authenticator(self, listing: SourceUserListing) -> None:
        """When the read cannot tell, look the authenticator up by email, active or not: found, they are
        PRESENT; ABSENT only when no row of the answer may hide them. A failed lookup leaves them UNKNOWN."""
        email = await self.authenticator_email()
        if not email or listing.presence(email) is not Presence.UNKNOWN:
            return
        wanted = email.strip().lower()
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_user_search_v2(username=email, includeInactive=True, maxResults=50)
            if response.status != HttpStatusCode.OK.value:
                return
            rows = self._safe_json_parse(response, "authenticator lookup")
        except Exception as e:
            self.logger.warning("Could not look up the authenticator among the Jira users: %s", e)
            return
        if not isinstance(rows, list):
            return
        def shown(row: object) -> str:
            address = row.get("emailAddress") if isinstance(row, dict) else None
            return address.strip().lower() if isinstance(address, str) else ""

        if any(shown(r) == wanted for r in rows):
            listing.settle(email, Presence.PRESENT)
        # A malformed row or one with its email hidden may be the authenticator, and a full page may hide the match.
        elif all("@" in shown(r) for r in rows) and len(rows) < 50:
            listing.settle(email, Presence.ABSENT)

    async def _fetch_users_via_list(self) -> list[dict[str, Any]] | None:
        """
        Cursor-paginated fetch via ``GET /rest/api/2/user/list``.

        Returns users on success, ``None`` when the endpoint is unavailable
        (caller falls back to ``/user/search``).
        """
        users: list[dict[str, Any]] = []
        cursor: str | None = None
        # DC has no OAuth refresh — one datasource for the whole pagination loop.
        datasource = await self._get_fresh_datasource()

        while True:
            # GET /rest/api/2/user/list documents only cursor and maxResults (11.2.1 and 10.3.27); rows carry
            # their own `active`, filtered below.
            response = await datasource.get_user_list_v2(
                cursor=cursor,
                maxResults=USER_LIST_PAGE_SIZE,
            )

            if response.status in (
                HttpStatusCode.NOT_FOUND.value,
                HttpStatusCode.METHOD_NOT_ALLOWED.value,
            ):
                self.logger.info(
                    "ℹ️ DC /user/list returned %s — falling back to /user/search",
                    response.status,
                )
                return None

            if response.status != HttpStatusCode.OK.value:
                if response.status in (
                    HttpStatusCode.UNAUTHORIZED.value,
                    HttpStatusCode.FORBIDDEN.value,
                ):
                    self._user_bulk_forbidden = True
                    if users or cursor is not None:
                        # Earlier pages were allowed, so this is not "no users".
                        self._user_read_unfinished = True
                    else:
                        self._user_bulk_refused = True
                    self.logger.warning(
                        "⚠️ DC /user/list returned %s — configuring user lacks "
                        "'Browse users and groups'. Returning %s users collected "
                        "so far; user resolution will degrade to PipesHub-directory "
                        "reverse lookup only.",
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
                raise Exception(f"Failed to fetch users via /user/list: {response.text()}")

            payload = self._safe_json_parse(response, "users list")
            if payload is None:
                self.logger.error("Failed to parse /user/list response, stopping list fetch")
                self._user_read_unfinished = True
                break

            page = _parse_jira_dc_user_list_page(payload)
            if page is None:
                self.logger.error("/user/list response is not a page of users, stopping list fetch")
                self._user_read_unfinished = True
                break
            batch_users, next_cursor = page
            self._user_list_rows_dropped += _non_user_rows(payload)
            users.extend(batch_users)
            self._note_rows_read(batch_users)
            if not next_cursor:
                is_last = payload.get("isLast") if isinstance(payload, dict) else None
                if is_last is False:
                    self.logger.error("/user/list says more users follow but gave no cursor")
                    self._user_read_unfinished = True
                elif is_last is not True:
                    self._user_list_end_unsaid = True
                break
            cursor = next_cursor

        self.logger.info("👥 Jira DC /user/list returned %s users", len(users))
        return users

    async def _fetch_users_via_search(self) -> list[dict[str, Any]]:
        """
        Paginated fetch via ``GET /rest/api/2/user/search?username=.``.

        Pages until an empty or short page. Dedupes by user key so a stuck
        ``startAt`` (Jira 10+ JRASERVER-78660) cannot loop forever.
        """
        users: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        start_at = 0
        datasource = await self._get_fresh_datasource()

        while True:
            response = await datasource.get_user_search_v2(
                username=".",
                includeInactive=False,
                maxResults=USER_PAGE_SIZE,
                startAt=start_at,
            )

            if response.status != HttpStatusCode.OK.value:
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
                        "⚠️ DC /user/search returned %s — configuring user lacks "
                        "'Browse users and groups'. Returning %s users collected "
                        "so far; user resolution will degrade to PipesHub-directory "
                        "reverse lookup only.",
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
                raise Exception(f"Failed to fetch users: {response.text()}")

            users_batch = self._safe_json_parse(response, "users fetch")
            if users_batch is None:
                self.logger.error("Failed to parse users response, stopping user fetch")
                self._user_read_unfinished = True
                break

            if isinstance(users_batch, list):
                batch_users = users_batch
            elif isinstance(users_batch, dict) and isinstance(users_batch.get("values"), list):
                batch_users = users_batch["values"]
            else:
                # Not a page of users: it says nothing about whether more follow.
                self.logger.error("/user/search response is not a page of users, stopping user fetch")
                self._user_read_unfinished = True
                break

            if not batch_users:
                break

            new_in_page = 0
            for user in batch_users:
                user_key = user.get("accountId") or user.get("key") or user.get("name")
                if user_key and user_key in seen_keys:
                    continue
                if user_key:
                    seen_keys.add(user_key)
                users.append(user)
                self._note_rows_read([user])
                new_in_page += 1

            if new_in_page == 0:
                self.logger.warning(
                    "⚠️ DC /user/search returned no new users at startAt=%s "
                    "(collected %s). Stopping pagination.",
                    start_at, len(users),
                )
                break

            if len(batch_users) < USER_PAGE_SIZE:
                break

            start_at += USER_PAGE_SIZE

        self.logger.info("👥 Jira DC /user/search returned %s users", len(users))
        return users

    async def _fetch_all_jira_users_bulk(self) -> list[dict[str, Any]]:
        """
        Fetch Jira DC users for sync matching.

        Prefers ``GET /rest/api/2/user/list`` (cursor pagination). Falls back to
        ``GET /rest/api/2/user/search?username=.`` when ``/list`` is unavailable;
        search results are marked incomplete so reverse lookup can fill gaps.

        Endpoint behaviour by Jira DC/Server version (JRASERVER-78660):

        - ``/user/list`` — full directory enumeration (cursor pagination, up to
          2000/page). Available on Jira 10.3.13+ (back-ported to the 10.3 LTS) and
          11.0.0+. Returns 404 on 8.x, 9.x, 10.0–10.3.12, and 10.4+ feature releases
          that predate the back-port; those fall back to ``/user/search``.

        - ``/user/search`` — relevance/substring endpoint, not a documented
          directory-enumeration API. ``username="."`` matches against name /
          username / email, and in practice nearly every user matches (emails
          contain a ``.``), so it usually returns the whole directory. But on
          Jira 10+ it is hard-capped at the first 100 results (``startAt`` cannot
          page past); on 9.x and below ``startAt`` paginates normally (up to 1000
          per request). Because completeness is not guaranteed by contract (and the
          100-cap actively truncates on Jira 10+), this path sets
          ``_user_bulk_incomplete`` and the caller sweeps PipesHub candidate emails
          via per-email reverse lookup to fill any gap.
        """
        self._user_bulk_forbidden = False
        self._user_bulk_refused = False
        self._user_bulk_incomplete = False
        self._user_list_end_unsaid = False
        self._user_list_rows_dropped = 0

        list_users = await self._fetch_users_via_list() if self._dc_profile.user_list else None
        if list_users is not None:
            return list_users

        self._user_bulk_incomplete = True
        self.logger.info(
            "👥 Using /user/search for bulk users (incomplete on Jira 10+; "
            "reverse lookup will sweep PipesHub candidates)"
        )
        return await self._fetch_users_via_search()

    async def _resolve_private_email_users(
        self,
        candidate_emails: set[str],
        unresolved_user_keys: set[str],
        resolved: dict[str, "AppUser"],
        name_to_source_id: dict[str, str] | None = None,
    ) -> int:
        """
        Reverse-lookup PipesHub emails against Jira DC to resolve hidden-email users.
        Uses GET /rest/api/2/user/search?username=<email> for each candidate.
        Bounded concurrency and early termination.
        Returns the number of newly resolved users.
        """
        unresolved_count = len(unresolved_user_keys)
        new_found = 0
        semaphore = asyncio.Semaphore(10)
        datasource = await self._get_fresh_datasource()
        # Emails whose lookup failed without an answer, as opposed to "no such user".
        failed_lookups: list[str] = []

        async def try_resolve_email(email: str) -> Optional[tuple[str, str, str]]:
            """Returns (user_key, email, displayName) if found, else None."""
            async with semaphore:
                try:
                    response = await datasource.get_user_search_v2(
                        username=email,
                        maxResults=50,
                    )

                    if response.status != HttpStatusCode.OK.value:
                        if _is_unanswered_user_lookup(response.status, bulk_forbidden=self._user_bulk_forbidden):
                            failed_lookups.append(email)
                        return None

                    results = self._safe_json_parse(response, f"user_search({email})")
                    if results is None:
                        failed_lookups.append(email)
                        return None
                    if not results or not isinstance(results, list):
                        return None

                    # ``username=<email>`` is a substring match over name/username/
                    # email and can return several users, so don't trust results[0]:
                    # pick the exact email match. Otherwise trust a lone hit only
                    # when its email is hidden (absent) — a lone hit with a visible
                    # *mismatching* email is a fuzzy name/username match, not us.
                    matches = [u for u in results if isinstance(u, dict)]
                    user = next(
                        (u for u in matches if (u.get("emailAddress") or "").lower() == email.lower()),
                        None,
                    )
                    if user is None:
                        if len(matches) != 1:
                            return None
                        lone_email = matches[0].get("emailAddress")
                        if lone_email and lone_email.lower() != email.lower():
                            return None
                        user = matches[0]
                    user_key = user.get("accountId") or user.get("key") or user.get("name")
                    if not user_key:
                        return None
                    username = user.get("name")
                    if username:
                        self._dc_name_to_source_id[username.lower()] = user_key
                    display_name = user.get("displayName") or email
                    return (user_key, email, display_name)
                except Exception as e:
                    self.logger.debug(f"⚠️ Reverse lookup failed for {email}: {e}")
                    failed_lookups.append(email)
                    return None

        batch_size = 20
        email_list = list(candidate_emails)
        # When bulk was forbidden or incomplete, ``unresolved_count`` only reflects
        # the (partial) bulk set — disable early-exit and sweep all candidates.
        skip_early_exit = self._user_bulk_forbidden or self._user_bulk_incomplete

        for i in range(0, len(email_list), batch_size):
            if not skip_early_exit and new_found >= unresolved_count:
                break

            batch = email_list[i:i + batch_size]
            tasks = [try_resolve_email(email) for email in batch]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, Exception) or result is None:
                    continue
                user_key, email, display_name = result
                if user_key not in resolved:
                    resolved[user_key] = AppUser(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_user_id=user_key,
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
            and (skip_early_exit or not unresolved_user_keys <= resolved.keys())
        ):
            self._user_read_unfinished = True
            self.logger.warning(
                "⚠️ %s Jira DC user lookup(s) by email failed; those users may be missing this sync",
                len(failed_lookups),
            )

        return new_found

    async def _fetch_application_roles_to_groups_mapping(self) -> dict[str, list[dict[str, str]]]:
        """
        Fetch all application roles and their associated groups via
        ``GET /rest/api/2/applicationrole`` (Data Center).
        Always fetches fresh data from the API so that group membership
        changes in Jira are picked up on every sync.
        """
        mapping: dict[str, list[dict[str, str]]] = {}
        self._app_roles_forbidden = False
        self._app_roles_unread = False
        self._app_roles_read = False
        self._projects_naming_unread_roles = set()

        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_all_application_roles_v2()

            if response.status != HttpStatusCode.OK.value:
                if response.status == HttpStatusCode.FORBIDDEN.value:
                    self._app_roles_forbidden = True
                    self.logger.warning(
                        "⚠️ Application roles API returned 403 — configuring user is not a Jira admin. "
                        "Projects whose permission scheme uses applicationRole holders will "
                        "grant the configuring user direct access instead."
                    )
                    await self.notify(
                        type=NotificationType.CONNECTOR_WARNING,
                        severity=NotificationSeverity.WARNING,
                        title=self._notification_title("is missing the admin permission for application roles"),
                        message=(
                            "The connector's Jira account doesn't have Jira admin access, "
                            "so some users may not see all the Jira issues they can access "
                            "in Jira. Ask a Jira admin to grant it."
                        ),
                    )
                else:
                    # 400/404 answer the same way on every sync, so they map to nothing as before;
                    # anything else (401, 408, 429, 5xx, ...) leaves the mapping unknown.
                    self._app_roles_unread = is_inconclusive_status(response.status)
                    self.logger.warning(
                        "⚠️ Failed to fetch application roles (HTTP %s)", response.status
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

            defined_roles = 0
            for role in roles_data:
                role_key = role.get("key") if isinstance(role, dict) else None
                groups = role.get("groups") if isinstance(role, dict) else None
                if not role_key or not isinstance(groups, list) or not all(
                    isinstance(g, str) and g.strip() for g in groups
                ):
                    # Unreadable, or no key: it may be a role a project grants, so the roles
                    # missing from this mapping are unknown, not "no groups".
                    self._app_roles_unread = True
                    continue
                if role.get("defined") is False:
                    # `defined` has no description in ApplicationRoleBean (Jira DC REST 11.2,
                    # https://developer.atlassian.com/server/jira/platform/rest/v11002/api-group-applicationrole/),
                    # so a role marked not defined is not taken to grant access.
                    continue
                defined_roles += 1

                normalized = _application_role_groups_from_dc_role(role)
                if normalized:
                    mapping[role_key] = normalized
                    self.logger.debug(
                        "ApplicationRole '%s' → %s groups", role_key, len(normalized),
                    )

            if self._app_roles_unread:
                self.logger.warning("⚠️ Application roles response has an entry that is not a readable role")
            # Only an administrator reads the roles ("403 Returned if the current user is not an administrator",
            # Jira DC REST 11.2 GET /rest/api/2/applicationrole), so a list of readable roles is the whole picture.
            self._app_roles_read = defined_roles > 0 and not self._app_roles_unread
            self.logger.info(f"🔐 Fetched {len(mapping)} application roles with group mappings")

        except Exception as e:
            self.logger.error(f"❌ Error fetching application roles: {e}", exc_info=True)
            # A network error or an unparseable body: the mapping is unknown, not empty.
            self._app_roles_unread = True
            return {}

        return mapping

    async def _fallback_permissions_for_forbidden_scheme(
        self,
        project_key: str,
        status: int,
        stage: str,
    ) -> Optional[list[Permission]]:
        """Build a single-user BROWSE permission for the configuring user when
        the permission-scheme endpoints return 401/403 for this project.

        Mirrors the ``_app_roles_forbidden`` fallback in
        ``_fetch_application_roles_to_groups_mapping``: rather than indexing
        the project with no ACLs (which would silently hide it from search
        results across the org), give the configuring user direct READ access
        so they can still discover their own data.
        """
        if status == HttpStatusCode.UNAUTHORIZED.value and not await self._stop_if_signed_out():
            # The sign-in may be dead: it must not replace stored access with the owner's alone.
            self.logger.warning(
                "%s for %s returned 401 and Jira could not confirm the sign-in; keeping the project's stored access.",
                stage, project_key,
            )
            return None
        if self.creator_email:
            self.logger.warning(
                "⚠️ %s for %s returned %s — configuring user lacks Administer "
                "Projects. Granting configuring user '%s' direct BROWSE access "
                "instead of dropping all ACLs for this project.",
                stage, project_key, status, self.creator_email,
            )
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title(f"couldn't read permissions for project {project_key}"),
                message=(
                    f"The connector's Jira account can't read the permission scheme for "
                    f"{project_key}. Grant it project admin access; until then, only the "
                    "connector owner can access this project's issues in PipesHub."
                ),
            )
            return [Permission(
                entity_type=EntityType.USER,
                email=self.creator_email,
                type=PermissionType.READ,
            )]

        # A 403 doesn't say the project grants no one; saving [] would replace its stored access.
        self.logger.warning(
            "⚠️ %s for %s returned %s and no configuring user email resolved — "
            "keeping the project's stored access.",
            stage, project_key, status,
        )
        return None

    async def _fetch_project_permission_scheme(
        self,
        project_key: str,
        app_roles_mapping: dict[str, list[dict[str, str]]] = None,
        user_by_key: dict[str, "AppUser"] = None
    ) -> Optional[list[Permission]]:
        """
        Fetch permission holders for a project from its Permission Scheme (Data Center).

        Two calls, uniform across builds: ``GET /project/{key}/permissionscheme``
        (no expand) for the scheme id, then ``GET /permissionscheme/{schemeId}/permission``
        for the grants. ``?expand=all`` on the project endpoint is avoided because it
        500s on some DC/Server builds (internal RequestScope NPE from lazy holder
        expansion); the standalone grants endpoint expands no holders inline.

        Permission Schemes grant permissions (like BROWSE_PROJECTS) through different holder types:
        - group: Direct group permissions (e.g., "jira-software-users")
        - applicationRole: Product access (e.g., "jira-software") - resolved to associated groups
        - user: Individual user permissions (by accountId/email)
        - anyone: All authenticated users (org-level access)
        - projectRole: Project-specific roles (e.g., "Administrators", "Developers") inside that user or groups in role
        - projectLead: The project's designated lead user
        - sd.customer.portal.only: JSM portal customers (external users)
        - groupCustomField/userCustomField: Dynamic permissions based on issue fields

        Returns None when the scheme could not be read (on a 401/403, only when the
        configuring user's email can't be resolved for the fallback grant), so the caller
        keeps the project's stored access instead of replacing it.
        """
        permissions: list[Permission] = []
        self._browse_issue_holders.pop(project_key, None)

        try:
            datasource = await self._get_fresh_datasource()

            # Resolve the scheme in two steps instead of one ``?expand=all`` call.
            # ``GET /project/{key}/permissionscheme?expand=all`` 500s on some
            # DC/Server builds (internal RequestScope NPE — holders are expanded
            # lazily during serialization, after the request scope is torn down).
            # A bare scheme lookup + the standalone grants endpoint expands no
            # holders inline, so it works uniformly across builds.

            # Step 1: the scheme id assigned to this project (no expand).
            scheme_response = await datasource.get_assigned_permission_scheme_v2(
                projectKeyOrId=project_key,
            )

            if scheme_response.status != HttpStatusCode.OK.value:
                # ``GET /project/{key}/permissionscheme`` requires *Administer
                # Projects* (or global *Administer Jira*). Non-admin sync users
                # get a 401/403 with ``"You cannot edit the configuration of
                # this project."`` — same shape as the applicationroles 403
                # handled in ``_fetch_application_roles_to_groups_mapping``.
                # Mirror that fallback: rather than silently dropping all
                # BROWSE holders (which leaves the project indexed with empty
                # ACLs), grant the configuring user direct BROWSE so they can
                # at least see their own project content.
                if scheme_response.status in (
                    HttpStatusCode.UNAUTHORIZED.value,
                    HttpStatusCode.FORBIDDEN.value,
                ):
                    return await self._fallback_permissions_for_forbidden_scheme(
                        project_key=project_key,
                        status=scheme_response.status,
                        stage="permission scheme",
                    )
                self.logger.warning(f"⚠️ Failed to fetch permission scheme for {project_key}: {scheme_response.text()}")
                return None

            scheme_id = scheme_response.json().get("id")
            # Jira's built-in "Default Permission Scheme" has id 0, so only a missing id counts.
            if scheme_id is None:
                self.logger.warning(
                    "⚠️ Permission scheme for %s has no id — cannot fetch grants",
                    project_key,
                )
                return None

            # Step 2: grants from the standalone endpoint. No expand — the grant
            # ``holder.parameter`` (group name / user key / role id) is always
            # present, user emails resolve via ``user_by_key``, and expanding
            # holders inline is what triggers the NPE above.
            grants_response = await datasource.get_permission_scheme_grants_v2(
                schemeId=scheme_id,
            )

            if grants_response.status != HttpStatusCode.OK.value:
                if grants_response.status in (
                    HttpStatusCode.UNAUTHORIZED.value,
                    HttpStatusCode.FORBIDDEN.value,
                ):
                    return await self._fallback_permissions_for_forbidden_scheme(
                        project_key=project_key,
                        status=grants_response.status,
                        stage=f"permission grants (scheme {scheme_id})",
                    )
                self.logger.warning(
                    "⚠️ Failed to fetch permission grants for scheme %s: %s",
                    scheme_id,
                    grants_response.text(),
                )
                return None

            grants_answer = grants_response.json()
            holders = _browse_holders_of(grants_answer)
            if holders is None:
                # Not a PermissionGrantsBean: the project's stored access and holders stay as they are.
                self.logger.warning("Permission grants of scheme %s are not a list of grants; keeping %s as stored",
                                    scheme_id, project_key)
                return None
            self._browse_issue_holders[project_key] = holders
            permission_grants = grants_answer["permissions"]

            # Step 3: Filter for BROWSE_PROJECTS permission (determines who can see the project)
            relevant_permission_types = ["BROWSE_PROJECTS"]

            seen_holders = set()

            for grant in permission_grants:
                permission_name = grant.get("permission")

                if permission_name not in relevant_permission_types:
                    continue

                holder = grant.get("holder", {})
                holder_type = holder.get("type")
                holder_param = holder.get("parameter")
                holder_value = holder.get("value")

                # Create unique key for deduplication
                holder_key = f"{holder_type}:{holder_value or holder_param}"
                if holder_key in seen_holders:
                    continue
                seen_holders.add(holder_key)

                # Process different holder types and create Permission objects
                if holder_type == "group":
                    # DC uses ``parameter``; Cloud often uses ``value`` — accept either.
                    group_id = holder_param or holder_value
                    if group_id:
                        permissions.append(Permission(
                            entity_type=EntityType.GROUP,
                            external_id=group_id,
                            type=PermissionType.READ
                        ))

                elif holder_type == "applicationRole":
                    role_key = holder_param

                    if role_key and app_roles_mapping and role_key in app_roles_mapping:
                        role_groups = app_roles_mapping[role_key]
                        for group_info in role_groups:
                            # The group's name, as ``AppUserGroup.source_user_group_id``
                            # (``_normalize_jira_dc_group_row``), so ``on_new_record_groups`` resolves the edge.
                            group_key_value = group_info.get("groupId") or group_info.get("name")
                            if group_key_value:
                                group_key = f"group:{group_key_value}"
                                if group_key not in seen_holders:
                                    seen_holders.add(group_key)
                                    permissions.append(Permission(
                                        entity_type=EntityType.GROUP,
                                        external_id=group_key_value,
                                        type=PermissionType.READ
                                    ))
                    elif not role_key:
                        # Bare applicationRole (no parameter) = "any licensed user"
                        permissions.append(Permission(
                            entity_type=EntityType.ORG,
                            external_id="all_licensed_users",
                            type=PermissionType.READ
                        ))
                    elif self._app_roles_forbidden and self.creator_email:
                        # API returned 403 — can't resolve role to groups,
                        # grant only the configuring user instead of over-granting to ORG
                        user_key = f"user:{self.creator_email.lower()}"
                        if user_key not in seen_holders:
                            seen_holders.add(user_key)
                            permissions.append(Permission(
                                entity_type=EntityType.USER,
                                email=self.creator_email,
                                type=PermissionType.READ,
                            ))
                            self.logger.info(
                                "applicationRole '%s' unresolvable (403) — granting configuring user '%s' direct access on %s",
                                role_key, self.creator_email, project_key
                            )
                    elif self._app_roles_unread:
                        # The role's groups are unknown, not none: run_sync keeps this project's
                        # stored access, or saves what was read when nothing is stored.
                        self._projects_naming_unread_roles.add(project_key)
                        self.logger.warning(
                            "Cannot resolve applicationRole '%s' for project %s: the application roles "
                            "could not be read",
                            role_key, project_key,
                        )
                    else:
                        self.logger.warning(
                            "Cannot resolve applicationRole '%s' for project %s — skipping",
                            role_key, project_key
                        )

                elif holder_type == "user" and holder_param:
                    # Only an account in the synced directory is granted, never one an inline holder email names: that
                    # may be an account withdrawn this sync. The holder's "user" bean is an expandable element
                    # (https://docs.atlassian.com/software/jira/docs/api/REST/9.12.0/#api/2/permissionscheme-getPermissionSchemeGrants,
                    # "expand":"user,group,projectRole,field,all"), and this read does not expand. The parameter is the
                    # user key on every supported release, never a username (which another account may hold once
                    # renamed): Jira stores "the userkey, not the username"
                    # (https://developer.atlassian.com/server/jira/platform/renamable-users-in-jira-6-0/), and the
                    # single-user grant reads its argument as a "user key string" in the Java API of 8.5.0, 9.12.0,
                    # 10.3.0 and 11.0.0 (e.g. https://docs.atlassian.com/software/jira/docs/api/11.0.0/com/atlassian/jira/security/type/SingleUser.html).
                    listed = (user_by_key or {}).get(holder_param)
                    resolved_email = listed.email if listed else None
                    if resolved_email:
                        permissions.append(Permission(
                            entity_type=EntityType.USER,
                            email=resolved_email,
                            type=PermissionType.READ
                        ))
                    else:
                        self.logger.debug(f"  {project_key}: User permission skipped - cannot resolve key '{holder_param}'")

                elif holder_type == "anyone":
                    # All authenticated users have access handle public condition
                    permissions.append(Permission(
                        entity_type=EntityType.ORG,
                        external_id="anyone_authenticated",
                        type=PermissionType.READ
                    ))

                elif holder_type == "projectRole":
                    project_role = holder.get("projectRole", {})
                    role_name = project_role.get("name", f"Role_{holder_param}")
                    role_id = holder_param or project_role.get("id")

                    if role_name == "atlassian-addons-project-access":
                        continue

                    permissions.append(Permission(
                        entity_type=EntityType.ROLE,
                        external_id=f"{project_key}_{role_id}",
                        type=PermissionType.READ
                    ))

                elif holder_type == "sd.customer.portal.only":
                    # JSM Service Desk customers (portal access)
                    # These are external customers who only access via the service desk portal
                    # Their access is limited to their own tickets through the portal UI
                    self.logger.debug(f"  {project_key}: Skipping JSM portal customers (external users, not synced)")

                elif holder_type == "projectLead":
                    permissions.append(Permission(
                        entity_type=EntityType.ROLE,
                        external_id=f"{project_key}_projectLead",
                        type=PermissionType.READ
                    ))

                elif holder_type in BROWSE_ISSUE_HOLDER_TYPES:
                    # Named per issue: granted on each issue (core/jira_issue_security.py), not here.
                    continue

                else:
                    self.logger.warning(f"⚠️  {project_key}: Unknown holder type '{holder_type}' with param '{holder_param}' - skipping")

            return permissions

        except ReconnectRequiredError:
            raise
        except Exception as e:
            self.logger.error(f"❌ Error fetching permission scheme for project {project_key}: {e}", exc_info=True)
            return None

    async def _notify_group_sync_failed(self) -> None:
        await self.notify(
            type=NotificationType.CONNECTOR_GROUP_SYNC_ERROR,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title("couldn't sync user groups"),
            message=(
                "Couldn't load groups from Jira. The connector's Jira account needs "
                "the Browse users and groups global permission."
            ),
        )

    async def _eligible_users(self, jira_users: list[AppUser]) -> list[AppUser]:
        """The users with Jira product access: active members of a group of some application role.

        Jira treats any other account as anonymous, so its group, role and user grants never
        reach it, and stored users without it lose the connector. When the roles or a role
        group's members can't be read, the stored users are kept and no one else is linked,
        but the connector's own account, which uses Jira.
        """
        self._app_roles_mapping = await self._fetch_application_roles_to_groups_mapping()
        # On a version whose REST API was not checked, product access is not taken from it.
        self._licensed_keys = await self._read_licensed_keys() if self._dc_profile.supported else None
        eligible = self._licensed_keys
        if eligible is None:
            eligible = {u.source_user_id for u in self._stored_app_users} | {self._own_key}
            self.logger.warning("Jira product access could not be read: linking no new Jira user this sync")
        kept = [u for u in jira_users if u.source_user_id in eligible]
        if len(kept) < len(jira_users):
            self.logger.info(f"{len(jira_users) - len(kept)} Jira user(s) without known Jira product access left out")
        jira_users = kept
        await self._withdraw_ineligible_app_users(jira_users)
        return jira_users

    async def _read_licensed_keys(self) -> set[str] | None:
        if not self._app_roles_read:
            return None
        names = {g["name"] for groups in self._app_roles_mapping.values() for g in groups if g.get("name")}
        if not names:
            return set()  # every role read, none with a group: Jira grants product access only through them
        keys: set[str] = set()
        for name in sorted(names):
            members = await self._fetch_group_members(name, name)  # active members only
            if members is None:
                self.logger.warning("Could not read the members of product group %s; linking no new Jira user", name)
                return None
            keys.update(members)
        return keys

    async def _withdraw_ineligible_app_users(self, jira_users: list[AppUser]) -> None:
        """Take the connector away from stored users without product access (deactivated ones
        included: the product groups are read without them), unless an account with their email
        keeps it."""
        licensed = self._licensed_keys
        if licensed is None:
            return
        # Only a real email keeps an account: two accounts with a hidden email share nothing.
        kept_emails = {
            u.email.lower() for u in (*jira_users, *self._stored_app_users)
            if u.source_user_id in licensed and u.email
        }
        gone = [
            u for u in self._stored_app_users
            if u.source_user_id and u.source_user_id not in licensed and (u.email or "").lower() not in kept_emails
        ]
        if gone:
            # Its own grants go with it, as for an account the user list no longer shows.
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone, drop_grants=True)
            # No longer linked: a user list cut short must not count them as linked accounts it did not show.
            self._stored_app_users = [u for u in self._stored_app_users if u not in gone]

    async def _sync_user_groups(self, jira_users: list[AppUser]) -> Optional[GroupMemberships]:
        """
        Sync user groups and return their members, for resolving project roles.

        A group whose members could not be read maps to None and is not saved. Returns
        None when the group list itself could not be read, so roles can't be resolved
        this run. A list cut off at the picker limit still saves the groups it holds
        (saving only upserts those groups, so the ones past the limit keep what is
        stored) and comes back marked ``cut_off``.
        """
        try:
            self.logger.info("🚀 Starting Jira user group synchronization")

            page = await self._fetch_groups()
            if page is None:
                return None
            groups, cut_off = page
            if not groups:
                self.logger.info("ℹ️ No groups found in Jira")
                return GroupMemberships({}, cut_off)

            self.logger.info(f"👥 Found {len(groups)} groups. Fetching members...")

            # Create user_key -> AppUser lookup for efficient matching
            user_by_key = {user.source_user_id: user for user in jira_users if user.source_user_id}

            user_groups_batch = []
            # Group name -> members, for role actor lookup (``_normalize_jira_dc_group_row``: the name is the group's id)
            groups_members_map: dict[str, Optional[list[AppUser]]] = {}

            for group in groups:
                try:
                    group_id = group.get("groupId")
                    group_name = group.get("name")

                    if not group_id or not group_name:
                        continue

                    self.logger.debug(f"Processing group: {group_name} ({group_id})")

                    # Create AppUserGroup (always create, even if no members)
                    user_group = AppUserGroup(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_user_group_id=group_id,
                        name=group_name,
                        org_id=self.data_entities_processor.org_id,
                        description=f"Jira user group: {group_name}"
                    )

                    # Fetch member keys for this group
                    member_keys = await self._fetch_group_members(group_id, group_name)
                    if member_keys is None:
                        # Saving the group now would replace its members with an empty list.
                        self.logger.warning(
                            "Keeping the stored members of group %s: its member list could not be read",
                            group_name,
                        )
                        groups_members_map[group_name] = None
                        continue

                    # Map member keys to AppUser objects
                    app_users = []
                    skipped_members = 0
                    if member_keys:
                        for user_key in member_keys:
                            user = user_by_key.get(user_key)
                            if user:
                                app_users.append(user)
                            else:
                                skipped_members += 1

                    if skipped_members:
                        self.logger.debug(
                            "Group %s: %s member(s) skipped (no AppUser; hidden email or not in PipesHub)",
                            group_name,
                            skipped_members,
                        )

                    groups_members_map[group_name] = app_users

                    # Add group to batch (with or without members)
                    user_groups_batch.append((user_group, app_users))

                    if app_users:
                        self.logger.debug(f"Group {group_name}: {len(app_users)} members")
                    else:
                        self.logger.debug(f"Group {group_name}: no members with email")

                except Exception as group_error:
                    self.logger.error(f"❌ Failed to process group {group.get('name')}: {group_error}")
                    # Unknown members, not no members: roles that include this group keep what is stored.
                    self._note_unread(None)
                    if group.get("name"):
                        groups_members_map[group["name"]] = None
                    continue

            if self._user_read_unfinished:
                user_groups_batch = await self._without_stored_members("user_group", user_groups_batch)

            # One transaction per group: a large site's groups in one outlive the transaction timeout.
            if user_groups_batch:
                for entry in user_groups_batch:
                    await self.data_entities_processor.on_new_user_groups([entry])
                    self._principals_stored[("user_group", entry[0].source_user_group_id)] = True
            else:
                self.logger.info("ℹ️ No groups with valid members to sync")

            return GroupMemberships(groups_members_map, cut_off)

        except StoredAccessReadError:
            raise
        except Exception as e:
            self.logger.error(f"❌ Error syncing user groups: {e}")
            self._note_unread(None)
            await self._notify_group_sync_failed()
            return None

    async def _fetch_groups(self) -> Optional[GroupPickerPage]:
        """List DC groups via ``GET /rest/api/2/groups/picker?query=&maxResults=1000``.

        Returns None when the list could not be read (an error status, an unexpected
        response shape or a network error), so callers don't mistake it for "no groups".
        The picker has no offset, so when Jira matched more groups than it returned the
        page is marked ``cut_off``: the groups past the limit can't be read at all.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.groups_picker_get_v2(
                query="",
                maxResults=GROUPS_PICKER_MAX,
            )

            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(
                    "DC /groups/picker failed (%s): %s",
                    response.status,
                    response.text()[:300],
                )
                if response.status == HttpStatusCode.FORBIDDEN.value:
                    await self._notify_group_sync_failed()
                # The groups are unknown, so on a refusal every project's stored grants, and the
                # groups and roles they name, are kept.
                self._note_unread(response.status, ("projects", ""))
                self._note_unread(response.status, ("user_groups", ""))
                self._note_unread(response.status, ("project_role_ids", ""))
                return None

            # A missing or malformed list, or any malformed row, is not "no groups": the
            # groups it leaves out would look gone to a full sync's unlink.
            payload = response.json()
            if not isinstance(payload, dict):
                self._note_unread(None)
                return None

            raw_groups = payload.get("groups")
            if not isinstance(raw_groups, list):
                self.logger.warning("DC /groups/picker answered without a group list")
                self._note_unread(None)
                return None

            total = payload.get("total")
            cut_off = isinstance(total, int) and not isinstance(total, bool) and total > len(raw_groups)
            if cut_off:
                self.logger.warning(
                    "More than %s groups (Jira reports %s): roles that include groups past "
                    "the first %s were left unchanged.",
                    len(raw_groups),
                    total,
                    len(raw_groups),
                )

            groups = [
                _normalize_jira_dc_group_row(row) if isinstance(row, dict) else None
                for row in raw_groups
            ]
            if any(group is None for group in groups):
                self.logger.warning("DC /groups/picker answered with a group row that has no name")
                self._note_unread(None)
                return None

            self.logger.info(
                "👥 Fetched %s groups from /groups/picker (server total=%s)",
                len(groups),
                payload.get("total"),
            )
            return GroupPickerPage(groups, cut_off)

        except Exception as e:
            self.logger.error("❌ Error fetching groups via /groups/picker: %s", e)
            self._note_unread(None)
            return None

    async def _fetch_group_members(self, group_id: str, group_name: str) -> Optional[list[str]]:
        """
        Fetch group members via Data Center ``GET /rest/api/2/group/member``.

        Returns list of user keys (accountId/key/name) which are always present
        in the response regardless of email visibility settings, or None when a
        page of members could not be read.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")
        if not group_name:
            self.logger.warning(
                "⚠️ Skipping group members fetch (missing group name) for id=%s", group_id
            )
            return []

        member_keys: list[str] = []
        start_at = 0
        max_results = GROUP_MEMBER_PAGE_SIZE

        while True:
            try:
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_users_from_group_v2(
                    groupname=group_name,
                    includeInactiveUsers=False,
                    startAt=start_at,
                    maxResults=max_results,
                )

                if response.status == HttpStatusCode.NOT_FOUND.value:
                    # The group no longer exists, so it has no members to keep (not even earlier pages).
                    self.logger.warning("Group %s was not found while reading its members", group_name)
                    return []

                if response.status != HttpStatusCode.OK.value:
                    self.logger.warning(
                        "⚠️ Failed to fetch members for group %s: %s",
                        group_name,
                        response.text()[:500],
                    )
                    self._note_unread(response.status, ("user_group", group_id))
                    return None

                payload = response.json()
                if isinstance(payload, list):
                    batch_members = payload
                    is_last = None
                elif isinstance(payload, dict) and isinstance(payload.get("values"), list):
                    batch_members = payload["values"]
                    is_last = payload.get("isLast")
                else:
                    # Not a page: the members are unknown, not none (read as the end, the members read so far
                    # would pass for all of them).
                    self.logger.warning("Group %s answered a member page that is not a page", group_name)
                    self._note_unread(None)
                    return None

                if not batch_members:
                    break

                for raw_member in batch_members:
                    member = raw_member if isinstance(raw_member, dict) else {}
                    if not (member.get("accountId") or member.get("key") or member.get("name")):
                        # A member we cannot name: skipping it would read the list as complete without them.
                        self.logger.warning("Group %s answered a member without a key or name", group_name)
                        self._note_unread(None)
                        return None
                    user_key = self._account_key(member)
                    if user_key:  # none: a username the user list did not show, so no synced account
                        member_keys.append(user_key)

                if is_last is True:
                    break
                # Only a bare list (no isLast) falls back to "a short page is the last one";
                # Jira can return short pages before the end when isLast says more follow.
                if is_last is None and len(batch_members) < max_results:
                    break
                start_at += len(batch_members)

            except Exception as e:
                self.logger.error("❌ Error fetching members for group %s: %s", group_name, e)
                self._note_unread(None)
                return None

        return member_keys

    def _resolve_dc_app_user_from_role_actor(
        self,
        actor: dict[str, Any],
        user_by_account_id: dict[str, AppUser],
        name_to_source_id: dict[str, str] | None = None,
    ) -> AppUser | None:
        """Resolve a DC project-role user actor to a synced ``AppUser``: by a key it carries, or by its username
        through ``name_to_source_id``. A username is never looked up as a key.

        A role actor names its user by username and carries no email ("actors": id, displayName, type, name,
        avatarUrl; https://docs.atlassian.com/software/jira/docs/api/REST/9.12.0/#api/2/project/{projectIdOrKey}/role-getProjectRole),
        and an email may be shared with another account. A key can equal another account's username: existing users
        were given "a key that is equal to the lowercase of the username" and usernames can change
        (https://developer.atlassian.com/server/jira/platform/renamable-users-in-jira-6-0/). Every synced account's
        username is in ``name_to_source_id`` (``_fetch_users`` records it from each row it resolves), so a username
        missing from it names no synced account, and resolves to none.
        """
        actor_user = actor.get("actorUser") or {}
        if not isinstance(actor_user, dict):
            actor_user = {}

        for identifier in (actor_user.get("accountId"), actor_user.get("key"), actor.get("key")):
            if identifier:
                user = user_by_account_id.get(identifier)
                if user:
                    return user

        actor_name = actor_user.get("name") or actor.get("name")
        source_id = (name_to_source_id or {}).get(actor_name.lower()) if actor_name else None
        return user_by_account_id.get(source_id) if source_id else None

    async def _sync_project_roles(
        self,
        project_keys: list[str],
        jira_users: list[AppUser],
        groups_members_map: dict[str, Optional[list[AppUser]]] = None,
        *,
        groups_cut_off: bool = False,
    ) -> None:
        """
        Sync project roles as AppRole entities using DC
        ``GET /rest/api/2/project/.../role`` and ``GET /rest/api/2/project/.../role/{id}``.

        groups_members_map: Mapping of group_id/name -> list of AppUser members (from _sync_user_groups);
            None marks a group whose members could not be read.
        groups_cut_off: The group list stopped at the picker limit, so a group missing
            from the map may exist past it; a role that includes one keeps its stored members.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        if groups_members_map is None:
            groups_members_map = {}

        self.logger.info(f"🔐 Syncing project roles for {len(project_keys)} projects (DC GET /rest/api/2/project/.../role)...")

        # accountId -> AppUser lookup
        user_by_account_id: dict[str, AppUser] = {
            user.source_user_id: user
            for user in jira_users
            if user.source_user_id
        }

        roles_to_sync: list[tuple[AppRole, list[AppUser]]] = []
        total_roles = 0
        total_members = 0
        failed_project_keys: list[str] = []

        for project_key in project_keys:
            try:
                # Step 1: List role URLs for this project (GET /rest/api/2/project/{key}/role)
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_project_roles_v2(projectIdOrKey=project_key)

                if response.status != HttpStatusCode.OK.value:
                    self.logger.warning(f"⚠️ Failed to fetch roles for project {project_key}: {response.status}")
                    self._note_unread(response.status, ("project_roles", project_key))
                    failed_project_keys.append(project_key)
                    continue

                roles_dict = response.json()
                if not isinstance(roles_dict, dict):
                    # Not "no roles": the stored ones would look gone to a full sync's unlink.
                    self.logger.warning(f"⚠️ The role list of project {project_key} is not a mapping")
                    self._note_unread(None)
                    failed_project_keys.append(project_key)
                    continue

                if not roles_dict:
                    self.logger.debug(f"No roles found for project {project_key}")
                    continue

                # Step 2: For each role, fetch role details including actors
                role_detail_failed = False
                for role_name, role_url in roles_dict.items():
                    try:
                        # Skip app-only roles
                        if role_name == "atlassian-addons-project-access":
                            continue

                        # Extract role id from URL (string; DC may use non-numeric ids)
                        role_id = role_url.rstrip('/').split('/')[-1]

                        # Fetch role details with actors (GET /rest/api/2/project/{key}/role/{id})
                        role_datasource = await self._get_fresh_datasource()
                        role_response = await role_datasource.get_project_role_v2(
                            projectIdOrKey=project_key,
                            id=role_id,
                            excludeInactiveUsers=True,
                        )

                        if role_response.status != HttpStatusCode.OK.value:
                            self.logger.warning(f"  {project_key}: Failed to fetch role {role_name}: {role_response.status}")
                            self._note_unread(role_response.status, ("role", f"{project_key}_{role_id}"))
                            role_detail_failed = True
                            continue

                        role_data = role_response.json()
                        actors = role_data.get("actors", [])

                        # Extract available fields from role_data
                        role_name_display = role_data.get("name", role_name)
                        if isinstance(role_data.get("name"), str):
                            # A restricted comment names its role by name (ProjectRoleBean ``name``, 10.2 to 11.3
                            # specs). Roles are defined for the whole site, so one project's read names it for all; the
                            # id is the one the role is synced under.
                            self._role_ids[role_data["name"]] = role_id

                        # Build AppRole with external_id matching Permission format
                        app_role = AppRole(
                            app_name=self.connector_name,
                            connector_id=self.connector_id,
                            source_role_id=f"{project_key}_{role_id}",
                            name=f"{project_key} - {role_name_display}",
                            org_id=self.data_entities_processor.org_id,
                            source_created_at=None,  # Jira API doesn't provide role creation timestamp
                            source_updated_at=None   # Jira API doesn't provide role update timestamp
                        )

                        # Step 3: Extract member users from actors
                        member_users: list[AppUser] = []
                        unreadable_group: Optional[str] = None
                        group_past_cap: str | None = None

                        for actor in actors:
                            actor_type = actor.get("type", "")

                            if actor_type == "atlassian-user-role-actor":
                                user = self._resolve_dc_app_user_from_role_actor(
                                    actor,
                                    user_by_account_id,
                                    self._dc_name_to_source_id,
                                )

                                if user:
                                    member_users.append(user)
                                else:
                                    actor_user = actor.get("actorUser") or {}
                                    self.logger.debug(
                                        f"  {project_key}/{role_name}: User not found - "
                                        f"accountId={actor_user.get('accountId')}, "
                                        f"key={actor_user.get('key') or actor.get('key')}, "
                                        f"name={actor_user.get('name') or actor.get('name')}, "
                                        f"email={actor_user.get('emailAddress')}"
                                    )

                            elif actor_type == "atlassian-group-role-actor":
                                # A group actor names its group by name (RoleActorBean: ``name``), the map's only key.
                                group_name = actor.get("name") or actor.get("displayName")

                                group_members: Optional[list[AppUser]] = []
                                if group_name and group_name in groups_members_map:
                                    group_members = groups_members_map[group_name]
                                elif groups_cut_off:
                                    group_past_cap = group_name
                                    break
                                else:
                                    self.logger.debug(
                                        f"  {project_key}/{role_name}: Group actor '{group_name}' not found in synced groups"
                                    )

                                if group_members is None:
                                    unreadable_group = group_name
                                    break

                                self.logger.debug(
                                    f"  {project_key}/{role_name}: Group actor '{group_name}' "
                                    f"found {len(group_members)} members"
                                )
                                # Add all group members directly to role members (USER->ROLE, not GROUP->ROLE)
                                member_users.extend(group_members)

                        if group_past_cap:
                            # Past the picker limit on every sync, so not a failure to report;
                            # _fetch_groups already warns about the limit once per run. Lasting,
                            # so the kept role is noted as seen.
                            self._kept_after_refusal.append(("role", f"{project_key}_{role_id}"))
                            self.logger.info(
                                f"  {project_key}: Keeping the stored members of role {role_name}: "
                                f"group '{group_past_cap}' is past the first groups Jira lists"
                            )
                            continue

                        if unreadable_group:
                            # Saving the role now would drop that group's members from it. The group
                            # read already decided whether this sync is incomplete; the kept role is
                            # noted as seen either way.
                            self._kept_after_refusal.append(("role", f"{project_key}_{role_id}"))
                            self.logger.warning(
                                f"  {project_key}: Keeping the stored members of role {role_name}: "
                                f"members of group '{unreadable_group}' could not be read"
                            )
                            role_detail_failed = True
                            continue

                        roles_to_sync.append((app_role, member_users))
                        total_roles += 1
                        total_members += len(member_users)

                    except Exception as role_error:
                        self.logger.error(
                            f"  {project_key}: Error processing role {role_name}: {role_error}"
                        )
                        self._note_unread(None)
                        role_detail_failed = True
                        continue

                if role_detail_failed:
                    failed_project_keys.append(project_key)

            except Exception as project_error:
                self._note_unread(None)
                failed_project_keys.append(project_key)
                self.logger.error(f"❌ Error syncing roles for project {project_key}: {project_error}")
                continue

        if failed_project_keys:
            preview = ", ".join(failed_project_keys[:10])
            if len(failed_project_keys) > 10:
                preview = f"{preview}, and {len(failed_project_keys) - 10} more"
            self.logger.warning(
                "⚠️ Project role sync failed for %s/%s projects: %s",
                len(failed_project_keys), len(project_keys), preview,
            )
            await self.notify(
                type=NotificationType.CONNECTOR_ROLE_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("couldn't sync project roles"),
                message=(
                    f"Couldn't sync roles for: {preview}. "
                    "This is usually because the connector's Jira account lacks Administer Projects "
                    "on those projects, but can also be temporary — existing roles are "
                    "preserved and will retry next sync."
                ),
            )

        if self._user_read_unfinished:
            roles_to_sync = await self._without_stored_members("role", roles_to_sync)

        # Step 4: Sync all roles in batch
        if roles_to_sync:
            await self.data_entities_processor.on_new_app_roles(roles_to_sync)
            self._principals_stored.update({("role", role.source_role_id): True for role, _ in roles_to_sync})
            self.logger.info(
                f"✅ Synced {total_roles} project roles with {total_members} direct user members"
            )
        else:
            self.logger.info("ℹ️ No project roles to sync")

    async def _sync_project_lead_roles(
        self,
        raw_projects: list[dict[str, Any]],
        jira_users: list[AppUser]
    ) -> None:
        """
        Sync project lead as AppRole for each project.
        """

        # Build accountId -> AppUser lookup
        user_by_account_id: dict[str, AppUser] = {
            user.source_user_id: user
            for user in jira_users
            if user.source_user_id
        }

        lead_roles_to_sync: list[tuple[AppRole, list[AppUser]]] = []
        # Lead role id -> (project key, project id) for leads the short user list did not have.
        unresolved_leads: dict[str, tuple[str, Optional[str]]] = {}
        total_leads = 0

        # Iterate through raw project data already fetched with lead
        for project in raw_projects:
            try:
                project_key = project.get("key")
                lead_data = project.get("lead")

                # Create AppRole for project lead (even if no lead exists - to clean up old edges)
                # Extract project timestamps if available
                project_created = project.get("createdAt")
                project_updated = project.get("updatedAt")

                app_role = AppRole(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_role_id=f"{project_key}_projectLead",
                    name=f"{project_key} - Project Lead",
                    org_id=self.data_entities_processor.org_id,
                    source_created_at=self._parse_jira_timestamp(project_created) if project_created else None,
                    source_updated_at=self._parse_jira_timestamp(project_updated) if project_updated else None
                )

                # Determine lead user (if any)
                lead_user = None
                if lead_data:
                    # Classic DC projects expose ``lead`` with ``key``/``name`` only;
                    # newer DC builds may also expose ``accountId``. ``_fetch_users``
                    # populates ``source_user_id`` from ``accountId or key or name``
                    # (~1326), so accept the same fallback chain here.
                    lead_identifier = (
                        lead_data.get("accountId")
                        or lead_data.get("key")
                        or lead_data.get("name")
                    )
                    lead_display_name = lead_data.get("displayName", "Unknown")

                    if lead_identifier:
                        lead_user = self._synced_account(lead_data, user_by_account_id)

                        if not lead_user and self._user_read_unfinished:
                            unresolved_leads[app_role.source_role_id] = (project_key, project.get("id"))
                        if not lead_user:
                            self.logger.warning(f"Project lead {lead_display_name} not found in synced users for {project_key}")
                    else:
                        self.logger.warning(f"No identifier (accountId/key/name) for project lead in {project_key}")
                else:
                    self.logger.debug(f"No lead for project {project_key} - syncing role to clean up old edges")

                # Always sync the role (even with empty members list) to ensure old edges are deleted
                members = [lead_user] if lead_user else []
                lead_roles_to_sync.append((app_role, members))
                total_leads += 1


            except Exception as lead_error:
                self._note_unread(None)
                self.logger.error(f"Error processing lead for project {project.get('key')}: {lead_error}")
                continue

        if unresolved_leads:
            lead_roles_to_sync = await self._without_unresolved_stored_leads(lead_roles_to_sync, unresolved_leads)

        # Sync all project lead roles in batch
        if lead_roles_to_sync:
            await self.data_entities_processor.on_new_app_roles(lead_roles_to_sync)
        else:
            self.logger.info("No project leads to sync")

    # ============================================================================
    # Project Management
    # ============================================================================

    async def _list_all_projects_dc(self) -> list[dict[str, Any]]:
        """Fetch all projects visible to the integration user via ``GET /rest/api/2/project``."""
        if not self.data_source:
            raise ValueError("DataSource not initialized")
        datasource = await self._get_fresh_datasource()
        response = await datasource.list_projects_get_v2(
            expand=["description", "url", "issueTypes", "lead"],
        )
        if response.status != HttpStatusCode.OK.value:
            raise Exception(f"Failed to fetch projects: {response.text()}")
        raw = self._safe_json_parse(response, "project list DC")
        if raw is None:
            raise Exception("Failed to parse project list response")
        if not isinstance(raw, list):
            raise Exception(f"Unexpected project list shape from /rest/api/2/project: {type(raw).__name__}")
        return [p for p in raw if isinstance(p, dict)]

    async def _fetch_projects(
        self,
        project_keys: Optional[list[str]] = None,
        project_keys_operator: Optional[FilterOperatorType] = None,
        jira_users: list["AppUser"] = None,
        app_roles_mapping: Optional[dict[str, list[dict[str, str]]]] = None,
    ) -> tuple[list[tuple[RecordGroup, Optional[list[Permission]]]], list[dict[str, Any]]]:
        """
        Fetch projects via one ``GET /rest/api/2/project`` call, then apply project-key filters
        in-process (include / exclude lists). Only the resulting rows are turned into
        ``RecordGroup``s and synced.

        Args:
            project_keys: ``None`` or empty list = sync all visible projects; non-empty list =
                keys to include (IN) or exclude (NOT_IN).
            project_keys_operator: IN vs NOT_IN when ``project_keys`` is non-empty.
            app_roles_mapping: Pre-computed application-role → groups mapping
                from ``run_sync``. Falls back to a fresh fetch when ``None`` so
                that callers (e.g. the personal-variant override or tests) that
                bypass ``run_sync`` continue to work.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        # Single GET /rest/api/2/project, then IN / NOT_IN / none applied in-process (DC has no
        # server-side project key filter on this endpoint).
        all_projects = await self._list_all_projects_dc()

        is_exclude = False
        if project_keys_operator:
            operator_value = (
                project_keys_operator.value
                if hasattr(project_keys_operator, "value")
                else str(project_keys_operator)
            )
            is_exclude = operator_value == "not_in"

        if project_keys:
            if is_exclude:
                self.logger.info(f"📁 Excluding project keys (client-side filter): {project_keys}")
                excluded_keys = set(project_keys)
                projects = [
                    p for p in all_projects
                    if p.get("key") and p.get("key") not in excluded_keys
                ]
            else:
                self.logger.info(f"📁 Including only project keys (client-side filter): {project_keys}")
                allowed = set(project_keys)
                projects = [
                    p for p in all_projects
                    if p.get("key") and p.get("key") in allowed
                ]
        else:
            self.logger.info("📁 No project key filter — syncing all visible projects (DC)")
            projects = list(all_projects)

        if app_roles_mapping is None:
            app_roles_mapping = await self._fetch_application_roles_to_groups_mapping()

        self._browse_issue_holders = {}
        perm_user_by_key: dict[str, AppUser] = {}
        if jira_users:
            perm_user_by_key = {u.source_user_id: u for u in jira_users if u.source_user_id}

        record_groups: list[tuple[RecordGroup, Optional[list[Permission]]]] = []
        for project in projects:
            project_id = project.get("id")
            project_name = project.get("name")
            project_key = project.get("key")

            description = project.get("description")
            if not description or not isinstance(description, str):
                description = None

            record_group = RecordGroup(
                id=str(uuid4()),
                org_id=self.data_entities_processor.org_id,
                external_group_id=project_id,
                connector_id=self.connector_id,
                connector_name=self.connector_name,
                name=project_name,
                short_name=project_key,
                group_type=RecordGroupType.PROJECT,
                description=description,
                web_url=project.get("url"),
            )

            # This determines which groups/users can access the project
            project_permissions = await self._fetch_project_permission_scheme(
                project_key, app_roles_mapping, perm_user_by_key
            )

            record_groups.append((record_group, project_permissions))

            if project_permissions:
                self.logger.info(f"🔐 Project {project_key}: {len(project_permissions)} permission grants from scheme")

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
        total_synced = 0
        new_count = 0
        updated_count = 0
        failed_project_keys: list[str] = []
        # Project key -> the status its issue read failed with (None: transport or other error).
        failed_project_statuses: dict[str, Optional[int]] = {}
        full_sync_project_ids: set[str] = set()
        leveled_reread_project_ids: set[str] = set()
        # A context left from the last sync must not decide this one's stubs before it is read again.
        self._issue_security = {}
        self._people_read_due = []
        self._unreadable_security = {}
        self._never_tightened_security = set()
        self._skipped_holders_logged = set()
        self._parent_levels = {}
        self._scheme_members = {}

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
                if project_stats.get("leveled_reread"):
                    leveled_reread_project_ids.add(project.external_group_id)
            except Exception as e:
                failed_project_keys.append(project.short_name)
                failed_project_statuses[project.short_name] = getattr(e, "status", None)
                self.logger.error(f"❌ Error processing issues for project {project.short_name}: {e}", exc_info=True)
                continue
            finally:
                self._retry_given_up = False

        await self._warn_unreadable_security()

        return {
            "total_synced": total_synced,
            "new_count": new_count,
            "updated_count": updated_count,
            "failed_project_keys": failed_project_keys,
            "failed_project_statuses": failed_project_statuses,
            "full_sync_project_ids": full_sync_project_ids,
            "leveled_reread_project_ids": leveled_reread_project_ids,
        }

    async def _security_read(
        self, call: Callable[[JiraDataSource], Awaitable[Any]], label: str,
    ) -> tuple[int, dict[str, Any] | None]:
        """One read-only issue security call: ``(status, JSON body)``. A request that never
        got an answer is status 0, and one that kept getting 429 or 5xx has that status;
        ``http_status_is_transient`` reads both as worth retrying."""
        async def op() -> HTTPResponse:
            return await call(await self._get_fresh_datasource())

        try:
            response = await call_with_retry(op, logger=self.logger, label=label)
        except httpx.HTTPStatusError as e:
            return e.response.status_code, None
        except httpx.HTTPError as e:
            self.logger.warning("Could not read %s: %s", label, e)
            return 0, None
        try:
            body = response.json()
        except Exception:
            body = None
        return response.status, body if isinstance(body, dict) else None

    async def _load_issue_security(self, project_key: str, *, cached: bool = True) -> IssueSecurityContext:
        """Read the project's issue security scheme and its level members.

        Two calls per project, and one members read per distinct scheme per sync. A read that
        fails leaves ``knowledge`` UNKNOWN (``defer_checkpoint`` when it may succeed on retry),
        so a leveled issue is closed rather than opened to the project. ``cached=False`` reads
        the members afresh and leaves the sync's cache alone (a reindex runs between syncs).
        """
        if not self._enforces_issue_security:
            return IssueSecurityContext(knowledge=SchemeKnowledge.NONE, enforce=False)
        status, body = await self._security_read(
            lambda ds: ds.get_project_issue_security_scheme_v2(projectKeyOrId=project_key),
            f"the issue security scheme of {project_key}",
        )
        # The account lists this project, so a 404 that carries an error message is Jira
        # saying the project has no scheme.
        knowledge, scheme_id = classify_scheme_response(status, body, project_is_visible=True)
        context = IssueSecurityContext(
            knowledge=knowledge,
            scheme_id=scheme_id,
            scheme_forbidden=status == HttpStatusCode.FORBIDDEN.value,
            # A not-found that does not say "no scheme" may pass: the stored state is kept, not cleared.
            defer_checkpoint=http_status_is_transient(status)
            or (knowledge == SchemeKnowledge.UNKNOWN and status == HttpStatusCode.NOT_FOUND.value),
            read_status=status if knowledge == SchemeKnowledge.UNKNOWN else None,
            scope_refused=knowledge == SchemeKnowledge.UNKNOWN and refuses_a_scope(body),
        )
        if knowledge != SchemeKnowledge.PRESENT or scheme_id is None:
            return context
        if scheme_has_no_levels(body):
            context.members_readable = True
            return context
        members = self._scheme_members.get(scheme_id) if cached else None
        if members is None:
            async def fetch_page(start_at: int) -> tuple[int, dict[str, Any] | None]:
                return await self._security_read(
                    lambda ds: ds.get_issue_security_level_members_v2(
                        issueSecuritySchemeId=scheme_id, startAt=start_at, maxResults=100,
                        expand="user,group,projectRole",
                    ),
                    f"the issue security level members of scheme {scheme_id}",
                )

            members_status, values = await collect_paged_values(fetch_page)
            if values is None:
                # This route is not in Data Center's documented REST API (10.3 and 11.2 document only
                # /issuesecurityschemes, /issuesecurityschemes/{id}, /project/{key}/issuesecuritylevelscheme,
                # /project/{key}/securitylevel and /securitylevel/{id}; https://developer.atlassian.com/server/jira/platform/rest/v11002/),
                # so no answer of it is lasting: stored grants are kept and the read is retried.
                context.defer_checkpoint = True
                context.read_status = members_status
                return context  # members_readable stays False: leveled issues are closed
            members = (True, index_members(self._groups_by_name(values)))
            if cached:
                self._scheme_members[scheme_id] = members
        context.members_readable, context.members_by_level = members
        context.custom_field_ids = custom_field_ids_from_members(context.members_by_level)
        return context

    @staticmethod
    def _groups_by_name(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Data Center stores a group under its name, which a group holder carries in ``parameter``."""
        return [
            {**row, "holder": {**row["holder"], "value": row["holder"]["parameter"]}}
            if isinstance(row.get("holder"), dict) and row["holder"].get("type") == "group"
            and row["holder"].get("parameter") else row
            for row in rows
        ]

    async def _read_level_roles(self) -> None:
        """The role list security levels apply this sync (``roles_for_levels``): the one read, or the last one kept."""
        read = not (self._app_roles_forbidden or self._app_roles_unread)
        self._level_roles, expired = await roles_for_levels(
            self.issues_sync_point, self._app_roles_mapping, read=read, now_ms=get_epoch_timestamp_in_ms(),
            max_age_ms=self.ROLE_LIST_MAX_AGE_MS,
        )
        if expired:
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("cannot read Jira roles"),
                message="Jira roles unreadable: grant the connector account Jira admin to restore role-based access.",
            )

    async def _attach_browse_holders(
        self, security: IssueSecurityContext, project_key: str, *, fresh: bool = False,
    ) -> IssueSecurityContext:
        """Give the context the project's per-issue Browse holders: from this sync's scheme read, or
        with ``fresh`` (a reindex between syncs) read now, leaving the sync's copy alone. They stay
        None when the scheme could not be read."""
        if security.enforce:
            holders = await self._read_browse_issue_holders(project_key) if fresh else (
                self._browse_issue_holders.get(project_key)
            )
            security.browse_holders = holders
            security.custom_field_ids = sorted({
                *security.custom_field_ids, *custom_field_ids_from_members({"browse": holders or []}),
            })
            if fresh:
                try:
                    await self._mark_browse_holders_pending(project_key, security.browse_fingerprint())
                except Exception as e:
                    # Unmarked, a grant from these holders could outlive a scheme changed back before the next sync:
                    # this reindex writes as if they were unread (no grant from them; a level is still applied).
                    self.logger.warning("Could not mark the Browse holders of %s for a re-read: %s", project_key, e)
                    security.browse_holders = None
        return security

    async def _mark_browse_holders_pending(self, project_key: str, fingerprint: str) -> None:
        """A reindex that could not read the holders, or read other holders than the last sync applied to the
        project, wrote this issue by them; the `?` marker makes the next sync that reads them re-read the project's
        issues, even if the scheme is changed back meanwhile and its digest matches the stored one again."""
        stored = ((await self._get_project_sync_checkpoint(project_key)) or {}).get("browse_holders") or ""
        if stored not in (fingerprint, "?"):
            await self._update_project_sync_checkpoint(project_key, browse_holders="?")

    async def _read_browse_issue_holders(self, project_key: str) -> list[dict[str, Any]] | None:
        try:
            status, scheme = await self._security_read(
                lambda ds: ds.get_assigned_permission_scheme_v2(projectKeyOrId=project_key),
                f"the permission scheme of {project_key}",
            )
            scheme_id = scheme.get("id") if status == HttpStatusCode.OK.value and scheme else None
            if scheme_id is None:
                return None
            status, grants = await self._security_read(
                lambda ds: ds.get_permission_scheme_grants_v2(schemeId=scheme_id),
                f"the permission grants of scheme {scheme_id}",
            )
            if status != HttpStatusCode.OK.value or grants is None:
                return None
            return _browse_holders_of(grants)
        except Exception as e:
            self.logger.warning("Could not read the permission scheme of %s: %s", project_key, e)
            return None

    async def _warn_unreadable_security(self) -> None:
        """One warning per reason for the projects whose issue security levels could not be
        applied this sync, and one notification for the connector's owner."""
        lines: list[str] = []
        for reason, effect, project_keys, line in unreadable_security_notices(
            self._unreadable_security, self._never_tightened_security,
        ):
            self.logger.warning(
                "Issues with a security level in %s project(s) %s until their levels can be read; %s: %s",
                len(project_keys), effect, UNREADABLE_REASONS[reason], ", ".join(project_keys),
            )
            lines.append(line)
        if lines:
            await self.notify(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("can't read issue security levels"),
                message=" ".join(lines),
            )

    def _issue_security_fields(self, project_id: str) -> list[str]:
        """Custom fields named by level holders (reporter-like fields), which the grants read."""
        context = self._issue_security.get(project_id)
        return list(context.custom_field_ids) if context else []

    async def _sync_project_issues(
        self,
        project: RecordGroup,
        jira_users: list[AppUser],
        global_last_sync_time: Optional[int]
    ) -> dict[str, Any]:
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

        # Use last_issue_updated if available (works for both resume and incremental sync)
        # For new projects, don't use any timestamp to fetch ALL issues
        # Fall back to project sync time, then global sync time (only for existing projects)
        resume_from_timestamp = None
        if not is_new_project:
            resume_from_timestamp = project_sync_data.get("last_issue_updated")
            if not resume_from_timestamp:
                resume_from_timestamp = project_sync_data.get("last_sync_time") or global_last_sync_time

        # Set project_last_sync_time for fallback in _fetch_issues_batched
        project_last_sync_time = project_sync_data.get("last_sync_time") or global_last_sync_time if not is_new_project else None

        if is_new_project:
            self.logger.info(f"🆕 New project detected: {project_key}. Fetching ALL issues (no timestamp filter).")
        elif resume_from_timestamp:
            self.logger.info(f"🔄 Starting sync for project {project_key} from timestamp {resume_from_timestamp}")

        # Per-project sync: reset Epic Link key→id cache
        self._issue_key_to_id_cache.clear()
        self._issue_id_to_key_cache.clear()
        self._failed_issue_attempts_before = _stored_map((project_sync_data or {}).get("failed_issue_attempts"))
        self._held_issues = {}
        self._issues_not_written = set()
        self._issues_failed_to_build = set()
        self._given_up_issues = _stored_map((project_sync_data or {}).get("given_up_issues"))

        # Issue security. No issue's `updated` moves when a level gains or loses a member, so the
        # members of each level are fingerprinted in the checkpoint and only the issues in a level
        # whose members changed are read again, after the normal incremental pass. A project
        # synced before levels were applied has no digest, which reads every leveled issue again once.
        security = await self._attach_browse_holders(await self._load_issue_security(project_key), project_key)
        self._issue_security[project_id] = security
        self._issue_build_failures = 0
        self._holders_unresolved = False
        self._reread_whole_project = False
        readable = security.knowledge == SchemeKnowledge.PRESENT and security.members_readable
        if (reason := unreadable_reason(security)) is not None:
            self._unreadable_security[project_key] = reason
        try:
            stored_levels = json.loads((project_sync_data or {}).get("security_levels"))
        except (TypeError, ValueError):
            stored_levels = None  # synced before level tracking existed
        if not isinstance(stored_levels, dict):
            stored_levels = None
        people_read = (project_sync_data or {}).get("people_read")
        people_read = int(people_read) if str(people_read).isdigit() else 0
        owed = people_read < self._people_generation
        self._accounts_to_hand = set(self._newly_listed_user_keys) if owed else set()
        given_up_retried = (project_sync_data or {}).get("given_up_retried")
        self._retry_given_up = owed and str(given_up_retried) != str(self._people_generation)
        if owed and stored_levels and "*" not in stored_levels and not is_new_project:
            # An issue's level grants name only listed accounts, and a withdrawn one lost them: an account
            # listed again (or for the first time) gets them back when the leveled issues are read again.
            # Saved first, so a walk that fails repeats it. A project missing from the project list meanwhile
            # still has the older generation when it is back.
            stored_levels = {**stored_levels, "*": "retry"}
            await self._record_security_levels(project_key, stored_levels, force=True)
        reread, changed_levels, levels_to_save = plan_level_reread(
            security, stored_levels, is_new_project=is_new_project, app_roles_mapping=self._level_roles,
        )
        # A change of who the Browse holders name on each issue moves no issue's `updated`.
        stored_browse = (project_sync_data or {}).get("browse_holders") or ""
        if security.browse_holders is None and not stored_browse and not is_new_project:
            # Synced before the holders were tracked: nothing was granted this way, so nothing is lost. A project
            # with no checkpoint (never synced, or cleared by a full resync) may have stored issues they grant.
            security.browse_holders = []
        browse = security.browse_fingerprint()
        browse_changed = not is_new_project and browse not in ("?", stored_browse)
        # The per-issue holders may name an account this project missed while the queue was emptied: those accounts
        # are no longer queued, so every stored issue is read again.
        missed_queue = owed and people_read < self._people_base and bool(security.browse_holders)
        if browse_changed or (missed_queue and not is_new_project):
            reread, changed_levels = "project", None
        browse_to_save = browse
        if browse != stored_browse and stored_browse != "?":
            # Saved before the walk, as the level marker is: issues written meanwhile keep their stored grants, and a
            # walk cut short (a first one too) leaves grants of these holders written; only this marker makes the
            # next sync re-read, even if the scheme then names other holders, or none, and matches the stored digest.
            await self._update_project_sync_checkpoint(project_key, browse_holders="?")
            stored_browse = "?"
        if levels_to_save.get("*") == "held":
            self._never_tightened_security.add(project_key)  # hidden meanwhile, not kept as stored
        unreadable = not readable and security.knowledge != SchemeKnowledge.NONE
        if security.defer_checkpoint or (unreadable and reread):
            # Saved before the walk: a page that fails later leaves issues written with their
            # level unapplied behind the advanced cursor, and only this marker reads them again.
            retry = pre_walk_marker(stored_levels)
            if retry != stored_levels:
                await self._record_security_levels(project_key, retry, force=True)
        await self._reread_comment_retry(project_key, project_id, jira_users, project_sync_data)
        if _stored_map((project_sync_data or {}).get("child_parents")):
            await self._settle_children(project_key, project_id, jira_users, {"new_count": 0, "updated_count": 0}, {})

        def checkpoint_at(last_seen: int | None) -> int | None:
            # A failed issue keeps the checkpoint at its own updated time so the next search finds it again.
            held = [updated for _, updated in self._held_issues.values()]
            if not held:
                return last_seen
            if None in held:
                return resume_from_timestamp
            return min(held + ([last_seen] if last_seen else []))

        # Fetch and process issues in batches
        total_issues_processed = 0
        batch_number = 0
        last_issue_updated_in_batch = None
        stats = {"new_count": 0, "updated_count": 0}

        async for issues_batch, _has_more, last_issue_timestamp in self._fetch_issues_batched(
            project_key,
            project_id,
            jira_users,
            project_last_sync_time,
            resume_from_timestamp,
            is_new_project=is_new_project,
        ):
            batch_number += 1
            batch_size = len(issues_batch)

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
                        last_issue_updated=checkpoint_at(last_issue_updated_in_batch),
                        failed_issue_attempts=self._held_issue_attempts(),
                        given_up_issues=self._given_up_issues_to_keep(checkpoint_at(last_issue_updated_in_batch)),
                        comment_retry=json.dumps(sorted(self._comment_retry)),
                    )
                continue

            self.logger.info(f"📦 Processing batch {batch_number} for project {project_key}: {batch_size} records")

            # An issue read again may have a new level, which Jira copies onto its sub-tasks without
            # moving their `updated`, and which decides whether its stories stay filed under it. A
            # full read reaches every child itself.
            # A project with no scheme has no level to copy.
            parents = {} if is_new_project or security.knowledge == SchemeKnowledge.NONE else dict(self._batch_parents)
            self._batch_parents = {}

            # Process this batch
            await self._process_new_records(issues_batch, project_key, stats)
            total_issues_processed += batch_size
            if parents:
                # Before the cursor passes these parents, which would not bring them back.
                await self._settle_children(project_key, project_id, jira_users, stats, parents)

            # Update checkpoint AFTER successful processing
            if last_issue_updated_in_batch:
                current_time = get_epoch_timestamp_in_ms()
                await self._update_project_sync_checkpoint(
                    project_key,
                    last_sync_time=current_time,
                    last_issue_updated=checkpoint_at(last_issue_updated_in_batch),
                    failed_issue_attempts=self._held_issue_attempts(),
                    given_up_issues=self._given_up_issues_to_keep(checkpoint_at(last_issue_updated_in_batch)),
                    comment_retry=json.dumps(sorted(self._comment_retry)),
                )

        # Final checkpoint update if we processed any issues (ensures last_sync_time stays close to last_issue_updated)
        if last_issue_updated_in_batch:
            current_time = get_epoch_timestamp_in_ms()
            await self._update_project_sync_checkpoint(
                project_key,
                last_sync_time=current_time,
                last_issue_updated=checkpoint_at(last_issue_updated_in_batch),
                failed_issue_attempts=self._held_issue_attempts(),
                given_up_issues=self._given_up_issues_to_keep(checkpoint_at(last_issue_updated_in_batch)),
                comment_retry=json.dumps(sorted(self._comment_retry)),
            )

        if self._reread_whole_project and reread != "project":
            reread, changed_levels = "project", None
        if reread:
            self.logger.info(
                f"Issue security of project {project_key} changed: reading again "
                + {"levels": f"the stored issues in levels {changed_levels}",
                   "leveled": "every stored issue that has a level",
                   "project": "every stored issue"}[reread]
            )
            await self._reread_stored_issues(
                project_key, project_id, jira_users, stats, changed_levels, every_issue=reread == "project"
            )
        if (
            reread != "project" and not is_new_project and security.browse_holders and self._accounts_to_hand
            and await self._reread_issues_naming(project_key, project_id, jira_users, stats, security.browse_holders)
        ):
            stored_browse = "?"  # saved: the digest is saved again only after every issue is read
        if self._reread_whole_project:
            # Jira refused the JQL naming children, here or in the pass above. Every stored issue is read
            # before the digests are saved, and the parents wait in the checkpoint until it has been.
            if reread != "project":
                self.logger.info(f"Reading every stored issue of project {project_key}, as Jira refused the JQL naming children")
                await self._reread_stored_issues(project_key, project_id, jira_users, stats, None, every_issue=True)
                reread = "project"
            if not self._issue_build_failures:
                await self._update_project_sync_checkpoint(project_key, child_parents="{}")
        if (
            security.enforce and security.knowledge == SchemeKnowledge.PRESENT
            and (project_sync_data or {}).get("no_level_read") != NO_LEVEL_READ
        ):
            failures_before = self._issue_build_failures
            if not is_new_project and reread != "project" and stored_levels is not None:
                # Stored before Data Center's missing key was read as "no level", and closed; an
                # unchanged issue is not read again by the incremental pass, so they are read once here.
                # A checkpoint with no level digest was written before levels were applied at all,
                # when an issue with no level was stored open: there is nothing to open.
                self.logger.info(f"Reading every stored issue of project {project_key} once, to open those with no level")
                await self._reread_stored_issues(project_key, project_id, jira_users, stats, None, every_issue=True)
                reread = "project"
            if self._issue_build_failures == failures_before:
                await self._update_project_sync_checkpoint(project_key, no_level_read=NO_LEVEL_READ)
        if browse_to_save != stored_browse and not self._issue_build_failures:
            await self._update_project_sync_checkpoint(project_key, browse_holders=browse_to_save)
        levels_to_save = levels_after_walk(levels_to_save, self._issue_build_failures)
        if self._holders_unresolved:
            levels_to_save = pre_walk_marker(levels_to_save)  # the marker saved during the walk stays
        if is_new_project or levels_to_save != stored_levels:
            await self._record_security_levels(project_key, levels_to_save, force=security.defer_checkpoint)
        # The generation is covered by a walk over every leveled issue (or a project with none): a sync whose level
        # read was deferred walked nothing, so it leaves the generation, and the retry of given-up issues, owed.
        walked = is_new_project or reread in ("leveled", "project") or not stored_levels
        if owed and walked:
            # With the retry marker, the attempts and give-ups the walk changed: an issue it revived that failed
            # again is held, read by the next walk, and given up again after the usual attempts.
            await self._update_project_sync_checkpoint(
                project_key, failed_issue_attempts=self._held_issue_attempts(),
                given_up_issues=self._given_up_issues_to_keep(None),
                given_up_retried=self._people_generation if self._retry_given_up else None,
            )
            if not self._issue_build_failures:
                self._people_read_due.append(project_key)
        self._retry_given_up = False
        # After every pass of this project (the re-reads after the walk add to it too), whether or not the cursor moved,
        # and whatever a cursor write saved meanwhile: the list as it ends is the one the next sync reads.
        await self._update_project_sync_checkpoint(project_key, comment_retry=json.dumps(sorted(self._comment_retry)))
        if self._issues_not_written and self.data_entities_processor.full_sync_running(self.connector_id) is True:
            # Scanned rather than looked up where the write failed: that lookup is often what failed.
            await self._keep_stored_records(project_id, self._issues_not_written, close=self._issues_failed_to_build)

        if total_issues_processed == 0:
            self.logger.info(f"ℹ️ No new/updated issues for project {project_key}")
        else:
            self.logger.info(f"✅ Synced {total_issues_processed} records for project {project_key}")

        return {
            "total_synced": total_issues_processed,
            "new_count": stats["new_count"],
            "updated_count": stats["updated_count"],
            "is_new_project": is_new_project,
            # Any second pass rewrote leveled issues, so their stubs are re-secured too.
            # The naming pass for admitted accounts rewrote issues too, and their stubs may name those accounts.
            "leveled_reread": reread is not None or (owed and bool(security.browse_holders)),
        }

    async def _mark_levels_to_retry(self, project_key: str) -> None:
        """``_save_levels_retry``, logging a failure instead of raising it."""
        try:
            await self._save_levels_retry(project_key)
        except Exception as e:
            # Never let this cost the close: the holders then wait for the issue's next change at source.
            self.logger.warning("Could not save the retry marker for project %s: %s", project_key, e)

    async def _save_levels_retry(self, project_key: str) -> None:
        """Save the retry marker in the project's level map, if it is not there."""
        if not project_key:
            return
        try:
            stored = json.loads((await self._get_project_sync_checkpoint(project_key) or {}).get("security_levels"))
        except (TypeError, ValueError):
            stored = None
        marker = pre_walk_marker(stored if isinstance(stored, dict) else None)
        if marker != stored:
            await self._update_project_sync_checkpoint(project_key, security_levels=json.dumps(marker, sort_keys=True))

    async def _record_security_levels(
        self, project_key: str, levels: dict[str, str], *, force: bool = False,
    ) -> None:
        """Save the level map only after a clean walk, so a failed one repeats next sync.
        ``force`` saves a retry marker, which only ever asks for more reading."""
        if force or not self._issue_build_failures:
            await self._update_project_sync_checkpoint(project_key, security_levels=json.dumps(levels, sort_keys=True))

    async def _reread_stored_issues(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        level_ids: list[str] | None, *, every_issue: bool = False,
    ) -> None:
        """Rebuild the stored issues in ``level_ids``; when it is None, every stored issue
        with a level, or every stored issue with ``every_issue``. The children of a rebuilt
        issue are read again too: a story stored under an epic that now has a level must leave it."""
        self._batch_parents = {}
        self._collect_parents = not every_issue
        try:
            async for batch, _more, _ts in self._fetch_issues_batched(
                project_key, project_id, users, None, None, is_new_project=True, stored_only=True,
                level_ids=level_ids, leveled_only=level_ids is None and not every_issue,
            ):
                if not batch:
                    continue
                parents, self._batch_parents = self._batch_parents, {}
                await self._process_new_records(batch, project_key, stats)
                if parents:
                    await self._settle_children(project_key, project_id, users, stats, parents)
        finally:
            self._collect_parents = False
            self._batch_parents = {}

    async def _settle_children(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        parents: dict[str, str | None],
    ) -> None:
        """Read the children of ``parents`` again, and of any parents an earlier read left unsettled.

        The parents are saved in the checkpoint first, so a crash or a child that could not be read
        is retried next sync.
        """
        stored = _stored_map((await self._get_project_sync_checkpoint(project_key)).get("child_parents"))
        pending = {**stored, **parents}
        await self._update_project_sync_checkpoint(project_key, child_parents=json.dumps(pending, sort_keys=True))
        failures_before = self._issue_build_failures
        await self._reread_children(project_key, project_id, users, stats, pending)
        if self._issue_build_failures != failures_before:
            self.logger.warning(f"Some child issues of {project_key} could not be read again; reading them next sync")
            return
        if self._reread_whole_project:
            return  # the whole-project read at the end of the sync reads them; it clears the parents
        await self._update_project_sync_checkpoint(project_key, child_parents="{}")

    async def _reread_children(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        parents: dict[str, str | None],
    ) -> None:
        """Rebuild the stored children of issues this sync wrote again.

        Jira copies a parent's security level onto its sub-tasks without moving their
        ``updated``, so an incremental read never sees a sub-task's level change with its
        parent's. A story is filed under its epic only while everyone who reads the story reads
        the epic, so an epic's new level moves its stories. A server that refuses the JQL naming
        children has every stored issue of the project read instead.
        """
        ids = [i for i in parents if str(i).isdigit()]
        collecting, self._collect_parents = self._collect_parents, False  # children's children are not read
        self._rereading_children = True
        clauses = [f"parent in ({', '.join(ids[i:i + CHILD_REREAD_CHUNK])})" for i in range(0, len(ids), CHILD_REREAD_CHUNK)]
        epic_field = (self._epic_link_field_id or "").removeprefix("customfield_")
        epic_keys = [k for k in parents.values() if k and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-\d+", k)]
        if epic_field.isdigit():
            clauses += [
                f"cf[{epic_field}] in ({', '.join(epic_keys[i:i + CHILD_REREAD_CHUNK])})"
                for i in range(0, len(epic_keys), CHILD_REREAD_CHUNK)
            ]
        try:
            for clause in clauses:
                async for batch, _more, _ts in self._fetch_issues_batched(
                    project_key, project_id, users, None, None, is_new_project=True, stored_only=True, extra_jql=clause,
                ):
                    if batch:
                        await self._process_new_records(batch, project_key, stats)
        except JiraReadError as e:
            if e.status != HttpStatusCode.BAD_REQUEST.value:
                raise
            self.logger.warning(f"Jira refused the JQL naming children in {project_key}; reading every stored issue")
            self._reread_whole_project = True
        finally:
            self._collect_parents = collecting
            self._rereading_children = False

    async def _reread_comment_retry(
        self, project_key: str, project_id: str, users: list[AppUser], project_sync_data: dict[str, Any] | None,
    ) -> list[str]:
        """Read again, by id, the stored issues whose restricted comments an earlier sync could not write in full (a
        comment list or a role not read): the cursor has passed them, and nothing at the source moves their ``updated``.
        Every stored id stays on the list, so every save names it, until its comment records are written in full
        (``_process_new_records``) or Jira answers the search without it (moved to another project, whose sync reads
        it). Jira rejects a whole ``id in`` clause with 400 ("Returned if there is a problem
        with the JQL query", POST /rest/api/2/search, 10.2 to 11.3 specifications) when one id is unknown to it: the
        clause is split until that id is alone, and an id Jira does not know (deleted, or no longer visible to the
        sync account) leaves the list with its comment records, so none stays granted."""
        try:
            stored = sorted({str(i) for i in json.loads((project_sync_data or {}).get("comment_retry") or "[]")
                             if str(i).isdigit()})
        except (TypeError, ValueError):
            stored = []
        self._comment_retry, self._comment_retry_written = set(stored), set()

        async def reread(ids: list[str]) -> None:
            self._issues_seen = set()
            try:
                async for batch, _more, _ts in self._fetch_issues_batched(
                    project_key, project_id, users, None, None, is_new_project=True, stored_only=True,
                    extra_jql=f"id in ({', '.join(ids)})",
                ):
                    if batch:
                        await self._process_new_records(batch, project_key, {"new_count": 0, "updated_count": 0})
                # Answered in full without them: not in this project any more.
                self._comment_retry -= set(ids) - self._issues_seen
            except JiraReadError as e:
                if e.status != HttpStatusCode.BAD_REQUEST.value:
                    raise
                if len(ids) > 1:
                    await reread(ids[: len(ids) // 2])
                    await reread(ids[len(ids) // 2:])
                    return
                comments = await self._stored_comment_records(ids[0])
                if comments:
                    result = await self.data_entities_processor.on_records_deleted_cascade(
                        [c.id for c in comments], self.connector_id, cascade_children=False,
                    )
                    if not isinstance(result, dict) or not result.get("success", False):
                        raise RuntimeError(f"could not delete the comment records of issue {ids[0]}: {result}") from e
                self._comment_retry.discard(ids[0])
                self.logger.info("Issue %s is no longer in Jira for this account; its comment records are removed", ids[0])

        try:
            for start in range(0, len(stored), CHILD_REREAD_CHUNK):
                await reread(stored[start:start + CHILD_REREAD_CHUNK])
        finally:
            self._issues_seen = None

    async def _reread_issues_naming(
        self, project_key: str, project_id: str, users: list[AppUser], stats: dict[str, int],
        holders: list[dict[str, Any]],
    ) -> bool:
        """Rebuild the stored issues whose per-issue Browse holders may name a newly linked account. Its grant
        there is resolved through the linked accounts, so it arrives only when the issue is read again, and
        nothing on the issue changed. A server that refuses the JQL has every stored issue read instead; that read,
        or an issue that fails to build, leaves the holders marked unread, so the next sync reads every stored
        issue unless this one completes. True when the marker was saved."""
        names = sorted(n for n, key in self._dc_name_to_source_id.items() if key in self._accounts_to_hand)
        jql_fields: set[str] = set()
        for h in holders:
            field = str(h.get("parameter") or h.get("value") or "")
            if h.get("type") in ("reporter", "assignee"):
                jql_fields.add(h["type"])
            elif h.get("type") == "userCustomField" and field.removeprefix("customfield_").isdigit():
                jql_fields.add(f"cf[{field.removeprefix('customfield_')}]")
        if not names or not jql_fields:
            return False
        failures_before = self._issue_build_failures
        try:
            for i in range(0, len(names), HOLDER_REREAD_CHUNK):
                quoted = ", ".join(json.dumps(n) for n in names[i:i + HOLDER_REREAD_CHUNK])
                clause = "(" + " OR ".join(f"{f} in ({quoted})" for f in sorted(jql_fields)) + ")"
                async for batch, _more, _ts in self._fetch_issues_batched(
                    project_key, project_id, users, None, None, is_new_project=True, stored_only=True, extra_jql=clause,
                ):
                    if batch:
                        await self._process_new_records(batch, project_key, stats)
        except JiraReadError as e:
            if e.status != HttpStatusCode.BAD_REQUEST.value:
                raise
            self.logger.warning(f"Jira refused the JQL naming newly linked accounts in {project_key}; reading every stored issue")
            self._reread_whole_project = True
        if self._reread_whole_project or self._issue_build_failures > failures_before:
            # The accounts are handed to this project anyway; the marker is kept until every issue was read.
            await self._update_project_sync_checkpoint(project_key, browse_holders="?")
            return True
        return False

    async def _fetch_issues_batched(
        self,
        project_key: str,
        project_id: str,
        users: list[AppUser],
        last_sync_time: Optional[int] = None,
        resume_from_timestamp: Optional[int] = None,
        is_new_project: bool = False,
        *,
        stored_only: bool = False,
        level_ids: list[str] | None = None,
        leveled_only: bool = False,
        extra_jql: str | None = None,
    ) -> AsyncGenerator[tuple[list[tuple[Record, list[Permission]]], bool, Optional[int]], None]:
        """
        Fetch issues for a project in batches, yielding processed records.

        ``stored_only`` rebuilds only issues already stored as real records, with no date
        filter: the security pass must reach every stored issue, and the filters still decide
        what else is synced. ``leveled_only`` and ``level_ids`` keep the issues that carry a
        level (or one of these) and are applied here to the search result, since the JQL
        ``level`` clause differs between Jira versions. ``extra_jql`` adds one JQL clause.

        Uses **POST /rest/api/2/search** (``search_issues_post_v2``) with ``startAt`` /
        ``maxResults`` and (by default) ``fieldsByKeys: false``. DC search does not
        accept ``expand`` in the body; use ``get_issue_v2(..., expand=...)`` when you
        need per-issue data not returned by search.

        Yields:
            Tuple of (records_batch, has_more, last_issue_updated)
            - records_batch: List of (Record, permissions) tuples for this batch
            - has_more: True if there are more batches, False if this is the last batch
            - last_issue_updated: Updated timestamp of last issue in this batch (for resume)
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        # Build JQL query
        jql_conditions = [f'project = "{project_key}"']

        # The security passes read every stored issue, whatever the date filters.
        sync_filters = None if stored_only else self.sync_filters
        if extra_jql:
            jql_conditions.append(extra_jql)

        # Get modified filter
        modified_filter = sync_filters.get(SyncFilterKey.MODIFIED) if sync_filters else None
        modified_after = None
        modified_before = None

        if modified_filter:
            modified_after, modified_before = modified_filter.get_value(default=(None, None))

        # Get created filter
        created_filter = sync_filters.get(SyncFilterKey.CREATED) if sync_filters else None
        created_after = None
        created_before = None

        if created_filter:
            created_after, created_before = created_filter.get_value(default=(None, None))

        # Determine modified_after from filter and/or checkpoint
        # resume_from_timestamp can be from last_issue_updated (resume) or last_sync_time (incremental)
        if resume_from_timestamp:
            # Use checkpoint timestamp (works for both resume and incremental sync)
            modified_after = resume_from_timestamp
            self.logger.info(f"🔄 Starting from timestamp: {resume_from_timestamp}")
        elif modified_after:
            if last_sync_time:
                modified_after = max(modified_after, last_sync_time)
        elif last_sync_time:
            modified_after = last_sync_time

        # JQL date literals like ``"2024-01-15 10:30"`` are interpreted in the **Jira
        # server's local timezone**, not UTC. Formatting UTC-based checkpoints with
        # ``strftime`` and quoting them as JQL silently shifts the boundary by the
        # server's UTC offset and causes missed/duplicated issues at every incremental
        # sync. Use Jira's **relative-time** syntax (``-Nm``) instead: durations are
        # timezone-independent so the same query yields the same result regardless of
        # where the server is configured.
        now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
        # 1-minute buffer absorbs clock skew / ``-Nm`` minute rounding. Downstream
        # ``_process_new_records`` dedupes unchanged issues by ``source_updated_at``.
        _jql_buffer_minutes = 1

        def _jql_minutes_ago(epoch_ms: int) -> Optional[int]:
            """Convert ``epoch_ms`` to ``N`` for JQL ``-Nm``.

            Returns ``None`` for timestamps at or in the future (degenerate filter
            inputs); callers should omit the JQL condition in that case rather than
            emit a meaningless ``-Nm``.
            """
            delta_ms = now_ms - epoch_ms
            if delta_ms <= 0:
                return None
            return max(1, (delta_ms // 60_000) + _jql_buffer_minutes)

        if modified_after:
            mins = _jql_minutes_ago(modified_after)
            if mins is not None:
                jql_conditions.append(f'updated >= -{mins}m')

        if modified_before:
            mins = _jql_minutes_ago(modified_before)
            if mins is not None:
                jql_conditions.append(f'updated <= -{mins}m')

        if created_after:
            mins = _jql_minutes_ago(created_after)
            if mins is not None:
                jql_conditions.append(f'created >= -{mins}m')

        if created_before:
            mins = _jql_minutes_ago(created_before)
            if mins is not None:
                jql_conditions.append(f'created <= -{mins}m')

        # Build final JQL (ORDER BY required for consistent pagination)
        # Add id ASC as secondary sort for stable ordering when timestamps are equal
        jql = " AND ".join(jql_conditions) + " ORDER BY updated ASC, id ASC"
        self.logger.info(f"🔍 JQL Query for {project_key}: {jql}")

        page_count = 0
        start_at = 0
        # Track last issue updated timestamp for resume (starts with resume_from_timestamp if resuming)
        last_issue_updated = resume_from_timestamp
        search_fields = self._get_issue_search_fields() + self._issue_security_fields(project_id)

        while True:
            page_count += 1

            try:
                response = await self._search_issues_with_retry(
                    project_key=project_key,
                    jql=jql,
                    start_at=start_at,
                    max_results=DEFAULT_MAX_RESULTS,
                    fields=search_fields,
                )

                if response.status != HttpStatusCode.OK.value:
                    raise JiraReadError(response.status, f"Failed to fetch issues: {response.text()}")

                issues_batch_response = self._safe_json_parse(response, f"issues fetch for {project_key}")
                if issues_batch_response is None:
                    raise Exception(f"Failed to parse issues response for project {project_key}")

            except Exception as e:
                self.logger.error(f"❌ Failed to fetch issues for project {project_key}: {e}")
                raise

            batch_issues = issues_batch_response.get("issues") if isinstance(issues_batch_response, dict) else None
            if batch_issues is None and isinstance(issues_batch_response, dict) and issues_batch_response.get("total") == 0:
                batch_issues = []  # SearchResultsBean does not require ``issues``: a zero total is an empty search
            if not isinstance(batch_issues, list):
                # Any other page without the list is not the end of the search: read as one, it would be taken as read.
                raise ValueError(f"The issue search for {project_key} answered without an issues list")
            total_matching = int(issues_batch_response.get("total", 0) or 0)

            if not batch_issues:
                if start_at < total_matching:
                    # Jira counted more than it gave: the issues past here are unread, not gone. Inconclusive, as a 503:
                    # the project's sync fails with its cursor and stored access kept, and the next sync reads on.
                    raise JiraReadError(
                        HttpStatusCode.SERVICE_UNAVAILABLE.value,
                        f"The issue search for {project_key} ended at {start_at} of the {total_matching} it counted",
                    )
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

            project_security = self._issue_security.get(project_id)
            if (project_security is not None and project_security.enforce
                    and project_security.knowledge == SchemeKnowledge.PRESENT):
                unsettled = await self._null_levels_jira_left_out(batch_issues)
                if unsettled:
                    # Stored closed, they would keep this timestamp and the next sync would skip them.
                    raise JiraReadError(
                        HttpStatusCode.SERVICE_UNAVAILABLE.value,
                        f"Could not check the security level of {len(unsettled)} issue(s) of {project_key}",
                    )
            to_build = batch_issues
            if leveled_only or level_ids:
                wanted = set(level_ids or [])
                to_build = [
                    i for i in batch_issues
                    if (lv := read_security_level((i or {}).get("fields")))[1] is not None
                    and (not wanted or lv[1] in wanted)
                ]

            # Build records for this batch
            records_batch = await self._build_issue_records(
                to_build, project_id, users,
                is_new_project=is_new_project,
                stored_only=stored_only,
            )

            self.logger.debug(
                f"📦 Fetched batch {page_count}: {len(batch_issues)} issues -> {len(records_batch)} records "
                f"(startAt={start_at}, total={total_matching}, last updated: {last_issue_updated})"
            )

            next_start = start_at + len(batch_issues)
            has_more = next_start < total_matching

            # Yield this batch with resume info
            # But we store last_issue_updated timestamp for resume on next sync
            yield records_batch, has_more, last_issue_updated

            if not has_more:
                break

            start_at = next_start

    @staticmethod
    def _hold_grants_while_holders_unread(
        record: Record, security: IssueSecurityContext | None, stored: Record | None, *, changed: bool,
    ) -> None:
        """While the Browse holders are unread, an open top-level issue unchanged since it was stored keeps the
        grants stored for it (its holders'), whether its level came back null or not at all. One stored RESTRICTED
        had a level, whose holders those grants are, so it loses them; so does one that changed, whose reporter,
        assignee or fields may no longer name those people: it is read by its project until the holders are read."""
        if (
            security is None or not security.enforce or security.browse_holders is not None or stored is None
            or record.parent_external_record_id or record.access_rule == AccessRule.RESTRICTED
        ):
            return
        if stored.access_rule == AccessRule.RESTRICTED or changed:
            record.access_rule, record.rewrite_permissions = AccessRule.STRICT, True
        else:
            record.access_rule, record.rewrite_permissions = AccessRule.OPEN, False

    async def _keeps_stored_grants(self, record: Record) -> bool:
        """An issue already stored whose access rule was set without its grants (a level or the
        Browse holders not read, which may pass on a retry), so the grants it has stay."""
        context = self._issue_security.get(record.external_record_group_id)
        browse_unread = context is not None and context.browse_holders is None
        if (
            not isinstance(record, TicketRecord) or record.rewrite_permissions or record.is_placeholder
            or not (record.access_rule == AccessRule.RESTRICTED or (record.access_rule == AccessRule.OPEN and browse_unread))
        ):
            return False
        stored = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=record.external_record_id
        )
        return stored is not None and not stored.is_placeholder

    async def _process_new_records(
        self,
        records_with_permissions: list[tuple[Record, list[Permission]]],
        project_name: str,
        stats: dict[str, int]
    ) -> None:
        """
        Process records (new and updated) in batches.
        on_new_records internally handles both new and updated.
        """
        # Sort records: records without parent_external_record_id (Epics) come first
        sorted_records = sorted(
            records_with_permissions,
            key=lambda x: (x[0].parent_external_record_id is not None, x[0].parent_external_record_id or "")
        )
        # Comment records go in batches of their own, after every issue: the write gives an issue a stub's id when an
        # earlier record left one for it, and a comment must name the id its issue was written under.
        comments = [x for x in sorted_records if isinstance(x[0], CommentRecord)]
        issues = {r.external_record_id: r for r, _ in sorted_records if isinstance(r, TicketRecord)}

        batch_size = BATCH_PROCESSING_SIZE
        others = [x for x in sorted_records if not isinstance(x[0], CommentRecord)]
        batches = [part[i:i + batch_size] for part in (others, comments) for i in range(0, len(part), batch_size)]

        for i, batch in enumerate(batches):
            # An issue stored already whose level could not be read keeps its grants: on_new_records
            # would replace them with none on the first write of a full sync, and a holder would lose
            # the issue until the level is read again.
            rest = []
            for item in batch:
                if isinstance(item[0], CommentRecord) and item[0].parent_external_record_id in issues:
                    item[0].parent_node_id = issues[item[0].parent_external_record_id].id
                if await self._keeps_stored_grants(item[0]):
                    # Here to keep its grants: no reindex unless the save sees a new revision.
                    await self.data_entities_processor.on_record_content_update(item[0], content_changed=False)
                else:
                    rest.append(item)
            if rest:
                await self.data_entities_processor.on_new_records(rest)

            # Update stats
            new_in_batch = sum(1 for r, _ in batch if r.version == 0)
            stats["new_count"] += new_in_batch
            stats["updated_count"] += len(batch) - new_in_batch

            # Log batch summary
            issues_count = sum(1 for r, _ in batch if isinstance(r, TicketRecord))
            files_count = sum(1 for r, _ in batch if isinstance(r, FileRecord))
            self.logger.info(
                f"📦 Batch {i + 1}: {issues_count} issues, "
                f"{files_count} attachments ({new_in_batch} new, {len(batch) - new_in_batch} updated)"
            )

        # Every comment record of these issues is written: each takes the time of its read now, and leaves the retry list.
        for ext, issue in issues.items():
            if ext in self._comment_retry_written:
                self._comment_retry_written.discard(ext)
                self._comment_retry.discard(ext)
            settled = self._settle_after_comments.pop(ext, None)
            if settled is not None:
                issue.source_updated_at = settled
                await self.data_entities_processor.on_record_metadata_update(issue)

    # ============================================================================
    # Issue Processing
    # ============================================================================

    def _related_records(self, issue: dict[str, Any]) -> list[RelatedExternalRecord]:
        """Issue links, then the addresses and issue keys in the summary and
        description, which join the issue to those records in any connector."""
        fields = (issue or {}).get("fields") or {}
        return self._parse_issue_links(issue) + mentions_in(fields.get("summary"), fields.get("description"))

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

    async def _discover_hierarchy_link_field_ids(self) -> None:
        """Discover Epic Link and Parent Link custom field ids via GET /rest/api/2/field (once at init)."""
        if self._epic_link_field_id is not None and self._parent_link_field_id is not None:
            return
        self._epic_link_field_id = ""
        self._parent_link_field_id = ""
        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_fields_v2()
            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(
                    "Failed to discover hierarchy link fields: HTTP %s", response.status
                )
                return
            fields_list = self._safe_json_parse(response, "hierarchy link field discovery")
            if isinstance(fields_list, list):
                for field in fields_list:
                    if not isinstance(field, dict):
                        continue
                    name = field.get("name")
                    schema = field.get("schema") or {}
                    custom = schema.get("custom") if isinstance(schema, dict) else None
                    field_id = field.get("id")
                    if not field_id:
                        continue
                    if (
                        not self._epic_link_field_id
                        and (name == DC_EPIC_LINK_FIELD_NAME or custom == DC_EPIC_LINK_SCHEMA_CUSTOM)
                    ):
                        self._epic_link_field_id = str(field_id)
                        self.logger.info(
                            "Discovered Epic Link field: %s", self._epic_link_field_id
                        )
                    elif (
                        not self._parent_link_field_id
                        and (
                            name == DC_PARENT_LINK_FIELD_NAME
                            or custom == DC_PARENT_LINK_SCHEMA_CUSTOM
                        )
                    ):
                        self._parent_link_field_id = str(field_id)
                        self.logger.info(
                            "Discovered Parent Link field: %s", self._parent_link_field_id
                        )
                    if self._epic_link_field_id and self._parent_link_field_id:
                        break
            if not self._epic_link_field_id:
                self.logger.debug(
                    "Epic Link field not found (non-Scrum or custom epic link configuration)"
                )
            if not self._parent_link_field_id:
                self.logger.debug(
                    "Parent Link field not found (Advanced Roadmaps may be unavailable)"
                )
        except Exception as e:
            self.logger.warning("Hierarchy link field discovery failed: %s", e)

    def _get_issue_search_fields(self) -> list[str]:
        fields = list(ISSUE_SEARCH_FIELDS)
        if self._epic_link_field_id:
            fields.append(self._epic_link_field_id)
        if self._parent_link_field_id:
            fields.append(self._parent_link_field_id)
        return fields

    def _get_ancestor_stub_fields(self) -> list[str]:
        fields = list(ANCESTOR_STUB_FIELDS) + sorted({f for ctx in self._issue_security.values() for f in ctx.custom_field_ids})
        if self._epic_link_field_id:
            fields.append(self._epic_link_field_id)
        if self._parent_link_field_id:
            fields.append(self._parent_link_field_id)
        return fields

    @staticmethod
    def _extract_link_ref_from_value(raw: Any) -> tuple[str | None, str | None]:
        """Extract (issue_id, issue_key) from Epic Link / expanded issue ref shapes."""
        if isinstance(raw, str) and raw.strip():
            return None, raw.strip()
        if isinstance(raw, dict):
            key = raw.get("key")
            inline_id = raw.get("id")
            issue_key = str(key).strip() if key else None
            issue_id = str(inline_id) if inline_id is not None and inline_id != "" else None
            return issue_id, issue_key
        return None, None

    @staticmethod
    def _extract_parent_link_ref(raw: Any) -> tuple[str | None, str | None]:
        """Extract (issue_id, issue_key) from Parent Link field value.

        Documented AR shape nests under ``data``; also tolerates plain string / top-level id/key.
        """
        if not raw:
            return None, None
        if isinstance(raw, str) and raw.strip():
            return None, raw.strip()
        if not isinstance(raw, dict):
            return None, None
        data = raw.get("data")
        if isinstance(data, dict):
            return JiraDataCenterConnector._extract_link_ref_from_value(data)
        if data is None and ("hasEpicLinkFieldDependency" in raw or "showField" in raw):
            return None, None
        return JiraDataCenterConnector._extract_link_ref_from_value(raw)

    async def _resolve_issue_id_from_key_or_id(
        self,
        *,
        issue_id: str | None,
        issue_key: str | None,
        context: str,
    ) -> str | None:
        if issue_id:
            if issue_key:
                self._issue_key_to_id_cache[issue_key] = issue_id
                self._issue_id_to_key_cache[issue_id] = issue_key
            return issue_id
        if not issue_key:
            return None

        cached = self._issue_key_to_id_cache.get(issue_key)
        if cached:
            return cached

        try:
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_issue_v2(issueIdOrKey=issue_key, fields=["id"])
            if response.status == HttpStatusCode.NOT_FOUND.value:
                self.logger.debug("%s target issue %s not found", context, issue_key)
                return None
            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(
                    "Failed to resolve %s key %s: HTTP %s", context, issue_key, response.status
                )
                return None
            issue = self._safe_json_parse(response, f"{context} resolve {issue_key}")
            resolved_id = issue.get("id") if issue else None
        except Exception as e:
            self.logger.warning("Failed to resolve %s key %s: %s", context, issue_key, e)
            return None
        if not resolved_id:
            return None
        resolved_id = str(resolved_id)
        self._issue_key_to_id_cache[issue_key] = resolved_id
        self._issue_id_to_key_cache[resolved_id] = issue_key
        return resolved_id

    async def _resolve_hierarchy_parent_id(
        self,
        fields: dict[str, Any],
        *,
        is_subtask: bool,
        parent_from_parent_field: str | None,
    ) -> str | None:
        """Resolve parent id from fields.parent, Epic Link, or Parent Link."""
        if is_subtask or parent_from_parent_field:
            return parent_from_parent_field

        epic_link_field_id = self._epic_link_field_id
        if epic_link_field_id:
            raw = fields.get(epic_link_field_id)
            if raw:
                epic_id, epic_key = self._extract_link_ref_from_value(raw)
                resolved = await self._resolve_issue_id_from_key_or_id(
                    issue_id=epic_id, issue_key=epic_key, context="Epic Link"
                )
                if resolved:
                    return resolved

        parent_link_field_id = self._parent_link_field_id
        if parent_link_field_id:
            raw = fields.get(parent_link_field_id)
            if raw:
                parent_id, parent_key = self._extract_parent_link_ref(raw)
                if parent_id or parent_key:
                    return await self._resolve_issue_id_from_key_or_id(
                        issue_id=parent_id, issue_key=parent_key, context="Parent Link"
                    )
                if not isinstance(raw, (str, dict)):
                    self.logger.debug(
                        "Unrecognized Parent Link value type: %s", type(raw).__name__
                    )

        return None

    async def _extract_issue_data_with_parent(
        self,
        issue: dict[str, Any],
        user_by_account_id: dict[str, AppUser],
    ) -> dict[str, Any]:
        """Extract issue fields and resolve hierarchy parent (parent / Epic Link / Parent Link)."""
        issue_data = self._extract_issue_data(issue, user_by_account_id)
        fields = issue.get("fields", {}) or {}
        issue_data["parent_external_id"] = await self._resolve_hierarchy_parent_id(
            fields,
            is_subtask=issue_data["is_subtask"],
            parent_from_parent_field=issue_data["parent_external_id"],
        )
        return issue_data

    # -------------------------------------------------------------------------
    # Placeholder Sweep
    # -------------------------------------------------------------------------

    async def _sweep_placeholder_records(
        self,
        synced_project_ids: set[str],
        full_sync_project_ids: set[str] | None = None,
    ) -> int | None:
        """Backfill metadata for placeholder ancestor stubs left unreconciled.

        Time/created-time sync filters don't respect hierarchy: an in-scope child can be
        synced while its parent (and higher ancestors) are filtered out, leaving stubs
        keyed by the ancestors' issue ids with no name, status or weburl.

        Seeds are ticket stubs inside ``synced_project_ids``. Of those, only never-backfilled
        stubs (``external_revision_id is None``) or stubs in ``full_sync_project_ids``
        (edge restore after full sync) are processed. Already-backfilled stubs are skipped
        on incremental sync.

        Returns:
            Total number of placeholder stubs refreshed from source (all BFS depths); None when the
            sweep was skipped because the synced users could not be read, or an ancestor could not be read.
        """
        if not synced_project_ids:
            return 0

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
            return 0

        try:
            # An empty directory from a failed read would take every stub's level grants away.
            synced_users = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
        except Exception as e:
            self.logger.warning("Placeholder sweep skipped: the synced users could not be read: %s", e)
            return None
        user_by_account_id: dict[str, AppUser] = {
            u.source_user_id: u for u in synced_users if u.source_user_id
        }

        level_users = self._users_with_usernames(user_by_account_id)
        total_backfilled = 0
        depth = 0
        self._ancestor_read_failed = False
        while frontier:
            depth += 1
            self.logger.info("Placeholder sweep: backfilling %s ancestor stub(s)", len(frontier))
            issues = await self._fetch_ancestor_level(frontier)

            backfills: list[tuple[Record, list[Permission]]] = []
            parent_refs: list[str] = []
            for stub, issue in zip(frontier, issues):
                if issue:
                    record = await self._build_ancestor_stub(issue, stub, user_by_account_id)
                    total_backfilled += 1
                else:
                    record = stub
                record.is_placeholder = True
                backfills.append((record, self._secure_ancestor_stub(record, issue, level_users) if issue else []))
                if record.parent_external_record_id:
                    parent_refs.append(record.parent_external_record_id)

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
                    continue
                if not parent_record.is_placeholder:
                    continue
                next_frontier.append(parent_record)

            if depth >= PLACEHOLDER_SWEEP_MAX_DEPTH and next_frontier:
                self.logger.error(
                    "Placeholder sweep hit the depth cap (%s) with %s stub(s) unresolved; aborting",
                    PLACEHOLDER_SWEEP_MAX_DEPTH,
                    len(next_frontier),
                )
                break
            frontier = next_frontier

        self.logger.info(
            "Placeholder sweep: backfilled %s ancestor stub(s) total",
            total_backfilled,
        )
        return None if self._ancestor_read_failed else total_backfilled

    async def _fetch_ancestor_level(
        self, frontier: list[Record]
    ) -> list[dict[str, Any] | None]:
        """Fetch one frontier level, aligned with ``frontier`` (``None`` if missing).

        Prefer paginated ``_search_issues_with_retry`` with ``id in (...)`` per chunk
        (``startAt`` / ``maxResults``). Jira DC rejects the whole query if any id is
        unknown/deleted, so on non-OK / transport failure fall back to per-id
        ``_get_issue_with_retry`` (tolerates 404s).
        """
        fields = self._get_ancestor_stub_fields()
        issue_by_id: dict[str, dict[str, Any]] = {}

        for i in range(0, len(frontier), PLACEHOLDER_SWEEP_BATCH):
            chunk = frontier[i:i + PLACEHOLDER_SWEEP_BATCH]
            # Preserve order for logging; dedupe for the API call.
            issue_ids = list(dict.fromkeys(
                str(stub.external_record_id)
                for stub in chunk
                if stub.external_record_id
            ))
            if not issue_ids:
                continue
            fetched = await self._search_ancestors_by_jql(issue_ids, fields)
            if fetched is None:
                fetched = await self._fetch_ancestors_by_get(issue_ids, fields)
            issue_by_id.update(fetched)

        # Only a project with a scheme applies a level to a stub; elsewhere a missing key is already no level.
        unsettled = await self._null_levels_jira_left_out([
            issue for issue in issue_by_id.values()
            if (context := self._issue_security.get(str(((issue.get("fields") or {}).get("project") or {}).get("id") or "")))
            is not None and context.enforce and context.knowledge == SchemeKnowledge.PRESENT
        ])
        if unsettled:
            # Left a stub, as after a failed read, so the next sweep reads them again.
            self._ancestor_read_failed = True
            for issue_id in unsettled:
                issue_by_id.pop(issue_id, None)
        return [issue_by_id.get(str(stub.external_record_id)) for stub in frontier]

    async def _search_ancestors_by_jql(
        self,
        issue_ids: list[str],
        fields: list[str],
    ) -> dict[str, dict[str, Any]] | None:
        """Fetch issues by id via paginated ``_search_issues_with_retry``.

        Returns ``None`` when the caller should fall back to GET (e.g. DC rejects the
        whole ``id in`` clause if any id is unknown/deleted).
        """
        # ORDER BY id ASC keeps startAt pagination stable (same as project issue sync).
        jql = f"id in ({', '.join(issue_ids)}) ORDER BY id ASC"
        page_size = min(DEFAULT_MAX_RESULTS, PLACEHOLDER_SWEEP_BATCH, len(issue_ids))
        start_at = 0
        issue_by_id: dict[str, dict[str, Any]] = {}

        while True:
            try:
                response = await self._search_issues_with_retry(
                    project_key="placeholder-sweep",
                    jql=jql,
                    start_at=start_at,
                    max_results=page_size,
                    fields=fields,
                )
            except Exception as e:
                self.logger.warning(
                    "Placeholder sweep: JQL id-in failed at startAt=%s for %s id(s): %s — using get_issue_v2",
                    start_at,
                    len(issue_ids),
                    e,
                )
                return None

            if response.status != HttpStatusCode.OK.value:
                # DC returns 400 with "A value with ID '…' does not exist for the field 'id'"
                # when any id in the clause is unknown — the whole batch is rejected.
                self.logger.warning(
                    "Placeholder sweep: JQL id-in HTTP %s at startAt=%s for %s id(s) — using get_issue_v2 "
                    "(often caused by a deleted/unknown issue id in the batch)",
                    response.status,
                    start_at,
                    len(issue_ids),
                )
                return None

            payload = self._safe_json_parse(response, "placeholder ancestor search")
            if not isinstance(payload, dict):
                self.logger.warning(
                    "Placeholder sweep: JQL id-in returned unparseable body at startAt=%s — using get_issue_v2",
                    start_at,
                )
                return None

            page_issues = payload.get("issues") or []
            for issue in page_issues:
                if isinstance(issue, dict) and issue.get("id"):
                    issue_by_id[str(issue["id"])] = issue

            total_matching = int(payload.get("total", 0) or 0)
            next_start = start_at + len(page_issues)
            if not page_issues or next_start >= total_matching:
                break
            start_at = next_start

        return issue_by_id

    async def _fetch_ancestors_by_get(
        self,
        issue_ids: list[str],
        fields: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Concurrent ``_get_issue_with_retry``; skips missing/inaccessible ids."""
        if not issue_ids:
            return {}

        semaphore = asyncio.Semaphore(10)
        results: dict[str, dict[str, Any]] = {}

        async def fetch_one(issue_id: str) -> None:
            async with semaphore:
                try:
                    response = await self._get_issue_with_retry(issue_id, fields)
                    if response.status != HttpStatusCode.OK.value:
                        # GET /rest/api/2/issue: "404 Returned if the requested issue is not found, or the user does not
                        # have permission to view it" is the only answer documented; any other status (403 included) is
                        # a read that may pass next time.
                        # (https://developer.atlassian.com/server/jira/platform/rest/v11002/api-group-issue/)
                        if response.status != HttpStatusCode.NOT_FOUND.value:
                            self._ancestor_read_failed = True
                        return
                    issue = self._safe_json_parse(response, f"placeholder ancestor {issue_id}")
                    if isinstance(issue, dict) and issue.get("id"):
                        results[str(issue["id"])] = issue
                except Exception as e:
                    self._ancestor_read_failed = True
                    self.logger.debug(
                        "Placeholder sweep: get_issue_with_retry failed for %s: %s", issue_id, e
                    )

        await asyncio.gather(*(fetch_one(i) for i in issue_ids))
        return results

    async def _build_ancestor_stub(
        self,
        issue: dict[str, Any],
        stub: Record,
        user_by_account_id: dict[str, AppUser],
    ) -> Record:
        """Refresh a stub's metadata from source, keeping it a stub."""
        issue_data = await self._extract_issue_data_with_parent(issue, user_by_account_id)
        fields = issue.get("fields") or {}
        project = fields.get("project") or {}
        parent_external_id = issue_data["parent_external_id"]
        issue_key = issue_data["issue_key"]
        atlassian_domain = self.site_url or ""
        project_id = project.get("id")
        if project_id is not None:
            project_id = str(project_id)

        return TicketRecord(
            id=stub.id,
            org_id=self.data_entities_processor.org_id,
            priority=issue_data["priority"],
            status=issue_data["status"],
            source_status=issue_data.get("source_status"),
            resolved_at=issue_data.get("resolved_at"),
            due_date=issue_data.get("due_date"),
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
            external_record_group_id=project_id or stub.external_record_group_id,
            parent_external_record_id=parent_external_id,
            parent_record_type=RecordType.TICKET if parent_external_id else None,
            version=stub.version,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl=(
                f"{atlassian_domain}/browse/{issue_key}"
                if atlassian_domain and issue_key
                else None
            ),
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

    def _extract_issue_data(
        self,
        issue: dict[str, Any],
        user_by_account_id: dict[str, AppUser]
    ) -> dict[str, Any]:
        """
        Extract and process issue data from raw Jira issue dictionary.
        """
        issue_id = issue.get("id")
        issue_key = issue.get("key")
        fields = issue.get("fields", {})
        issue_summary = fields.get("summary") or f"Issue {issue_key}"

        # DC returns description as wiki/plain string (not ADF).
        description_raw = fields.get("description")
        if isinstance(description_raw, str) and description_raw.strip():
            description_text = description_raw
        else:
            description_text = None

        # Extract issue type information
        issue_type_obj = fields.get("issuetype", {}) or {}
        raw_issue_type = issue_type_obj.get("name") if issue_type_obj else None
        # Map issue type to standardized value using value mapper
        issue_type = self.value_mapper.map_type(raw_issue_type)

        # Extract parent issue information (sub-task parent at extract time; Epic Link resolved later)
        parent_obj = fields.get("parent")
        parent_external_id = parent_obj.get("id") if parent_obj else None
        parent_key = parent_obj.get("key") if parent_obj else None

        is_subtask = bool(issue_type_obj.get("subtask"))
        is_epic = (raw_issue_type or "").strip().lower() == "epic"

        # Build record name with issue key in square brackets at start for better searchability
        issue_name = f"[{issue_key}] {issue_summary}" if issue_key else issue_summary

        # Add issue type to description for full searchability
        if issue_type and description_text:
            description = f"Issue Type: {issue_type}\n\n{description_text}"
        elif issue_type:
            description = f"Issue Type: {issue_type}"
        else:
            description = description_text

        # Extract and map status to standardized value
        status_obj = fields.get("status", {})
        raw_status = status_obj.get("name") if status_obj else None
        status = self.value_mapper.map_status(raw_status)

        # Extract and map priority to standardized value
        priority_obj = fields.get("priority", {})
        raw_priority = priority_obj.get("name") if priority_obj else None
        priority = self.value_mapper.map_priority(raw_priority)

        # Email is rarely on issue user references; the synced directory fills it.
        # DC names users by ``key``/``name`` on legacy projects (no ``accountId``).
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
            "description": description,
            "issue_type": issue_type,
            "is_epic": is_epic,
            "is_subtask": is_subtask,
            "parent_external_id": parent_external_id,
            "parent_key": parent_key,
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
        }

    def _held_issue_attempts(self) -> dict[str, int]:
        return {issue_id: attempts for issue_id, (attempts, _) in self._held_issues.items()}

    def _given_up_issues_to_keep(self, checkpoint_ms: int | None) -> dict[str, str]:
        """Given-up issues the search can still return; older ones are forgotten so the record stays small."""
        if not checkpoint_ms:
            return dict(self._given_up_issues)
        return {
            issue_id: updated
            for issue_id, updated in self._given_up_issues.items()
            if self._parse_jira_timestamp(updated) >= checkpoint_ms - GIVEN_UP_ISSUE_MEMORY_MS
        }

    def _is_given_up_issue(self, issue: dict[str, Any]) -> bool:
        """True for an issue given up on that hasn't changed since; a changed one is tried afresh."""
        issue_id = str(issue.get("id") or "")
        if issue_id not in self._given_up_issues:
            return False
        if self._given_up_issues[issue_id] == (issue.get("fields") or {}).get("updated") and not self._retry_given_up:
            return True
        del self._given_up_issues[issue_id]
        return False

    def _note_failed_issue(self, issue: dict[str, Any], error: Exception) -> bool:
        """Hold the checkpoint for an issue that failed to process, until it has failed too many runs. True when it was
        given up on already and stays so: the caller closes it, since it cannot be written with its access."""
        issue_id = str(issue.get("id") or "") if isinstance(issue, dict) else ""
        issue_key = (issue.get("key") if isinstance(issue, dict) else None) or issue_id or "unknown"
        updated_text = str((issue.get("fields") or {}).get("updated") or "") if isinstance(issue, dict) else ""
        if issue_id and self._given_up_issues.get(issue_id) == updated_text:
            # Given up on already and unchanged since: a pass that read it again for the project's access is not held
            # by it, or that pass would repeat every sync.
            self.logger.warning(f"Issue {issue_key}, given up on, still could not be processed; it stays given up: {error}")
            return True
        self._issue_build_failures += 1
        attempts = self._failed_issue_attempts_before.get(issue_id, 0) + 1
        if attempts >= MAX_FAILED_ISSUE_ATTEMPTS:
            self.logger.error(
                f"❌ Issue {issue_key} still could not be processed after {attempts} syncs; moving on without it. "
                f"It is read again when it next changes. Last error: {error}"
            )
            self._given_up_issues[issue_id] = str((issue.get("fields") or {}).get("updated") or "")
            return False
        try:
            updated: int | None = self._parse_jira_timestamp((issue.get("fields") or {}).get("updated")) or None
        except Exception:
            updated = None
        self._held_issues[issue_id] = (attempts, updated)
        self.logger.error(
            f"❌ Failed to process issue {issue_key}; it is read again next sync "
            f"(attempt {attempts} of {MAX_FAILED_ISSUE_ATTEMPTS}): {error}",
            exc_info=True,
        )
        return False

    async def _close_stored_issue(self, issue_id: str) -> None:
        """Close a stored issue that a pass for a change of its access could not rebuild: its stored grants may name
        people Jira no longer lets read it. It opens again once it can be built (``close_stored_issue``)."""
        stored = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=issue_id
        )
        if stored is not None:
            await close_stored_issue(self.data_entities_processor, stored)

    def _users_with_usernames(self, user_by_key: dict[str, AppUser]) -> dict[str, AppUser]:
        """The synced users by key, and also by username: a level names its user holders either way. A username that
        is the key of an account the user list showed is left out: existing users were given "a key that is equal to
        the lowercase of the username" and usernames can change
        (https://developer.atlassian.com/server/jira/platform/renamable-users-in-jira-6-0/), so it may name that other
        account, which may have no access.

        shortcut: an account the user list did not show (a list cut short) is not known here, so its key could still
        match a listed account's username; upgrade when level holders are read with their key."""
        listed_keys = set(self._dc_name_to_source_id.values())
        aliases = {
            name: user_by_key[key]
            for name, key in self._dc_name_to_source_id.items()
            if key in user_by_key and name not in user_by_key and name not in listed_keys
        }
        return {**aliases, **user_by_key}

    def _account_key(self, ref: dict[str, Any]) -> str | None:
        """The key a user reference names: its own key, or its username's key in the user list. A username is never
        taken for a key, since one account's key can be another account's username (see ``_users_with_usernames``)."""
        key, name = ref.get("accountId") or ref.get("key"), ref.get("name")
        if not isinstance(key or "", str) or not isinstance(name or "", str):
            # Not a reference this code can read: the caller's read fails instead of naming no one.
            raise TypeError("a user reference whose key or name is not a string")
        if key:
            return key
        return self._dc_name_to_source_id.get(name.lower()) if name else None

    def _synced_account(self, ref: dict[str, Any], user_by_key: dict[str, AppUser]) -> AppUser | None:
        key = self._account_key(ref)
        return user_by_key.get(key) if key else None

    def _directory_extra(self) -> list[AppUser]:
        """The linked accounts an issue's people also resolve against: on a user list not read in full, those it did not
        show (the last complete state); and those the active-user list shows whose email is hidden, left out of the
        directory a sync builds (it keeps a cached account only with an email), so held by account."""
        return [*self._linked_not_read(),
                *(u for u in self._stored_app_users if u.source_user_id and not u.email and u.source_user_id in self._listed_user_keys)]

    def _grant_directory(self, users: dict[str, AppUser]) -> dict[str, AppUser]:
        """The accounts an issue's people resolve against: the synced directory and the linked accounts
        ``_directory_extra`` adds (as ``_directory_grants`` counts them)."""
        linked = self._directory_extra()
        if not linked:
            return users
        # Aliases rebuilt over every account, the added ones too: a key always names its own account, never a username
        # alias that ``users`` may carry for the same string.
        return self._users_with_usernames({
            **{u.source_user_id: u for u in linked if u.source_user_id},
            **{key: u for key, u in users.items() if key == u.source_user_id},
        })

    def _remember_parent_levels(self, issues: list[dict[str, Any]]) -> None:
        """Note the project and level of each issue read that may parent a story."""
        for issue in issues:
            fields = (issue or {}).get("fields") if isinstance(issue, dict) else None
            if not isinstance(fields, dict) or not issue.get("id") or (fields.get("issuetype") or {}).get("subtask"):
                continue
            present, level_id = read_security_level(fields)
            project_id = str((fields.get("project") or {}).get("id") or "")
            if present and project_id and (fields.get("security") is None or level_id is not None):
                self._parent_levels[str(issue["id"])] = (project_id, level_id)

    async def _null_levels_jira_left_out(self, issues: list[dict[str, Any] | None]) -> set[str]:
        """Give an explicit null ``security`` to each issue that has no level but came back without the key.

        Data Center leaves ``security`` out of an issue with no level, where Cloud returns null, so every such
        issue would stay closed. A field configuration that hides the field leaves the key out of a leveled issue
        too, so the key's absence alone is not "no level": ``level IS EMPTY`` reads the stored level whatever the
        field configuration shows, and only the issues it names are given the null.

        Returns the ids the query could not settle (a failed read). The caller holds them for a retry rather than
        storing them closed under a timestamp the next sync would skip. A batch Jira rejects (400: an id it no
        longer knows) is split until the unknown id is alone; that one is left missing, and a missing key stays
        closed.
        """
        missing = {
            str(issue["id"]): issue["fields"]
            for issue in issues
            if isinstance(issue, dict) and str(issue.get("id") or "").isdigit() and isinstance(issue.get("fields"), dict)
            and "security" not in issue["fields"]
        }
        unsettled: set[str] = set()

        async def check(chunk: list[str]) -> None:
            try:
                response = await self._search_issues_with_retry(
                    project_key="security-level-check",
                    jql=f"id in ({', '.join(chunk)}) AND level IS EMPTY",
                    start_at=0,
                    max_results=len(chunk),
                    fields=["id"],
                )
            except Exception as e:
                self.logger.warning("Could not check which of %s issue(s) have no security level: %s", len(chunk), e)
                unsettled.update(chunk)
                return
            if response.status == HttpStatusCode.BAD_REQUEST.value and len(chunk) > 1:
                half = len(chunk) // 2
                await check(chunk[:half])
                await check(chunk[half:])
                return
            if response.status == HttpStatusCode.BAD_REQUEST.value:
                return  # Jira no longer knows this id: deleted since it was read
            payload = self._safe_json_parse(response, "security level check")                 if response.status == HttpStatusCode.OK.value else None
            if not isinstance(payload, dict):
                self.logger.warning(
                    "Could not check which of %s issue(s) have no security level: HTTP %s", len(chunk), response.status,
                )
                unsettled.update(chunk)
                return
            rows = payload.get("issues")
            if rows is None and payload.get("total") == 0:
                rows = []  # SearchResultsBean does not require ``issues``: a zero total says none of them matched
            if not isinstance(rows, list):
                # Any other answer without the list settles none of them.
                self.logger.warning("Could not check which of %s issue(s) have no security level: no issues list", len(chunk))
                unsettled.update(chunk)
                return
            for row in rows:
                fields = missing.get(str(row.get("id"))) if isinstance(row, dict) else None
                if fields is not None:
                    fields["security"] = None

        ids = list(missing)
        for start in range(0, len(ids), PLACEHOLDER_SWEEP_BATCH):
            await check(ids[start:start + PLACEHOLDER_SWEEP_BATCH])
        return unsettled

    async def _parent_level(self, parent_id: str) -> tuple[str, str | None] | None:
        """The project and level of a parent issue, read once per sync. None when Jira has no such
        issue for the account (deleted, or hidden from it). Raises on a read that may pass on a
        retry, so the story is held and read again rather than filed on a guess."""
        if parent_id not in self._parent_levels:
            response = await self._get_issue_with_retry(parent_id, PARENT_LEVEL_FIELDS)
            # 404 is the documented answer for an issue that is missing or hidden from the caller; 403 is not
            # documented (Jira DC REST 11.2 GET /rest/api/2/issue/{issueIdOrKey},
            # https://developer.atlassian.com/server/jira/platform/rest/v11002/api-group-issue/), so it is a failed read.
            if response.status == HttpStatusCode.NOT_FOUND.value:
                self._parent_levels[parent_id] = None
            elif response.status != HttpStatusCode.OK.value:
                raise JiraReadError(response.status, f"Failed to read the level of parent issue {parent_id}")
            else:
                parent_issue = self._safe_json_parse(response, f"parent issue {parent_id}") or {}
                if await self._null_levels_jira_left_out([parent_issue]):
                    raise JiraReadError(
                        HttpStatusCode.SERVICE_UNAVAILABLE.value, f"Could not check the level of parent issue {parent_id}",
                    )
                self._remember_parent_levels([parent_issue])
                if parent_id not in self._parent_levels:
                    raise JiraReadError(response.status, f"Parent issue {parent_id} came back without its level")
        return self._parent_levels[parent_id]

    async def _files_under_parent(
        self, fields: dict[str, Any], parent_id: str, security: IssueSecurityContext | None,
        *, stored_parent: str | None = None, stored: bool = False, is_subtask: bool = False,
    ) -> bool:
        """Whether an issue (a story, or a sub-task) is filed under its parent issue.

        A record inherits the record it is filed under, so a story under its epic needs the
        epic's readers too. The issue stays under a leveled parent only when it has the same
        level and that level grants the same people on every issue (``level_reads_alike``),
        and the parent is in its project. Jira copies a parent's level onto its sub-tasks, but
        a holder naming people on each issue (reporter, assignee, a user field) grants the
        sub-task's own people, who need not read the parent, so a sub-task is weighed the same.
        A parent in a project with no scheme, read from the same project, has no level to weigh
        and keeps filing as before; a parent in another project is read, since it may have one.
        A story whose reporter or assignee may read it through a Browse holder, without the epic,
        is not filed under it; while the holders are unread it stays where it was (``stored_parent``).
        A sub-task with no level leaves its parent only where such a holder may read it alone, and only
        when its parent has no level either; while the holders are unread a stored one stays where it was
        (``stored``, ``stored_parent``) and a new one under its parent. A sub-task whose level cannot be
        applied is closed wherever it is filed, so it stays under its parent.
        """
        if security is None or not security.enforce:
            return True
        if is_subtask:
            present, level_id = read_security_level(fields)
            if level_id is not None:
                if not security.members_readable:
                    return True  # never read wider than Jira
                if not level_reads_alike(security, level_id):
                    return False  # its own people, whom the level names on it, need not read the parent
            elif security.browse_holders is None:
                return not stored or stored_parent == parent_id
            elif not security.browse_holders:
                return True
            elif security.knowledge == SchemeKnowledge.NONE:
                return False  # no scheme: no level on it or its parent
            elif not present:
                return True  # no level read is a payload behind its parent's
            else:
                parent = await self._parent_level(parent_id)
                return parent is not None and parent[1] is not None
        elif security.browse_holders is None:
            return stored_parent == parent_id
        elif security.browse_holders:
            return False
        if security.knowledge == SchemeKnowledge.NONE:
            parent_key = self._issue_id_to_key_cache.get(str(parent_id), "")
            if parent_key and parent_key.rsplit("-", 1)[0] == str((fields.get("project") or {}).get("key") or ""):
                return True
        parent = await self._parent_level(parent_id)
        if parent is None:
            return False
        parent_project_id, parent_level = parent
        if parent_level is None:
            return True
        present, level_id = read_security_level(fields)
        project_id = str((fields.get("project") or {}).get("id") or "")
        return (
            present and level_id == parent_level and parent_project_id == project_id
            and level_reads_alike(security, parent_level)
        )

    async def _note_newly_listed(self, jira_users: list[AppUser]) -> set[str]:
        """``_note_people_to_reread`` for the listed accounts no stored link names yet, and for the linked accounts with a
        hidden email the directory now holds that it did not before (``_directory_extra``: an issue written before
        they were held left out their grants)."""
        linked_before = {u.source_user_id for u in self._stored_app_users}
        newly = {u.source_user_id for u in jira_users if u.source_user_id} - linked_before
        try:
            point = (await self.issues_sync_point.read_sync_point(ADMITTED_WITHOUT_EMAIL_KEY)) or {}
            held = set(json.loads(point.get("accounts") or "[]"))
            key_only_before = set(json.loads(point.get("key_only") or "[]"))
        except (TypeError, ValueError):
            held, key_only_before = set(), set()
        admitted = {u.source_user_id for u in self._directory_extra() if u.source_user_id and not u.email}
        # A linked account the user list did not show resolves by key alone: a level naming it by username does not
        # reach it until a list shows it again.
        key_only = {u.source_user_id for u in self._linked_not_read() if u.source_user_id}
        shown_again = (key_only_before - key_only) & self._listed_user_keys
        pending = await self._note_people_to_reread(newly | (admitted - held) | shown_again)
        if admitted != held or key_only != key_only_before:
            # After the accounts to re-read are saved: a sync that fails in between re-reads them, never forgets them.
            await self.issues_sync_point.update_sync_point(ADMITTED_WITHOUT_EMAIL_KEY, {
                "accounts": json.dumps(sorted(admitted)), "key_only": json.dumps(sorted(key_only))})
        return pending

    async def _note_people_to_reread(self, newly_listed: set[str]) -> set[str]:
        """The accounts whose leveled issues need reading again: these, and those an earlier sync saved but did
        not hand to every project. Saved before the accounts are linked, since once linked they are no longer new."""
        try:
            point = (await self.issues_sync_point.read_sync_point(PEOPLE_REREAD_KEY)) or {}
            saved = set(json.loads(point.get("accounts") or "[]"))
            # A queue saved before generations were kept is owed to every project.
            generation = int(point.get("generation") or (1 if saved else 0))
            base = int(point.get("base") or 0)
        except (TypeError, ValueError):
            saved, generation, base = set(), 0, 0
        pending = saved | newly_listed
        if newly_listed:
            # Each admission is new work, for an account still queued too: it may have lost its grants since.
            generation += 1
            await self.issues_sync_point.update_sync_point(
                PEOPLE_REREAD_KEY, {"accounts": json.dumps(sorted(pending)), "generation": generation, "base": base})
        self._people_generation, self._people_base = generation, base
        return pending

    async def _withdraw_unlisted_app_users(self, jira_users: list[AppUser]) -> None:
        """Take the connector and their own grants from stored users the user list shows deactivated, or a complete
        active-user list no longer shows (removed), unless another listed account has their email. Absence means
        nothing on a list cut short; a deactivated row does. A list refused, or read through the search fallback (a
        release without /user/list), withdraws nobody."""
        if self._user_bulk_incomplete or self._user_bulk_refused:
            return
        complete = self._directory_read_complete()
        kept_emails = {u.email.lower() for u in jira_users if u.email}
        gone = [
            u for u in self._stored_app_users
            if u.source_user_id and u.source_user_id not in self._listed_user_keys
            and (complete or u.source_user_id in self._seen_user_keys)
            and (u.email or "").lower() not in kept_emails
        ]
        # A row that shows the account deactivated, or without product access, is evidence whatever the count; an
        # account missing from the list is held when many are, until later complete reads agree.
        absent = [u for u in gone if u.source_user_id not in self._seen_user_keys]
        due, just_held = await absent_accounts_due(
            self.issues_sync_point, {u.source_user_id for u in absent}, len(self._stored_app_users),
            get_epoch_timestamp_in_ms(),
        ) if self._directory_read_complete() else (True, False)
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
            await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone, drop_grants=True)
            # No longer linked: the rest of this sync must not count them as linked accounts.
            self._stored_app_users = [u for u in self._stored_app_users if u not in gone]

    def _directory_read_complete(self) -> bool:
        """The active-user list was read in full through ``/user/list``: not cut short, refused, or read through
        the search fallback (incomplete on Jira 10+), and not empty when accounts were linked before. Only then
        may an account missing from it lose access."""
        if (self._user_read_unfinished or self._user_bulk_forbidden or self._user_bulk_refused
                or self._user_bulk_incomplete):
            return False
        return bool(self._listed_user_keys) or not self._stored_app_users

    def _linked_not_read(self) -> list[AppUser]:
        """On a user list not read in full, the linked accounts it did not show: they keep their last complete
        state. One it showed deactivated does not."""
        if self._directory_read_complete():
            return []
        return [u for u in self._stored_app_users if u.source_user_id not in self._seen_user_keys]

    def _directory_grants(self, permissions: list[Permission], users: dict[str, AppUser]) -> list[Permission]:
        """An issue's own grants (reporter, assignee, level members) name only accounts in the synced
        directory. When it was not read in full, the linked accounts it did not show (the last complete state)
        count too, but never one the issue payload alone names, such as an account withdrawn earlier."""
        linked = self._directory_extra()
        listed = {u.email.lower() for u in [*users.values(), *linked] if u.email}
        # A grant by account (the directory holds no email for it) is kept when that account is listed.
        accounts = set(users) | {u.source_user_id for u in linked if u.source_user_id}
        return [p for p in permissions if p.entity_type != EntityType.USER or (p.email or "").lower() in listed
                or (p.external_id and p.external_id in accounts)]

    def _secure_ancestor_stub(
        self, record: Record, issue: dict[str, Any], level_users: dict[str, AppUser],
    ) -> list[Permission]:
        """Give a stub its issue's level, so browsing lists its title only to the level's holders.
        ``level_users`` is ``_users_with_usernames`` of the synced users."""
        fields = issue.get("fields") or {}
        context = self._issue_security.get(str((fields.get("project") or {}).get("id") or ""))
        if context is None:
            if fields.get("security") is not None:
                # The project was not read this sync, so the level cannot be applied: closed, not open.
                record.access_rule = AccessRule.RESTRICTED
                record.rewrite_permissions = True
            return []
        permissions, _ = apply_issue_access(
            record,
            fields,
            is_subtask=bool((fields.get("issuetype") or {}).get("subtask")),
            project_key=(fields.get("project") or {}).get("key") or "",
            context=context,
            user_by_account_id=self._grant_directory(level_users),
            app_roles_mapping=self._level_roles,
            reporter_email=record.reporter_email,
            assignee_email=record.assignee_email,
        )
        return self._directory_grants(permissions, level_users)

    async def _build_issue_records(
        self,
        issues: list[dict[str, Any]],
        project_id: str,
        users: list[AppUser],
        is_new_project: bool = False,
        *,
        stored_only: bool = False,
    ) -> list[tuple[Record, list[Permission]]]:
        """
        Build issue records with permissions from raw issue data, respecting Jira hierarchy.

        An issue with a security level is RESTRICTED and granted to its level's holders; one
        with no level inherits its project, as before. ``stored_only`` skips issues not already
        stored as real records.

        When is_new_project is True (full sync wiped sync points), the "skip unchanged
        issues" short-circuit is bypassed so every issue flows through _process_record
        and its BELONGS_TO / NODE_RELATIONS / PERMISSION / ENTITY_RELATIONS edges are
        recreated after full-sync edge deletion.
        """
        all_records: list[tuple[Record, list[Permission]]] = []
        skipped_unchanged_count = 0

        # Use the user-facing site URL for weburl construction
        atlassian_domain = self.site_url if self.site_url else ""

        # Create accountId -> AppUser lookup for matching issue creators/assignees. A user list not read in full
        # leaves out linked accounts, whose grants (a level holder named by key alone) would be dropped.
        user_by_account_id = {u.source_user_id: u for u in [*self._linked_not_read(), *users] if u.source_user_id}
        self._remember_parent_levels(issues)
        level_users = self._users_with_usernames(user_by_account_id)  # once per batch, not per issue

        for issue in issues:
            if self._issues_seen is not None and isinstance(issue, dict):
                self._issues_seen.add(str(issue.get("id") or ""))
            # A pass for a change of the project's access reads it anyway: skipped, it would keep the old grants.
            if not stored_only and isinstance(issue, dict) and self._is_given_up_issue(issue):
                skipped_unchanged_count += 1
                continue
            if stored_only and self._retry_given_up and isinstance(issue, dict):
                # The first walk for a generation revives it: a fresh attempt budget, its failures counted as usual.
                self._given_up_issues.pop(str(issue.get("id") or ""), None)
            try:
                issue_data = await self._extract_issue_data_with_parent(issue, user_by_account_id)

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

                # Permissions: empty unless the issue has a security level; records inherit project-level
                # permissions via inherit_permissions=True
                permissions = []

                fields = issue.get("fields", {})

                # Check for existing record (works for both Epics and regular issues)
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=issue_id
                )

                if stored_only and (existing_record is None or existing_record.is_placeholder):
                    skipped_unchanged_count += 1
                    continue

                record_id = existing_record.id if existing_record else str(uuid4())
                is_new = existing_record is None
                # Stub created by _handle_parent_record when a child arrived before this
                # ancestor was in scope — promote it like a new record so revision/content
                # replace the placeholder breadcrumb.
                is_placeholder = bool(existing_record and existing_record.is_placeholder)

                # Only increment version if issue content actually changed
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
                    # Skip unchanged issues silently - no need to log every unchanged issue

                # Skip processing if issue is unchanged, unless this is a full sync
                # (is_new_project=True means sync points were wiped, so edges need to be
                # recreated even for unchanged issues; _process_record is idempotent).
                if not is_issue_changed and not is_new_project:
                    skipped_unchanged_count += 1
                    continue

                # Set parent relationships and record group
                external_record_group_id = project_id
                record_group_type = RecordGroupType.PROJECT
                parent_record_id = None
                parent_record_type = None

                security = self._issue_security.get(project_id)
                # A record inherits the record it is filed under.
                if (
                    parent_external_id
                    and not await self._files_under_parent(
                        fields, parent_external_id, security,
                        stored_parent=existing_record.parent_external_record_id if existing_record else None,
                        stored=existing_record is not None and not existing_record.is_placeholder,
                        is_subtask=issue_data["is_subtask"],
                    )
                ):
                    parent_external_id = None
                if parent_external_id:
                    parent_record_id = parent_external_id
                    parent_record_type = RecordType.TICKET

                # Every ticket is a root node
                issue_record = TicketRecord(
                    id=record_id,
                    org_id=self.data_entities_processor.org_id,
                    priority=priority,
                    status=status,
                    source_status=issue_data.get("source_status"),
                    resolved_at=issue_data.get("resolved_at"),
                    due_date=issue_data.get("due_date"),
                    type=issue_type,
                    creator_email=creator_email,
                    creator_name=creator_name,
                    reporter_email=reporter_email,
                    reporter_name=reporter_name,
                    assignee=assignee_name,
                    assignee_email=assignee_email,
                    **issue_data["ticket_people"],
                    external_record_id=issue_id,
                    external_revision_id=str(updated_at) if updated_at else None,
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

                if security is not None:
                    issue_project_key = (fields.get("project") or {}).get("key") or str(issue_key).rsplit("-", 1)[0]
                    permissions, skipped_holders = apply_issue_access(
                        issue_record,
                        fields,
                        is_subtask=issue_data["is_subtask"],
                        project_key=issue_project_key,
                        context=security,
                        user_by_account_id=self._grant_directory(level_users),
                        app_roles_mapping=self._level_roles,
                        reporter_email=reporter_email,
                        assignee_email=assignee_email,
                    )
                    permissions = self._directory_grants(permissions, level_users)
                    self._hold_grants_while_holders_unread(
                        issue_record, security,
                        existing_record if existing_record and not existing_record.is_placeholder else None,
                        changed=is_issue_changed,
                    )
                    if (
                        issue_record.access_rule == AccessRule.RESTRICTED and not issue_record.rewrite_permissions
                        and (is_issue_changed or self._rereading_children)
                    ):
                        # The level could not be read for now. An issue Jira changed, or a child that follows its
                        # parent, may have a different level, so it must not keep the old level's holders.
                        issue_record.rewrite_permissions = True
                    if HOLDER_USER in skipped_holders and self._user_read_unfinished and not self._holders_unresolved:
                        # A list cut short may have left out the holder's account: the next sync, reading it in
                        # full, reads the leveled issues again. Saved before this issue is written without the
                        # holder's grant (a failed save holds the issue). A list that is never complete (the search
                        # fallback, a refusal) would repeat the walk every sync without naming the holder.
                        await self._save_levels_retry(issue_project_key)
                        self._holders_unresolved = True
                    if skipped_holders and (logged := (project_id, read_security_level(fields)[1], ",".join(skipped_holders))) \
                            not in self._skipped_holders_logged:
                        self._skipped_holders_logged.add(logged)
                        self.logger.warning(
                            f"Issue {issue_key} and the others in its security level: "
                            f"holders of type {skipped_holders} were not granted"
                        )
                # Before the issue is listed: a comment step that raises leaves the issue as stored, held for the next sync.
                comment_records = await self._restricted_comment_records(
                    issue, issue_record,
                    existing_record if existing_record is not None and not existing_record.is_placeholder else None,
                ) if self._enforces_issue_security else []
                all_records.append((issue_record, permissions))
                all_records.extend(comment_records)
                if (
                    (self._collect_parents or (not stored_only and not is_new_project)) and not issue_data["is_subtask"]
                    and (read_security_level(fields)[1] is not None
                         or (existing_record is not None and existing_record.access_rule == AccessRule.RESTRICTED))
                ):
                    # Only an incremental batch names parents, and only one that has a level now or had one:
                    # a full read reaches every child itself, and a parent that never had one changes none.
                    self._batch_parents[str(issue_id)] = issue_key if issue_data["is_epic"] else None

                # Attachments follow their issue
                permissions = []

                # Fetch attachments and create FileRecords
                try:
                    attachment_records = await self._fetch_issue_attachments(
                        issue_id,
                        issue_key,
                        fields,
                        permissions,
                        external_record_group_id,
                        record_group_type,
                        parent_node_id=issue_record.id,
                    )
                    if attachment_records:
                        all_records.extend(attachment_records)
                except Exception as e:
                    self.logger.error(f"❌ Failed to fetch attachments for issue {issue_key}: {e}")
            except Exception as e:
                if isinstance(issue, dict) and (failed_id := str(issue.get("id") or "")):
                    self._issues_not_written.add(failed_id)
                    self._issues_failed_to_build.add(failed_id)
                if self._note_failed_issue(issue, e):
                    await self._close_stored_issue(str(issue.get("id") or ""))
            else:
                self._issues_failed_to_build.discard(str(issue_id))

        # Log summary only if there were skipped issues
        if skipped_unchanged_count > 0:
            self.logger.debug(f"⏭️ Skipped {skipped_unchanged_count} unchanged issue(s)")

        return all_records

    async def _stored_comment_records(self, issue_id: str) -> list[Record]:
        return await self.data_entities_processor.get_records_by_parent(
            self.connector_id, issue_id, RecordType.COMMENT.value,
        )

    def _comment_grants(self, comment: dict[str, Any], project_key: str) -> list[Permission]:
        """Who Jira shows a restricted comment to, among the readers of its issue: the members of the group, or of the
        project role in the issue's project, that its ``visibility`` names. Data Center names both by name
        (VisibilityJsonBean: ``type`` group|role and ``value``, in the 10.2, 10.7, 11.0 and 11.3 specifications); a group's
        name is its id here, and a role's name resolves through the roles this sync read. Anything else grants nobody."""
        visibility = comment.get("visibility")
        kind, value = (visibility.get("type"), str(visibility.get("value") or "")) if isinstance(visibility, dict) else (None, "")
        if kind == "group" and value:
            return [Permission(entity_type=EntityType.GROUP, external_id=value, type=PermissionType.READ)]
        if kind == "role" and (role_id := self._role_ids.get(value)):
            return [Permission(entity_type=EntityType.ROLE, external_id=f"{project_key}_{role_id}", type=PermissionType.READ)]
        return []

    async def _grants_stored(self, grants: list[Permission]) -> bool:
        """Whether every group or role these grants name is stored. The write drops a grant to one that is not (a role
        whose group actor could not be read, a group past the picker limit, on a first sync), which would leave the
        comment readable by no one. A principal not written this sync counts when it is kept from an earlier one."""
        for grant in grants:
            key = ("role" if grant.entity_type == EntityType.ROLE else "user_group", str(grant.external_id))
            if key not in self._principals_stored:
                self._principals_stored[key] = await self._has_stored_access(*key)
            if not self._principals_stored[key]:
                return False
        return True

    async def _restricted_comment_records(
        self, issue: dict[str, Any], issue_record: TicketRecord, stored: Record | None,
    ) -> list[tuple[Record, list[Permission]]]:
        """A record under the issue for each comment restricted to a group or a project role. The issue's content holds
        only the comments everyone who opens it may read; each of these is PARENT_AND_GRANT: read by whoever reads the
        issue, by any path, and is in the group or role it names, as Jira shows it.

        The stored ones that are gone or now public are deleted. When the comments cannot be read in full, every stored
        one is deleted; then, and when a role cannot be resolved (that comment is written with no grant), the issue goes
        on the project's comment retry list, which every sync reads again until it is written in full. An issue with
        comment records is stored as changed until they are written (``_process_new_records`` settles it).
        """
        issue_id = issue_record.external_record_id
        fields = issue.get("fields") or {}
        project_key = (fields.get("project") or {}).get("key") or str(issue.get("key") or "").rsplit("-", 1)[0]
        stored_by_id = {r.external_record_id: r for r in await self._stored_comment_records(issue_id)} if stored else {}
        failure: Exception | None = None
        comment_field = fields.get("comment")
        comments: Any = comment_field.get("comments") if isinstance(comment_field, dict) else comment_field
        if comments is None and isinstance(comment_field, dict) and comment_field.get("total") == 0:
            comments = []  # a page of none
        if comment_field is not None and not (isinstance(comments, list) and all(isinstance(c, dict) for c in comments)):
            # Not a list of comments: none is taken for public, or kept with an old audience.
            comments, failure = [], ValueError(f"the comment field of issue {issue_id} is not a list of comments")
        comments = list(comments or [])
        if isinstance(comment_field, dict) and failure is None:
            total = comment_field.get("total")
            try:
                if isinstance(total, int) and not isinstance(total, bool) and total > len(comments):
                    comments = await self._fetch_all_issue_comments(issue_id, comments, total, raise_on_error=True)
            except Exception as e:
                comments, failure = [], e  # unknown, so none is taken for public or kept with an old audience
        out: list[tuple[Record, list[Permission]]] = []
        for comment in comments:
            if not isinstance(comment, dict) or not comment.get("id") or not is_restricted_comment(comment):
                continue
            external_id = f"{COMMENT_RECORD_PREFIX}{comment['id']}"
            existing = stored_by_id.pop(external_id, None)
            created = self._parse_jira_timestamp(comment.get("created") or "")
            updated = self._parse_jira_timestamp(comment.get("updated") or "") or created
            author = comment.get("author") if isinstance(comment.get("author"), dict) else {}
            record = CommentRecord(
                id=existing.id if existing else new_record_id(self.connector_id, external_id),
                org_id=self.data_entities_processor.org_id,
                record_name=f"Comment by {author.get('displayName') or 'Unknown'} on {issue.get('key') or issue_id}",
                record_type=RecordType.COMMENT,
                external_record_id=external_id,
                external_revision_id=str(updated) if updated else None,
                version=0 if existing is None else existing.version + int(existing.source_updated_at != updated),
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                parent_external_record_id=issue_id,
                parent_record_type=RecordType.TICKET,
                external_record_group_id=issue_record.external_record_group_id,
                record_group_type=RecordGroupType.PROJECT,
                source_created_at=created,
                source_updated_at=updated,
                created_at=created,
                updated_at=updated,
                weburl=f"{issue_record.weburl}?focusedCommentId={comment['id']}" if issue_record.weburl else None,
                author_source_id=str(author.get("key") or author.get("name") or ""),
                preview_renderable=False,
                is_dependent_node=True,
                parent_node_id=issue_record.id,
                inherit_permissions=True,
                rewrite_permissions=True,
                access_rule=AccessRule.PARENT_AND_GRANT,
            )
            record.indexing_status = issue_record.indexing_status
            grants = self._comment_grants(comment, project_key)
            if failure is None and (not grants or not await self._grants_stored(grants)):
                failure = ValueError(f"comment {comment['id']} names a group or role that could not be resolved or is not stored")
            out.append((record, grants))
        if failure is not None:
            # Not the failed-issue budget: an issue given up on is skipped until it changes, and its comment would stay
            # closed after its role or comments can be read again. Saved before its comment records are deleted and the
            # issue is written with this read's time: a pass past the cursor that stops later must not lose it.
            self.logger.warning("Issue %s is read again by the next sync: %s", issue.get("key") or issue_id, failure)
            self._comment_retry.add(issue_id)
            self._comment_retry_written.discard(issue_id)
            await self._update_project_sync_checkpoint(project_key, comment_retry=json.dumps(sorted(self._comment_retry)))
        else:
            # Read in full: it leaves the list once its comment records are written (``_process_new_records``).
            self._comment_retry_written.add(issue_id)
        if stored_by_id:
            result = await self.data_entities_processor.on_records_deleted_cascade(
                [r.id for r in stored_by_id.values()], self.connector_id, cascade_children=False,
            )
            if not isinstance(result, dict) or not result.get("success", False):
                # Left behind, a comment made public or moved to another role or group keeps its old audience.
                raise RuntimeError(f"could not delete the stale comment records of issue {issue_id}: {result}")
        if out:
            # Stored as changed until its comment records are written: a comment batch that fails leaves it to be read
            # again, not skipped as unchanged.
            self._settle_after_comments[issue_id] = issue_record.source_updated_at
            kept = stored.source_updated_at if stored is not None else None
            issue_record.source_updated_at = kept if kept and kept != issue_record.source_updated_at else 0
        return out

    # ============================================================================
    # Attachments
    # ============================================================================

    async def _fetch_issue_attachments(
        self,
        issue_id: str,
        issue_key: str,
        issue_fields: dict[str, Any],
        parent_permissions: list[Permission],
        parent_record_group_id: str,
        parent_record_group_type: RecordGroupType,
        parent_node_id: Optional[str] = None,
    ) -> list[tuple[FileRecord, list[Permission]]]:
        """
        Fetch attachments for an issue from issue fields.
        All attachments have the issue as their parent.
        """
        attachment_records: list[tuple[FileRecord, list[Permission]]] = []

        try:
            # Get attachments from issue fields (already fetched in ISSUE_SEARCH_FIELDS)
            attachments = issue_fields.get("attachment", [])

            if not attachments:
                return []

            # Construct web URL for attachments - use issue browse URL
            weburl = None
            if self.site_url and issue_key:
                weburl = f"{self.site_url}/browse/{issue_key}"

            for attachment in attachments:
                attachment_id = attachment.get("id")
                if not attachment_id:
                    continue

                # One attachment that cannot be built must not drop the issue's others: it is left out, and a
                # full sync keeps it as stored with its issue (``_keep_stored_records``).
                try:
                    # Check for existing attachment record
                    existing_record = await self.data_entities_processor.get_record_by_external_id(
                        connector_id=self.connector_id,
                        external_record_id=f"attachment_{attachment_id}"
                    )

                    # Get attachment metadata
                    filename = attachment.get("filename", "unknown")
                    file_size = attachment.get("size", 0)
                    mime_type = attachment.get("mimeType", MimeTypes.UNKNOWN.value)

                    # Parse timestamps
                    created_str = attachment.get("created")
                    created_at = self._parse_jira_timestamp(created_str) if created_str else 0

                    # Determine version (increment if file was updated)
                    record_id = existing_record.id if existing_record else None
                    is_new = existing_record is None

                    if is_new:
                        version = 0
                    elif hasattr(existing_record, 'source_updated_at') and existing_record.source_updated_at != created_at:
                        version = existing_record.version + 1
                    else:
                        version = existing_record.version if existing_record else 0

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

                    attachment_records.append((attachment_record, attachment_permissions))
                except Exception as e:
                    self.logger.error(
                        f"Skipping attachment {attachment_id} on issue {issue_key}: failed to build its record: {e}",
                        exc_info=True,
                    )
                    self._issues_not_written.add(str(issue_id))

            self.logger.info(f"📎 Returning {len(attachment_records)} attachment records for issue {issue_key}")
            return attachment_records

        except Exception as e:
            self.logger.error(f"Failed to fetch attachments for issue {issue_key}: {e}", exc_info=True)
            self._issues_not_written.add(str(issue_id))
            return []

    # ============================================================================
    # BlockGroups & Blocks Parsing
    # ============================================================================

    def _organize_issue_comments_to_threads(
        self,
        comments_data: list[dict[str, Any]]
    ) -> list[list[dict[str, Any]]]:
        """
        Group Jira comments by thread (parent comment) and sort by created timestamp.
        Returns list of threads, each thread is a list of comments sorted by created.

        Jira supports threaded comments via 'parent' field on comment objects.
        - Top-level comments (no parent) start their own thread
        - Replies grouped under their parent's thread_id
        - Each thread sorted by created timestamp (oldest first)
        - Threads sorted by first comment's created timestamp
        """
        if not comments_data:
            return []

        threads: dict[str, list[dict[str, Any]]] = {}

        for comment in comments_data:
            comment_id = comment.get("id", "")
            parent = comment.get("parent", {})
            # Thread ID is parent's ID if it's a reply, or self ID if top-level
            thread_id = parent.get("id") if parent and parent.get("id") else comment_id
            if not thread_id:
                continue

            if thread_id not in threads:
                threads[thread_id] = []
            threads[thread_id].append(comment)

        # Sort each thread by created timestamp (oldest first)
        for thread_id in threads:
            threads[thread_id].sort(
                key=lambda c: self._parse_jira_timestamp(c.get("created", "")) or 0
            )

        # Sort threads by first comment's created timestamp (oldest thread first)
        return sorted(
            threads.values(),
            key=lambda t: self._parse_jira_timestamp(t[0].get("created", "")) or 0 if t else 0
        )


    def _markdown_from_raw_wiki(self, raw_body: object, inlined_html: str) -> str | None:
        """Rebuild a description or comment body from its raw wiki markup.

        Used when Jira's rendered HTML dropped text (see ``has_unknown_macro_placeholder``).
        On Data Center, REST v2 returns ``fields.description`` and a comment's ``body`` as
        wiki-markup strings (there is no ADF), so the raw text is indexed as is: it still holds
        everything the renderer dropped, and it already names its images (``!shot.png!``).
        Images that were inlined into the rendered HTML are appended. Images that were not
        inlined are left out, since their attachment URLs need the connector's credentials.
        Returns ``None`` when the raw value has no text, so the caller keeps the rendered HTML.
        """
        text = raw_body.strip() if isinstance(raw_body, str) else ""
        if not text:
            return None
        images = [
            line for line in inline_images_as_markdown(inlined_html)
            if "](data:" in line or not self._RENDERED_ATTACHMENT_URL_RE.search(line)
        ]
        if images:
            text = f"{text}\n\n" + "\n\n".join(images)
        return text

    async def _parse_issue_to_blocks(
        self,
        issue_data: dict[str, Any],
        issue_key: str,
        weburl: Optional[str] = None,
        attachment_children_map: Optional[dict[str, ChildRecord]] = None,
        attachment_mime_types: Optional[dict[str, str]] = None,
        rendered_fields: Optional[dict[str, Any]] = None,
        *,
        restricted: bool = False,
    ) -> BlocksContainer:
        """
        Parse Jira issue data into BlocksContainer with BlockGroups and Blocks.

        ``restricted`` keeps comments restricted to a role or group: only for a comment record's own content.

        Uses rendered HTML from ``renderedFields`` (via ``?expand=renderedFields``)
        for description and comments. Images are fetched via authenticated API and
        inlined as base64 data URIs before storing.

        Fallback: Jira's wiki renderer reads plain text containing ``{`` (a pasted JSON
        payload, for example) as a macro and replaces it with an "Unknown macro" error, so
        that text is missing from the rendered HTML. When the description or a comment shows
        that placeholder, its raw wiki markup is indexed instead (as markdown).

        This creates:
        - Description BlockGroup (index=0) with:
          - Issue description HTML (images converted to base64)
          - children_records: non-image files linked inline in description HTML
        - Thread BlockGroups (index=1,2,...) for each comment thread
        - Comment BlockGroup objects (sub_type=COMMENT) for each comment
        """
        issue_id = issue_data.get("id", "")
        fields = issue_data.get("fields", {})
        resolved_issue_key = issue_key or issue_data.get("key", "") or ""
        issue_summary = fields.get("summary") or f"Issue {resolved_issue_key or issue_id}"
        issue_name = (
            f"[{resolved_issue_key}] {issue_summary}" if resolved_issue_key else issue_summary
        )

        if not weburl:
            raise ValueError("weburl is required when creating BlockGroup for issues")

        block_groups: list[BlockGroup] = []
        blocks: list[Block] = []
        block_group_index = 0

        _attachment_mime_types = dict(attachment_mime_types or {})
        raw_attachments = fields.get("attachment") or []
        if not isinstance(raw_attachments, list):
            raw_attachments = []

        def is_image_attachment(attachment_id: str) -> bool:
            mime_type = _attachment_mime_types.get(attachment_id, "")
            return mime_type.startswith("image/")

        # Get rendered HTML from renderedFields
        rendered = rendered_fields or {}
        rendered_description_html = rendered.get("description") or ""

        # Build rendered comments lookup by comment ID
        rendered_comments_field = rendered.get("comment", {})
        rendered_comments_list: list[dict[str, Any]] = []
        if isinstance(rendered_comments_field, dict):
            rendered_comments_list = rendered_comments_field.get("comments", []) or []
        elif isinstance(rendered_comments_field, list):
            rendered_comments_list = rendered_comments_field
        rendered_comment_body_by_id: dict[str, str] = {}
        for rc in rendered_comments_list:
            cid = rc.get("id", "")
            body = rc.get("body", "")
            if cid and body:
                rendered_comment_body_by_id[cid] = body

        comments_data = issue_data.get("comments", [])
        if isinstance(comments_data, dict):
            comments_data = comments_data.get("comments", [])
        # A comment restricted to a role or group would reach everyone who can open the issue: it is a record of its own.
        comments_data = [c for c in comments_data or [] if restricted or not c.get("visibility")]

        # 1. Description BlockGroup (index=0) — rendered HTML
        if isinstance(rendered_description_html, str) and rendered_description_html.strip():
            description_content, _desc_inlined = await self._process_html_images_with_auth(
                rendered_description_html, issue_id, raw_attachments
            )
        else:
            description_content = ""

        description_format = DataFormat.HTML
        fallback = None
        if isinstance(rendered_description_html, str) and has_unknown_macro_placeholder(
            rendered_description_html
        ):
            fallback = self._markdown_from_raw_wiki(fields.get("description"), description_content)
        if fallback is not None:
            self.logger.info(
                "Jira issue %s: rendered description lost text to an unknown-macro "
                "placeholder; indexing the raw description instead",
                resolved_issue_key or issue_id,
            )
            description_content = f"# {issue_name}\n\n{fallback}"
            description_format = DataFormat.MARKDOWN
        elif not description_content:
            description_content = f"<h1>{issue_name}</h1>"
        else:
            description_content = f"<h1>{issue_name}</h1>\n{description_content}"

        description_block_group = BlockGroup(
            id=str(uuid4()),
            index=block_group_index,
            name=issue_name,
            type=GroupType.TEXT_SECTION,
            sub_type=GroupSubType.CONTENT,
            description=f"Description for issue {issue_key}" if issue_key else "Issue description",
            source_group_id=f"{issue_id}_description",
            data=description_content,
            format=description_format,
            weburl=weburl,
            requires_processing=True,
        )
        block_groups.append(description_block_group)
        block_group_index += 1

        # 2. Comment Thread BlockGroups (index=1,2,...) and Comment Blocks
        if comments_data:
            sorted_threads = self._organize_issue_comments_to_threads(comments_data)

            for thread_comments in sorted_threads:
                if not thread_comments:
                    continue

                first_comment = thread_comments[0]
                parent = first_comment.get("parent", {})
                first_comment_id = first_comment.get("id", "")
                thread_id = parent.get("id") if parent and parent.get("id") else first_comment_id

                thread_block_group_index = block_group_index
                thread_block_group = BlockGroup(
                    id=str(uuid4()),
                    index=thread_block_group_index,
                    parent_index=0,
                    name=f"Comment Thread - {thread_id[:8]}" if thread_id else "Comment Thread",
                    type=GroupType.TEXT_SECTION,
                    sub_type=GroupSubType.COMMENT_THREAD,
                    description=f"Comment thread for issue {issue_key}" if issue_key else "Comment thread",
                    source_group_id=f"{issue_id}_thread_{thread_id}" if thread_id else f"{issue_id}_thread_{thread_block_group_index}",
                    weburl=weburl,
                    requires_processing=False,
                )
                block_groups.append(thread_block_group)
                block_group_index += 1

                for comment in thread_comments:
                    comment_id = comment.get("id", "")

                    # Use rendered HTML: prefer renderedBody (from paginated fetch), then lookup
                    comment_html = (
                        comment.get("renderedBody")
                        or rendered_comment_body_by_id.get(comment_id, "")
                    )
                    if not comment_html or not isinstance(comment_html, str) or not comment_html.strip():
                        continue

                    # Process images in comment HTML
                    comment_body, _comment_inlined = await self._process_html_images_with_auth(
                        comment_html, issue_id, raw_attachments
                    )

                    if not comment_body:
                        continue

                    comment_format = DataFormat.HTML
                    if has_unknown_macro_placeholder(comment_html):
                        fallback = self._markdown_from_raw_wiki(comment.get("body"), comment_body)
                        if fallback is not None:
                            self.logger.info(
                                "Jira issue %s: rendered comment %s lost text to an unknown-macro "
                                "placeholder; indexing the raw comment instead",
                                resolved_issue_key or issue_id, comment_id,
                            )
                            comment_body = fallback
                            comment_format = DataFormat.MARKDOWN

                    # Build comment weburl
                    if self.site_url and issue_key and comment_id:
                        comment_weburl = f"{self.site_url}/browse/{issue_key}?focusedCommentId={comment_id}"
                    else:
                        comment_weburl = weburl

                    author = comment.get("author", {})
                    author_name = author.get("displayName", "Unknown")

                    # Detect non-image attachment links in this comment's HTML
                    comment_children: list[ChildRecord] = []
                    if attachment_children_map:
                        link_ids = self._extract_attachment_ids_from_html_links(comment_html)
                        for att_id in link_ids:
                            if (
                                att_id in attachment_children_map
                                and not is_image_attachment(att_id)
                            ):
                                comment_children.append(attachment_children_map[att_id])

                    comment_block_group = BlockGroup(
                        id=str(uuid4()),
                        index=block_group_index,
                        parent_index=thread_block_group_index,
                        type=GroupType.TEXT_SECTION,
                        sub_type=GroupSubType.COMMENT,
                        name=f"Comment by {author_name}",
                        description=f"Comment by {author_name}",
                        source_group_id=comment_id,
                        data=comment_body,
                        format=comment_format,
                        weburl=comment_weburl,
                        requires_processing=True,
                        children_records=comment_children if comment_children else None,
                    )
                    block_groups.append(comment_block_group)
                    block_group_index += 1

        # Non-image files linked inline in description HTML only (not standalone attachments)
        description_children: list[ChildRecord] = []
        if attachment_children_map and rendered_description_html:
            link_ids = self._extract_attachment_ids_from_html_links(rendered_description_html)
            for att_id in link_ids:
                if (
                    att_id in attachment_children_map
                    and not is_image_attachment(att_id)
                ):
                    description_children.append(attachment_children_map[att_id])

        if description_children:
            description_block_group.children_records = description_children

        # Populate children arrays for BlockGroups
        blockgroup_children_map: dict[int, list[int]] = defaultdict(list)
        block_children_map: dict[int, list[int]] = defaultdict(list)

        for bg in block_groups:
            if bg.parent_index is not None:
                blockgroup_children_map[bg.parent_index].append(bg.index)

        for b in blocks:
            if b.parent_index is not None:
                block_children_map[b.parent_index].append(b.index)

        for bg in block_groups:
            child_block_indices = []
            child_bg_indices = []

            if bg.index in blockgroup_children_map:
                child_bg_indices = sorted(blockgroup_children_map[bg.index])

            if bg.index in block_children_map:
                child_block_indices = sorted(block_children_map[bg.index])

            if child_block_indices or child_bg_indices:
                bg.children = BlockGroupChildren.from_indices(
                    block_indices=child_block_indices,
                    block_group_indices=child_bg_indices
                )

        return BlocksContainer(blocks=blocks, block_groups=block_groups)

    async def _process_issue_attachments_for_children(
        self,
        attachments_data: list[dict[str, Any]],
        issue_id: str,
        issue_node_id: str,
        project_id: str,
        issue_weburl: Optional[str],
    ) -> dict[str, ChildRecord]:
        """
        Process issue attachments and create ChildRecords for TableRowMetadata.
        Creates FileRecords if they don't exist (for new attachments added after sync).

        ALL attachments are processed including images.
        Returns a MAP of attachment_id -> ChildRecord for proper mapping to description/comments.

        Args:
            attachments_data: List of attachment data from Jira API
            issue_id: Issue external ID
            issue_node_id: Internal record ID of issue
            project_id: Project ID for external_record_group_id
            issue_weburl: Issue web URL (used as weburl for FileRecords)

        Returns:
            Dict mapping attachment_id -> ChildRecord for proper location assignment
        """
        attachment_children_map: dict[str, ChildRecord] = {}
        new_file_records: list[tuple[FileRecord, list[Permission]]] = []

        for attachment in attachments_data:
            try:
                attachment_id = attachment.get("id", "")
                if not attachment_id:
                    continue

                # Look up existing attachment record from database
                external_id = f"attachment_{attachment_id}"
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    connector_id=self.connector_id,
                    external_record_id=external_id
                )

                # Create FileRecord if it doesn't exist (new attachment added after sync)
                if not existing_record:
                    filename = attachment.get("filename", "unknown")
                    file_size = attachment.get("size", 0)
                    mime_type = attachment.get("mimeType", MimeTypes.UNKNOWN.value)
                    created_str = attachment.get("created")
                    created_at = self._parse_jira_timestamp(created_str) if created_str else 0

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
                self.logger.error(f"❌ Error processing issue attachment {attachment_id} for children_records: {e}", exc_info=True)
                continue

        # Save any new FileRecords
        if new_file_records:
            await self.data_entities_processor.on_new_records(new_file_records)
            self.logger.info(f"📎 Created {len(new_file_records)} new FileRecords for attachments added after sync")

        return attachment_children_map

    async def _search_issues_with_retry(
        self,
        *,
        project_key: str,
        jql: str,
        start_at: int,
        max_results: int,
        fields: list[str],
        max_attempts: int = 3,
    ) -> Any:
        """Search Jira issues, retrying transport errors and 429 / 5xx answers with backoff.

        Honours ``Retry-After`` on 429. Replaying the same JQL and ``startAt`` is safe:
        search is read-only and httpx evicts a broken connection on failure.
        """
        async def _search() -> HTTPResponse:
            datasource = await self._get_fresh_datasource()
            return await datasource.search_issues_post_v2(
                jql=jql,
                startAt=start_at,
                maxResults=max_results,
                fields=fields,
            )

        try:
            return await call_with_retry(
                _search,
                logger=self.logger,
                label=f"issue search {project_key} startAt={start_at}",
                max_attempts=max_attempts,
            )
        except httpx.HTTPError as e:
            raise Exception(
                f"Failed to fetch issues for {project_key} (startAt={start_at}) "
                f"after {max_attempts} attempts: {e}"
            ) from e

    async def _get_issue_with_retry(
        self,
        issue_id: str,
        fields: list[str],
        expand: list[str] | None = None,
        max_attempts: int = 3,
    ) -> Any:
        """Fetch a Jira issue, retrying on transient httpx transport errors.

        Targeted at the failure mode where the httpx connection pool reuses a
        socket that the LB/proxy in front of Jira DC has already half-closed
        past its idle timeout, raising ``RemoteProtocolError`` before any
        response is received. GETs are idempotent, so retrying with backoff is
        safe; httpx evicts the broken connection on failure, so the retry hits
        a fresh socket.
        """
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                datasource = await self._get_fresh_datasource()
                return await datasource.get_issue_v2(
                    issueIdOrKey=issue_id,
                    fields=fields,
                    expand=expand,
                )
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
                    "Transient transport error fetching issue %s "
                    "(attempt %s/%s): %s — retrying in %.1fs",
                    issue_id, attempt + 1, max_attempts, e, backoff,
                )
                await asyncio.sleep(backoff)

        # Re-raised bare: to_stream_error reads the status/timeout off the SDK
        # exception itself and does not walk __cause__, so wrapping it here would
        # turn a 504-worthy ReadTimeout into a generic 500.
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(
            f"Failed to fetch issue {issue_id} after {max_attempts} attempts"
        )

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
            record: TicketRecord to stream, or a restricted comment's CommentRecord: its issue's title, then the comment

        Returns:
            bytes: Serialized BlocksContainer as JSON bytes

        Raises:
            Exception: If issue data cannot be fetched or processed
        """
        is_comment = record.record_type == RecordType.COMMENT
        issue_id = str(record.parent_external_record_id or "") if is_comment else record.external_record_id

        # Fetch issue with comments. ``"comments"`` is not a valid v2 ``expand`` value
        # (valid expands: ``renderedFields``, ``names``, ``schema``, ``transitions``,
        # ``operations``, ``editmeta``, ``changelog``, ``versionedRepresentations``).
        # Comments are returned via ``fields=comment``.
        #
        # The httpx pool occasionally hands out a keep-alive socket that the
        # Jira DC LB / nginx has already half-closed past its idle timeout. The
        # very next request raises ``httpx.RemoteProtocolError`` ("Server
        # disconnected without sending a response") before any HTTP response is
        # received. The same shape also surfaces as ``httpx.ReadError`` /
        # ``ConnectError`` for transient infra blips. These are safe to retry —
        # a GET that never reached the server is idempotent — and the failing
        # socket gets evicted from the pool automatically, so the retry picks
        # up a fresh connection. Without this, the indexing consumer burns its
        # tenacity retries on a single dead-keepalive and surfaces a misleading
        # 500 to the user.
        response = await self._get_issue_with_retry(
            issue_id=issue_id,
            fields=["summary", "description", "attachment", "comment", "project"],
            expand=["renderedFields"],
        )
        if response.status != HttpStatusCode.OK.value:
            self.logger.warning(
                "Failed to fetch issue %s for streaming: HTTP %s — %s",
                issue_id, response.status, response.text(),
            )
            raise map_source_status(response.status, connector=self.display_name)

        issue_data = response.json()
        if not issue_data:
            raise not_found_at_source(self.display_name)

        fields = issue_data.get("fields", {})
        rendered_fields = issue_data.get("renderedFields", {})

        # Get issue key from API response
        issue_key = issue_data.get("key", "")

        # Build issue weburl
        if self.site_url and issue_key:
            issue_weburl = f"{self.site_url}/browse/{issue_key}"
        else:
            issue_weburl = record.weburl

        # Get attachments and comments from issue data
        attachments_data = fields.get("attachment", [])

        # Handle comments — embedded in ``fields.comment`` as
        # ``{startAt, maxResults, total, comments: [...]}`` (or as a bare list on
        # some legacy DC builds). The embedded page uses the server's default size
        # (typically 20–50), so when ``total`` exceeds that we paginate the rest via
        # the dedicated ``/rest/api/2/issue/{idOrKey}/comment`` endpoint to avoid
        # silently dropping later comments.
        comments_field = fields.get("comment", {})
        if isinstance(comments_field, dict):
            comments_data = list(comments_field.get("comments", []) or [])
            embedded_total = comments_field.get("total")
            if isinstance(embedded_total, int) and embedded_total > len(comments_data):
                comments_data = await self._fetch_all_issue_comments(
                    issue_id_or_key=issue_id,
                    already_fetched=comments_data,
                    expected_total=embedded_total,
                    raise_on_error=is_comment,
                )
        elif isinstance(comments_field, list):
            comments_data = list(comments_field)
        else:
            comments_data = []
        if is_comment:
            comment_id = record.external_record_id.removeprefix(COMMENT_RECORD_PREFIX)
            comments_data = [c for c in comments_data if isinstance(c, dict) and str(c.get("id")) == comment_id]
            if not comments_data:
                raise not_found_at_source(self.display_name)
            # The issue's description and files are its own record's content; the file list stays for the images the
            # comment shows inline (they are read by issue, and read like the issue).
            fields = {k: v for k, v in fields.items() if k in ("summary", "project", "attachment")}
            issue_data["fields"] = fields
            rendered_fields = {"comment": (rendered_fields or {}).get("comment")}

        # Resolve project for new attachment FileRecords. Prefer the stored ticket
        # group id; fall back to Jira ``fields.project`` when legacy rows have an
        # empty ``external_record_group_id``.
        project_id = record.external_record_group_id or ""
        if not project_id:
            project = fields.get("project") or {}
            project_id = project.get("id") or ""

        # Build attachment_id -> mimeType map (wiki inline images vs file attachments).
        attachment_mime_types: dict[str, str] = {}
        for attachment in attachments_data:
            att_id = attachment.get("id", "")
            mime_type = attachment.get("mimeType", "")
            if att_id:
                attachment_mime_types[str(att_id)] = mime_type

        # Fetch child records from database - get map of attachment_id -> ChildRecord
        attachment_children_map: dict[str, ChildRecord] = {}

        # Process attachments (including images). A comment record files none: its issue's stream does.
        if attachments_data and not is_comment:
            attachment_children_map = await self._process_issue_attachments_for_children(
                attachments_data=attachments_data,
                issue_id=issue_id,
                issue_node_id=record.id,
                project_id=project_id,
                issue_weburl=issue_weburl,
            )

        # Add comments to issue_data for parsing
        issue_data["comments"] = comments_data

        # Parse issue to BlocksContainer using rendered HTML
        # attachment_children_map maps attachment_id -> ChildRecord
        # attachment_mime_types maps attachment_id -> mimeType (for image detection)
        # This allows proper mapping: comment attachments -> comment block, others -> description
        blocks_container = await self._parse_issue_to_blocks(
            issue_data=issue_data,
            issue_key=issue_key,
            weburl=issue_weburl,
            attachment_children_map=attachment_children_map if attachment_children_map else None,
            attachment_mime_types=attachment_mime_types if attachment_mime_types else None,
            rendered_fields=rendered_fields,
            restricted=is_comment,
        )

        # Serialize BlocksContainer to JSON bytes
        blocks_json = blocks_container.model_dump_json(indent=2)
        return blocks_json.encode('utf-8')

    # ============================================================================
    # Media & Streaming
    # ============================================================================

    async def _get_issue_attachments_cached(self, issue_id: str) -> list[dict[str, Any]]:
        """
        Fetch issue attachments with per-issue caching to avoid repeated API calls.
        """
        if issue_id in self._issue_attachments_cache:
            return self._issue_attachments_cache[issue_id]

        datasource = await self._get_fresh_datasource()
        response = await datasource.get_issue_v2(
            issueIdOrKey=issue_id,
            fields=["attachment"]
        )
        if response.status != HttpStatusCode.OK.value:
            self.logger.warning(f"⚠️ Failed to fetch issue {issue_id} for media: {response.status}")
            return []

        issue_details = self._safe_json_parse(response, f"issue attachments for {issue_id}")
        if not issue_details:
            return []

        attachments = issue_details.get("fields", {}).get("attachment", []) or []
        self._issue_attachments_cache[issue_id] = attachments
        return attachments

    async def _fetch_media_as_base64(
        self,
        issue_id: str,
        media_id: str,
        media_alt: str
    ) -> Optional[str]:
        """
        Fetch attachment content and return as base64 data URI.

        Matches by attachment id first, then by filename (exact and partial).
        """
        try:
            # Get issue attachments (cached per issue to avoid repeated calls)
            attachments = await self._get_issue_attachments_cached(issue_id)

            if not attachments:
                self.logger.debug(f"No attachments found for issue {issue_id}")
                return None

            # First, try to find attachment by media_id (most reliable - per Jira API docs)
            target_attachment = None
            if media_id:
                for attachment in attachments:
                    if str(attachment.get("id", "")) == str(media_id):
                        target_attachment = attachment
                        self.logger.debug(f"Found attachment by media_id: {media_id}")
                        break

            # Fallback: find attachment matching the filename (alt text)
            if not target_attachment and media_alt:
                for attachment in attachments:
                    filename = attachment.get("filename", "")
                    if filename == media_alt:
                        target_attachment = attachment
                        self.logger.debug(f"Found attachment by exact filename: {media_alt}")
                        break

            # Fallback: try partial filename match
            if not target_attachment and media_alt:
                for attachment in attachments:
                    filename = attachment.get("filename", "")
                    if media_alt in filename or filename in media_alt:
                        target_attachment = attachment
                        self.logger.debug(f"Found attachment by partial filename match: {media_alt} ~ {filename}")
                        break

            if not target_attachment:
                self.logger.debug(f"No attachment found matching media_id='{media_id}' or filename='{media_alt}' in issue {issue_id}")
                return None

            # Fetch attachment content via secure URL (client base_url)
            attachment_id = target_attachment.get("id")
            mime_type = target_attachment.get("mimeType", "application/octet-stream")
            filename = target_attachment.get("filename")
            if not attachment_id or not filename:
                self.logger.debug(
                    f"Missing attachment id or filename for media_id='{media_id}' "
                    f"filename='{media_alt}' in issue {issue_id}"
                )
                return None

            datasource = await self._get_fresh_datasource()
            content_response = await datasource.get_secure_attachment_v2(
                id=str(attachment_id),
                filename=str(filename),
            )

            if content_response.status != HttpStatusCode.OK.value:
                self.logger.warning(
                    "Failed to fetch attachment content for inline media: "
                    "attachment_id=%s issue_id=%s filename=%s status=%s response=%s",
                    attachment_id,
                    issue_id,
                    filename,
                    content_response.status,
                    content_response.text()[:500],
                )
                return None

            # Convert to base64
            content_bytes = content_response.bytes()
            base64_data = base64.b64encode(content_bytes).decode('utf-8')

            # Create data URI
            data_uri = f"data:{mime_type};base64,{base64_data}"

            self.logger.debug(f"Successfully converted attachment '{media_alt or media_id}' to base64 ({len(base64_data)} chars)")
            return data_uri

        except Exception as e:
            self.logger.warning(f"⚠️ Error fetching media (id='{media_id}', alt='{media_alt}') for issue {issue_id}: {e}")
            return None

    # Regex to extract attachment IDs from Jira rendered HTML img/a URLs
    _RENDERED_ATTACHMENT_URL_RE = re.compile(
        r'/secure/(?:attachment|thumbnail)/(\d+)/'
    )

    async def _process_html_images_with_auth(
        self,
        html_content: str,
        issue_id: str,
        attachments_data: list[dict[str, Any]],
    ) -> tuple[str, set[str]]:
        """Replace Jira attachment image URLs with base64 data URIs.

        For each ``<img>`` pointing to a Jira attachment/thumbnail URL:
        1. Fetches the binary via authenticated API → base64 data URI
        2. Sets ``alt="Image_N"`` so the HTML parser can resolve it
        3. Unwraps Jira's ``<span class="image-wrap">`` / ``<a>`` wrappers
           so the ``<img>`` becomes a direct child of the block element

        Returns:
            Tuple of (modified_html, set_of_inlined_attachment_ids).
        """
        inlined_ids: set[str] = set()
        if not html_content:
            return html_content, inlined_ids

        attachment_by_id: dict[str, dict[str, Any]] = {}
        for att in attachments_data:
            att_id = str(att.get("id", ""))
            if att_id:
                attachment_by_id[att_id] = att

        soup = BeautifulSoup(html_content, "html.parser")
        image_counter = 1

        for img_tag in soup.find_all("img"):
            src = img_tag.get("src", "")
            match = self._RENDERED_ATTACHMENT_URL_RE.search(src)
            if not match:
                continue
            attachment_id = match.group(1)
            if attachment_id not in attachment_by_id:
                continue
            att_meta = attachment_by_id[attachment_id]
            if not att_meta.get("mimeType", "").startswith("image/"):
                continue

            data_uri = await self._fetch_media_as_base64(
                issue_id, attachment_id, att_meta.get("filename", "")
            )
            if not data_uri:
                continue

            img_tag["src"] = data_uri
            img_tag["alt"] = f"Image_{image_counter}"
            image_counter += 1
            inlined_ids.add(attachment_id)

            # Unwrap Jira wrappers: <span class="image-wrap"><a>…</a></span>
            # so <img> becomes a direct child of the block element (p, td, li)
            parent = img_tag.parent
            if parent and parent.name == "a":
                parent.unwrap()
                parent = img_tag.parent
            if parent and parent.name == "span" and "image-wrap" in (
                parent.get("class") or []
            ):
                parent.unwrap()

        # Remove Jira UI icons (rendericon class) that aren't content images.
        for icon in soup.find_all("img", class_="rendericon"):
            icon.decompose()

        return str(soup), inlined_ids

    def _extract_attachment_ids_from_html_links(self, html_content: str) -> set[str]:
        """Extract attachment IDs referenced in <a href="..."> links in rendered HTML.

        Used to detect non-image attachments (PDFs, docs) embedded in comment/description HTML.
        """
        if not html_content:
            return set()
        ids: set[str] = set()
        for match in self._RENDERED_ATTACHMENT_URL_RE.finditer(html_content):
            ids.add(match.group(1))
        return ids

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
            self.logger.error(f"❌ Failed to parse JSON from {context}: {e}")
            return None

    async def _fetch_all_issue_comments(
        self,
        issue_id_or_key: str,
        already_fetched: list[dict[str, Any]],
        expected_total: int,
        *,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        """Page out the remaining comments for an issue using DC v2.

        ``raise_on_error`` raises on a page that cannot be read instead of returning what was read.

        ``fields.comment`` embedded in ``get_issue_v2`` returns only the server's
        default first page; this paginates ``/rest/api/2/issue/{idOrKey}/comment``
        until ``expected_total`` comments are gathered (or the server stops returning
        rows). The caller passes in the comments already extracted from the embedded
        page so we don't refetch them.
        """
        if expected_total <= len(already_fetched):
            return already_fetched

        all_comments: list[dict[str, Any]] = list(already_fetched)
        # Continue from where the embedded page ended.
        start_at = len(all_comments)
        # Use a reasonable page size; DC typically caps this around 1000 but we keep
        # it modest to avoid oversized responses for issues with thousands of comments.
        page_size = 100

        datasource = await self._get_fresh_datasource()
        # Hard stop to defend against servers reporting a wrong ``total``.
        safety_limit = max(expected_total, len(all_comments)) + page_size

        while len(all_comments) < expected_total and start_at < safety_limit:
            response = await datasource.get_issue_comments_v2(
                issueIdOrKey=issue_id_or_key,
                startAt=start_at,
                maxResults=page_size,
                expand="renderedBody",
            )
            if response.status != HttpStatusCode.OK.value:
                if raise_on_error:
                    raise JiraReadError(response.status, f"comment listing of issue {issue_id_or_key} returned HTTP {response.status}")
                self.logger.warning(
                    "⚠️ Comment pagination stopped for issue %s at startAt=%s: HTTP %s",
                    issue_id_or_key,
                    start_at,
                    response.status,
                )
                break

            payload = response.json() or {}
            batch = payload.get("comments", []) if isinstance(payload, dict) else []
            if raise_on_error and not (isinstance(batch, list) and all(isinstance(c, dict) for c in batch)):
                raise JiraReadError(response.status, f"comment listing of issue {issue_id_or_key} is not a list of comments")
            if not isinstance(batch, list) or not batch:
                break

            all_comments.extend(batch)
            advanced = len(batch)
            start_at += advanced
            # Stop if the server returned fewer than requested (last page).
            if advanced < page_size:
                break

        if len(all_comments) < expected_total:
            if raise_on_error:
                # Not the whole list: a restricted comment left out would be taken for gone.
                raise JiraReadError(HttpStatusCode.OK.value,
                                    f"comment listing of issue {issue_id_or_key} ended at {len(all_comments)} of {expected_total}")
            self.logger.warning(
                "⚠️ Fetched %s/%s comments for issue %s (server returned fewer rows than reported total)",
                len(all_comments),
                expected_total,
                issue_id_or_key,
            )
        return all_comments

    async def handle_webhook_notification(self, notification: dict) -> None:
        pass

    # ============================================================================
    # Public API Methods
    # ============================================================================

    async def get_signed_url(self, record: Record) -> str:
        """Create a signed URL for a specific record"""
        return ""

    async def test_connection_and_access(self) -> bool:
        """Test connection and access to Jira using DataSource"""
        try:
            if not self.data_source:
                await self.init()

            # Test by fetching user info (GET /rest/api/2/myself — DC)
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_current_user_v2()
            if response.status != HttpStatusCode.OK.value:
                raise ApiCallError(f"/myself returned {response.status}", status_code=response.status)
            return True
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
            # Clear attachments cache
            self._issue_attachments_cache.clear()

            self.logger.info("Jira connector cleanup completed")
        except Exception as e:
            self.logger.warning(f"Error during cleanup: {e}")

    async def stream_record(self, record: Record) -> StreamingResponse:
        """
        Stream record content (issue, comment, or attachment).
        """
        try:
            if not self.data_source:
                await self.init()

            if record.is_placeholder:
                raise not_downloadable(
                    f"Cannot stream placeholder record {record.external_record_id}: "
                    "it is a stub for an out-of-scope ancestor and has no content",
                    connector=self.display_name,
                )

            if record.record_type in (RecordType.TICKET, RecordType.COMMENT):
                # Stream BlocksContainer as JSON
                content_bytes = await self._process_issue_blockgroups_for_streaming(record)

                return StreamingResponse(
                    iter([content_bytes]),
                    media_type=MimeTypes.BLOCKS.value,
                    headers={
                        "Content-Disposition": f'inline; filename="{record.external_record_id}.json"'
                    }
                )

            elif record.record_type == RecordType.FILE:
                # Stream attachment content via secure URL (client base_url)
                attachment_id = record.external_record_id.replace("attachment_", "")
                filename = record.record_name if hasattr(record, 'record_name') else None
                if not filename:
                    raise HTTPException(
                        status_code=HttpStatusCode.BAD_REQUEST.value,
                        detail=f"Attachment {attachment_id} is missing filename for download",
                    )

                datasource = await self._get_fresh_datasource()
                response = await datasource.get_secure_attachment_v2(
                    id=attachment_id,
                    filename=filename,
                )

                if response.status != HttpStatusCode.OK.value:
                    error_body = response.text()
                    if response.status == HttpStatusCode.NOT_FOUND.value:
                        self.logger.warning(
                            f"Attachment {attachment_id} not found at source "
                            f"(record {record.external_record_id}) — likely deleted in Jira"
                        )
                    else:
                        self.logger.error(
                            "Failed to fetch Jira attachment content for stream_record: "
                            "attachment_id=%s record_id=%s filename=%s status=%s response=%s",
                            attachment_id,
                            record.id,
                            filename,
                            response.status,
                            error_body[:500],
                        )
                    raise map_source_status(response.status, connector=self.display_name)

                # Stream the attachment content
                async def generate_attachment() -> AsyncGenerator[bytes, None]:
                    content_bytes = response.bytes()
                    yield content_bytes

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

                return create_stream_record_response(
                    generate_attachment(),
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
            # Already a structured HTTP error (e.g. 404 from a deleted
            # attachment) — surface it unchanged so the router preserves
            # the upstream status instead of collapsing it into a 500.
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

            self.logger.info(f"Starting reindex for {len(record_results)} Jira records")

            # Ensure external clients are initialized
            if not self.data_source:
                raise Exception("DataSource not initialized. Call init() first.")

            # Resolve emails against the synced user directory once: an issue read rarely carries them,
            # and a level's user holders are named by key.
            synced_users = self._users_with_usernames({
                u.source_user_id: u
                for u in await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
                if u.source_user_id
            })

            # Check records at source for updates
            updated_records = []
            non_updated_records = []
            # Each project's issue security is read once per reindex, not once per issue.
            security_by_project: dict[str, IssueSecurityContext] = {}

            for record in record_results:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(
                        record, synced_users, security_by_project
                    )
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    self.logger.error(f"Error checking record {record.id} at source: {e}")
                    continue

            # Update DB only for records that changed at source
            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records)
                self.logger.info(f"Updated {len(updated_records)} records in DB that changed at source")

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
                        self.logger.info(f"Published reindex events for {len(reindexable_records)} records")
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
        self, record: Record, synced_users: Optional[dict[str, AppUser]] = None,
        security_by_project: Optional[dict[str, IssueSecurityContext]] = None,
    ) -> Optional[tuple[Record, list[Permission]]]:
        """Fetch record from source and return data for reindexing.

        Only a restricted comment is a record of its own; the others are Blocks within the issue's
        BlocksContainer. An issue's reindex leaves its comment records to the next sync.
        """
        try:
            if record.record_type == RecordType.COMMENT:
                return None  # re-indexed as stored: its issue's sync keeps it current
            if record.record_type == RecordType.TICKET:
                return await self._check_and_fetch_updated_issue(record, synced_users, security_by_project)
            elif record.record_type == RecordType.FILE:
                return await self._check_and_fetch_updated_attachment(record)
            else:
                self.logger.warning(f"Unsupported record type for reindex: {record.record_type}")
                return None

        except Exception as e:
            self.logger.error(f"Error checking record {record.id} at source: {e}")
            return None

    async def _check_and_fetch_updated_issue(
        self, record: Record, synced_users: Optional[dict[str, AppUser]] = None,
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
            response = await datasource.get_issue_v2(
                issueIdOrKey=issue_id,
                expand=[]
            )
            if response.status == HttpStatusCode.GONE.value or response.status == HttpStatusCode.BAD_REQUEST.value:
                self.logger.warning(f"Issue {issue_id} not found at source, may have been deleted")
                return None

            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"Failed to fetch issue {issue_id}: HTTP {response.status}")
                return None

            issue = response.json()
            fields = issue.get("fields", {})

            # Check if updated timestamp changed
            current_updated_at = self._parse_jira_timestamp(fields.get("updated")) if fields.get("updated") else 0

            # Compare with stored timestamp
            if hasattr(record, 'source_updated_at') and record.source_updated_at == current_updated_at:
                self.logger.debug(f"Issue {issue_id} has not changed at source")
                return None

            self.logger.info(f"Issue {issue_id} has changed at source (timestamp: {record.source_updated_at if hasattr(record, 'source_updated_at') else 'N/A'} -> {current_updated_at})")
            # Build user lookup from emailAddress if available (for _extract_issue_data).
            # Legacy DC issues expose only ``key``/``name`` on user references (no
            # ``accountId``); ``_fetch_users`` keys ``source_user_id`` by
            # ``accountId or key or name`` (~1326), so use the same fallback here.
            if synced_users is None:
                synced_users = self._users_with_usernames({
                    u.source_user_id: u
                    for u in await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
                    if u.source_user_id
                })
            # The directory is shared by every issue of the reindex; only this issue's own people are added.
            user_by_account_id = ChainMap({}, synced_users)
            for user_field in ["creator", "reporter", "assignee"]:
                # Jira returns JSON ``null`` for unassigned users; ``get(k, {})`` keeps
                # ``None`` when the key exists — normalize to an empty dict.
                user_obj = fields.get(user_field) or {}
                identifier = (
                    user_obj.get("accountId")
                    or user_obj.get("key")
                    or user_obj.get("name")
                )
                email = user_obj.get("emailAddress")
                if identifier and email:
                    user_by_account_id[identifier] = AppUser(
                        id="",
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        email=email,
                        full_name=user_obj.get("displayName") or email,
                        source_user_id=identifier
                    )

            issue_data = await self._extract_issue_data_with_parent(issue, user_by_account_id)
            parent_external_id = issue_data["parent_external_id"]

            # Get project info
            project = fields.get("project") or {}
            project_id = project.get("id", "")

            # A level set since the last sync arrives only with the issue, and the next sync skips
            # an issue whose timestamp this write already stored.
            project_ref = project.get("key") or project_id
            security = (security_by_project or {}).get(project_ref)
            if security is None:
                security = await self._attach_browse_holders(
                    await self._load_issue_security(project_ref, cached=False), project_ref, fresh=True,
                )
                if security_by_project is not None:
                    security_by_project[project_ref] = security
            if security is not None and security.enforce and security.knowledge == SchemeKnowledge.PRESENT and (
                await self._null_levels_jira_left_out([issue])
            ):
                self.logger.info(f"Issue {issue_id}: its security level could not be checked; leaving the stored record")
                return None
            if parent_external_id:
                # The parent's level may have changed since the last sync read it.
                self._parent_levels.pop(str(parent_external_id), None)
                if not await self._files_under_parent(
                    fields, str(parent_external_id), security, stored_parent=record.parent_external_record_id,
                    stored=True, is_subtask=issue_data["is_subtask"],
                ):
                    parent_external_id = None

            # Increment version
            version = record.version + 1 if hasattr(record, 'version') else 1

            # Create updated TicketRecord preserving record ID and existing relationships
            issue_record = TicketRecord(
                id=record.id,
                org_id=self.data_entities_processor.org_id,
                priority=issue_data["priority"],
                status=issue_data["status"],
                source_status=issue_data.get("source_status"),
                resolved_at=issue_data.get("resolved_at"),
                due_date=issue_data.get("due_date"),
                type=issue_data.get("issue_type"),
                creator_email=issue_data["creator_email"],
                creator_name=issue_data["creator_name"],
                reporter_email=issue_data["reporter_email"],
                reporter_name=issue_data["reporter_name"],
                assignee=issue_data["assignee_name"],
                assignee_email=issue_data["assignee_email"],
                **issue_data["ticket_people"],
                external_record_id=issue_id,
                external_revision_id=str(current_updated_at) if current_updated_at else None,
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
                created_at=issue_data["created_at"],
                updated_at=current_updated_at,
                preview_renderable=False,
                is_dependent_node=False,  # Tickets are not dependent
                parent_node_id=None,  # Tickets have no parent node
            )

            # _process_record deletes and rewrites every link edge from this list,
            # so a reindexed issue without it would lose its links and mentions.
            issue_record.related_external_records = self._related_records(issue)

            comment_field = fields.get("comment")
            comments = comment_field if isinstance(comment_field, list) else (
                (comment_field.get("comments") or []) if isinstance(comment_field, dict) else [])
            if self._enforces_issue_security and (
                any(isinstance(c, dict) and is_restricted_comment(c) for c in comments)
                or (isinstance(comment_field, dict) and isinstance(comment_field.get("total"), int)
                    and comment_field["total"] > len(comments))
                or await self._stored_comment_records(issue_id)
            ):
                # A reindex does not rebuild comment records (it has not read the role lists a sync reads). The issue
                # keeps its stored time, so the next sync reads it as changed and writes them: a comment given to
                # another role or group meanwhile does not keep its old audience.
                issue_record.source_updated_at = getattr(record, "source_updated_at", None) or 0

            permissions, skipped_holders, settled = apply_issue_access_settled(
                issue_record,
                fields,
                is_subtask=issue_data["is_subtask"],
                project_key=project.get("key") or str(issue.get("key") or "").rsplit("-", 1)[0],
                context=security,
                user_by_account_id=self._grant_directory(synced_users),  # not the copy widened with this issue's people
                app_roles_mapping=self._level_roles,
                reporter_email=issue_data["reporter_email"],
                assignee_email=issue_data["assignee_email"],
            )
            permissions = self._directory_grants(permissions, synced_users)
            self._hold_grants_while_holders_unread(issue_record, security, record, changed=True)  # a reindex reads only changed issues
            if (not settled or skipped_holders) and getattr(record, "access_rule", None) != AccessRule.RESTRICTED:
                # Stored open, and the issue is not known to be without a level now: closed, not left readable
                # by the project. (A stored leveled issue keeps its grants below; its level is not stored.)
                issue_record.access_rule = AccessRule.RESTRICTED
                issue_record.rewrite_permissions = True
                # The write stores the issue's new timestamp, so the sync would skip it: leave the retry marker
                # a failed sync leaves, and the next sync that reads the levels reads this issue again.
                await self._mark_levels_to_retry(str(project.get("key") or ""))
                return (issue_record, [])
            if not settled or skipped_holders:
                # The level could not be read in full (a null level always can), or a holder did not
                # resolve (application roles are read by the sync): writing would replace the stored
                # audience with a partial one. The stored record stays as it is for the next sync.
                self.logger.info(
                    f"Issue {issue_id}: its security level cannot be applied outside a sync; "
                    "leaving the stored record for the next sync"
                )
                return None

            if security is not None and security.enforce and security.browse_holders is None:
                # Written without its holders' grants: the stored timestamp stays, so a sync whose search returns the
                # issue reads it as changed and grants them; a project re-read (the `?` mark, when it was saved) too.
                issue_record.source_updated_at = getattr(record, "source_updated_at", None) or 0
            return (issue_record, permissions)

        except Exception as e:
            self.logger.error(f"Error fetching issue {record.external_record_id}: {e}")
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
                self.connector_id, issue_id
            )
            parent_node_id = parent_ticket_record.id if parent_ticket_record else None

            # Fetch issue to get attachment metadata
            datasource = await self._get_fresh_datasource()
            response = await datasource.get_issue_v2(
                issueIdOrKey=issue_id,
                expand=[]
            )
            if response.status == HttpStatusCode.GONE.value or response.status == HttpStatusCode.BAD_REQUEST.value:
                self.logger.warning(f"Parent issue {issue_id} not found at source")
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

            # Check if created timestamp changed (attachments don't have updated field)
            current_created = attachment_data.get("created")
            current_created_at = self._parse_jira_timestamp(current_created) if current_created else 0

            # Compare with stored timestamp
            if hasattr(record, 'source_updated_at') and record.source_updated_at == current_created_at:
                self.logger.debug(f"Attachment {attachment_id} has not changed at source")
                return None

            self.logger.info(f"🔄 Attachment {attachment_id} has changed at source")

            # Get attachment metadata
            filename = attachment_data.get("filename", "unknown")
            file_size = attachment_data.get("size", 0)
            mime_type = attachment_data.get("mimeType", MimeTypes.UNKNOWN.value)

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
            self.logger.error(f"Error fetching attachment {record.external_record_id}: {e}")
            return None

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
    ) -> BaseConnector:
        return cls(logger, data_entities_processor, data_store_provider, config_service, connector_id, scope, created_by)
