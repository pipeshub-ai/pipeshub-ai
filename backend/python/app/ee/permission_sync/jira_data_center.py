# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Jira Data Center: reading who may see what from Jira.

Project permission schemes, groups with their members, project roles and leads, issue security levels and comment
restrictions.
The free connector keeps listing and syncing projects and issues and calls these methods; without a licence
key a company-wide connector reads none of this (the processor's licence gate).
"""

import json
import logging
from collections.abc import Awaitable, Callable
from itertools import groupby
from typing import Any, NamedTuple, Optional

import httpx  # type: ignore

from app.config.constants.arangodb import (
    AccessRule,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.atlassian.core.read_outcome import (
    StoredAccessReadError,
)
from app.connectors.utils.record_ids import new_record_id
from app.ee.permission_sync.jira_comment_access import (
    COMMENT_RECORD_PREFIX,
    is_restricted_comment,
)
from app.ee.permission_sync.jira_issue_security import (
    BROWSE_ISSUE_HOLDER_TYPES,
    UNREADABLE_REASONS,
    UNREADABLE_VIEWERS_PERMISSION,
    IssueSecurityContext,
    SchemeKnowledge,
    browse_issue_holders,
    classify_scheme_response,
    custom_field_ids_from_members,
    http_status_is_transient,
    pre_walk_marker,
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
    RecordGroupType,
    RecordType,
    TicketRecord,
    get_epoch_timestamp_in_ms,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.notification.types import (
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.http.http_response import HTTPResponse
from app.sources.client.http.http_retry import call_with_retry
from app.sources.external.jira.jira import JiraDataSource
from app.utils.error_class import error_text, log_skipped_part


def _browse_holders_of(answer: object) -> list[dict[str, Any]] | None:
    """The per-issue Browse holders of a permission grants answer; None unless ``permissions`` is a list of grants,
    since a malformed answer is not "no holders" (an empty list is, and drops their grants)."""
    grants = answer.get("permissions") if isinstance(answer, dict) else None
    if not isinstance(grants, list) or not all(isinstance(grant, dict) for grant in grants):
        return None
    return browse_issue_holders(grants)


GROUPS_PICKER_MAX: int = 1000  # maxResults for GET /rest/api/2/groups/picker
# GET /user/permission/search: "The maximum allowed value is 100 (The combination of maxResults and startAt is limited to
# the first 100 results)" from 10.6 (10.3 allows 1000; 10.2, 10.4 and 10.5 say nothing), so 100 on every version, and a full
# page is split along the synced usernames (``_issue_viewers``). BROWSE_PROJECTS is the built-in key of Browse Projects.
VIEWER_PAGE: int = 100
BROWSE_PERMISSION: str = "BROWSE_PROJECTS"


class GroupPickerPage(NamedTuple):
    """One ``/groups/picker`` answer. ``cut_off`` when Jira matched more groups than it returned."""

    groups: list[dict[str, Any]]
    cut_off: bool = False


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


class JiraDataCenterPermissionsMixin:
    """The permission-reading half of ``JiraDataCenterConnector``."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from Jira. The processor then keeps every
        stored grant, group and role whatever is handed to it (``skips_permission_writes``), so the gated answers
        below are empty, not None: None is this connector's "could not read", which leaves the project, space or
        page unsaved or skipped, as unreadable, on every run."""
        return await self.data_entities_processor.skips_permission_writes(self.connector_id)

    async def _without_stored_members(
        self,
        entity: str,
        items: list[tuple[Any, list[AppUser]]],
        only: set[str] | None = None,
        reason: str = "the Jira user list could not be read in full",
    ) -> list[tuple[Any, list[AppUser]]]:
        """On an unfinished user read, leave out the groups or roles (``entity`` is
        ``user_group`` or ``role``) whose members are stored, so they keep them. One with
        no members stored is saved with the members that were read. With ``only``, just
        the groups or roles whose id is in it are held back this way."""
        kept: list[tuple[Any, list[AppUser]]] = []
        for item, members in items:
            external_id = item.source_user_group_id if entity == "user_group" else item.source_role_id
            if (only is None or external_id in only) and await self._has_stored_access(entity, external_id):
                self.logger.warning("Keeping the stored members of %s: %s", item.name, reason)
                continue
            kept.append((item, members))
        return kept

    _UNPROVEN_HANDOVER = (
        "it names an account at an address whose change of account this sync's user read cannot confirm"
    )

    def _names_unproven_handover(self, *keys: str | None) -> bool:
        """Whether one of ``keys`` belongs to an address whose handover this run cannot prove
        (``_without_unproven_handovers``). That address is missing from the synced user list
        this run, so a write that replaces members from the list would drop its stored grants."""
        return any(key in self._unproven_handover_keys for key in keys if key)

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

    async def _fallback_permissions_for_forbidden_scheme(
        self,
        project_key: str,
        status: int,
        stage: str,
    ) -> Optional[list[Permission]]:
        """Jira refused (401/403) to share who may open this project: the connected account isn't a project admin.

        The project is noted, so ``_keep_stored_project_access`` keeps the access already stored on it. What is
        returned is for a project with nothing stored: direct READ for the configuring user, never the organisation.
        None when that user's email is unknown: nothing is written for the project then.
        """
        if status == HttpStatusCode.UNAUTHORIZED.value and not await self._stop_if_signed_out():
            # The sign-in may be dead: it must not replace stored access with the owner's alone.
            self.logger.warning(
                "%s for %s returned 401 and Jira could not confirm the sign-in; keeping the project's stored access.",
                stage, project_key,
            )
            return None
        self._projects_scheme_refused.add(project_key)
        self.logger.warning(
            "%s for %s returned %s: the connected Jira account needs Administer Projects. Keeping the project's "
            "stored access; with nothing stored, only the configuring user is granted, when their email is known",
            stage, project_key, status,
        )
        await self.notify(
            type=NotificationType.CONNECTOR_WARNING,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title(f"couldn't read permissions for project {project_key}"),
            message=(
                f"Jira refused to share who can open {project_key}, so the sync can finish only in part. PipesHub "
                "keeps the access it last read, even for someone since removed from the project in Jira. If it has "
                "never read this project's access, nobody but the connector owner can open it. Give the connector's "
                f"Jira account project admin on {project_key}; the next sync then updates access."
            ),
        )
        if not self.creator_email:
            return None
        # The authenticated account's user key (``/myself``) names it, so after its address passes to another
        # account this grant reaches only the account the connector signs in as.
        return [Permission(
            entity_type=EntityType.USER,
            email=self.creator_email,
            external_id=self._own_key,
            type=PermissionType.READ,
        )]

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
        if await self._copies_no_source_access():
            return []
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
                # Same rule as there: the stored access is kept, and a project
                # with nothing stored is granted to the configuring user only.
                if scheme_response.status in (
                    HttpStatusCode.UNAUTHORIZED.value,
                    HttpStatusCode.FORBIDDEN.value,
                ):
                    return await self._fallback_permissions_for_forbidden_scheme(
                        project_key=project_key,
                        status=scheme_response.status,
                        stage="permission scheme",
                    )
                self.logger.warning(
                    "Failed to fetch permission scheme for %s: HTTP %s", project_key, scheme_response.status,
                )
                return None

            scheme_id = scheme_response.json().get("id")
            # Jira's built-in "Default Permission Scheme" has id 0, so only a missing id counts.
            if scheme_id is None:
                self.logger.warning(
                    "Permission scheme for %s has no id — cannot fetch grants",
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
                    "Failed to fetch permission grants for scheme %s: HTTP %s",
                    scheme_id,
                    grants_response.status,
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

                    # A bare holder is "any logged-in user": an account with product access, so the union of the
                    # groups of every application role, as on Cloud. Never a new ORG grant.
                    if role_key:
                        role_groups = (app_roles_mapping or {}).get(role_key)
                    else:
                        role_groups = [g for groups in (app_roles_mapping or {}).values() for g in groups] or None
                        if role_groups is not None and self._app_roles_unread:
                            # One role could not be read, so the union is partial: run_sync keeps the stored access.
                            self._projects_naming_unread_roles.add(project_key)

                    if role_groups is not None:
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
                    elif self._app_roles_unread or self._app_roles_forbidden:
                        # Unread or refused (403): the role's groups are unknown, not none. run_sync keeps this
                        # project's stored access (after a refusal, its stored groups and organisation grant), or saves what was read when
                        # nothing is stored.
                        self._projects_naming_unread_roles.add(project_key)
                        if not role_key:
                            self._projects_open_to_any_user.add(project_key)
                        self.logger.log(
                            # A refused list has already been logged as this run's one warning.
                            logging.INFO if self._app_roles_forbidden else logging.WARNING,
                            "Cannot resolve applicationRole '%s' for project %s: the application roles "
                            "could not be read",
                            role_key, project_key,
                        )
                        if self._creator_roles and (not role_key or role_key in self._creator_roles) and "creator" not in seen_holders:
                            seen_holders.add("creator")
                            permissions.append(Permission(
                                entity_type=EntityType.USER,
                                email=self.creator_email,
                                external_id=self._creator_key,
                                type=PermissionType.READ,
                            ))
                        # A creator whose roles Jira shows has their own grant above: the stand-in is then only the
                        # connected account's, under its own address.
                        own_email = self._own_email if self._creator_roles else self.creator_email
                        user_key = f"user:{(own_email or '').lower()}"
                        if self._app_roles_forbidden and own_email and not seen_holders & {user_key, "fallback"}:
                            # For a project with nothing stored: only the configuring user, never ORG. Not noted as
                            # their own holder, which would skip a real grant that names them further down.
                            seen_holders.add("fallback")
                            fallback = Permission(
                                entity_type=EntityType.USER,
                                email=own_email,
                                external_id=self._own_key,
                                type=PermissionType.READ,
                            )
                            self._refused_role_grants[project_key] = fallback
                            permissions.append(fallback)
                    else:
                        self.logger.warning(
                            "Cannot resolve applicationRole '%s' for project %s — skipping",
                            role_key, project_key
                        )

                elif holder_type == "user" and holder_param:
                    # Only an account in the synced directory is granted, never one an inline holder email names: that
                    # may be an account withdrawn this sync. Data Center names the user by username here (a live 10.3
                    # server answers {"type": "user", "parameter": "outsider"} for the account keyed JIRAUSER10106, and
                    # PermissionHolderBean's example is "parameter": "admin" in the 10.2 to 11.3 specifications), and the
                    # read does not expand the holder's "user" bean. A username is read first; a key only when the list,
                    # read in full, has no account of that username, since a legacy key can be another account's
                    # current username (https://developer.atlassian.com/server/jira/platform/renamable-users-in-jira-6-0/).
                    key = self._dc_name_to_source_id.get(holder_param.lower())
                    if key is None and self._directory_read_complete():
                        key = holder_param
                    listed = (user_by_key or {}).get(key) if key else None
                    if not listed and self._names_unproven_handover(key):
                        # The address is left out of the list this run: its stored grant on the project is kept.
                        self._projects_naming_unproven.add(project_key)
                    resolved_email = listed.email if listed else None
                    if resolved_email:
                        # The user key lets the processor tell a re-used address's new holder from an earlier account.
                        permissions.append(Permission(
                            entity_type=EntityType.USER,
                            email=resolved_email,
                            external_id=holder_param,
                            type=PermissionType.READ
                        ))
                    else:
                        self.logger.debug(f"  {project_key}: User permission skipped - cannot resolve a user holder")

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
                    self.logger.warning(f" {project_key}: Unknown holder type '{holder_type}' - skipping")

            return permissions

        except ReconnectRequiredError:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error fetching permission scheme for project {project_key}: {error_text(e)}")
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

    async def _sync_user_groups(self, jira_users: list[AppUser]) -> Optional[GroupMemberships]:
        """
        Sync user groups and return their members, for resolving project roles.

        A group whose members could not be read maps to None and is not saved. Returns
        None when the group list itself could not be read, so roles can't be resolved
        this run. A list cut off at the picker limit still saves the groups it holds
        (saving only upserts those groups, so the ones past the limit keep what is
        stored) and comes back marked ``cut_off``.
        """
        if await self._copies_no_source_access():
            return GroupMemberships({})
        try:
            self.logger.info("Starting Jira user group synchronization")

            page = await self._fetch_groups()
            if page is None:
                return None
            groups, cut_off = page
            if not groups:
                self.logger.info("No groups found in Jira")
                return GroupMemberships({}, cut_off)

            self.logger.info(f"Found {len(groups)} groups. Fetching members...")

            # Create user_key -> AppUser lookup for efficient matching
            user_by_key = {user.source_user_id: user for user in jira_users if user.source_user_id}

            user_groups_batch = []
            # Ids of the groups naming an address whose handover is unproven: their stored members are kept.
            unproven_groups: set[str] = set()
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

                    if member_keys and self._names_unproven_handover(*member_keys):
                        unproven_groups.add(group_id)
                        self._groups_naming_unproven.add(group_name)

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
                    log_skipped_part(self.logger, group_error, f"Failed to process group {group.get('name')}: {error_text(group_error)}")
                    # Unknown members, not no members: roles that include this group keep what is stored.
                    self._note_unread(None)
                    if group.get("name"):
                        groups_members_map[group["name"]] = None
                    continue

            if self._user_read_unfinished:
                user_groups_batch = await self._without_stored_members("user_group", user_groups_batch)
            elif unproven_groups:
                user_groups_batch = await self._without_stored_members(
                    "user_group", user_groups_batch, only=unproven_groups, reason=self._UNPROVEN_HANDOVER
                )

            # One transaction per group: a large site's groups in one outlive the transaction timeout.
            if user_groups_batch:
                for entry in user_groups_batch:
                    await self.data_entities_processor.on_new_user_groups([entry])
                    self._principals_stored[("user_group", entry[0].source_user_group_id)] = True
            else:
                self.logger.info("No groups with valid members to sync")

            return GroupMemberships(groups_members_map, cut_off)

        except StoredAccessReadError:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error syncing user groups: {error_text(e)}")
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
                self.logger.warning("DC /groups/picker failed (HTTP %s)", response.status)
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
                "Fetched %s groups from /groups/picker (server total=%s)",
                len(groups),
                payload.get("total"),
            )
            return GroupPickerPage(groups, cut_off)

        except Exception as e:
            log_skipped_part(self.logger, e, "Error fetching groups via /groups/picker: %s", error_text(e))
            self._note_unread(None)
            return None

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
        if await self._copies_no_source_access():
            return
        if not self.data_source:
            raise ValueError("DataSource not initialized")

        if groups_members_map is None:
            groups_members_map = {}

        self.logger.info(f"Syncing project roles for {len(project_keys)} projects (DC GET /rest/api/2/project/.../role)...")

        # accountId -> AppUser lookup
        user_by_account_id: dict[str, AppUser] = {
            user.source_user_id: user
            for user in jira_users
            if user.source_user_id
        }

        roles_to_sync: list[tuple[AppRole, list[AppUser]]] = []
        # Ids of the roles naming an address whose handover is unproven, directly or by a group: their stored
        # members are kept.
        unproven_roles: set[str] = set()
        total_roles = 0
        total_members = 0
        failed_project_keys: list[str] = []

        for project_key in project_keys:
            try:
                # Step 1: List role URLs for this project (GET /rest/api/2/project/{key}/role)
                datasource = await self._get_fresh_datasource()
                response = await datasource.get_project_roles_v2(projectIdOrKey=project_key)

                if response.status != HttpStatusCode.OK.value:
                    self.logger.warning(f"Failed to fetch roles for project {project_key}: {response.status}")
                    self._note_unread(response.status, ("project_roles", project_key))
                    failed_project_keys.append(project_key)
                    continue

                roles_dict = response.json()
                if not isinstance(roles_dict, dict):
                    # Not "no roles": the stored ones would look gone to a full sync's unlink.
                    self.logger.warning(f"The role list of project {project_key} is not a mapping")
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
                        actors = role_data.get("actors") if isinstance(role_data, dict) else None
                        if not isinstance(actors, list):
                            # ProjectRoleBean lists ``actors``: without the list the members are unread, not none, so the
                            # stored ones stay.
                            self.logger.warning(f"  {project_key}: role {role_name} answered without its actors")
                            self._note_unread(None)
                            role_detail_failed = True
                            continue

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
                                    if not isinstance(actor_user, dict):
                                        actor_user = {}
                                    actor_name = actor_user.get("name") or actor.get("name")
                                    if self._names_unproven_handover(
                                        actor_user.get("accountId"), actor_user.get("key"), actor.get("key"),
                                        self._dc_name_to_source_id.get(actor_name.lower())
                                        if isinstance(actor_name, str) else None,
                                    ):
                                        unproven_roles.add(app_role.source_role_id)
                                    self.logger.debug(
                                        f"  {project_key}/{role_name}: User not found"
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
                                if group_name in self._groups_naming_unproven:
                                    unproven_roles.add(app_role.source_role_id)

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
                        log_skipped_part(
                            self.logger, role_error,
                            f"  {project_key}: Error processing role {role_name}: {error_text(role_error)}",
                        )
                        self._note_unread(None)
                        role_detail_failed = True
                        continue

                if role_detail_failed:
                    failed_project_keys.append(project_key)

            except Exception as project_error:
                self._note_unread(None)
                failed_project_keys.append(project_key)
                log_skipped_part(self.logger, project_error, f"Error syncing roles for project {project_key}: {error_text(project_error)}")
                continue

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
                    "on those projects, but can also be temporary — existing roles are "
                    "preserved and will retry next sync."
                ),
            )

        if self._user_read_unfinished:
            roles_to_sync = await self._without_stored_members("role", roles_to_sync)
        elif unproven_roles:
            roles_to_sync = await self._without_stored_members(
                "role", roles_to_sync, only=unproven_roles, reason=self._UNPROVEN_HANDOVER
            )

        # Step 4: Sync all roles in batch
        if roles_to_sync:
            await self.data_entities_processor.on_new_app_roles(roles_to_sync)
            self._principals_stored.update({("role", role.source_role_id): True for role, _ in roles_to_sync})
            self.logger.info(
                f"Synced {total_roles} project roles with {total_members} direct user members"
            )
        else:
            self.logger.info("No project roles to sync")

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

                    if lead_identifier:
                        lead_user = self._synced_account(lead_data, user_by_account_id)

                        if not lead_user and (
                            self._user_read_unfinished or self._names_unproven_handover(self._account_key(lead_data))
                        ):
                            unresolved_leads[app_role.source_role_id] = (project_key, project.get("id"))
                        if not lead_user:
                            self.logger.warning(f"Project lead not found in synced users for {project_key}")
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
                log_skipped_part(self.logger, lead_error, f"Error processing lead for project {project.get('key')}: {error_text(lead_error)}")
                continue

        if unresolved_leads:
            lead_roles_to_sync = await self._without_unresolved_stored_leads(lead_roles_to_sync, unresolved_leads)

        # Sync all project lead roles in batch
        if lead_roles_to_sync:
            await self.data_entities_processor.on_new_app_roles(lead_roles_to_sync)
        else:
            self.logger.info("No project leads to sync")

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
            # Status only: the retry's give-up is DEBUG, and the body may quote the source's data.
            self.logger.warning("Could not read %s: HTTP %s after retries", label, e.response.status_code)
            return e.response.status_code, None
        except httpx.HTTPError as e:
            self.logger.warning("Could not read %s: %s", label, error_text(e))
            return 0, None
        try:
            body = response.json()
        except Exception:
            body = None
        return response.status, body if isinstance(body, dict) else None

    async def _load_issue_security(self, project_key: str) -> IssueSecurityContext:
        """Read the project's issue security scheme and its levels. A read that fails leaves ``knowledge`` UNKNOWN
        (``defer_checkpoint`` when it may succeed on retry), so a leveled issue is closed rather than opened to the
        project. Who reads a leveled issue is read per issue (``viewers``)."""
        if not self._enforces_issue_security:
            return IssueSecurityContext(knowledge=SchemeKnowledge.NONE, enforce=False)
        if await self._copies_no_source_access():
            # Not "no scheme" (that re-reads every stored issue and saves an empty level map): nothing read, nothing
            # changed. Holders unknown ("?"), so the first licensed read re-reads what they name.
            return IssueSecurityContext(knowledge=SchemeKnowledge.NONE, enforce=False, unlicensed=True, browse_holders=None)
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
        # No route lists a level's members on Data Center: 10.2 to 11.3 document only /issuesecurityschemes,
        # /issuesecurityschemes/{id}, /project/{key}/issuesecuritylevelscheme, /project/{key}/securitylevel and
        # /securitylevel/{id}, none of which names them, and a live 10.3 answers 404 for /issuesecurityschemes/{id}/members
        # (https://dac-static.atlassian.com/server/jira/platform/jira_software_dc_11003_swagger.v3.json). So on a supported
        # version each leveled issue is granted to the users Jira lists as able to browse it (``_issue_viewers``).
        context.level_names = {
            str(level["id"]): str(level.get("name") or level["id"])
            for level in (body or {}).get("levels") or [] if isinstance(level, dict) and level.get("id") is not None
        }
        context.viewers = self._dc_profile.supported
        return context  # members_readable stays False: a leveled issue its viewers do not grant is closed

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
                    self.logger.warning("Could not mark the Browse holders of %s for a re-read: %s", project_key, error_text(e))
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
            self.logger.warning("Could not read the permission scheme of %s: %s", project_key, error_text(e))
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

    async def _viewers_page(self, issue_key: str, username: str | None) -> tuple[int, list[dict[str, Any]] | None]:
        """One page of the active users with Browse Projects on the issue whose username, name or email matches
        ``username`` (all of them when None): ``(status, users)``, users None when the page is not a list of users."""
        async def op() -> HTTPResponse:
            return await (await self._get_fresh_datasource()).find_users_with_permissions_v2(
                permissions=BROWSE_PERMISSION, issueKey=issue_key, username=username, startAt=0, maxResults=VIEWER_PAGE)

        try:
            response = await call_with_retry(op, logger=self.logger, label=f"who may browse {issue_key}")
        except httpx.HTTPStatusError as e:
            return e.response.status_code, None
        except httpx.HTTPError as e:
            self.logger.warning("Could not read who may browse %s: %s", issue_key, error_text(e))
            return 0, None
        if response.status != HttpStatusCode.OK.value:
            return response.status, None
        try:
            body = response.json()
        except Exception:
            body = None
        ok = isinstance(body, list) and all(isinstance(u, dict) and isinstance(u.get("name") or "", str) for u in body)
        return response.status, body if ok else None

    async def _issue_viewers(self, issue_key: str, usernames: list[str]) -> tuple[int, list[dict[str, Any]] | None]:
        """The users Jira lists as able to browse the issue (Browse Projects there, its security level applied):
        ``(status, users)``, users None when a read failed. Every user a page lists has the permission, so a page is never
        read as wider than it is. A full page is split along ``usernames`` (the synced accounts, the only ones a grant can
        name): the filter is asked for each prefix they share until a page is not full. An account whose own username
        still fills a page and is not on it is not granted (fewer readers, never more); so is a synced account whose
        username is not known, unless a page read lists it. A full page with no username at all to split on is unread: the first
        page alone would leave out viewers past it. Any split page that cannot be read makes the whole read unread."""
        status, first = await self._viewers_page(issue_key, None)
        if first is None or len(first) < VIEWER_PAGE:
            return status, first
        if not usernames:
            self.logger.warning(f"Issue {issue_key}: {VIEWER_PAGE} or more users may browse it and no synced username is "
                                "known to split them by, so who may is not read")
            return status, None
        found = {str(u.get("name") or "").lower(): u for u in first}
        missed: list[str] = []

        async def split(prefix: str, names: list[str]) -> int:
            status, rows = await self._viewers_page(issue_key, prefix)
            if rows is None:
                return status if status != HttpStatusCode.OK.value else 0  # a 200 that is not a page of users is no answer
            # Everyone a page lists may browse it, those this split does not ask about too (an account with no known name).
            found.update((str(u.get("name") or "").lower(), u) for u in rows)
            rest = [n for n in names if n not in found]
            if len(rows) < VIEWER_PAGE:
                return HttpStatusCode.OK.value
            if prefix in rest:
                missed.append(prefix)
            for _, group in groupby((n for n in rest if n != prefix), key=lambda n: n[len(prefix)]):
                names = list(group)
                if (status := await split(names[0][:len(prefix) + 1], names)) != HttpStatusCode.OK.value:
                    return status
            return HttpStatusCode.OK.value

        for _, group in groupby(sorted(n for n in set(usernames) if n and n not in found), key=lambda n: n[0]):
            names = list(group)
            if (status := await split(names[0][0], names)) != HttpStatusCode.OK.value:
                return status, None
        if missed:
            self.logger.warning(
                f"Issue {issue_key}: more than {VIEWER_PAGE} users match the usernames {missed}; those not listed are not granted")
        return HttpStatusCode.OK.value, list(found.values())

    async def _viewer_grants(
        self, record: Record, issue_key: str, project_key: str, users: dict[str, AppUser],
        *, stored: Record | None = None,
    ) -> list[Permission]:
        """Grant a leveled issue to exactly the synced users Jira lists as able to browse it: their own grants, inheriting
        nothing, since a reader need not read its project or its parent (a Browse holder such as its reporter). OPEN, as
        a grant alone admits there. A read that fails for now (5xx, 429, no answer, a 401 with the sign-in not confirmed)
        keeps the rule and grants of ``stored``, the stored issue when Jira did not change it; a 401 with the sign-in dead
        stops the run. Any other failed read leaves it RESTRICTED with no grant (no one) until the next sync."""
        record.inherit_permissions, record.rewrite_permissions, record.inherit_permissions_from_group = False, True, False
        record.access_rule = AccessRule.RESTRICTED
        directory = self._grant_directory(users)
        accounts = {u.source_user_id for u in directory.values() if u.source_user_id}
        # A reindex in a process that has not read the user list knows no username: it can only read a page that is not full.
        # An account whose username is not known (a list cut short, the search fallback) is granted only if a page lists it.
        status, viewers = await self._issue_viewers(
            issue_key, [name for name, key in self._dc_name_to_source_id.items() if key in accounts])
        try:
            listed = [a for viewer in viewers or [] if (a := self._synced_account(viewer, directory)) is not None]
        except TypeError:
            viewers = None
        if viewers is None:
            refused = status == HttpStatusCode.FORBIDDEN.value
            if status == HttpStatusCode.UNAUTHORIZED.value:
                # A 401 is a dead sign-in (the check raises and the run stops) or, with the sign-in confirmed, a missing
                # permission, refused as a 403 is. Only a confirmed sign-in is kept: an answer that could not tell is
                # asked again. A close on the kept answer has the sign-in asked again before its batch is written.
                cached = bool(self._viewers_sign_in)
                if not cached:
                    self._viewers_sign_in = await self._stop_if_signed_out() or None
                refused = bool(self._viewers_sign_in)
                self._closed_on_kept_sign_in |= refused and cached
            if refused:
                self._unreadable_security[project_key] = UNREADABLE_VIEWERS_PERMISSION
            elif stored is not None and (http_status_is_transient(status) or status == HttpStatusCode.UNAUTHORIZED.value):
                # Unchanged, so its level is too: the grants stored from the last read stand until a read passes.
                self.logger.warning(f"Issue {issue_key}: who may browse it could not be read (HTTP {status}); "
                                    "it keeps what is stored")
                record.access_rule, record.rewrite_permissions = stored.access_rule, False
                self._viewers_kept.add(record.external_record_id)
                return []
            self.logger.warning(f"Issue {issue_key}: who may browse it could not be read (HTTP {status}); it stays closed")
            return []
        record.access_rule = AccessRule.OPEN
        return self._directory_grants([
            Permission(entity_type=EntityType.USER, email=a.email or None, external_id=None if a.email else a.source_user_id,
                       type=PermissionType.READ) for a in listed], users)

    async def _mark_levels_to_retry(self, project_key: str) -> None:
        """``_save_levels_retry``, logging a failure instead of raising it."""
        try:
            await self._save_levels_retry(project_key)
        except Exception as e:
            # Never let this cost the close: the holders then wait for the issue's next change at source.
            self.logger.warning("Could not save the retry marker for project %s: %s", project_key, error_text(e))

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

    async def _confirm_sign_in_before_write(self) -> None:
        """Ask Jira for the sign-in again when an issue about to be written closed on a 401 read with the kept answer: the
        token may have been revoked since. A dead sign-in raises before the write; an answer that cannot tell is not kept."""
        if self._closed_on_kept_sign_in:
            self._viewers_sign_in, self._closed_on_kept_sign_in = None, False
            self._viewers_sign_in = await self._stop_if_signed_out() or None

    async def _keeps_stored_grants(self, record: Record) -> bool:
        """An issue already stored whose access rule was set without its grants (a level or the
        Browse holders not read, which may pass on a retry), so the grants it has stay."""
        context = self._issue_security.get(record.external_record_group_id)
        browse_unread = context is not None and context.browse_holders is None
        viewers_kept = record.external_record_id in self._viewers_kept
        self._viewers_kept.discard(record.external_record_id)
        if (
            not isinstance(record, TicketRecord) or record.rewrite_permissions or record.is_placeholder
            or not (viewers_kept or record.access_rule == AccessRule.RESTRICTED
                    or (record.access_rule == AccessRule.OPEN and browse_unread))
        ):
            return False
        stored = await self.data_entities_processor.get_record_by_external_id(
            connector_id=self.connector_id, external_record_id=record.external_record_id
        )
        return stored is not None and not stored.is_placeholder

    def _synced_account(self, ref: dict[str, Any], user_by_key: dict[str, AppUser]) -> AppUser | None:
        key = self._account_key(ref)
        return user_by_key.get(key) if key else None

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
        gated: bool | None = None  # read at the first restricted comment (``_copies_no_source_access``)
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
            if gated is None:
                gated = await self._copies_no_source_access()
            # Unlicensed, groups and roles are not read: the comment is written with no grant, so no one reads it, and it
            # is not held for a retry that no read could resolve.
            grants = [] if gated else self._comment_grants(comment, project_key)
            if failure is None and not gated and (not grants or not await self._grants_stored(grants)):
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
