# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Jira issue security levels for the team connectors.

Issue security is not the project permission scheme. A project browse grant
does not show an issue that has a security level. Jira judges every issue by its
own level: it copies a parent's level onto its sub-tasks, so a sub-task's own
``security`` field carries it, but an epic's level does not reach the epic's
children, which keep their own. A record inherits the record it is filed under,
so the connector files a sub-task under its parent, and a story under its epic only
when everyone who can read the story can read the epic (``level_reads_alike``);
any other issue inherits its project.

Documented responses this code trusts (Cloud REST v3, same paths on Data
Center ``/rest/api/2`` where the server exposes them):

* ``GET /rest/api/3/project/{id}/issuesecuritylevelscheme`` — 200 body is a
  scheme with ``id``. Documented errors are 400, 401, 403 (project visible,
  caller is not an admin) and 404 (project missing or not visible). 404 is
  not "this project has no scheme". A 200 body without ``id`` is not a scheme
  either, and must not be treated as one.
* ``GET /rest/api/3/issuesecurityschemes/project`` — a page of
  ``{projectId, issueSecuritySchemeId}`` for classic projects that use a
  scheme (Administer Jira). A completed 200 page that does not contain the
  project is the positive "no scheme" result for a company-managed project.
  Team-managed projects (``style`` ``next-gen``) are outside this API, so
  their absence is not "no scheme".
* ``GET /rest/api/3/issuesecurityschemes/{id}/members`` — one page of holders
  per scheme, not per issue. Holder ``type`` values seen in the API are
  ``user``, ``group``, ``projectRole``, ``reporter``, ``assignee``, plus
  ``applicationRole``, ``projectLead``, and custom-field holders via
  ``expand=field``.
* Issue field ``security`` is JSON ``null`` when the issue has no level, or
  ``{id, name, ...}`` when it does. A missing key is not ``null``: the field
  was not returned. The scheme's default level is applied when an issue is
  created, not when this field is null, so a null field stays visible to
  everyone who can browse the project.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AccessRule, CollectionNames
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.models.entities import Record

# Same org scope the browse-scheme "anyone" holder already uses.
ANYONE_AUTHENTICATED_SCOPE = "anyone_authenticated"
ADDONS_PROJECT_ROLE = "atlassian-addons-project-access"

HOLDER_USER = "user"
HOLDER_GROUP = "group"
HOLDER_PROJECT_ROLE = "projectRole"
HOLDER_REPORTER = "reporter"
HOLDER_ASSIGNEE = "assignee"
HOLDER_PROJECT_LEAD = "projectLead"
HOLDER_APPLICATION_ROLE = "applicationRole"
HOLDER_ANYONE = "anyone"
HOLDER_USER_FIELD = "userCustomField"
HOLDER_GROUP_FIELD = "groupCustomField"
_FIELD_HOLDERS = (HOLDER_USER_FIELD, HOLDER_GROUP_FIELD)
# Browse holders that name people on each issue, so the grant goes on the issue, not the project.
BROWSE_ISSUE_HOLDER_TYPES: tuple[str, ...] = (HOLDER_REPORTER, HOLDER_ASSIGNEE, *_FIELD_HOLDERS)
# Holders that name the same people on every issue of a project. Reporter, assignee and
# the field holders name people on each issue, so two issues in one level can differ.
_SAME_ON_EVERY_ISSUE = frozenset({
    HOLDER_USER, HOLDER_GROUP, HOLDER_PROJECT_ROLE, HOLDER_PROJECT_LEAD,
    HOLDER_APPLICATION_ROLE, HOLDER_ANYONE,
})
# Someone Browse names may be in the level through members not known: the issue is written without them and read again.
LEVEL_MEMBERS_UNREAD = "levelMembers"
_ANY_READER = ("*", "*")  # stands for every reader, when a level holds ``anyone``
def level_group_external_id(project_id: str, level_id: str) -> str:
    """The external id of the record group that holds a level's holders (one per project and level)."""
    return f"level:{project_id}:{level_id}"


def picker_group_external_id(project_id: str, level_id: str, group_ids: set[str] | frozenset[str]) -> str:
    """The external id of the record group of a level's issues whose group pickers select ``group_ids``: the level's
    holders that name the same people on every issue, and those groups (one per project, level and set of groups)."""
    digest = hashlib.sha256(",".join(sorted(group_ids)).encode()).hexdigest()[:16]
    return f"{level_group_external_id(project_id, level_id)}:groups:{digest}"


class SchemeKnowledge(str, Enum):
    """Whether this project has an issue security scheme."""

    NONE = "none"
    PRESENT = "present"
    UNKNOWN = "unknown"


@dataclass
class IssueSecurityContext:
    knowledge: SchemeKnowledge
    scheme_id: str | None = None
    members_by_level: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    members_readable: bool = False
    custom_field_ids: list[str] = field(default_factory=list)
    scheme_forbidden: bool = False
    # Personal connectors do not enforce issue security.
    enforce: bool = True
    # Set only for a transient scheme read (429, 5xx, network). A 403 or a
    # team-managed project advances the issue cursor; those issues stay closed.
    defer_checkpoint: bool = False
    # The HTTP status of the scheme or members read that failed, so the warning can tell
    # a token without the scope (401) from an account without the permission (403).
    read_status: int | None = None
    # Jira said the token lacks a scope. Any other 401 is a token Jira no longer accepts.
    scope_refused: bool = False
    # Browse Projects holders that name people on each issue (reporter, assignee, user or group
    # field). None when the project's permission scheme could not be read.
    browse_holders: list[dict[str, Any]] | None = field(default_factory=list)
    # Level id -> its name, from the scheme read, to name the level's record group.
    level_names: dict[str, str] = field(default_factory=dict)
    # Level id -> the people its same-on-every-issue holders name (``level_readers``), None for a level whose members
    # were not read. None when not tracked: then a person is matched to the level by a user holder only.
    level_readers: dict[str, frozenset[tuple[str, str]] | None] | None = None
    # Group id -> the members a reindex read for its levels, None when the read failed (``_reindex_level_readers``).
    reindex_groups: dict[str, list[Any] | None] = field(default_factory=dict)
    # Project role or lead (``<key>_<role id>``, ``<key>_projectLead``) -> its members a reindex read, None when not read.
    reindex_roles: dict[str, list[Any] | None] = field(default_factory=dict)
    # Group id -> its members, None for a group not read: how a person is in the group a group picker on an issue selects
    # (``_reads_alone``). The sync's groups, or a reindex's ``reindex_groups``; None when not tracked. With ``groups_complete``
    # every group of the site was listed, so a group this map does not hold has no member (it was deleted).
    group_members: dict[str, list[Any] | None] | None = None
    groups_complete: bool = False
    # Whether a group picker entry may name its group by name, as on Data Center, whose groups are keyed by name. Jira Cloud
    # sets False: there ``groupId`` "uniquely identifies the group" (GroupName) and a name may be another group's id.
    group_names_are_ids: bool = True
    # Data Center lists no level's members, so each leveled issue is granted to the users Jira lists as able to browse
    # it (``GET /user/permission/search``), read per issue.
    viewers: bool = False
    # The emails more than one account of the directory the issues resolve against holds (``shared_emails``), set once per
    # directory by the connector. None: ``_reads_alone`` reads them from the directory it is given.
    shared_emails: frozenset[str] | None = None
    # Not read because the install has no licence key: the stored levels and their digests stay as they are.
    unlicensed: bool = False

    def browse_fingerprint(self) -> str:
        """"?" when the holders are unknown, "" when there are none, else a digest of them."""
        if self.browse_holders is None:
            return "?"
        return hashlib.sha256(",".join(sorted(
            f"{h.get('type')}:{h.get('parameter') or h.get('value') or (h['field'].get('id') if isinstance(h.get('field'), dict) else '')}"
            for h in self.browse_holders
        )).encode()).hexdigest()[:16] if self.browse_holders else ""

    def level_fingerprints(
        self, app_roles_mapping: dict[str, list[dict[str, Any]]] | None = None, *, split: bool = False,
    ) -> dict[str, str]:
        """Level id -> a digest of its holders, so a change names the levels it touched.

        An application-role holder is granted as that role's groups, so the groups are part
        of its digest: a group leaving the role re-reads the level's issues. ``split`` gives
        ``"<same on every issue>.<per issue>"``, so a change can tell a level whose record
        group alone changed (see ``level_group_grants``) from one whose issues did.
        """
        def digest(holders: list[dict[str, Any]]) -> str:
            return hashlib.sha256(",".join(sorted(
                _holder_fingerprint(holder, app_roles_mapping) for holder in holders
            )).encode()).hexdigest()[:16]

        out: dict[str, str] = {}
        for level_id, listed in self.members_by_level.items():
            holders = [h for h in listed if isinstance(h, dict)]
            if not split:
                out[level_id] = digest(holders)
                continue
            static = [h for h in holders if h.get("type") in _SAME_ON_EVERY_ISSUE]
            dynamic = digest([h for h in holders if h not in static])
            if self.level_readers is not None and self.browse_holders:
                # An OPEN issue grants a member Browse names on it (``_reads_alone``): one leaving the level re-reads it.
                readers = self.level_readers.get(level_id)
                if self.shared_emails:
                    # A grant to an email two accounts hold is withheld: accounts that stop or start sharing one re-read it.
                    dynamic += ":e" + hashlib.sha256(",".join(sorted(self.shared_emails)).encode()).hexdigest()[:16]
                dynamic += ":" + ("?" if readers is None else hashlib.sha256(
                    ",".join(sorted(f"{k}={v}" for k, v in readers)).encode()).hexdigest()[:16])
            out[level_id] = f"{digest(static)}.{dynamic}"
        return out

    def fingerprint(self, app_roles_mapping: dict[str, list[dict[str, Any]]] | None = None) -> str:
        if self.knowledge == SchemeKnowledge.NONE:
            return "none"
        if self.knowledge != SchemeKnowledge.PRESENT:
            return "unknown"
        levels = self.level_fingerprints(app_roles_mapping)
        return "|".join([self.scheme_id or "", "1" if self.members_readable else "0",
                         *(f"{lid}={levels[lid]}" for lid in sorted(levels))])


def _holder_fingerprint(
    holder: dict[str, Any], app_roles_mapping: dict[str, list[dict[str, Any]]] | None = None,
) -> str:
    """Include the user. value alone misses an account change."""
    user = holder.get("user") if isinstance(holder.get("user"), dict) else {}
    account = user.get("accountId") or user.get("key") or user.get("name") or ""
    email = str(user.get("emailAddress") or "").lower()
    role_key = holder.get("parameter") or holder.get("value")
    # A deactivated user is not granted, so deactivation must change the digest too.
    active = "inactive" if user.get("active") is False else ""
    digest = f"{holder.get('type')}:{role_key}:{account}:{email}:{active}"
    if holder.get("type") == HOLDER_APPLICATION_ROLE:
        groups = application_role_groups(role_key, app_roles_mapping)
        digest += ":" + "+".join(sorted(str(_group_ref(g)) for g in groups))
    return digest


def application_role_groups(
    role_key: str | None, app_roles_mapping: dict[str, list[dict[str, Any]]] | None,
) -> list[dict[str, Any]]:
    """The groups an application-role holder stands for.

    A bare holder (no role key) is "Any logged in user": an account with access to any
    Jira product, which is the union of every role's groups, not the whole org.
    """
    mapping = app_roles_mapping or {}
    if role_key:
        groups = mapping.get(role_key) or []
    else:
        groups = [g for role_groups in mapping.values() for g in role_groups or []]
    return [g for g in groups if isinstance(g, dict) and _group_ref(g)]


def _group_ref(group_info: dict[str, Any]) -> str | None:
    return group_info.get("groupId") or group_info.get("name")


def http_status_is_transient(status: int | None) -> bool:
    """429, 5xx, and a failed request (status 0). A 401, 403, or 404 is not retried."""
    if status is None:
        return False
    return status == 0 or status == 429 or status >= 500


def resolve_scheme_knowledge(
    direct: tuple[SchemeKnowledge, str | None],
    mapped: tuple[SchemeKnowledge, str | None],
) -> tuple[SchemeKnowledge, str | None]:
    """Prefer a scheme id from the project call. Use the mapping only to prove there is none."""
    if direct[0] == SchemeKnowledge.PRESENT:
        return direct
    if direct[0] == SchemeKnowledge.NONE:
        return SchemeKnowledge.NONE, None
    if mapped[0] == SchemeKnowledge.PRESENT:
        return mapped
    if mapped[0] == SchemeKnowledge.NONE:
        return SchemeKnowledge.NONE, None
    return SchemeKnowledge.UNKNOWN, None


async def collect_paged_values(
    fetch_page: Callable[[int], Awaitable[tuple[int, dict[str, Any] | None]]],
) -> tuple[int, list[dict[str, Any]] | None]:
    """``fetch_page(start_at)`` returns ``(status, body)`` for one page of ``values``."""
    start = 0
    values: list[dict[str, Any]] = []
    while True:
        status, body = await fetch_page(start)
        if status != 200 or not isinstance(body, dict):
            return status, None
        page = body.get("values") or []
        if not isinstance(page, list):
            return status, None
        values.extend(item for item in page if isinstance(item, dict))
        if not page or body.get("isLast") is True:
            return 200, values
        if "isLast" not in body:
            # A server that pages with ``total`` only: complete when the total is reached, else keep reading
            # (an empty page ends it), never taken as complete after the first page.
            total = body.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and len(values) >= total:
                return 200, values
        step = body.get("maxResults") or len(page) or 50
        try:
            start += int(step)
        except (TypeError, ValueError):
            return status, None
        if start > 100_000:
            return status, None


def refuses_a_scope(body: object) -> bool:
    """Whether a Jira 401 body says the token lacks a scope ("Unauthorized; scope does not match")."""
    return isinstance(body, dict) and "scope does not match" in str(body.get("message") or "").lower()


def scheme_has_no_levels(body: object) -> bool:
    """A scheme body that lists no level. No issue can carry one, so its members need not
    be read. The "Simplified" schemes of team-managed projects are like this."""
    return isinstance(body, dict) and isinstance(body.get("levels"), list) and not body["levels"]


UNREADABLE_SCOPE = "scope"
UNREADABLE_AUTH = "auth"
UNREADABLE_PERMISSION = "permission"
UNREADABLE_ROLES = "roles"
UNREADABLE_NOT_LISTED = "not_listed"
UNREADABLE_MEMBERS_UNREAD = "members_unread"
UNREADABLE_UNCLEAR_404 = "unclear_404"
UNREADABLE_VIEWERS_PERMISSION = "viewers_permission"
UNREADABLE_VIEWERS_VERSION = "viewers_version"
UNREADABLE_TRANSIENT = "transient"
UNREADABLE_OTHER = "other"

UNREADABLE_REASONS = {
    UNREADABLE_SCOPE: (
        "Jira refused the connector's authorisation (HTTP 401). Add read:issue-security-level:jira "
        "and read:issue-security-scheme:jira to the Atlassian app, then reconnect the connector"
    ),
    UNREADABLE_AUTH: "Jira refused the connector's authorisation (HTTP 401). Reconnect the connector",
    UNREADABLE_PERMISSION: "the sync account lacks the Administer Jira permission (HTTP 403)",
    UNREADABLE_ROLES: "a level names an application role whose members could not be read this sync",
    UNREADABLE_NOT_LISTED: (
        "Jira does not list who holds each issue security level (HTTP 404, 405 or 501), "
        "so an issue that has a level cannot be shown to anyone"
    ),
    UNREADABLE_MEMBERS_UNREAD: (
        "Jira does not list who holds each issue security level (Jira Data Center documents no route for it, "
        "and the one read answered with an error)"
    ),
    UNREADABLE_VIEWERS_PERMISSION: (
        "Jira refused to list who may browse each issue (HTTP 403): the connector's account needs the Administer "
        "Projects permission on the project, or Jira administrator rights"
    ),
    UNREADABLE_VIEWERS_VERSION: (
        "the Jira Data Center version is not one the connector supports, so who may browse each issue is not read"
    ),
    UNREADABLE_TRANSIENT: "Jira did not answer this sync (rate limit, server or network error)",
    UNREADABLE_UNCLEAR_404: (
        "Jira answered the scheme read with a not-found that does not say the project has no scheme "
        "(HTTP 404; a proxy or a missing route can answer so)"
    ),
    UNREADABLE_OTHER: "the read failed",
}

# Reasons after which issues keep the grants they were stored with, until a sync reads the
# levels; after any other reason an issue that carries a level is closed to everyone.
UNREADABLE_KEEPS_STORED_ACCESS = frozenset({
    UNREADABLE_ROLES, UNREADABLE_TRANSIENT, UNREADABLE_UNCLEAR_404, UNREADABLE_MEMBERS_UNREAD,
})


def unreadable_reason(context: IssueSecurityContext) -> str | None:
    """Why a project's issue security levels cannot be applied, or None when they can (or
    the project has no scheme). One of the ``UNREADABLE_*`` keys."""
    if context.knowledge == SchemeKnowledge.NONE:
        return None
    if context.knowledge == SchemeKnowledge.PRESENT and context.members_readable:
        return None
    if (
        context.knowledge == SchemeKnowledge.PRESENT and context.defer_checkpoint
        and context.read_status in (401, 403, 404, 405, 501)
    ):
        # Only a read whose failures are all kept (Data Center's undocumented members route) gets here.
        return UNREADABLE_MEMBERS_UNREAD
    if context.read_status == 401:
        return UNREADABLE_SCOPE if context.scope_refused else UNREADABLE_AUTH
    if context.read_status == 403 or context.scheme_forbidden:
        return UNREADABLE_PERMISSION
    if context.knowledge == SchemeKnowledge.PRESENT and context.read_status is None and context.members_by_level:
        return UNREADABLE_ROLES
    if context.defer_checkpoint and context.knowledge == SchemeKnowledge.UNKNOWN and context.read_status == 404:
        return UNREADABLE_UNCLEAR_404
    if context.defer_checkpoint:
        return UNREADABLE_TRANSIENT
    if context.knowledge == SchemeKnowledge.PRESENT and context.read_status in (404, 405, 501):
        return UNREADABLE_NOT_LISTED
    return UNREADABLE_OTHER


def _says_no_scheme(message: object) -> bool:
    """A not-found message that names the issue security scheme or level: a proxy's "Not Found" or a
    missing project's message does not establish that the project has no scheme."""
    text = message.lower() if isinstance(message, str) else ""
    return "security" in text and ("scheme" in text or "level" in text)


def classify_scheme_response(
    status: int,
    body: object,
    *,
    project_style: str | None = None,
    project_is_visible: bool = False,
) -> tuple[SchemeKnowledge, str | None]:
    """A 200 body with an ``id`` is a scheme. A bare 404 or a 403 is unknown.

    ``project_is_visible``: the caller lists this project, so a 404 whose JSON body carries
    error messages is the server answering "no scheme" (Data Center documents 404 only for a
    project that is missing or hidden). A 404 with no such body may be a route the server lacks.

    Jira answers "this project has no issue security scheme" with 404 and
    ``Security level for project {id} does not exist``. A 403, or a 404 that
    does not say that, still means the scheme could not be read. Next-gen
    projects are not decided by this endpoint.
    """
    if status == 200 and isinstance(body, dict):
        scheme_id = body.get("id")
        if scheme_id not in (None, ""):
            return SchemeKnowledge.PRESENT, str(scheme_id)
    if (
        status == 404
        and (project_style or "").lower() != "next-gen"
        and isinstance(body, dict)
    ):
        messages = body.get("errorMessages") or []
        if project_is_visible and any(_says_no_scheme(message) for message in messages):
            return SchemeKnowledge.NONE, None
        if any(
            isinstance(message, str)
            and "security level for project" in message.lower()
            and "does not exist" in message.lower()
            for message in messages
        ):
            return SchemeKnowledge.NONE, None
    return SchemeKnowledge.UNKNOWN, None


def classify_project_mapping(
    project_id: str,
    values: list[dict[str, Any]] | None,
    *,
    complete: bool,
    http_status: int,
    project_style: str | None,
) -> tuple[SchemeKnowledge, str | None]:
    """Positive "no scheme" is a completed 200 mapping that omits a classic project,
    or names it without an ``issueSecuritySchemeId``.

    ``next-gen`` projects are not in this API, so a page that omits them does
    not say they have no ticket-level security.
    """
    if http_status != 200 or not complete or values is None:
        return SchemeKnowledge.UNKNOWN, None
    wanted = str(project_id)
    for row in values:
        if not isinstance(row, dict):
            continue
        if str(row.get("projectId")) != wanted:
            continue
        scheme_id = row.get("issueSecuritySchemeId")
        if scheme_id in (None, ""):
            # A completed row that names the project and carries no scheme id is
            # "no scheme". Next-gen projects are not covered by this API.
            if (project_style or "").lower() == "next-gen":
                return SchemeKnowledge.UNKNOWN, None
            return SchemeKnowledge.NONE, None
        return SchemeKnowledge.PRESENT, str(scheme_id)
    if (project_style or "").lower() == "next-gen":
        return SchemeKnowledge.UNKNOWN, None
    return SchemeKnowledge.NONE, None


def index_members(values: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_level: dict[str, list[dict[str, Any]]] = {}
    for row in values:
        if not isinstance(row, dict):
            continue
        level_id = row.get("issueSecurityLevelId")
        holder = row.get("holder")
        if level_id is None or not isinstance(holder, dict) or not holder.get("type"):
            continue
        by_level.setdefault(str(level_id), []).append(holder)
    return by_level


def custom_field_ids_from_members(
    members_by_level: dict[str, list[dict[str, Any]]], kinds: tuple[str, ...] = _FIELD_HOLDERS,
) -> list[str]:
    """The custom fields the holders of ``kinds`` (user and group fields by default) read."""
    found: set[str] = set()
    for holders in members_by_level.values():
        for holder in holders:
            if holder.get("type") not in kinds:
                continue
            raw = holder.get("parameter") or holder.get("value")
            field_obj = holder.get("field")
            if not raw and isinstance(field_obj, dict):
                raw = field_obj.get("id") or field_obj.get("key")
            if raw:
                found.add(_normalize_field_key(str(raw)))
    return sorted(found)


def read_security_level(fields: dict[str, Any] | None) -> tuple[bool, str | None]:
    """Return ``(field_present, level_id)``. A missing key is not a null level."""
    if not isinstance(fields, dict) or "security" not in fields:
        return False, None
    security = fields.get("security")
    if security is None:
        return True, None
    if isinstance(security, dict):
        level_id = security.get("id")
        if level_id not in (None, ""):
            return True, str(level_id)
    return True, None


def level_reads_alike(context: IssueSecurityContext, level_id: str) -> bool:
    """Whether two issues of one project in this level are read by the same people.

    True only when the level's members were read in full and none of them depends on
    the issue. False for a level with no members listed.
    """
    if not context.enforce or not context.members_readable:
        return False
    holders = context.members_by_level.get(level_id)
    return bool(holders) and all(holder.get("type") in _SAME_ON_EVERY_ISSUE for holder in holders)


def _normalize_field_key(raw: str) -> str:
    text = raw.strip()
    if text.startswith("customfield_") or not text.isdigit():
        return text
    return f"customfield_{text}"


def _email_of(user_by_id: dict[str, Any], identifier: str | None) -> str | None:
    if not identifier or identifier not in user_by_id:
        return None
    user = user_by_id[identifier]
    email = getattr(user, "email", None)
    if isinstance(email, str) and email.strip():
        return email
    return None


def _holder_user_email(holder: dict[str, Any], user_by_id: dict[str, Any]) -> tuple[str | None, bool, str | None]:
    """Return ``(email, skip_because_inactive, account)``: grant ``email``, or, when it is None, grant by ``account``.

    A person the payload names by account resolves only through the synced directory (``user_by_id``), never by the
    email the payload carries: an account outside it reads nothing in Jira (no product access, deactivated), and its
    email may be another, synced account's too. A synced account the directory holds no email for is granted by its
    account, so the grant reaches that linked user; an email would reach whoever else holds it, or a new external
    person. An email with no account names someone only when exactly one synced account holds it. Cloud's
    ``accountId`` "uniquely identifies the user across all Atlassian products" and its ``emailAddress`` "may be
    returned as null" (User, https://developer.atlassian.com/cloud/jira/platform/swagger-v3.v3.json); Data Center's
    ``key`` "will never change" (https://developer.atlassian.com/server/jira/platform/renamable-users-in-jira-6-0/)."""
    user = holder.get("user") if isinstance(holder.get("user"), dict) else {}
    if user.get("active") is False:
        return None, True, None
    account = user.get("accountId") or user.get("key") or user.get("name") or holder.get("parameter")
    raw = user.get("emailAddress")
    raw = raw if isinstance(raw, str) and raw.strip() else None
    if account:
        synced = user_by_id.get(str(account))
        if synced is not None:
            email = _email_of(user_by_id, str(account))
            # Its own source id: a Data Center username alias names the account by key there.
            return email, False, None if email else str(getattr(synced, "source_user_id", None) or account)
        # Outside the directory, like a deactivated account: no access, so the level's other holders are still written.
        # Named without an email, it may be an account a user read cut short left out, so it stays unread and is retried.
        return None, raw is not None, None
    if raw is None:
        return None, False, None
    holders = {id(u) for u in user_by_id.values() if (getattr(u, "email", None) or "").lower() == raw.strip().lower()}
    return (raw if len(holders) == 1 else None), False, None


def _permissions_for_holder(
    holder: dict[str, Any],
    *,
    project_key: str,
    fields: dict[str, Any],
    user_by_id: dict[str, Any],
    app_roles_mapping: dict[str, list[dict[str, Any]]] | None,
    reporter_email: str | None,
    assignee_email: str | None,
    seen: set[str],
    reporter_account: str | None = None,
    assignee_account: str | None = None,
    names_are_ids: bool = True,
) -> tuple[list[Permission], bool, str | None]:
    """Return ``(grants, field_unreadable, skipped_type)``.

    ``field_unreadable`` means a custom-field holder is on the level and that
    field is not in the issue payload. The issue must not fall open.
    """
    holder_type = holder.get("type")
    parameter = holder.get("parameter")
    value = holder.get("value")
    grants: list[Permission] = []

    def add_user(email: str | None, account: str | None = None) -> None:
        if not email and not account:
            return
        # By account: two accounts sharing an address (Data Center allows it) each keep their grant, and an account the directory
        # holds no address for still gets one. An address-only grant to an address a grant also names by account is dropped
        # (``_prefer_named``).
        key = f"user:{account or email.lower()}"
        if key in seen:
            return
        seen.add(key)
        # The account id lets the processor tell a re-used address's new holder from the deleted account, and resolves an
        # account without an address.
        grants.append(Permission(entity_type=EntityType.USER, email=email or None, external_id=account, type=PermissionType.READ))

    def add_group(external_id: str | None) -> None:
        if not external_id:
            return
        key = f"group:{external_id}"
        if key in seen:
            return
        seen.add(key)
        grants.append(Permission(
            entity_type=EntityType.GROUP, external_id=str(external_id), type=PermissionType.READ,
        ))

    def add_role(external_id: str) -> None:
        key = f"role:{external_id}"
        if key in seen:
            return
        seen.add(key)
        grants.append(Permission(
            entity_type=EntityType.ROLE, external_id=external_id, type=PermissionType.READ,
        ))

    if holder_type == HOLDER_GROUP:
        add_group(value or parameter)
        return grants, False, None

    if holder_type == HOLDER_USER:
        email, inactive, account = _holder_user_email(holder, user_by_id)
        if inactive:
            return grants, False, None
        # The account is named only beside an address the directory resolved: outside it, a person gets no grant at all.
        add_user(email, account or (_account_of(holder.get("user")) or parameter if email else None))
        # A person who resolves to no e-mail is unread, not outside the level.
        return grants, False, None if email or account else HOLDER_USER

    if holder_type == HOLDER_PROJECT_ROLE:
        role = holder.get("projectRole") if isinstance(holder.get("projectRole"), dict) else {}
        if role.get("name") == ADDONS_PROJECT_ROLE:
            return grants, False, None
        role_id = parameter or role.get("id")
        if role_id not in (None, ""):
            add_role(f"{project_key}_{role_id}")
        return grants, False, None

    if holder_type == HOLDER_REPORTER:
        if not _deactivated(fields.get("reporter")):
            add_user(reporter_email, reporter_account or (_account_of(fields.get("reporter")) if reporter_email else None))
        return grants, False, None

    if holder_type == HOLDER_ASSIGNEE:
        if not _deactivated(fields.get("assignee")):
            add_user(assignee_email, assignee_account or (_account_of(fields.get("assignee")) if assignee_email else None))
        return grants, False, None

    if holder_type == HOLDER_PROJECT_LEAD:
        add_role(f"{project_key}_projectLead")
        return grants, False, None

    if holder_type == HOLDER_APPLICATION_ROLE:
        # A security level must not become an org-wide grant. Resolve the role
        # to its groups, or skip it when those groups cannot be read.
        groups = application_role_groups(parameter or value, app_roles_mapping)
        if not groups:
            return grants, False, HOLDER_APPLICATION_ROLE
        for group_info in groups:
            add_group(_group_ref(group_info))
        return grants, False, None

    if holder_type == HOLDER_ANYONE:
        key = f"org:{ANYONE_AUTHENTICATED_SCOPE}"
        if key not in seen:
            seen.add(key)
            grants.append(Permission(
                entity_type=EntityType.ORG,
                external_id=ANYONE_AUTHENTICATED_SCOPE,
                type=PermissionType.READ,
            ))
        return grants, False, None

    if holder_type in _FIELD_HOLDERS:
        present, value_at_field = _holder_field_value(holder, fields)
        if not present:
            return grants, True, holder_type
        unresolved = False
        for entry in _field_entries(value_at_field):
            if holder_type == HOLDER_GROUP_FIELD:
                group_id = _entry_group_id(entry, names_are_ids=names_are_ids)
                add_group(group_id)
                unresolved = unresolved or not group_id  # a group not named by id grants nobody: unread, not granted
            else:
                email, inactive, account = _holder_user_email({"user": entry, "parameter": entry.get("accountId")}, user_by_id)
                if not inactive:
                    add_user(email, account or (_account_of(entry) if email else None))
                    unresolved = unresolved or not (email or account)
        return grants, False, holder_type if unresolved else None

    return grants, False, str(holder_type) if holder_type else "unknown"


def _holder_field_value(holder: dict[str, Any], fields: dict[str, Any]) -> tuple[bool, object]:
    """``(present, value)`` of the issue field a user or group field holder reads; not present when the holder names
    no field or the payload does not carry it."""
    raw = holder.get("parameter") or holder.get("value")
    field_obj = holder.get("field")
    if not raw and isinstance(field_obj, dict):
        raw = field_obj.get("id") or field_obj.get("key")
    if not raw:
        return False, None
    key = next((k for k in (_normalize_field_key(str(raw)), str(raw)) if k in fields), None)
    return (key is not None), (fields.get(key) if key is not None else None)


def _entry_group_id(entry: dict[str, Any], *, names_are_ids: bool) -> str | None:
    """The id of the group a group picker entry names: its ``groupId``, or, where names are ids, its name."""
    group_id = entry.get("groupId")
    if isinstance(group_id, str) and group_id:
        return group_id
    if not names_are_ids:
        return None
    fallback = entry.get("name") or entry.get("value")
    return str(fallback) if fallback else None


def field_group_entries(holders: list[dict[str, Any]], fields: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries this issue's group pickers hold for a level's ``groupCustomField`` holders, as the payload gives them."""
    return [entry for holder in holders if isinstance(holder, dict) and holder.get("type") == HOLDER_GROUP_FIELD
            for entry in _field_entries(_holder_field_value(holder, fields)[1])]


def field_group_ids(
    holders: list[dict[str, Any]], fields: dict[str, Any], *, names_are_ids: bool = False,
) -> tuple[set[str], bool]:
    """The ids of the groups this issue's group pickers select for a level's ``groupCustomField`` holders ("Grant for a
    user in the group selected in the specified custom field", api-group-permission-schemes), and whether one is not
    known: its field not returned, or an entry without ``groupId``, which "uniquely identifies the group" (GroupName,
    https://developer.atlassian.com/cloud/jira/platform/swagger-v3.v3.json). The value's shape on an issue is not in the
    spec; a group's name may be another group's id, so a name alone is never matched."""
    ids: set[str] = set()
    unknown = False
    for holder in holders:
        if not isinstance(holder, dict) or holder.get("type") != HOLDER_GROUP_FIELD:
            continue
        present, value = _holder_field_value(holder, fields)
        unknown = unknown or not present
        for entry in _field_entries(value):
            group_id = _entry_group_id(entry, names_are_ids=names_are_ids)
            if group_id:
                ids.add(group_id)
            else:
                unknown = True
    return ids, unknown


def group_members_digest(members: list[Any] | None) -> str:
    """A digest of who is in a group (``user_grant_key`` of each member), "?" when its members were not read."""
    if members is None:
        return "?"
    keys = {user_grant_key(getattr(u, "email", None), getattr(u, "source_user_id", None)) for u in members}
    return hashlib.sha256(",".join(sorted(f"{k}={v}" for k, v in keys)).encode()).hexdigest()[:16]


def _account_of(person: object) -> str | None:
    """The id a Jira user object names its account by, the id the connectors list users with: Cloud's carry accountId
    ("`id` (for account ID) used instead of `name` for user fields, such as `reporter` and `assignee`",
    https://developer.atlassian.com/cloud/jira/platform/deprecation-notice-user-privacy-api-migration-guide/); Data
    Center's carry the user key (UserJsonBean ``key``, https://docs.atlassian.com/software/jira/docs/api/REST/8.20.0/),
    and a legacy user only its ``name``, which the Data Center user sync then lists it by."""
    if not isinstance(person, dict):
        return None
    account = person.get("accountId") or person.get("key") or person.get("name")
    return str(account) if account else None


def _prefer_named(grants: list[Permission]) -> list[Permission]:
    """Without the address-only user grants of an address another grant names by account: one grant per person."""
    named = {p.email.lower() for p in grants if p.entity_type == EntityType.USER and p.email and p.external_id}
    return [p for p in grants
            if not (p.entity_type == EntityType.USER and p.email and not p.external_id and p.email.lower() in named)]


def _field_entries(value: object) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _deactivated(user: object) -> bool:
    """A deactivated account cannot sign in to Jira, so it reads nothing there."""
    return isinstance(user, dict) and user.get("active") is False


def browse_issue_holders(permission_grants: object) -> list[dict[str, Any]]:
    """The per-issue Browse holders of a permission scheme's grants; a malformed grant or holder is skipped."""
    found: list[dict[str, Any]] = []
    for grant in permission_grants if isinstance(permission_grants, list) else []:
        if not isinstance(grant, dict) or grant.get("permission") != "BROWSE_PROJECTS":
            continue
        holder = grant.get("holder")
        if isinstance(holder, dict) and holder.get("type") in BROWSE_ISSUE_HOLDER_TYPES:
            found.append(holder)
    return found


def browse_holder_grants(
    holders: list[dict[str, Any]], *, project_key: str, fields: dict[str, Any], user_by_id: dict[str, Any],
    reporter_email: str | None, assignee_email: str | None,
    reporter_account: str | None = None, assignee_account: str | None = None, names_are_ids: bool = True,
) -> list[Permission]:
    """The people a project's Browse holders name on this issue. A holder whose field is not
    in the payload grants nobody; it does not stop the others."""
    grants: list[Permission] = []
    seen: set[str] = set()
    for holder in holders:
        portion, _unreadable, _skipped = _permissions_for_holder(
            holder, project_key=project_key, fields=fields, user_by_id=user_by_id, app_roles_mapping=None,
            reporter_email=reporter_email, assignee_email=assignee_email, seen=seen,
            reporter_account=reporter_account, assignee_account=assignee_account, names_are_ids=names_are_ids,
        )
        grants.extend(portion)
    return _prefer_named(grants)


def level_grants(
    holders: list[dict[str, Any]],
    *,
    project_key: str,
    fields: dict[str, Any],
    user_by_id: dict[str, Any],
    app_roles_mapping: dict[str, list[dict[str, Any]]] | None,
    reporter_email: str | None,
    assignee_email: str | None,
    reporter_account: str | None = None,
    assignee_account: str | None = None,
    names_are_ids: bool = True,
) -> tuple[list[Permission], bool, list[str]]:
    grants: list[Permission] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        portion, unreadable, skipped_type = _permissions_for_holder(
            holder,
            project_key=project_key,
            fields=fields,
            user_by_id=user_by_id,
            app_roles_mapping=app_roles_mapping,
            reporter_email=reporter_email,
            assignee_email=assignee_email,
            seen=seen,
            reporter_account=reporter_account,
            assignee_account=assignee_account,
            names_are_ids=names_are_ids,
        )
        if unreadable:
            return [], True, skipped
        grants.extend(portion)
        if skipped_type and skipped_type not in skipped:
            skipped.append(skipped_type)
    return _prefer_named(grants), False, skipped


def user_grant_key(email: str | None, account: str | None) -> tuple[str, str]:
    """The key of the grant a person gets: by email, or by account when the directory holds no email for them."""
    return _grant_key(Permission(entity_type=EntityType.USER, email=email or None,
                                 external_id=None if email else account, type=PermissionType.READ))


def shared_emails(users: dict[str, Any]) -> frozenset[str]:
    """The emails more than one account of ``users`` holds (an account listed under two keys counts once)."""
    held_by: dict[str, set[int]] = {}
    for u in users.values():
        if email := (getattr(u, "email", None) or "").lower():
            held_by.setdefault(email, set()).add(id(u))
    return frozenset(e for e, accounts in held_by.items() if len(accounts) > 1)


def level_readers(
    grants: list[Permission], group_members: dict[str, Any], role_members: dict[str, Any],
) -> frozenset[tuple[str, str]] | None:
    """The people a level's record group grants (``level_group_grants``), with each group and role expanded to the
    members the sync read. None when a group or role among them was not read: no one is matched through it. A level that
    holds ``anyone`` names every reader, whatever its other members are."""
    if any(grant.entity_type == EntityType.ORG for grant in grants):
        return frozenset({_ANY_READER})
    keys: set[tuple[str, str]] = set()
    for grant in grants:
        if grant.entity_type == EntityType.USER:
            keys.add(_grant_key(grant))
        else:
            members = (group_members if grant.entity_type == EntityType.GROUP else role_members).get(str(grant.external_id))
            if not isinstance(members, list):
                return None
            keys.update(user_grant_key(getattr(u, "email", None), getattr(u, "source_user_id", None)) for u in members)
    return frozenset(keys)


def level_group_grants(
    holders: list[dict[str, Any]],
    *,
    project_key: str,
    user_by_id: dict[str, Any],
    app_roles_mapping: dict[str, list[dict[str, Any]]] | None,
) -> tuple[list[Permission], list[str]]:
    """The grants a level's record group holds once: its holders that name the same people on
    every issue. Returns ``(grants, skipped holder types)``."""
    grants, _, skipped = level_grants(
        [h for h in holders if isinstance(h, dict) and h.get("type") in _SAME_ON_EVERY_ISSUE],
        project_key=project_key, fields={}, user_by_id=user_by_id, app_roles_mapping=app_roles_mapping,
        reporter_email=None, assignee_email=None,
    )
    return grants, skipped


def apply_issue_access_settled(
    record: Record,
    fields: dict[str, Any] | None,
    *,
    is_subtask: bool,
    project_key: str,
    context: IssueSecurityContext,
    user_by_account_id: dict[str, Any] | None = None,
    app_roles_mapping: dict[str, list[dict[str, Any]]] | None = None,
    reporter_email: str | None = None,
    assignee_email: str | None = None,
    project_id: str | None = None,
    unchanged_stored_rule: AccessRule | None = None,
) -> tuple[list[Permission], list[str], bool]:
    """Set the issue's access rule and return the grants to write, the holder types
    skipped, and whether the result is settled. Settled means the level (or its
    absence) was read in full; a closed issue whose level could not be read is not,
    though both write no grants.

    An issue inherits the record it is filed under. A sub-task is filed under its parent
    issue, whose level Jira copies onto it; a story under its epic only when everyone who
    reads the story reads the epic; any other issue under its project. A parent in another
    project is handled by the processor, which keeps the child on its own project.
    Attachments are handled separately and stay empty. ``unchanged_stored_rule`` is the
    stored record's access rule when the issue has not changed since it was stored.

    With ``project_id``, a leveled issue other than a sub-task takes its access from its
    level's record group (``level_group_external_id``), which holds the holders that name
    the same people on every issue once (``level_group_grants``): the issue is STRICT,
    inherits that group and nothing it is filed under, and carries as its own grants only
    the holders it names itself (reporter, assignee, a field); OPEN when each of those is
    someone who reads it without the project (``_reads_alone``). It stays filed where it
    was; placement grants nothing. Every other issue names no group, so an earlier one is
    removed. Without ``project_id`` no group is managed: a leveled issue holds a copy of
    its level's holders, and a sub-task inherits its parent.

    A leveled sub-task always holds that copy and inherits its parent, so it is read only by
    those who read its parent too. Atlassian documents only that "Sub-tasks also inherit the
    security level of their parent issue" (Issue security schemes,
    https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-security-schemes/),
    not that a sub-task's own holders read it without its parent: fail-closed until checked live.
    """
    # None: no group is managed (or a stored one is kept); "": this issue has none. A personal
    # account has no levels, so no group.
    record.access_group_external_id = None if project_id is None or not context.enforce else ""
    if not context.enforce:
        # A personal account has no issue security. A nested issue inherits its
        # parent issue. One with no parent inherits the project, which inherits the app.
        record.inherit_permissions = True
        record.rewrite_permissions = True
        record.inherit_permissions_from_group = False
        return [], [], True
    record.inherit_permissions = True
    record.inherit_permissions_from_group = False
    users = user_by_account_id or {}
    reporter_account = assignee_account = None
    if isinstance(fields, dict):
        # The reporter and assignee the payload names resolve like any other person in it, not by the payload's email.
        if "reporter" in fields:
            reporter_email, _, reporter_account = _holder_user_email({"user": fields["reporter"]}, users) \
                if isinstance(fields["reporter"], dict) else (None, False, None)
        if "assignee" in fields:
            assignee_email, _, assignee_account = _holder_user_email({"user": fields["assignee"]}, users) \
                if isinstance(fields["assignee"], dict) else (None, False, None)
    present, level_id = read_security_level(fields)
    security = fields.get("security") if isinstance(fields, dict) else None

    def close() -> tuple[list[Permission], list[str], bool]:
        # RESTRICTED with no grant hides the issue. A transient failure is
        # retried, so the grants already stored stay until that retry.
        if context.defer_checkpoint:
            record.access_group_external_id = None  # and so does its level's group, with its stored rule
        record.access_rule = AccessRule.RESTRICTED
        record.rewrite_permissions = not context.defer_checkpoint
        return [], [], False

    def project_open() -> tuple[list[Permission], list[str], bool]:
        # An issue filed under another one, or a stub, only follows it. A top-level issue is
        # also read by the people the project's Browse holders name on it (its reporter, say),
        # who need not read the project, so a direct grant must be enough: OPEN, not STRICT.
        # A sub-task is read only with its parent: Atlassian does not document that a sub-task's own Browse holders (its
        # reporter, say) read it without its parent, so it gets no grant of its own until a live check shows they do.
        top_level = not (record.parent_external_record_id or getattr(record, "is_placeholder", False))
        # A sub-task still under its parent gets no grant here: Jira Cloud files one whose Browse holders name people on it off its
        # parent (JSWCLOUD-25762), so only unread or empty holders leave it here; Data Center keeps it under its parent.
        if top_level and context.browse_holders is None and not present:
            # Holders unread and the level not returned: keep the stored grants and stay OPEN so a stored
            # reporter grant still opens the issue. An explicit null level is not this: the issue may have
            # been RESTRICTED, and its old level members must lose it (OPEN would accept their grant alone).
            record.access_rule = AccessRule.OPEN
            record.rewrite_permissions = False
            return [], [], True
        if top_level and context.browse_holders is None and unchanged_stored_rule in (AccessRule.OPEN, AccessRule.STRICT):
            # Holders unread, no level now and none when it was stored, and the issue unchanged since: its stored
            # grants are the holders' grants for the same people, so they and its stored rule stay.
            record.access_rule = unchanged_stored_rule
            record.rewrite_permissions = False
            return [], [], True
        grants = browse_holder_grants(
            context.browse_holders or [], project_key=project_key, fields=fields or {},
            user_by_id=users, reporter_email=reporter_email, assignee_email=assignee_email,
            reporter_account=reporter_account, assignee_account=assignee_account,
            names_are_ids=context.group_names_are_ids,
        ) if top_level else []
        record.access_rule = AccessRule.OPEN if grants else AccessRule.STRICT
        record.rewrite_permissions = True
        return grants, [], True

    if present and security is None:
        # A null level is a positive "no level", whatever the scheme state: replace any stale grants.
        return project_open()

    if context.knowledge == SchemeKnowledge.UNKNOWN:
        return close()

    if context.knowledge == SchemeKnowledge.NONE:
        # A level id with no scheme to resolve is not opened to the project.
        if level_id or (present and security is not None):
            return close()
        return project_open()

    if not present or (security is not None and level_id is None):
        return close()
    if level_id is None:
        return project_open()

    if not context.members_readable:
        # Includes a Data Center that has no member route. A leveled issue stays
        # closed rather than opening to everyone who can browse the project.
        return close()

    holders = context.members_by_level.get(level_id, [])
    grouped = project_id is not None and level_id in context.members_by_level and not is_subtask
    if grouped:
        holders = [h for h in holders if isinstance(h, dict) and h.get("type") not in _SAME_ON_EVERY_ISSUE]
    grants, unreadable, skipped = level_grants(
        holders,
        project_key=project_key,
        fields=fields or {},
        user_by_id=users,
        app_roles_mapping=app_roles_mapping,
        reporter_email=reporter_email,
        assignee_email=assignee_email,
        reporter_account=reporter_account,
        assignee_account=assignee_account,
        names_are_ids=context.group_names_are_ids,
    )
    if unreadable:
        return close()
    record.rewrite_permissions = True
    if grouped:
        record.access_group_external_id = level_group_external_id(project_id, level_id)
        # An entry not named by id grants nobody (``_entry_group_id``) and is reported unresolved; the groups named by id
        # still go to the record group below, so a person Browse names who is in one of them reads the issue alone.
        picked, _ = field_group_ids(context.members_by_level.get(level_id, []), fields or {},
                                    names_are_ids=context.group_names_are_ids)
        # Only where the caller tracks group members (``group_members``) and so writes that record group.
        if context.browse_holders and context.group_members is not None and picked \
                and not getattr(record, "is_placeholder", False):
            # The picked groups' members read the issue with the project, and someone Browse names on it may read it alone
            # through them: on the issue a group grant would need the project too (STRICT) or admit all its members alone
            # (OPEN). Held by a record group under the project, as the level's own holders are, both hold.
            grants = [g for g in grants if not (g.entity_type == EntityType.GROUP and str(g.external_id) in picked)]
            record.access_group_external_id = picker_group_external_id(project_id, level_id, picked)
        alone, members_unread = _reads_alone(
            context, level_id, grants, project_key=project_key, fields=fields or {}, users=users,
            app_roles_mapping=app_roles_mapping, reporter_email=reporter_email, assignee_email=assignee_email,
            reporter_account=reporter_account, assignee_account=assignee_account)
        if members_unread:
            skipped = [*skipped, LEVEL_MEMBERS_UNREAD]
        # A grant of an OPEN record admits on its own (a seed), so the issue is OPEN only when every grant it holds is to someone
        # Jira shows it to without the project: Browse named on this issue, and named by its level.
        alone_keys = {_grant_key(g) for g in alone}
        if alone and all(_grant_key(g) in alone_keys for g in grants):
            record.access_rule = AccessRule.OPEN
            return alone, skipped, True
        # Someone who reads alone beside a grant that needs the project (an assignee the level names whom Browse does not) cannot
        # both be held: a rule is the record's, not the grant's. STRICT keeps the second exact and asks the first for the project
        # too, an under-share (permission corpus DELTA-18); OPEN would admit the second without the project.
        record.access_rule = AccessRule.STRICT
        return grants, skipped, True
    record.access_rule = AccessRule.RESTRICTED
    return grants, skipped, True


def _grant_key(grant: Permission) -> tuple[str, str]:
    return (str(grant.entity_type), (grant.email or "").lower() if grant.email else str(grant.external_id))


def _reads_alone(
    context: IssueSecurityContext, level_id: str, dynamic: list[Permission], *, project_key: str, fields: dict[str, Any],
    users: dict[str, Any], app_roles_mapping: dict[str, list[dict[str, Any]]] | None, reporter_email: str | None,
    assignee_email: str | None, reporter_account: str | None = None, assignee_account: str | None = None,
) -> tuple[list[Permission], bool]:
    """Who reads a leveled issue without browsing its project: a person the project's Browse holders name on this issue (its
    reporter, say) whom the level names too, on this issue, as a user holder, through a group, role or project lead
    (``context.level_readers``), or through a group a group picker on the issue selects (``context.group_members``).
    Jira shows it to them: Browse names them, and "these allow the visibility of individual issues to be adjusted,
    within the bounds of the project's permissions"
    (https://support.atlassian.com/jira/kb/jira-permissions-general-overview/). Also returns whether someone Browse names
    may be in the level through members that were not read."""
    if not context.browse_holders:
        return [], False
    # The same people the level's grants name, by account where the directory holds no email for them.
    browse = browse_holder_grants(context.browse_holders, project_key=project_key, fields=fields, user_by_id=users,
                                  reporter_email=reporter_email, assignee_email=assignee_email,
                                  reporter_account=reporter_account, assignee_account=assignee_account,
                                  names_are_ids=context.group_names_are_ids)
    static, _ = level_group_grants(context.members_by_level.get(level_id, []), project_key=project_key,
                                   user_by_id=users, app_roles_mapping=app_roles_mapping)
    named = {_grant_key(g) for g in dynamic} | {_grant_key(g) for g in static if g.entity_type == EntityType.USER}
    tracked = context.level_readers is not None
    readers = context.level_readers.get(level_id) if tracked else None
    if readers is not None:
        named |= readers
    # The members of the groups this issue's group pickers select are in the level on this issue (admin guide: "anyone
    # listed in a Group picker (single or multi-select) type field on a work item").
    picked, picked_unread = field_group_ids(context.members_by_level.get(level_id, []), fields,
                                            names_are_ids=context.group_names_are_ids)
    if context.group_members is not None:
        for group_id in picked:
            members = context.group_members.get(group_id, [] if context.groups_complete else None)
            picked_unread = picked_unread or members is None
            named |= {user_grant_key(getattr(u, "email", None), getattr(u, "source_user_id", None)) for u in members or []}
    anyone = readers is not None and _ANY_READER in readers
    # A grant goes to an email, so an email two synced accounts share cannot tell the account Browse names from the one the
    # level names, nor (with ``anyone``) from an account Browse does not name: that person needs the project.
    shared = context.shared_emails if context.shared_emails is not None else shared_emails(users)
    alone = [g for g in browse if (anyone or _grant_key(g) in named) and (g.email or "").lower() not in shared]
    # Not read: someone Browse names may be a member, unless the level has no holder beyond its users.
    unread = len(alone) < len(browse) and (
        (tracked and readers is None and any(g.entity_type != EntityType.USER for g in static))
        or (context.group_members is not None and picked_unread))
    return alone, unread


def apply_issue_access(
    record: Record,
    fields: dict[str, Any] | None,
    *,
    is_subtask: bool,
    project_key: str,
    context: IssueSecurityContext,
    user_by_account_id: dict[str, Any] | None = None,
    app_roles_mapping: dict[str, list[dict[str, Any]]] | None = None,
    reporter_email: str | None = None,
    assignee_email: str | None = None,
    project_id: str | None = None,
    unchanged_stored_rule: AccessRule | None = None,
) -> tuple[list[Permission], list[str]]:
    """``apply_issue_access_settled`` without the settled flag: the grants to write
    and the holder types skipped."""
    grants, skipped, _settled = apply_issue_access_settled(
        record, fields, is_subtask=is_subtask, project_key=project_key, context=context,
        user_by_account_id=user_by_account_id, app_roles_mapping=app_roles_mapping,
        reporter_email=reporter_email, assignee_email=assignee_email, project_id=project_id,
        unchanged_stored_rule=unchanged_stored_rule,
    )
    return grants, skipped


def apply_attachment_access(record: Record) -> list[Permission]:
    """An attachment has no security level of its own. It follows its issue and is not a seed."""
    record.inherit_permissions = True
    record.inherit_permissions_from_group = False
    record.access_rule = AccessRule.STRICT
    record.rewrite_permissions = True
    return []


# A sync that cannot read the application roles applies the last list read for a bounded time. The list needs
# "Administer Jira" and a 403 is "Returned if the user is not an administrator"
# (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-application-roles/), which lasts until the
# account is made one. 24 h, as long as other connectors trust a confirmation they cannot repeat.
ROLE_LIST_SYNC_KEY = "application_roles"
ROLE_LIST_MAX_AGE_MS = 24 * 60 * 60 * 1000


async def roles_for_levels(
    sync_point: Any,  # noqa: ANN401
    mapping: dict[str, list[dict[str, Any]]],
    *,
    read: bool,
    now_ms: int,
    max_age_ms: int = ROLE_LIST_MAX_AGE_MS,
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """The role list a sync applies to security levels, and whether to tell the owner that the last one expired.

    Read in full: it is kept with its time and applied. Otherwise the last list kept is applied while it is younger
    than ``max_age_ms``, so a level's other holders follow Jira and its role holders stay the groups the roles had.
    Past that, or with none kept, role holders are left out: fewer readers, never more. So a group removed from a
    role while the list cannot be read keeps its access for at most ``max_age_ms``. The expiry is told once."""
    if read:
        await sync_point.update_sync_point(ROLE_LIST_SYNC_KEY, {"roles": json.dumps(mapping, sort_keys=True), "read_at": now_ms})
        return mapping, False
    kept = await sync_point.read_sync_point(ROLE_LIST_SYNC_KEY) or {}
    read_at = kept.get("read_at")
    if isinstance(read_at, int) and now_ms - read_at <= max_age_ms:
        try:
            roles = json.loads(kept.get("roles") or "{}")
        except (TypeError, ValueError):
            roles = None
        if isinstance(roles, dict):
            return roles, False
    if read_at is None or kept.get("expired_told"):
        return {}, False
    await sync_point.update_sync_point(ROLE_LIST_SYNC_KEY, {**kept, "expired_told": True})
    return {}, True


def plan_level_reread(
    security: IssueSecurityContext,
    stored: dict[str, str] | None,
    *,
    is_new_project: bool,
    app_roles_mapping: dict[str, list[dict[str, Any]]] | None,
    split: bool = False,
) -> tuple[str | None, list[str] | None, dict[str, str]]:
    """Decide the second pass over already-stored issues, and the level map saved after it.

    No issue's ``updated`` moves when a level gains or loses a member, or when a level or
    the scheme is removed, so the checkpoint keeps a digest per level. ``"*"`` in it marks
    issues written while their level could not be applied: ``retry`` after a transient
    read (the stored grants were kept), ``held`` after one on a project never tightened (its
    leveled issues were closed), ``unreadable`` after a lasting one (they were closed). Returns ``(pass, level_ids, to_save)``; the pass is ``"levels"`` (only
    ``level_ids``), ``"leveled"`` (every issue with a level), ``"project"`` (every issue,
    since one may have lost its level without an update) or None. A project synced before
    levels were tracked has no map, which reads as ``"leveled"``: that is the one-time re-read
    that closes issues stored open before levels were applied.
    """
    if security.unlicensed:
        # Nothing was read, so nothing changed: no pass, and the stored map (digests and marker) is saved back as it is.
        return None, None, dict(stored or {})
    stored_real = {k: v for k, v in (stored or {}).items() if k != "*"}
    marker = (stored or {}).get("*")
    if security.defer_checkpoint:
        # Nothing was settled this sync: keep the digests and re-read once it is. A project never
        # tightened has no grants of its own to keep, so its leveled issues are closed meanwhile.
        # ``held`` marks that pass done, so a read that keeps failing does not repeat it.
        held = marker == "held"
        never_tightened = (
            not stored_real and not is_new_project and not held and security.knowledge != SchemeKnowledge.NONE
        )
        return ("leveled" if never_tightened else None), None, {
            **stored_real, "*": "held" if never_tightened or held else "retry"}
    if security.knowledge == SchemeKnowledge.NONE:
        # A removed scheme clears the issues' levels without changing their `updated`.
        return ("project" if stored and not is_new_project else None), None, {}
    if not security.members_readable or security.knowledge != SchemeKnowledge.PRESENT:
        # Close every leveled issue once; a lasting failure does not repeat the walk.
        closed = is_new_project or marker == "unreadable"
        return (None if closed else "leveled"), None, {**stored_real, "*": "unreadable"}
    current = security.level_fingerprints(app_roles_mapping, split=split)
    if is_new_project:
        return None, None, current
    if stored is None:
        # Synced before levels were tracked: every leveled issue, holder-less levels included.
        return "leveled", None, current
    if stored_real.keys() - current.keys():
        # A level lost its last holder or was deleted. An issue moved out of it to no level
        # matches no level predicate.
        return "project", None, current
    if marker is not None:
        return "leveled", None, current
    changed = sorted(lid for lid in current if stored_real.get(lid) != current[lid])
    return ("levels" if changed else None), changed or None, current


def closed_level_groups(stored: dict[str, str] | None, current: dict[str, str]) -> list[str]:
    """Levels whose record group was written by an earlier sync and that the scheme no longer
    lists: their groups are written with no holder, so their issues close at once."""
    return sorted(k for k, v in (stored or {}).items() if k != "*" and "." in v and k not in current)


def pre_walk_marker(stored: dict[str, str] | None) -> dict[str, str]:
    """The level map saved before the walk when a read is deferred: the digests, and a marker that
    asks for a re-read. A pass already done on a project never tightened (``held``) stays marked, so
    a read that keeps failing does not repeat it."""
    held = (stored or {}).get("*") == "held"
    return {**{k: v for k, v in (stored or {}).items() if k != "*"}, "*": "held" if held else "retry"}


def levels_after_walk(levels_to_save: dict[str, str], build_failures: int) -> dict[str, str]:
    """The level map to save after the walk. An issue that failed to build in a pass that closed the
    leveled issues of a project never tightened may have stayed open, so the pass is not marked done."""
    if build_failures and levels_to_save.get("*") == "held":
        return {**levels_to_save, "*": "retry"}
    return levels_to_save


def unreadable_security_notices(
    unreadable: dict[str, str], never_tightened: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[str, str, list[str], str]]:
    """``(reason, effect, project keys, message)`` per reason and effect, for the projects (key ->
    ``UNREADABLE_*`` reason) whose issue security levels could not be applied this sync.
    ``never_tightened``: projects with no grants of their own stored yet, whose leveled issues are
    hidden even after a read that may pass."""
    by_reason: dict[tuple[str, str], list[str]] = {}
    for project_key, reason in unreadable.items():
        keeps = reason in UNREADABLE_KEEPS_STORED_ACCESS and project_key not in never_tightened
        effect = "keep the access they had" if keeps else "are hidden from everyone"
        by_reason.setdefault((reason, effect), []).append(project_key)
    notices = []
    for (reason, effect), project_keys in by_reason.items():
        keys = sorted(project_keys)
        notices.append((reason, effect, keys, (
            f"{', '.join(keys)}: {UNREADABLE_REASONS[reason]}. Issues with a "
            f"security level there {effect} until their levels can be read."
        )))
    return notices


async def close_stored_issue(processor: Any, stored: Record) -> None:  # noqa: ANN401
    """Store an issue closed: ``RESTRICTED`` with no grants of its own, so no one reads it, and no one reads its files
    and comments, which read through it (a file inherits it, a comment needs it as well as its own grant). Its links
    stay (``None``: not read on this write; the scan does not load them), so it opens again with its access once a sync
    builds it: it is stored with no source time, so the next read takes it as changed even when Jira's ``updated`` has
    not moved. An attachment is closed the same way. A placeholder has no access to close."""
    if stored.is_placeholder:
        return
    stored.access_rule = AccessRule.RESTRICTED
    stored.rewrite_permissions = True
    stored.source_updated_at = 0
    stored.related_external_records = None
    await processor.on_new_records([(stored, [])])


async def close_kept_issues(
    processor: Any, stored: list[Record], issue_ids: set[str], logger: Any,  # noqa: ANN401
) -> set[str]:
    """Close (``close_stored_issue``) the records among ``stored`` named in ``issue_ids`` (issues, and attachments whose
    record could not be built), before a full sync keeps them: their build failed, so their access was not read again
    and may no longer be what Jira gives (an attachment may now be shown only in a restricted comment). Returns the ids
    of those that could not be closed, which the caller must not keep: the full sync then unlinks them. A close is read
    back, with the record's permission edges, as a write the schema refuses is skipped without an error (and a record
    may already be stored ``RESTRICTED`` with no source time but with grants: a leveled issue whose read failed). One in
    the trash is not written, which would bring it back: no one reads it there, and a sync that restores it builds it
    with its access."""
    unclosed: set[str] = set()
    for record in stored:
        if record.external_record_id not in issue_ids or record.is_deleted:
            continue
        try:
            await close_stored_issue(processor, record)
            if not record.is_placeholder:
                written = await processor.get_record_by_external_id(record.connector_id, record.external_record_id)
                if written is None or written.access_rule != AccessRule.RESTRICTED or written.source_updated_at != 0:
                    raise RuntimeError("the close was not stored")
                async with processor.data_store_provider.transaction() as tx_store:
                    if await tx_store.get_edges_to_node(
                        f"{CollectionNames.RECORDS.value}/{written.id}", CollectionNames.PERMISSION.value,
                        raise_on_error=True,
                    ):
                        raise RuntimeError("the close was not stored: the record still has grants")
        except Exception as e:
            logger.error(
                "Could not close stored record %s, whose build failed; the full sync unlinks it instead: %s",
                record.external_record_id, error_text(e),
            )
            unclosed.add(record.external_record_id)
    return unclosed
