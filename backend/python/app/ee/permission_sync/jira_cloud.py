# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Jira Cloud: reading who may see what from Jira.

Project permission schemes, groups with their members, project roles and leads, issue security levels
and comment restrictions. The free connector keeps listing and syncing projects and issues and calls these
methods; without a licence key a company-wide connector reads none of this (the processor's licence gate).
"""

import json
import logging
import re
from typing import (
    Any,
    Optional,
)
from uuid import uuid4

from app.config.constants.arangodb import (
    AccessRule,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.data_processor.source_accounts import NOT_SOURCE_ACCOUNTS
from app.connectors.sources.atlassian.core.read_outcome import (
    StoredAccessReadError,
)
from app.connectors.utils.record_ids import new_record_id
from app.ee.permission_sync.jira_comment_access import (
    COMMENT_RECORD_PREFIX,
    is_restricted_comment,
    restricted_comment_grants,
)
from app.ee.permission_sync.jira_issue_security import (
    BROWSE_ISSUE_HOLDER_TYPES,
    HOLDER_GROUP,
    HOLDER_GROUP_FIELD,
    HOLDER_USER,
    UNREADABLE_REASONS,
    IssueSecurityContext,
    SchemeKnowledge,
    browse_issue_holders,
    classify_scheme_response,
    collect_paged_values,
    custom_field_ids_from_members,
    field_group_entries,
    field_group_ids,
    group_members_digest,
    http_status_is_transient,
    index_members,
    level_group_external_id,
    level_group_grants,
    level_readers,
    picker_group_external_id,
    plan_level_reread,
    read_security_level,
    refuses_a_scope,
    roles_for_levels,
    scheme_has_no_levels,
    unreadable_security_notices,
)
from app.models.entities import (
    AppRole,
    AppUser,
    AppUserGroup,
    CommentRecord,
    MimeTypes,
    OriginTypes,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    TicketRecord,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.utils.error_class import error_text
from app.utils.log_redaction import redact_error_for_log
from app.utils.time_conversion import get_epoch_timestamp_in_ms

GROUP_PAGE_SIZE: int = 50

# --- Permission-scheme vocabulary (GET /rest/api/3/permissionscheme/{id}/permission) ---
# The only grant that decides who can see a project's issues at all; every other grant type
# in the scheme is ignored when building the RecordGroup ACL.
BROWSE_PROJECTS_PERMISSION: str = "BROWSE_PROJECTS"

# holder.type values. Anything not listed here is logged as unknown and skipped.
HOLDER_TYPE_GROUP: str = "group"

HOLDER_TYPE_APPLICATION_ROLE: str = "applicationRole"

HOLDER_TYPE_USER: str = "user"

HOLDER_TYPE_ANYONE: str = "anyone"

HOLDER_TYPE_PROJECT_ROLE: str = "projectRole"

HOLDER_TYPE_PROJECT_LEAD: str = "projectLead"

# JSM portal customers — external users PipesHub does not sync.
HOLDER_TYPE_SD_PORTAL_CUSTOMER: str = "sd.customer.portal.only"

# App-only project role: its members are Atlassian apps, not people, so it grants nobody.
ATLASSIAN_ADDONS_PROJECT_ROLE: str = "atlassian-addons-project-access"


def _is_app_group(name: object) -> bool:
    """An ``atlassian-addons`` group, whose members are app accounts: left out of every group read, on sync and reindex."""
    return str(name or "").startswith("atlassian-addons")

# Synthetic ORG-scope external ids for grants not tied to a concrete group or user.
ORG_SCOPE_ANYONE_AUTHENTICATED: str = "anyone_authenticated"

# actor.type values in a project role's actor list
# (GET /rest/api/3/project/{projectIdOrKey}/role/{id}).
ROLE_ACTOR_TYPE_USER: str = "atlassian-user-role-actor"

ROLE_ACTOR_TYPE_GROUP: str = "atlassian-group-role-actor"

# Marks a group a level names by a name no read resolved to an id: it names no group read, so its members are unknown.
_UNRESOLVED_GROUP: str = "unresolved-group-name:"
# Syncs in a row a group's members, or a role's group, may stay unread while their stored members are kept. A read that
# fails for longer is not passing: the stored members may hold someone Jira has since removed, so the group is written
# with no members and the role with the members read (``_unread_streaks``).
UNREAD_SYNCS_BEFORE_CLOSE: int = 5
UNREAD_STREAKS_KEY: str = "unread_streaks"
# An address in a vendor's error message, masked before it is logged.
_EMAIL_IN_TEXT = re.compile(r"[^\s@]+@[^\s@]+")


def _holds_anyone(grants: list[Permission]) -> bool:
    """A level's grants include ``anyone`` (``level_group_grants`` writes it as the organisation)."""
    return any(g.entity_type == EntityType.ORG for g in grants)


# Groups a reindex reads again per project to apply its issues' levels (``_reindex_level_readers``).
REINDEX_GROUP_READS: int = 20


def _listed(members: list[AppUser], listed: dict[str, AppUser]) -> list[AppUser]:
    """The members a group or role write holds: those the user list read this time (``_member_directory``)."""
    return [m for m in members if m.source_user_id in listed]


class JiraCloudPermissionsMixin:
    """The permission-reading half of ``JiraConnector``."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Jira. The processor then keeps every
        stored grant, group and role whatever is handed to it (``skips_permission_writes``), so the gated answers
        below are empty, not None: None is this connector's "could not read", which leaves the project, space or
        page unsaved or skipped, as unreadable, on every run."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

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

    def _member_directory(self, jira_users: list[AppUser]) -> tuple[dict[str, AppUser], dict[str, AppUser]]:
        """``(listed, members)``: the accounts the user list read this time, which group and role writes hold, and those plus
        the listed accounts with product access whose email is hidden (``_listed_without_email``), which level readers
        also hold, by account. Not the linked accounts a list cut short did not show: a group read says nothing of them."""
        listed = {user.source_user_id: user for user in jira_users if user.source_user_id}
        return listed, {**{u.source_user_id: u for u in self._listed_without_email() if u.source_user_id}, **listed}

    async def _fallback_permissions_for_forbidden_scheme(
        self,
        project_key: str,
        status: int,
        stage: str,
    ) -> Optional[list[Permission]]:
        """Jira refused (403) to share who may open this project: the connected account isn't a project admin.

        The project is noted, so ``_keep_stored_project_access`` keeps the access already stored on it. What is
        returned is for a project with nothing stored: direct READ for the account that fetched the issues, never
        the organisation. The connector creator reaches it through the ``authenticatedAs`` link when their PipesHub
        email differs. None when that account's email is unknown: nothing is written for the project then.
        """
        self._projects_scheme_refused.add(project_key)
        self.logger.warning(
            "%s for %s returned %s: the connected Jira account needs project admin. Keeping the project's stored "
            "access; with nothing stored, only the connected account is granted, when its email is known",
            stage, project_key, status,
        )
        jira_email = self._authenticated_jira_email
        account = f"the connector's Jira account{f' ({jira_email})' if jira_email else ''}"
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title(f"couldn't read permissions for project {project_key}"),
            message=(
                f"Jira refused to share who can open {project_key}, so the sync can finish only in part. PipesHub "
                "keeps the access it last read, even for someone since removed from the project in Jira. If it has "
                f"never read this project's access, nobody but {account}, and the connector owner through it, can "
                f"open it. Give that account project admin on {project_key}; the next sync then updates access."
            ),
            payload={
                "redirect_link": f"{self.site_url}/plugins/servlet/project-config/{project_key}/permissions",
            },
        )
        if not jira_email:
            return None
        # the account id too, so the grant reaches that account's own node where the connector keeps one
        return [Permission(
            entity_type=EntityType.USER,
            email=jira_email,
            external_id=self._authenticated_jira_account_id,
            type=PermissionType.READ,
        )]

    async def _fetch_project_permission_scheme(
        self,
        project_key: str,
        app_roles_mapping: dict[str, list[dict[str, str]]] = None,
        user_by_account_id: dict[str, "AppUser"] = None
    ) -> Optional[list[Permission]]:
        """
        Fetch permission holders for a project from its Permission Scheme.

        Permission Schemes grant permissions (like BROWSE_PROJECTS) through different holder types:
        - group: Direct group permissions (e.g., "jira-software-users")
        - applicationRole: Product access (e.g., "jira-software") - resolved to associated groups
        - user: Individual user permissions (by accountId/email)
        - anyone: Public, signed in or not; granted to the linked (licensed) Jira accounts only
        - projectRole: Project-specific roles (e.g., "Administrators", "Developers") inside that user or groups in role
        - projectLead: The project's designated lead user
        - sd.customer.portal.only: JSM portal customers (external users)
        - groupCustomField/userCustomField: Dynamic permissions based on issue fields

        Returns the BROWSE holders, or ``None`` when the scheme couldn't be determined due to a
        transient failure (429 after retries / 5xx / parse error). The caller then keeps the
        project's stored access and still syncs its issues. An empty list means the scheme was
        read and legitimately grants BROWSE to no one.
        """
        if await self._copies_no_source_access():
            return []
        permissions: list[Permission] = []
        self._browse_issue_holders.pop(project_key, None)

        try:
            # Step 1: Get the permission scheme assigned to this project (transport + 429 retry)
            scheme_response = await self._call_with_retry(
                lambda ds: ds.get_assigned_permission_scheme(projectKeyOrId=project_key, expand="all"),
                ctx=f"permission scheme for {project_key}",
            )

            if scheme_response.status != HttpStatusCode.OK.value:
                # Only a 403 is a genuine permission problem (the account isn't a project admin):
                # notify, and grant the connected account if nothing is stored. A 401
                # (auth/token) or a 5xx/429 is transient — return None. Either way the caller keeps
                # the project's stored access this run.
                if scheme_response.status == HttpStatusCode.FORBIDDEN.value:
                    return await self._fallback_permissions_for_forbidden_scheme(
                        project_key=project_key,
                        status=scheme_response.status,
                        stage="permission scheme",
                    )
                self.logger.warning(
                    f"Could not fetch permission scheme for {project_key} "
                    f"(HTTP {scheme_response.status}); keeping the project's stored access"
                )
                return None

            scheme_data = scheme_response.json()
            scheme_id = scheme_data.get("id")
            # Jira's built-in "Default Permission Scheme" has id 0, so only a missing id counts.
            if scheme_id is None:
                # Without an id the grants URL is malformed and can only fail; skip rather
                # than burn the retry budget. The caller keeps the project's stored access.
                self.logger.warning(
                    f"Permission scheme for {project_key} has no id; "
                    "keeping the project's stored access"
                )
                return None

            # Step 2: Get all permission grants in this scheme (transport + 429 retry)
            grants_response = await self._call_with_retry(
                lambda ds: ds.get_permission_scheme_grants(schemeId=scheme_id, expand="all"),
                ctx=f"permission grants (scheme {scheme_id}) for {project_key}",
            )

            if grants_response.status != HttpStatusCode.OK.value:
                # Same rule as the scheme fetch above: 403 → notify + connected-account fallback;
                # 401/5xx/429 → None; the caller keeps the project's stored access.
                if grants_response.status == HttpStatusCode.FORBIDDEN.value:
                    return await self._fallback_permissions_for_forbidden_scheme(
                        project_key=project_key,
                        status=grants_response.status,
                        stage=f"permission grants (scheme {scheme_id})",
                    )
                self.logger.warning(
                    f"Could not fetch permission grants for scheme {scheme_id} "
                    f"({project_key}, HTTP {grants_response.status}); "
                    "keeping the project's stored access"
                )
                return None

            grants_data = grants_response.json()
            permission_grants = grants_data.get("permissions", [])
            self._browse_issue_holders[project_key] = browse_issue_holders(permission_grants)

            # Step 3: Resolve each BROWSE_PROJECTS grant to holders. Isolate per-grant so a
            # single malformed grant can't collapse the whole project's ACL to empty.
            seen_holders: set[str] = set()

            for grant in permission_grants:
                try:
                    permissions.extend(
                        self._permissions_for_browse_grant(
                            grant, project_key, app_roles_mapping or {}, user_by_account_id or {}, seen_holders
                        )
                    )
                except Exception as e:
                    self.logger.warning(
                        f"{project_key}: skipping a malformed permission grant: {error_text(e)}", exc_info=True
                    )
                    continue

            # A user list cut short still grants a licensed account it did not show (``_permissions_for_browse_grant``):
            # an account outside the listing, so its address goes through the account check here.
            await self._check_unlisted_holders(permissions, user_by_account_id or {})
            return permissions

        except Exception as e:
            # Couldn't determine the scheme (transport exhaustion / parse error): the caller
            # keeps the project's stored access.
            self.logger.error(f"Error fetching permission scheme for project {project_key}: {error_text(e)}", exc_info=True)
            return None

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
            if fresh and holders is None:
                await self._mark_browse_holders_unread(project_key)
        return security

    async def _mark_browse_holders_unread(self, project_key: str) -> None:
        """A reindex that could not read the holders may have dropped a stored reporter or assignee
        grant; the `?` marker makes the next sync that reads them re-read the project's issues."""
        try:
            stored = ((await self._get_project_sync_checkpoint(project_key)) or {}).get("browse_holders") or ""
            if stored not in ("", "?"):
                await self._update_project_sync_checkpoint(project_key, browse_holders="?")
        except Exception as e:
            self.logger.warning("Could not mark the Browse holders of %s unread: %s", project_key, error_text(e))

    async def _read_browse_issue_holders(self, project_key: str) -> list[dict[str, Any]] | None:
        try:
            scheme = await self._call_with_retry(
                lambda ds: ds.get_assigned_permission_scheme(projectKeyOrId=project_key),
                ctx=f"permission scheme for {project_key}",
            )
            scheme_id = scheme.json().get("id") if scheme.status == HttpStatusCode.OK.value else None
            if scheme_id is None:
                return None
            grants = await self._call_with_retry(
                lambda ds: ds.get_permission_scheme_grants(schemeId=scheme_id, expand="all"),
                ctx=f"permission grants for {project_key}",
            )
            if grants.status != HttpStatusCode.OK.value:
                return None
            return browse_issue_holders(grants.json().get("permissions", []))
        except Exception as e:
            self.logger.warning("Could not read the permission scheme of %s: %s", project_key, error_text(e))
            return None

    def _keeps_stored_grants(self, record: Record) -> bool:
        context = self._issue_security.get(getattr(record, "external_record_group_id", None))
        # Every issue access path sets rewrite_permissions, except the ones that keep the stored grants (holders or
        # a level read that will be retried): those must not reach a full sync's first write, which replaces them.
        return (
            context is not None and context.enforce
            and isinstance(record, TicketRecord) and not getattr(record, "rewrite_permissions", False)
        )

    async def _check_unlisted_holders(self, permissions: list[Permission], listed: dict[str, "AppUser"]) -> None:
        """A holder the user listing does not hold goes through the account check before its grant is written, so its
        address passing to another account takes the earlier account's grants away. A listed person is checked by the
        listing, under the id it lists them by. Raises when the stored users cannot be read: the caller then keeps the
        project's stored access."""
        if self.connector_name in NOT_SOURCE_ACCOUNTS:
            return      # a personal connector links the person who set it up: its addresses are not checked
        listed_emails = {(getattr(u, "email", None) or "").lower() for u in listed.values()}
        pairs = [(p.email, p.external_id) for p in permissions
                 if p.entity_type == EntityType.USER and p.email and p.external_id
                 and p.external_id not in listed and p.email.lower() not in listed_emails]
        accounts = self.data_entities_processor.source_accounts(self.connector_id)
        if pairs and not await accounts.before_grants(pairs):
            raise RuntimeError("The stored users could not be read; the project's grants are not written this run")

    def _permissions_for_browse_grant(
        self,
        grant: dict[str, Any],
        project_key: str,
        app_roles_mapping: dict[str, list[dict[str, str]]],
        user_by_account_id: dict[str, "AppUser"],
        seen_holders: set,
    ) -> list[Permission]:
        """Resolve a single permission-scheme grant to the BROWSE Permission(s) it implies.

        Only BROWSE_PROJECTS grants produce permissions; anything else returns []. Mutates
        ``seen_holders`` for cross-grant dedup. Kept isolated (per-grant try/except in the
        caller) so one malformed grant can't drop the whole project's ACL.
        """
        grant_permissions: list[Permission] = []

        if grant.get("permission") != BROWSE_PROJECTS_PERMISSION:
            return grant_permissions

        holder = grant.get("holder", {}) or {}
        holder_type = holder.get("type")
        holder_param = holder.get("parameter")
        holder_value = holder.get("value")

        # Dedup identical holders across grants
        holder_key = f"{holder_type}:{holder_value or holder_param}"
        if holder_key in seen_holders:
            return grant_permissions
        seen_holders.add(holder_key)

        if holder_type == HOLDER_TYPE_GROUP and holder_value:
            grant_permissions.append(Permission(
                entity_type=EntityType.GROUP,
                external_id=holder_value,
                type=PermissionType.READ
            ))

        elif holder_type == HOLDER_TYPE_APPLICATION_ROLE:
            role_key = holder_param

            # A bare holder is "Any logged in user": any account that can log in to Jira, i.e.
            # one with product access. That is the union of the groups of every application
            # role, not an ORG grant (an active account without a licence would otherwise see
            # the project). Atlassian notes the scheme does not itself check application access
            # (JRASERVER-68771); accounts without it cannot log in, and portal customers are not
            # synced, so the union is the accounts that can reach the project.
            if role_key:
                role_groups = app_roles_mapping.get(role_key) if app_roles_mapping else None
            else:
                role_groups = [g for groups in (app_roles_mapping or {}).values() for g in groups] or None
                if role_groups is not None and self._app_roles_unread:
                    # The union needs every role, and one could not be read: run_sync keeps
                    # this project's stored access rather than saving a partial list.
                    self._projects_naming_unread_roles.add(project_key)

            if role_groups is not None:
                for group_info in role_groups:
                    group_id = group_info.get("groupId")
                    if group_id:
                        group_key = f"group:{group_id}"
                        if group_key not in seen_holders:
                            seen_holders.add(group_key)
                            grant_permissions.append(Permission(
                                entity_type=EntityType.GROUP,
                                external_id=group_id,
                                type=PermissionType.READ
                            ))
            elif self._app_roles_unread or self._app_roles_forbidden:
                # Unread or refused (403): the role's groups are unknown, not none. run_sync keeps this
                # project's stored access (after a refusal, its stored groups), or saves what was read when nothing is stored.
                self._projects_naming_unread_roles.add(project_key)
                self.logger.log(
                    # A refused list has already been logged as this run's one warning.
                    logging.INFO if self._app_roles_forbidden else logging.WARNING,
                    "Cannot resolve applicationRole '%s' for project %s: the application roles "
                    "could not be read",
                    role_key, project_key,
                )
                jira_email = self._authenticated_jira_email
                if self._app_roles_forbidden and jira_email and f"user:{jira_email.lower()}" not in seen_holders:
                    # For a project with nothing stored: only the connected Jira account, never ORG.
                    seen_holders.add(f"user:{jira_email.lower()}")
                    fallback = Permission(
                        entity_type=EntityType.USER,
                        email=jira_email,
                        external_id=self._authenticated_jira_account_id,
                        type=PermissionType.READ,
                    )
                    self._refused_role_grants[project_key] = fallback
                    grant_permissions.append(fallback)
            else:
                self.logger.warning(
                    "Cannot resolve applicationRole '%s' for project %s — skipping",
                    role_key, project_key
                )

        elif holder_type == HOLDER_TYPE_USER and holder_param:
            # holder_param is the accountId; resolve via AppUser map first, fall back to email
            user_data = holder.get("user") or {}
            user_email = user_data.get("emailAddress")

            resolved_email = None
            if user_by_account_id and holder_param in user_by_account_id:
                resolved_email = user_by_account_id[holder_param].email
            elif user_data.get("active") is False:
                # A deactivated account can no longer sign in to Jira; the grant is dormant.
                self.logger.debug(f"  {project_key}: User permission skipped - account '{holder_param}' is inactive")
                return grant_permissions
            elif (
                # Product access unknown (None) is not access: the project's stored access is kept instead.
                user_email and self._user_read_unfinished
                and self._licensed_account_ids is not None and holder_param in self._licensed_account_ids
                and user_data.get("accountType", "atlassian") == "atlassian"
            ):
                # Only a user list cut short leaves out a licensed account. After a complete read,
                # one missing from it has no Jira product access (or is a portal customer), and
                # Jira treats it as anonymous whatever the scheme names.
                resolved_email = user_email

            if resolved_email:
                # The account id lets the processor tell a re-used address's new holder from the deleted account.
                grant_permissions.append(Permission(
                    entity_type=EntityType.USER,
                    email=resolved_email,
                    external_id=holder_param,
                    type=PermissionType.READ
                ))
            else:
                self.logger.debug(f"  {project_key}: User permission skipped - cannot resolve accountId '{holder_param}'")

        elif holder_type == HOLDER_TYPE_ANYONE:
            # "Set the Browse spaces permission to Public ... to allow anyone to view a space and the work within it"
            # (https://support.atlassian.com/jira-cloud-administration/docs/use-permissions-to-make-a-space-publicly-visible/).
            # An ORG grant reaches only users who pass the connector gate, their own link to a licensed Jira account:
            # people without an account in Jira read nothing through it, whatever signed-out visitors see.
            grant_permissions.append(Permission(
                entity_type=EntityType.ORG,
                external_id=ORG_SCOPE_ANYONE_AUTHENTICATED,
                type=PermissionType.READ
            ))

        elif holder_type == HOLDER_TYPE_PROJECT_ROLE:
            project_role = holder.get("projectRole", {}) or {}
            role_name = project_role.get("name", f"Role_{holder_param}")
            role_id = holder_param or project_role.get("id")

            if role_name == ATLASSIAN_ADDONS_PROJECT_ROLE:
                return grant_permissions

            grant_permissions.append(Permission(
                entity_type=EntityType.ROLE,
                external_id=f"{project_key}_{role_id}",
                type=PermissionType.READ
            ))

        elif holder_type == HOLDER_TYPE_SD_PORTAL_CUSTOMER:
            # JSM Service Desk customers (portal access) — external, not synced
            self.logger.debug(f"  {project_key}: Skipping JSM portal customers (external users, not synced)")

        elif holder_type == HOLDER_TYPE_PROJECT_LEAD:
            grant_permissions.append(Permission(
                entity_type=EntityType.ROLE,
                external_id=f"{project_key}_projectLead",
                type=PermissionType.READ
            ))

        elif holder_type in BROWSE_ISSUE_HOLDER_TYPES:
            # Named per issue: granted on each issue (core/jira_issue_security.py), not here.
            return grant_permissions

        else:
            self.logger.warning(f" {project_key}: Unknown holder type '{holder_type}' with param '{holder_param}' - skipping")

        return grant_permissions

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

    async def _process_group(
        self,
        group: dict[str, Any],
        user_by_account_id: dict[str, "AppUser"],
    ) -> Optional[tuple[str, str, Optional[AppUserGroup], Optional[list["AppUser"]]]]:
        """Build an AppUserGroup and resolve its members.

        Returns ``(group_id, group_name, user_group, app_users)`` or ``None``
        when the group is left out on purpose. ``app_users`` (and ``user_group``
        after an error) is ``None`` when the group's members could not be read.
        """
        try:
            group_id = group.get("groupId")
            group_name = group.get("name")

            if not group_id or not group_name:
                return None

            if _is_app_group(group_name):
                self.logger.debug("Skipping system group: %s", group_name)
                return None

            self.logger.debug(f"Processing group: {group_name} ({group_id})")

            user_group = AppUserGroup(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_group_id=group_id,
                name=group_name,
                org_id=self.data_entities_processor.org_id,
                description=f"Jira user group: {group_name}",
            )

            member_account_ids, members_ok = await self._fetch_group_members(group_id, group_name)
            # Saving the group with no members would replace its stored members, taking away
            # everyone's access through it until a later sync succeeds. Keep what is stored.
            if not members_ok:
                self.logger.warning(
                    f"Keeping the stored members of group {group_name}: its member list could not be read"
                )
                return (group_id, group_name, user_group, None)

            app_users: list[AppUser] = []
            skipped_members = 0
            if member_account_ids:
                for account_id in member_account_ids:
                    user = user_by_account_id.get(account_id)
                    if user:
                        app_users.append(user)
                    else:
                        skipped_members += 1

            if skipped_members:
                self.logger.debug(
                    "Group %s: %s member(s) skipped (no AppUser; private email or not in PipesHub)",
                    group_name,
                    skipped_members,
                )

            if app_users:
                self.logger.debug(f"Group {group_name}: {len(app_users)} members")
            else:
                self.logger.debug(f"Group {group_name}: no resolved members")

            return (group_id, group_name, user_group, app_users)

        except Exception as group_error:
            self.logger.error(f"Failed to process group {group.get('name')}: {error_text(group_error)}")
            # Unknown members, not no members: roles that include this group keep what is stored.
            self._kept_unread_access = True
            return (group.get("groupId"), group.get("name"), None, None)

    async def _sync_user_groups(self, jira_users: list[AppUser]) -> Optional[dict[str, Optional[list[AppUser]]]]:
        """
        Sync user groups and return a mapping of group_id/name -> list of AppUser members.
        This mapping is used to resolve group members for project roles. A group whose
        members could not be read maps to None and is not saved. Returns None when the
        group list itself could not be read in full, so roles can't be resolved this run.
        """
        self._group_ids_by_name = {}
        # A group this read leaves unread is unknown to level readers, though the graph keeps its stored members.
        self._group_members = {}
        self._groups_complete = False
        self._principals_stored = {}  # roles are read after groups, and add theirs
        if await self._copies_no_source_access():
            return {}
        try:
            self.logger.info("Starting Jira user group synchronization")

            groups, fetch_failed = await self._fetch_groups()
            if fetch_failed and self._group_fetch_interrupted:
                # Memberships and roles keep their stored members, so a person removed in Jira
                # keeps access until a sync reads the groups again. Say so.
                await self.notify(
                    type=NotificationType.CONNECTOR_GROUP_SYNC_ERROR,
                    severity=NotificationSeverity.WARNING,
                    title=self._notification_title("couldn't read all user groups"),
                    message=(
                        "Jira's group list could not be read in full this sync. Groups and project roles "
                        "keep the members they had; changes made in Jira apply after the next successful sync."
                    ),
                )
            if fetch_failed and not groups:
                # Notify about a missing permission only on a genuine 403; a 401 auth/token
                # failure is already reported by the connection/sync-failed notification.
                if self._group_bulk_forbidden:
                    await self._notify_group_sync_failed()
                return None
            if not groups:
                self.logger.info("No groups found in Jira")
                self._groups_complete = True  # read in full: no name resolves because there is no group
                return {}

            self.logger.info(f"Found {len(groups)} groups. Fetching members...")

            # Create accountId -> AppUser lookup (accountId is always present in group member responses)
            listed, user_by_account_id = self._member_directory(jira_users)

            # Fetch members concurrently (read-only); assemble + single write below.
            results = await self._map_bounded(
                groups, lambda g: self._process_group(g, user_by_account_id)
            )

            user_groups_batch = []
            # Mapping: group_id -> members. By id only: a group's name may equal another group's id. A name resolves to an
            # id through ``group_ids_by_name``.
            groups_members_map: dict[str, Optional[list[AppUser]]] = {}
            group_ids_by_name: dict[str, str] = {}

            for res in results:
                if res is None:
                    continue
                group_id, group_name, user_group, app_users = res
                if group_id and group_name:
                    group_ids_by_name[group_name] = group_id
                if group_id:
                    groups_members_map[group_id] = app_users
                if app_users is None or user_group is None:
                    continue
                # Add group to batch (with or without members)
                user_groups_batch.append((user_group, _listed(app_users, listed)))

            # None for a group listed whose members were not read: unknown, never "no member" (``groups_complete``).
            self._group_members = groups_members_map
            unread = {group_id: (user_group, group_name) for group_id, group_name, user_group, app_users in
                      (r for r in results if r is not None) if group_id and app_users is None}
            closed_groups: list[tuple[AppUserGroup, list[AppUser]]] = []
            closing = await self._unread_streaks(
                "user_group", set(unread), {k for k, v in groups_members_map.items() if v is not None})
            for group_id in closing:
                user_group, group_name = unread[group_id]
                self.logger.error(
                    f"Group {group_name}: its members could not be read for {UNREAD_SYNCS_BEFORE_CLOSE} syncs in a row; "
                    "writing it with no members, so no one Jira removed keeps access"
                )
                closed_groups.append((user_group or AppUserGroup(
                    app_name=self.connector_name, connector_id=self.connector_id, source_user_group_id=group_id,
                    name=group_name or group_id, org_id=self.data_entities_processor.org_id,
                    description=f"Jira user group: {group_name or group_id}"), []))

            if self._user_read_unfinished:
                user_groups_batch = await self._without_stored_members("user_group", user_groups_batch)
            # After the short-read filter: the stored members it would keep are what the bound drops.
            user_groups_batch.extend(closed_groups)

            # One transaction per group, as the Confluence connector writes them: a large
            # site's groups in a single transaction (one user lookup per membership) outlive
            # the transaction timeout, and the rollback leaves the connector with no group.
            if user_groups_batch:
                for entry in user_groups_batch:
                    await self.data_entities_processor.on_new_user_groups([entry])
                    self._principals_stored[("user_group", entry[0].source_user_group_id)] = True
            else:
                self.logger.info("No groups with valid members to sync")
            # After the writes: the owner is told only what was saved.
            await self._tell_unread_closed(
                "user_group", {g.source_user_group_id: g.name for g, _ in closed_groups if not closing[g.source_user_group_id]},
                NotificationType.CONNECTOR_GROUP_SYNC_ERROR, "groups",
                "Their stored members were removed and they were saved with none, until a sync reads them in full.")

            # A list cut short may miss a group that took a name since: no name resolves then.
            self._group_ids_by_name = {} if fetch_failed else group_ids_by_name
            self._groups_complete = not fetch_failed
            return None if fetch_failed else groups_members_map

        except StoredAccessReadError:
            raise
        except Exception as e:
            self.logger.error(f"Error syncing user groups: {error_text(e)}")
            self._note_unread(None)
            await self._notify_group_sync_failed()
            return None

    async def _fetch_groups(self) -> tuple[list[dict[str, Any]], bool]:
        """
        Fetch all Jira groups using the bulk_get_groups API.

        Returns:
            (groups, fetch_failed) — fetch_failed is True when any page of the groups API
            failed (permission/API error), so ``groups`` may be only the pages before it;
            it is False when Jira simply has an empty group list.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        groups: list[dict[str, Any]] = []
        fetch_failed = False
        # Only a 403 means the account lacks Browse users and groups; a 401 is an auth/token
        # failure reported by the connection/sync-failed notification. Track it so the caller
        # notifies about a missing permission only for a genuine 403.
        self._group_bulk_forbidden = False
        self._group_fetch_interrupted = False
        start_at = 0
        max_results = GROUP_PAGE_SIZE

        while True:
            try:
                response = await self._call_with_retry(
                    lambda ds, start_at=start_at: ds.bulk_get_groups(
                        startAt=start_at,
                        maxResults=max_results
                    ),
                    ctx="listing groups",
                )

                if response.status != HttpStatusCode.OK.value:
                    self.logger.error("Failed to fetch groups: HTTP %s", response.status)
                    fetch_failed = True
                    self._group_fetch_interrupted = response.status not in (
                        HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value,
                    )
                    if not groups:
                        self._group_bulk_forbidden = (
                            response.status == HttpStatusCode.FORBIDDEN.value
                        )
                    # The groups past a refusal (403) are unknown, so every project's stored
                    # grants, the groups and roles they name, every stored group, and each
                    # project's roles are kept.
                    self._note_unread(response.status, ("projects", ""))
                    self._note_unread(response.status, ("user_groups", ""))
                    self._note_unread(response.status, ("project_role_ids", ""))
                    break

                groups_data = response.json()
                batch_groups = groups_data.get("values") if isinstance(groups_data, dict) else None
                if not isinstance(batch_groups, list) or not all(
                    isinstance(row, dict)
                    and isinstance(row.get("groupId"), str) and row["groupId"]
                    and isinstance(row.get("name"), str) and row["name"]
                    for row in batch_groups
                ):
                    # A missing or malformed list, or a malformed row, is not "no more groups":
                    # the groups it leaves out would look gone to a full sync's unlink.
                    self.logger.error(f"Group page at offset {start_at} is not a page of groups")
                    fetch_failed = True
                    self._note_unread(None)
                    break

                if not batch_groups:
                    break

                groups.extend(batch_groups)

                # isLast decides where the list ends; a short page is the end only without it.
                is_last = groups_data.get("isLast")
                if is_last is True or (is_last is None and len(batch_groups) < max_results):
                    break

                start_at += len(batch_groups)

            except Exception as e:
                self.logger.error(f"Error fetching groups at offset {start_at}: {error_text(e)}")
                fetch_failed = True
                self._note_unread(None)
                break

        self.logger.info(f"Fetched {len(groups)} total groups")
        return groups, fetch_failed

    async def _fetch_project_roles(
        self,
        project_key: str,
        user_by_email: dict[str, "AppUser"],
        user_by_account_id: dict[str, "AppUser"],
        groups_members_map: dict[str, Optional[list["AppUser"]]],
    ) -> tuple[str, list[tuple[AppRole, list["AppUser"]]], bool]:
        """Fetch a project's roles + actors and build ``(AppRole, members)`` tuples.

        Returns ``(project_key, roles, failed)``. A role that includes a group whose
        members could not be read is left out (keeping its stored members) and held in
        ``_roles_unread``: the caller marks its project as failed unless the unread bound
        closes it.
        """
        project_roles: list[tuple[AppRole, list[AppUser]]] = []
        role_skipped = False
        try:
            response = await self._call_with_retry(
                lambda ds: ds.get_project_roles(projectIdOrKey=project_key),
                ctx=f"roles for project {project_key}",
            )

            if response.status != HttpStatusCode.OK.value:
                self.logger.warning(f"Failed to fetch roles for project {project_key}: HTTP {response.status}")
                self._note_unread(response.status, ("project_roles", project_key))
                return project_key, project_roles, True

            roles_dict = response.json()
            if not isinstance(roles_dict, dict):
                # Not "no roles": the stored ones would look gone to a full sync's unlink.
                self.logger.warning(f"The role list of project {project_key} is not a mapping")
                self._note_unread(None)
                return project_key, project_roles, True

            if not roles_dict:
                self.logger.debug(f"No roles found for project {project_key}")
                return project_key, project_roles, False

            for role_name, role_url in roles_dict.items():
                try:
                    if role_name == ATLASSIAN_ADDONS_PROJECT_ROLE:
                        continue

                    role_id = role_url.rstrip('/').split('/')[-1]
                    self._role_ids.setdefault(project_key, {})[role_name] = role_id

                    role_response = await self._call_with_retry(
                        lambda ds, role_id=role_id: ds.get_project_role(
                            projectIdOrKey=project_key,
                            id=int(role_id),
                            excludeInactiveUsers=True,
                        ),
                        ctx=f"role {role_name} for project {project_key}",
                    )

                    if role_response.status != HttpStatusCode.OK.value:
                        # The role keeps its stored members; it is not "gone".
                        self.logger.warning(f"  {project_key}: Failed to fetch role {role_name}: {role_response.status}")
                        self._note_unread(role_response.status, ("role", f"{project_key}_{role_id}"))
                        role_skipped = True
                        continue

                    role_data = role_response.json()
                    actors = role_data.get("actors", [])
                    role_name_display = role_data.get("name", role_name)

                    app_role = AppRole(
                        app_name=self.connector_name,
                        connector_id=self.connector_id,
                        source_role_id=f"{project_key}_{role_id}",
                        name=f"{project_key} - {role_name_display}",
                        org_id=self.data_entities_processor.org_id,
                        source_created_at=None,
                        source_updated_at=None,
                    )

                    member_users, unreadable_group = self._role_actor_members(
                        f"{project_key}/{role_name}", actors, user_by_email, user_by_account_id, groups_members_map)

                    if unreadable_group:
                        # Saving the role now would drop that group's members from it. The group
                        # read already decided whether this sync is incomplete; the kept role is
                        # noted as seen either way.
                        self.logger.warning(
                            f"  {project_key}: Keeping the stored members of role {role_name}: "
                            f"members of group '{unreadable_group}' could not be read"
                        )
                        self._kept_after_refusal.append(("role", f"{project_key}_{role_id}"))
                        self._roles_unread.append((project_key, app_role, member_users, unreadable_group))
                        continue

                    project_roles.append((app_role, member_users))

                except Exception as role_error:
                    self.logger.error(
                        f"  {project_key}: Error processing role {role_name}: {error_text(role_error)}"
                    )
                    self._note_unread(None)
                    role_skipped = True
                    continue

            return project_key, project_roles, role_skipped

        except Exception as project_error:
            self.logger.error(f"Error syncing roles for project {project_key}: {error_text(project_error)}")
            self._note_unread(None)
            return project_key, project_roles, True

    async def _unread_streaks(self, kind: str, unread: set[str], read: set[str]) -> dict[str, bool]:
        """Count, per ``kind`` (``user_group`` or ``role``), the syncs in a row that left each one unread, saved across
        syncs; one read in full starts again at none and is told again if it closes later. Returns those unread for
        ``UNREAD_SYNCS_BEFORE_CLOSE`` syncs or more, each with whether the owner was told (``_tell_unread_closed``): a
        transient failure keeps the stored members, a lasting one does not. When the count cannot be read or saved, nothing
        is closed this sync and the group and role sync goes on."""
        try:
            state = (await self.issues_sync_point.read_sync_point(UNREAD_STREAKS_KEY)) or {}
            try:
                streaks = json.loads(state.get(kind) or "{}")
            except (TypeError, ValueError):
                streaks = {}
            if not isinstance(streaks, dict):
                streaks = {}
            told = set(self._told_unread_closed(state, kind))
            now = {k: v for k, v in streaks.items() if k not in read and isinstance(v, int)}
            now.update({k: now.get(k, 0) + 1 for k in unread})
            told_now = told - read
            if now != streaks or told_now != told:
                await self.issues_sync_point.update_sync_point(UNREAD_STREAKS_KEY, {
                    **state, kind: json.dumps(now, sort_keys=True), f"{kind}_told": json.dumps(sorted(told_now))})
        except Exception as e:
            self.logger.warning(f"Could not count the syncs that left a {kind} unread: {error_text(e)}")
            return {}
        return {k: k in told_now for k in unread if now[k] >= UNREAD_SYNCS_BEFORE_CLOSE}

    @staticmethod
    def _told_unread_closed(state: dict[str, Any], kind: str) -> list[str]:
        try:
            told = json.loads(state.get(f"{kind}_told") or "[]")
        except (TypeError, ValueError):
            told = []
        return [str(t) for t in told] if isinstance(told, list) else []

    async def _tell_unread_closed(
        self, kind: str, names: dict[str, str], notification_type: NotificationType, what: str, outcome_text: str,
    ) -> None:
        """Tell the connector's owner which groups or roles a sync closed (``_unread_streaks``), once each: an id is marked
        told only after the notice was sent, so a notice that was not sent goes out with the next close."""
        if not names:
            return
        listed = sorted(names.values())
        preview = ", ".join(listed[:10]) + (f", and {len(listed) - 10} more" if len(listed) > 10 else "")
        outcome = await self.notify_and_wait(
            type=notification_type,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title(f"stopped keeping the stored members of {what} it could not read"),
            message=(
                f"Jira {what} whose members could not be read for {UNREAD_SYNCS_BEFORE_CLOSE} syncs in a row: {preview}. "
                f"{outcome_text} So no one Jira removed from them keeps access through them."
            ),
        )
        if outcome is not NotificationOutcome.SENT:
            self.logger.info("The notice of closed %s was not delivered (%s); the next close sends it", what, outcome.value)
            return
        try:
            state = (await self.issues_sync_point.read_sync_point(UNREAD_STREAKS_KEY)) or {}
            told = sorted({*self._told_unread_closed(state, kind), *names})
            await self.issues_sync_point.update_sync_point(UNREAD_STREAKS_KEY, {**state, f"{kind}_told": json.dumps(told)})
        except Exception as e:
            self.logger.warning(f"Could not record that the closed {what} were notified: {error_text(e)}")

    @staticmethod
    def _role_actor_group_name(actor: dict[str, Any]) -> Optional[str]:
        group = actor.get("actorGroup") if isinstance(actor.get("actorGroup"), dict) else {}
        return group.get("name") or actor.get("name") or actor.get("displayName")

    def _role_actor_group_id(self, actor: dict[str, Any]) -> Optional[str]:
        """A group actor's id: ``actorGroup.groupId``, where Get project role for project documents it ("As a group's name can
        change, use of `groupId` is recommended to identify the group.",
        https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-project-roles/), else one given beside it or the
        id its name resolves to."""
        group = actor.get("actorGroup") if isinstance(actor.get("actorGroup"), dict) else {}
        return group.get("groupId") or actor.get("groupId") or self._group_ids_by_name.get(self._role_actor_group_name(actor) or "")

    def _role_actor_members(
        self, where: str, actors: list[dict[str, Any]], user_by_email: dict[str, AppUser],
        user_by_account_id: dict[str, AppUser], groups_members_map: dict[str, Optional[list[AppUser]]],
    ) -> tuple[list[AppUser], Optional[str]]:
        """A project role's members from its actors: users by account, then email; groups from ``groups_members_map``.
        Returns ``(members, the first group whose members are not known)``: one not read, without an id, or outside
        ``groups_members_map``. With a group named, the members are the others' only and the caller treats the role as
        unread."""
        member_users: list[AppUser] = []
        unknown: Optional[str] = None
        for actor in actors:
            actor_type = actor.get("type", "")
            if actor_type == ROLE_ACTOR_TYPE_USER:
                actor_user = actor.get("actorUser", {})
                account_id = actor_user.get("accountId")
                email = actor_user.get("emailAddress")
                user = user_by_account_id.get(account_id) if account_id else None
                if not user and email:
                    user = user_by_email.get(email.lower())
                if user:
                    member_users.append(user)
                else:
                    self.logger.debug(f"  {where}: User not found - accountId={account_id}")
            elif actor_type == ROLE_ACTOR_TYPE_GROUP:
                if _is_app_group(self._role_actor_group_name(actor)):
                    continue  # left out of the group read on purpose (``_process_group``): app accounts, not people
                # ProjectRoleGroup requires no field: a group with no id, or one outside the groups read, has members
                # unknown, which is never "no members".
                group_id = self._role_actor_group_id(actor)
                group_members = groups_members_map.get(group_id) if group_id else None
                if group_members is None:
                    unknown = unknown or group_id or actor.get("name") or actor.get("displayName") or "a group with no id"
                    continue
                member_users.extend(group_members)
        return member_users, unknown

    async def _sync_project_roles(
        self,
        project_keys: list[str],
        jira_users: list[AppUser],
        groups_members_map: dict[str, Optional[list[AppUser]]] = None
    ) -> None:
        """
        Sync project roles as AppRole entities.
        groups_members_map: Mapping of group_id/name -> list of AppUser members (from _sync_user_groups);
            None marks a group whose members could not be read.
        """
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        if groups_members_map is None:
            groups_members_map = {}
        # Role names from this read only: one an earlier sync read may since belong to another role (renamed).
        self._role_ids = {}
        self._role_members = {}  # a role this read leaves unread is unknown to level readers (``_group_members``)
        if await self._copies_no_source_access():
            return

        self.logger.info(f"Syncing project roles for {len(project_keys)} projects...")

        # Build email -> AppUser lookup for fast member resolution
        user_by_email: dict[str, AppUser] = {
            user.email.lower(): user
            for user in jira_users
            if user.email
        }

        # Also build accountId -> AppUser lookup (``_member_directory``)
        listed, user_by_account_id = self._member_directory(jira_users)

        roles_to_sync: list[tuple[AppRole, list[AppUser]]] = []
        total_roles = 0
        total_members = 0
        failed_project_keys: list[str] = []
        self._roles_unread = []

        # Fetch each project's roles concurrently (read-only); batch the single write below.
        role_fetch_results = await self._map_bounded(
            project_keys,
            lambda pk: self._fetch_project_roles(
                pk, user_by_email, user_by_account_id, groups_members_map
            ),
        )
        for project_key, project_roles, failed in role_fetch_results:
            if failed:
                failed_project_keys.append(project_key)
            roles_to_sync.extend(project_roles)
            # The members read, before a short user read keeps a role's stored ones in the graph.
            self._role_members.update({role.source_role_id: members for role, members in project_roles})
            total_roles += len(project_roles)
            total_members += sum(len(members) for _, members in project_roles)
        closed = await self._unread_streaks(
            "role", {role.source_role_id for _, role, _, _ in self._roles_unread}, {role.source_role_id for role, _ in roles_to_sync})
        closed_roles: list[tuple[AppRole, list[AppUser]]] = []
        for project_key, role, members, group in self._roles_unread:
            if role.source_role_id not in closed:
                # Its stored members are kept this sync, as the failure notice says.
                if project_key not in failed_project_keys:
                    failed_project_keys.append(project_key)
                continue
            # Its level readers stay unknown (no ``_role_members`` entry): issues that read through it wait.
            self.logger.error(
                f"Role {role.name}: the members of its group '{group}' could not be read for {UNREAD_SYNCS_BEFORE_CLOSE} "
                "syncs in a row; writing it with the members that were read, so no one Jira removed keeps access"
            )
            closed_roles.append((role, members))

        if failed_project_keys:
            preview = ", ".join(failed_project_keys[:10])
            if len(failed_project_keys) > 10:
                preview = f"{preview}, and {len(failed_project_keys) - 10} more"
            self.logger.warning(
                "Project role sync failed for %s/%s projects: %s",
                len(failed_project_keys), len(project_keys), preview,
            )
            await self.notify(
                type=NotificationType.CONNECTOR_ROLE_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("couldn't sync project roles"),
                message=(
                    f"Couldn't sync roles for: {preview}. "
                    "This is usually because the connector's Jira account lacks Administer Projects "
                    "on those projects, but can also be temporary rate limiting — existing roles are "
                    "preserved and will retry next sync."
                ),
            )

        if self._user_read_unfinished:
            roles_to_sync = await self._without_stored_members("role", roles_to_sync)
        # After the short-read filter: the stored members it would keep are what the bound drops.
        roles_to_sync.extend(closed_roles)

        # Step 4: Sync all roles in batch
        if roles_to_sync:
            await self.data_entities_processor.on_new_app_roles([(role, _listed(m, listed)) for role, m in roles_to_sync])
            self._principals_stored.update({("role", role.source_role_id): True for role, _ in roles_to_sync})
            self.logger.info(
                f"Synced {total_roles} project roles with {total_members} direct user members"
            )
        else:
            self.logger.info("No project roles to sync")
        # After the write: the owner is told only what was saved.
        await self._tell_unread_closed(
            "role", {role.source_role_id: role.name for role, _ in closed_roles if not closed[role.source_role_id]},
            NotificationType.CONNECTOR_ROLE_SYNC_ERROR, "project roles",
            "They were saved with the members read this sync; the members of the group that could not be read stay out "
            "until a sync reads it in full.")

    async def _sync_project_lead_roles(
        self,
        raw_projects: list[dict[str, Any]],
        jira_users: list[AppUser]
    ) -> None:
        """
        Sync project lead as AppRole for each project.
        """
        if await self._copies_no_source_access():
            return

        # Build accountId -> AppUser lookup (``_member_directory``)
        listed, user_by_account_id = self._member_directory(jira_users)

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
                    lead_account_id = lead_data.get("accountId")

                    if lead_account_id:
                        # Find the lead user in synced users
                        lead_user = user_by_account_id.get(lead_account_id)

                        if not lead_user and self._user_read_unfinished:
                            unresolved_leads[app_role.source_role_id] = (project_key, project.get("id"))
                        if not lead_user:
                            # Listed by a full read, with product access known: the account is deactivated, without
                            # product access or matches no PipesHub user. Otherwise it may only be unread or missing.
                            explained = (
                                self._directory_read_complete() and self._licensed_account_ids is not None
                                and lead_account_id in self._seen_account_ids
                            )
                            self.logger.log(
                                logging.INFO if explained else logging.WARNING,
                                f"Project lead {lead_account_id} not found in synced users for {project_key}",
                            )
                    else:
                        self.logger.warning(f"No accountId for project lead in {project_key}")
                else:
                    self.logger.debug(f"No lead for project {project_key} - syncing role to clean up old edges")

                # Always sync the role (even with empty members list) to ensure old edges are deleted
                members = [lead_user] if lead_user else []
                lead_roles_to_sync.append((app_role, members))
                total_leads += 1


            except Exception as lead_error:
                self._kept_unread_access = True
                self.logger.error(f"Error processing lead for project {project.get('key')}: {error_text(lead_error)}")
                continue

        # A lead not read (its project failed, or the short user list lacks them) is unknown to level readers.
        self._role_members = {k: v for k, v in self._role_members.items() if not k.endswith("_projectLead")}
        self._role_members.update({role.source_role_id: members for role, members in lead_roles_to_sync
                                   if role.source_role_id not in unresolved_leads})
        if unresolved_leads:
            lead_roles_to_sync = await self._without_unresolved_stored_leads(lead_roles_to_sync, unresolved_leads)

        # Sync all project lead roles in batch
        if lead_roles_to_sync:
            await self.data_entities_processor.on_new_app_roles([(role, _listed(m, listed)) for role, m in lead_roles_to_sync])
        else:
            self.logger.info("No project leads to sync")

    async def _load_issue_security(self, project_key: str, *, cached: bool = True) -> IssueSecurityContext:
        """Read the project's issue security scheme and its level members.

        Two calls per project, and one members read per distinct scheme per sync. A read that
        fails leaves ``knowledge`` UNKNOWN (``defer_checkpoint`` when it may succeed on retry),
        so a leveled issue is closed rather than opened to the project. ``cached=False`` reads
        the members afresh and leaves the sync's cache alone (the reindex path runs between syncs).
        """
        if not self._enforces_issue_security:
            return IssueSecurityContext(knowledge=SchemeKnowledge.NONE, enforce=False)
        if await self._copies_no_source_access():
            # Not "no scheme" (that re-reads every stored issue and saves an empty level map): nothing read, nothing
            # changed. Holders unknown ("?"), so the first licensed read re-reads what they name.
            return IssueSecurityContext(knowledge=SchemeKnowledge.NONE, enforce=False, unlicensed=True, browse_holders=None)
        response = await self._call_with_retry(
            lambda ds: ds.get_project_issue_security_scheme(projectKeyOrId=project_key),
            ctx=f"reading the issue security scheme of {project_key}",
        )
        try:
            body = response.json()
        except Exception:
            body = None
        knowledge, scheme_id = classify_scheme_response(response.status, body)
        context = IssueSecurityContext(
            knowledge=knowledge,
            scheme_id=scheme_id,
            group_names_are_ids=False,  # GroupName.groupId "uniquely identifies the group"; a name may be another's id
            scheme_forbidden=response.status == HttpStatusCode.FORBIDDEN.value,
            defer_checkpoint=http_status_is_transient(response.status),
            read_status=response.status if knowledge == SchemeKnowledge.UNKNOWN else None,
            scope_refused=knowledge == SchemeKnowledge.UNKNOWN and refuses_a_scope(body),
        )
        if knowledge != SchemeKnowledge.PRESENT or scheme_id is None:
            return context
        context.level_names = {
            str(level["id"]): str(level.get("name") or level["id"])
            for level in body.get("levels") or [] if isinstance(level, dict) and level.get("id") is not None
        } if isinstance(body.get("levels"), list) else {}
        if scheme_has_no_levels(body):
            context.members_readable = True
            return context
        members = self._scheme_members.get(scheme_id) if cached else None
        if members is None:
            refused: list[bool] = []

            async def fetch_page(start_at: int) -> tuple[int, dict[str, Any] | None]:
                resp = await self._call_with_retry(
                    lambda ds: ds.get_security_level_members(
                        schemeId=[scheme_id], startAt=str(start_at), maxResults="100",
                        expand="user,group,projectRole",
                    ),
                    ctx=f"reading issue security level members of scheme {scheme_id}",
                )
                page = self._safe_json_parse(resp, "issue security level members")
                refused.append(refuses_a_scope(page))
                return resp.status, page

            status, values = await collect_paged_values(fetch_page)
            if values is None:
                context.defer_checkpoint = http_status_is_transient(status)
                context.read_status = status
                context.scope_refused = bool(refused and refused[-1])
                return context  # members_readable stays False: leveled issues are closed
            members = (True, index_members(values))
            if cached:
                self._scheme_members[scheme_id] = members
        # A group holder is "`parameter` : group name, `value` : group ID" (api-group-permission-schemes): one with no id is
        # resolved by name to the group listed with it, or to no group, never granted by its name (``_by_group_id``).
        context.members_readable = members[0]
        context.members_by_level = {lid: self._by_group_id(holders) for lid, holders in members[1].items()}
        context.custom_field_ids = custom_field_ids_from_members(context.members_by_level)
        return context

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
                payload={"redirect_link": None},
            )

    def _level_readers(
        self, security: IssueSecurityContext, project_key: str, users: dict[str, AppUser],
    ) -> dict[str, frozenset[tuple[str, str]] | None]:
        """Each level's readers through its same-on-every-issue holders, from the members last saved."""
        out: dict[str, frozenset[tuple[str, str]] | None] = {}
        for level_id, holders in security.members_by_level.items():
            grants, skipped = level_group_grants(
                self._by_group_id(holders), project_key=project_key, user_by_id=users, app_roles_mapping=self._level_roles_by_id())
            # A user holder outside the directory reads nothing, so it leaves the others known; any other holder skipped
            # (an unmapped application role) may hold anyone, which a level that holds ``anyone`` already does.
            out[level_id] = None if set(skipped) - {HOLDER_USER} and not _holds_anyone(grants) else level_readers(
                grants, self._group_members, self._role_members)
        return out

    @staticmethod
    def _field_group_levels(security: IssueSecurityContext) -> list[str]:
        """The levels where a group picker can make someone Browse names on an issue read it alone (``_reads_alone``): a
        ``groupCustomField`` holder, in a project whose Browse holders name people on each issue."""
        if not security.browse_holders:
            return []
        return sorted(lid for lid, holders in security.members_by_level.items()
                      if any(isinstance(h, dict) and h.get("type") == HOLDER_GROUP_FIELD for h in holders))

    async def _save_field_groups(
        self, project_key: str, field_levels: list[str], stored: dict[str, Any], *, every_issue: bool, reread_levels: set[str],
    ) -> None:
        """Save, per level of ``field_levels``, the groups the group pickers of its issues select with a digest of their
        members, so the next sync reads the level's issues again when one of those groups changes (and only then).
        A level whose every stored issue was read this sync holds only the groups seen; any other adds them to those
        saved. After a failed issue the saved digests stay and a group first seen is saved unread, so the next sync
        reads the level again."""
        to_save: dict[str, dict[str, str]] = {}
        for lid in field_levels:
            kept = stored.get(lid) if isinstance(stored.get(lid), dict) else {}
            seen = self._field_groups_seen.get(lid, set())
            if self._issue_build_failures:
                to_save[lid] = {**dict.fromkeys(seen, "?"), **kept}
                continue
            groups = seen if every_issue or lid in reread_levels else {*kept, *seen}
            to_save[lid] = {gid: group_members_digest(self._group_members.get(gid, [] if self._groups_complete else None))
                            for gid in sorted(groups)}
        if to_save != stored:
            await self._update_project_sync_checkpoint(project_key, level_field_groups=json.dumps(to_save, sort_keys=True))

    def _by_group_id(self, holders: list[Any], names: dict[str, str] | None = None) -> list[Any]:
        """A level's holders with each group named only by its name resolved to its id (``names``, by default this sync's
        ``_group_ids_by_name``): members are held by group id, and a name may equal another group's id. One that does not
        resolve names no group read."""
        names = self._group_ids_by_name if names is None else names
        out = []
        for holder in holders:
            if isinstance(holder, dict) and holder.get("type") == HOLDER_GROUP and not holder.get("value"):
                name = str(holder.get("parameter") or "")
                out.append({**holder, "value": names.get(name) or f"{_UNRESOLVED_GROUP}{name}"})
            else:
                out.append(holder)
        return out

    def _level_roles_by_id(self, names: dict[str, str] | None = None) -> dict[str, list[dict[str, Any]]]:
        """``_level_roles`` with each group named only by its name resolved to its id, as ``_by_group_id``."""
        names = self._group_ids_by_name if names is None else names
        return {key: [g if g.get("groupId") else {**g, "groupId": names.get(str(g.get("name") or ""))
                                                  or f"{_UNRESOLVED_GROUP}{g.get('name')}"} for g in groups]
                for key, groups in self._level_roles.items()}

    async def _reindex_level_readers(
        self, security: IssueSecurityContext, project_key: str, synced: dict[str, AppUser], level_id: str | None,
        fields: dict[str, Any] | None = None,
    ) -> set[str]:
        """Add the readers of ``level_id`` (``_level_readers``) to ``security`` for a reindex, from members read now: the
        sync's are as old as the last sync, and a person Jira removed since must not read an issue alone through them.

        Only the level of the issue being reindexed, and only while Browse names people on each issue: level readers are read
        by nothing else (``_reads_alone``, which returns at once without such holders), so any other read changes no access.
        The groups, project roles and project lead the level names are read again, each once per reindex, from the accounts
        a sync would hold (``_member_directory``) and as the sync resolves them (``_role_actor_members``, the lead's account),
        groups at most ``REINDEX_GROUP_READS`` per project. One not read in full, or a group past the cap (a role's too), is
        unknown: its level grants no one alone (``LEVEL_MEMBERS_UNREAD``), and the issue waits for the next sync, as is a group
        named only by its name: the names held are the last sync's, and Jira may have given that name to another group since.
        The sync's member maps are left as they are. The groups the issue's group pickers select for the level are read the same way
        (``group_members``); returns their ids."""
        if not security.browse_holders or level_id not in security.members_by_level:
            return set()
        users = {**{u.source_user_id: u for u in self._listed_without_email() if u.source_user_id}, **synced}
        for entry in field_group_entries(security.members_by_level[level_id], fields or {}):
            if _is_app_group(entry.get("name")) and isinstance(entry.get("groupId"), str) and entry["groupId"]:
                # As the sync leaves it out of every group read: no member, and nothing read.
                security.reindex_groups.setdefault(entry["groupId"], [])
        picked, _ = field_group_ids(security.members_by_level[level_id], fields or {})
        for group_id in sorted(picked):
            await self._reindex_group_members(security, group_id, users)
        security.group_members = security.reindex_groups
        if security.level_readers is None:
            security.level_readers = {}
        if level_id in security.level_readers:
            return picked
        grants, skipped = level_group_grants(
            self._by_group_id(security.members_by_level[level_id], {}), project_key=project_key,
            user_by_id=self._grant_directory(synced), app_roles_mapping=self._level_roles_by_id({}))
        if set(skipped) - {HOLDER_USER} and not _holds_anyone(grants):
            security.level_readers[level_id] = None
            return picked
        for grant in grants:
            if grant.entity_type == EntityType.GROUP:
                await self._reindex_group_members(security, str(grant.external_id), users)
            elif grant.entity_type == EntityType.ROLE and str(grant.external_id) not in security.reindex_roles:
                security.reindex_roles[str(grant.external_id)] = await self._reindex_role_members(
                    security, project_key, str(grant.external_id), users)
        security.level_readers[level_id] = level_readers(grants, security.reindex_groups, security.reindex_roles)
        return picked

    async def _reindex_group_members(
        self, security: IssueSecurityContext, group_id: str, users: dict[str, AppUser],
    ) -> list[AppUser] | None:
        """A group's members for a reindex, read once (``reindex_groups``). None when not read in full or past the cap."""
        groups = security.reindex_groups
        if group_id not in groups:
            if len(groups) >= REINDEX_GROUP_READS or group_id.startswith(_UNRESOLVED_GROUP):
                return None
            try:
                ids, ok = await self._fetch_group_members(group_id, group_id, note=False)
            except Exception as e:
                self.logger.warning(f"Could not read the members of group {group_id} for a reindex: {error_text(e)}")
                ok = False
            groups[group_id] = [users[i] for i in ids if i in users] if ok else None
        return groups[group_id]

    async def _reindex_role_members(
        self, security: IssueSecurityContext, project_key: str, role_id: str, users: dict[str, AppUser],
    ) -> list[AppUser] | None:
        """The members of a level's role (``<key>_<role id>``) or project lead (``<key>_projectLead``) for a reindex, as
        ``_fetch_project_roles`` and ``_sync_project_lead_roles`` read them. None when not read in full. Get project: "the
        project description, issue types, and project lead are included in all responses by default"; Get project role for
        project returns "a project role's details and actors associated with the project"
        (https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-projects/, .../api-group-project-roles/)."""
        try:
            if role_id == f"{project_key}_projectLead":
                response = await self._call_with_retry(
                    lambda ds: ds.get_project(projectIdOrKey=project_key, expand="lead"), ctx=f"lead of project {project_key}")
                body = response.json() if response.status == HttpStatusCode.OK.value else None
                if not isinstance(body, dict):
                    self._warn_reindex_read_failed(f"Get project {project_key}", response)
                    return None
                lead = body.get("lead") if isinstance(body.get("lead"), dict) else {}
                return [users[lead["accountId"]]] if lead.get("accountId") in users else []
            response = await self._call_with_retry(
                lambda ds: ds.get_project_role(
                    projectIdOrKey=project_key, id=int(role_id.removeprefix(f"{project_key}_")), excludeInactiveUsers=True),
                ctx=f"role {role_id} for a reindex")
            body = response.json() if response.status == HttpStatusCode.OK.value else None
            actors = body.get("actors") if isinstance(body, dict) else None
            if not isinstance(actors, list):
                self._warn_reindex_read_failed(f"Get project role {role_id}", response)
                return None
            actor_groups = {gid: await self._reindex_group_members(security, gid, users) for actor in actors
                            if isinstance(actor, dict) and actor.get("type") == ROLE_ACTOR_TYPE_GROUP
                            and not _is_app_group(self._role_actor_group_name(actor))
                            and (gid := self._role_actor_group_id(actor))}
            members, unread = self._role_actor_members(
                f"{project_key}/{role_id}", [a for a in actors if isinstance(a, dict)],
                {u.email.lower(): u for u in users.values() if u.email}, users, actor_groups)
            if unread:
                self.logger.warning(f"Role {role_id} for a reindex: the members of its group {unread} are not known")
                return None
            return members
        except Exception as e:
            self.logger.warning(f"Could not read the members of {role_id} for a reindex: {error_text(e)}")
            return None

    def _warn_reindex_read_failed(self, operation: str, response: Any) -> None:  # noqa: ANN401
        """Log a read a reindex could not use: the operation, its HTTP status and Jira's own error messages
        (ErrorCollection.errorMessages, https://developer.atlassian.com/cloud/jira/platform/rest/v3/intro/#status-codes),
        masked (``redact_error_for_log``) with any address in them replaced. ``errors`` is left out: it echoes input values."""
        try:
            messages = response.json().get("errorMessages")
        except Exception:
            messages = None
        text = "; ".join(m for m in messages if isinstance(m, str)) if isinstance(messages, list) else ""
        self.logger.warning(
            "%s for a reindex: HTTP %s %s; its level grants no one alone until the next sync", operation,
            getattr(response, "status", None), _EMAIL_IN_TEXT.sub("[email]", redact_error_for_log(text, max_len=300)),
        )

    def _plan_level_reread(
        self, security: IssueSecurityContext, stored: dict[str, str] | None, *, is_new_project: bool,
    ) -> tuple[str | None, list[str] | None, dict[str, str]]:
        return plan_level_reread(
            security, stored, is_new_project=is_new_project, app_roles_mapping=self._level_roles, split=True,
        )

    async def _write_level_groups(
        self, project_id: str, project_key: str, security: IssueSecurityContext, level_ids: list[str],
        user_by_account_id: dict[str, AppUser],
    ) -> None:
        """Write the record group of each level: its holders that name the same people on every
        issue, once (``level_group_grants``). A level the scheme no longer lists is written with
        none, so its issues close at once. One write per level, whatever the number of its issues."""
        groups = await self._level_group_entries(project_id, project_key, security, [(lid, None) for lid in level_ids],
                                                 user_by_account_id)
        if groups:
            await self.data_entities_processor.on_new_record_groups(groups)

    async def _level_group_entries(
        self, project_id: str, project_key: str, security: IssueSecurityContext, levels: list[tuple[str, set[str] | None]],
        user_by_account_id: dict[str, AppUser],
    ) -> list[tuple[RecordGroup, list[Permission]]]:
        """The record groups ``_write_level_groups`` writes, one per ``(level, picked)``. With ``picked``, the record group
        of the level's issues whose group pickers select those groups (``picker_group_external_id``): the same holders, and
        those groups."""
        groups: list[tuple[RecordGroup, list[Permission]]] = []
        for level_id, picked in levels:
            # As the readers resolve them (``_level_readers``), so the group grants the people they match.
            grants, skipped = level_group_grants(
                self._by_group_id(security.members_by_level.get(level_id, [])), project_key=project_key,
                user_by_id=user_by_account_id, app_roles_mapping=self._level_roles_by_id(),
            )
            external_id = picker_group_external_id(project_id, level_id, picked) if picked \
                else level_group_external_id(project_id, level_id)
            if not self._groups_complete and any(
                    g.entity_type == EntityType.GROUP and str(g.external_id).startswith(_UNRESOLVED_GROUP) for g in grants) and \
                    await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, external_id) is not None:
                # A group named only by its name, with the group list not read in full: unknown, not gone. The stored group
                # keeps its grants until a sync reads the list.
                await self.data_entities_processor.note_kept_record_group(self.connector_id, external_id)
                continue
            grants += [Permission(entity_type=EntityType.GROUP, external_id=gid, type=PermissionType.READ)
                       for gid in sorted(picked or ()) if gid not in {g.external_id for g in grants}]
            if skipped:
                self.logger.warning(
                    f"Security level {level_id} of {project_key}: holders of type {skipped} were not granted")
                # Only an unfinished user read leaves a user holder unknown; a role holder resolves (or not) from the role
                # list the levels apply (``roles_for_levels``), so past its bound the group drops the roles' groups.
                if self._user_read_unfinished and HOLDER_USER in skipped and await \
                        self.data_entities_processor.get_record_group_by_external_id(self.connector_id, external_id) is not None:
                    # A holder unread is not out of the level: the stored group keeps its grants, seen by a full sync.
                    await self.data_entities_processor.note_kept_record_group(self.connector_id, external_id)
                    continue
            groups.append((RecordGroup(
                id=str(uuid4()),
                org_id=self.data_entities_processor.org_id,
                external_group_id=external_id,
                parent_external_group_id=project_id,
                connector_id=self.connector_id,
                connector_name=self.connector_name,
                name=f"Security level: {security.level_names.get(level_id, level_id)}",
                group_type=RecordGroupType.PROJECT,
                # RESTRICTED under its project: a reader needs a grant here and to browse the project.
                inherit_permissions=True,
                access_rule=AccessRule.RESTRICTED,
                access_only=True,  # its issues are listed where they are filed, not under it
            ), grants))
        return groups

    async def _ensure_level_group(
        self, project_id: str, project_key: str, security: IssueSecurityContext, level_id: str | None,
        user_by_account_id: dict[str, AppUser],
    ) -> list[str]:
        """Outside a sync: write the level's record group with the holders read now, as a sync does (a level added
        since, or holders changed since: the issue inherits the group). Returns the holder types its grants would
        skip, so the caller keeps the stored record rather than write a partial audience (application roles are
        read by the sync). A group named only by its name is left to the sync too: the names held are the last sync's."""
        grants, skipped = level_group_grants(
            self._by_group_id(security.members_by_level.get(level_id or "", []), {}), project_key=project_key,
            user_by_id=user_by_account_id, app_roles_mapping=self._level_roles_by_id({}),
        )
        if any(g.entity_type == EntityType.GROUP and str(g.external_id).startswith(_UNRESOLVED_GROUP) for g in grants):
            skipped = [*skipped, HOLDER_GROUP]
        if not skipped and level_id:
            await self._write_level_groups(project_id, project_key, security, [level_id], user_by_account_id)
        return skipped

    async def _ensure_picker_group(
        self, record: Record, project_id: str, project_key: str, security: IssueSecurityContext, fields: dict[str, Any],
        user_by_account_id: dict[str, AppUser], *, once: bool = True,
    ) -> None:
        """Write the record group a leveled issue inherits when its group pickers select groups (``picker_group_external_id``)
        before the issue is written; ``once`` per project sync."""
        level_id = read_security_level(fields)[1]
        picked, _ = field_group_ids(security.members_by_level.get(level_id or "", []), fields)
        if not level_id or not picked or record.access_group_external_id != picker_group_external_id(project_id, level_id, picked):
            return
        self._picker_groups_used.add(record.access_group_external_id)
        if once and record.access_group_external_id in self._picker_groups_written:
            return
        await self._write_picker_groups(project_id, project_key, security, [(level_id, sorted(picked))], user_by_account_id)

    async def _write_picker_groups(
        self, project_id: str, project_key: str, security: IssueSecurityContext, picks: list[tuple[str, list[str]]],
        user_by_account_id: dict[str, AppUser],
    ) -> None:
        """Write the record group of each ``(level, picked groups)`` (``picker_group_external_id``), one write per level: the
        level's holders that name the same people on every issue and those groups, or no grant when the level no longer
        gives one (``_field_group_levels``)."""
        field_levels = self._field_group_levels(security)
        by_level: dict[str, list[list[str]]] = {}
        for level_id, group_ids in picks:
            by_level.setdefault(level_id, []).append(list(group_ids))
        for level_id, picked in by_level.items():
            if level_id in field_levels:
                groups = await self._level_group_entries(
                    project_id, project_key, security, [(level_id, set(gids)) for gids in picked], user_by_account_id)
            else:
                groups = [(RecordGroup(
                    id=str(uuid4()), org_id=self.data_entities_processor.org_id,
                    external_group_id=picker_group_external_id(project_id, level_id, set(gids)),
                    parent_external_group_id=project_id, connector_id=self.connector_id, connector_name=self.connector_name,
                    name=f"Security level: {security.level_names.get(level_id, level_id)}", group_type=RecordGroupType.PROJECT,
                    inherit_permissions=True, access_rule=AccessRule.RESTRICTED, access_only=True,
                ), []) for gids in picked]
            if groups:
                await self.data_entities_processor.on_new_record_groups(groups)
            if level_id in field_levels:
                for gids in picked:
                    self._picker_groups_written[picker_group_external_id(project_id, level_id, set(gids))] = (level_id, gids)

    async def _save_picker_groups(
        self, project_key: str, stored: list[tuple[str, list[str]]], *, every_issue: bool, reread_levels: set[str],
    ) -> None:
        """Save the record groups of picked groups the next sync writes before any issue (``_write_picker_groups``): those
        written with grants this sync, less one no issue inherits now when every stored issue of its level was written. After
        a failed issue every saved one stays, so one a failed issue may still inherit is written again (or closed)."""
        keep = {(lid, tuple(gids)) for ext, (lid, gids) in self._picker_groups_written.items()
                if ext in self._picker_groups_used or not (every_issue or lid in reread_levels)}
        if self._issue_build_failures:
            keep |= {(lid, tuple(gids)) for lid, gids in stored}
            keep |= {(lid, tuple(gids)) for lid, gids in self._picker_groups_written.values()}
        to_save = sorted([lid, list(gids)] for lid, gids in keep)
        if to_save != sorted([lid, gids] for lid, gids in stored):
            await self._update_project_sync_checkpoint(project_key, picker_groups=json.dumps(to_save))

    async def _record_security_levels(
        self, project_key: str, levels: dict[str, str], *, force: bool = False,
    ) -> None:
        """Save the level map only after a clean walk, so a failed one repeats next sync.
        ``force`` saves a retry marker, which only ever asks for more re-reading."""
        if force or not self._issue_build_failures:
            await self._update_project_sync_checkpoint(
                project_key, security_levels=json.dumps(levels, sort_keys=True)
            )

    def _product_access_groups(self) -> list[str] | None:
        """Ids of the groups that give Jira product access, or None when they could not be read in full."""
        if self._app_roles_unread or self._app_roles_forbidden or not self._app_roles_mapping:
            return None
        return sorted({str(g["groupId"]) for groups in self._app_roles_mapping.values() for g in groups if g.get("groupId")})

    async def _comment_readers_stored(self, comment: dict[str, Any], grants: list[Permission]) -> bool:
        """Whether the role or group a restricted comment names, or every group with product access for an internal note, is
        stored. The write drops a grant to one that is not (a role or group whose members could not be read on a first
        sync), which would leave the comment without those readers. One not written this sync counts when it is kept from
        an earlier one. A product access group a complete group read left out (an app's) has no people to miss."""
        if not comment.get("visibility") and self._groups_complete:
            grants = [g for g in grants if g.external_id in self._group_members] or grants
        for grant in grants:
            key = ("role" if grant.entity_type == EntityType.ROLE else "user_group", str(grant.external_id))
            if key not in self._principals_stored:
                try:
                    self._principals_stored[key] = await self.data_entities_processor.principal_is_stored(
                        key[0], self.connector_id, key[1])
                except Exception as e:
                    raise StoredAccessReadError(f"Could not read whether {key[0]} {key[1]} is stored") from e
            if not self._principals_stored[key]:
                return False
        return bool(grants)

    async def _restricted_comment_records(
        self, issue_record: TicketRecord, comments: list[Any], project_key: str, issue_key: str, *, stored: bool,
    ) -> tuple[list[tuple[Record, list[Permission], bool]], list[str], bool]:
        """A record under the issue for each comment only some of its readers may read, the ids
        of the stored ones that are gone or now public (the issue's own content shows those), with
        the files filed under them (a file still on the issue is filed again by this read), and
        whether a comment's role, group or product access could not be resolved.

        Each is PARENT_AND_GRANT under the issue: read by those who read the issue, by any path (a
        reporter who reads it only as its reporter, too), and are named by its ``visibility`` (or, for
        an internal note, have product access), as Jira shows it.
        """
        stored_by_id = {
            r.external_record_id: r for r in await self._stored_comment_records(issue_record.external_record_id)
        } if stored else {}
        product_access_groups = self._product_access_groups()
        out: list[tuple[Record, list[Permission], bool]] = []
        unresolved = False
        for comment in comments:
            if not isinstance(comment, dict) or not comment.get("id") or not is_restricted_comment(comment):
                continue
            external_id = f"{COMMENT_RECORD_PREFIX}{comment['id']}"
            existing = stored_by_id.pop(external_id, None)
            created = self._parse_jira_timestamp(comment.get("created") or "")
            updated = self._parse_jira_timestamp(comment.get("updated") or "") or created
            changed = existing is None or existing.source_updated_at != updated
            author = comment.get("author") if isinstance(comment.get("author"), dict) else {}
            record = CommentRecord(
                id=existing.id if existing else new_record_id(self.connector_id, external_id),
                org_id=self.data_entities_processor.org_id,
                record_name=f"Comment by {author.get('displayName') or 'Unknown'} on {issue_key}",
                record_type=RecordType.COMMENT,
                external_record_id=external_id,
                external_revision_id=str(updated) if updated else None,
                version=0 if existing is None else existing.version + int(changed),
                origin=OriginTypes.CONNECTOR,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                mime_type=MimeTypes.BLOCKS.value,
                parent_external_record_id=issue_record.external_record_id,
                parent_record_type=RecordType.TICKET,
                external_record_group_id=issue_record.external_record_group_id,
                record_group_type=RecordGroupType.PROJECT,
                source_created_at=created,
                source_updated_at=updated,
                created_at=created,
                updated_at=updated,
                weburl=f"{issue_record.weburl}?focusedCommentId={comment['id']}" if issue_record.weburl else None,
                author_source_id=str(author.get("accountId") or ""),
                preview_renderable=False,
                is_dependent_node=True,
                parent_node_id=issue_record.id,
                inherit_permissions=True,
                rewrite_permissions=True,
                access_rule=AccessRule.PARENT_AND_GRANT,
            )
            record.indexing_status = issue_record.indexing_status
            grants = restricted_comment_grants(
                comment, project_key=project_key, role_ids=self._role_ids.get(project_key, {}), group_ids_by_name=self._group_ids_by_name,
                product_access_groups=product_access_groups,
            )
            # Unlicensed, roles and groups are not read: no grant is expected, and the processor keeps the stored ones.
            if not await self._copies_no_source_access() and not await self._comment_readers_stored(comment, grants):
                unresolved = True
                self.logger.warning(
                    "Comment %s of issue %s names a role, group or product access that could not be read or is not stored; "
                    "its readers are incomplete until a sync resolves it", comment["id"], issue_key,
                )
            out.append((record, grants, changed))
        return out, await self._with_their_files(list(stored_by_id.values())), unresolved
