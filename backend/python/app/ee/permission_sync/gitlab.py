# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""GitLab: reading who may see what from GitLab.

Project and group members with their access levels (as user grants, or pseudo-groups for members
without an email), and the authors and assignees who keep a confidential issue. The free connector
keeps syncing projects, groups, issues, merge requests and code through ``ProjectsSync`` and
``IssuesSync``; without a licence key a company-wide connector reads none of this (the processor's
licence gate). The personal connector (``GitLabPersonalProjectsSync``) overrides the project and group
entry points and never asks for confidential-issue grants, so it reads none of it either.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors, RecordTypes
from app.connectors.core.base.data_processor.source_accounts import account_node_id
from app.connectors.sources.gitlab.constants import PSEUDO_USER_GROUP_PREFIX
from app.connectors.sources.gitlab.listing import WholePages
from app.models.entities import AppUserGroup
from app.models.permission import EntityType, Permission, PermissionType
from app.services.notification.types import (
    NotificationOutcome,
    NotificationSeverity,
    NotificationType,
)
from app.utils.error_class import error_text, log_failure
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Iterable

    from gitlab.v4.objects import GroupMember, Project, ProjectIssue


def member_has_access(member: object) -> bool:
    """GitLab gives nothing to a blocked, deactivated or banned user, nor to a member still
    awaiting a seat; members listings include all of them."""
    state = getattr(member, "state", None)
    membership = getattr(member, "membership_state", None)
    return (state if isinstance(state, str) else "active") == "active" and membership != "awaiting"


def project_reader_ids(members: Iterable[GroupMember]) -> set[int]:
    """GitLab ids of the members who can read the project: active, at Guest or above."""
    return {
        int(m.id) for m in members
        if member_has_access(m) and (getattr(m, "access_level", 0) or 0) >= 10
    }


def exception_holder_ids(members: Iterable[GroupMember]) -> tuple[set[str], set[str]]:
    """GitLab ids of the members at Guest or above who may keep a confidential issue they wrote or were assigned:
    those who can read the project, and those whose account cannot sign in now (blocked, deactivated, ...) but whose
    membership stands. GitLab reactivates a dormant account at sign-in, and its issues are readable again."""
    active: set[str] = set()
    inactive: set[str] = set()
    for m in members:
        if (getattr(m, "access_level", 0) or 0) < 10 or getattr(m, "membership_state", None) == "awaiting":
            continue
        (active if member_has_access(m) else inactive).add(str(m.id))
    return active, inactive


class _NotTheirs:
    """A GitLab id answered a user under an address GitLab never showed for that account."""

    def __repr__(self) -> str:
        return "NOT_THEIRS"


NOT_THEIRS = _NotTheirs()

# A project's confidential-issue grants removed in one run, at most: this share of the stored ones, or the floor.
REMOVAL_SHARE = 0.1
REMOVAL_FLOOR = 10
REMOVALS_LIMITED_KEY = "gitlab-confidential-removals-limited:{project_id}"
_REMOVALS_NOTICE_INTERVAL_MS = 24 * 60 * 60 * 1000
_READ_CHUNK = 1000
_PRINCIPAL_COLLECTIONS = frozenset({
    CollectionNames.USERS.value, CollectionNames.GROUPS.value, CollectionNames.PEOPLE.value,
    CollectionNames.SOURCE_ACCOUNTS.value,
})


@dataclass
class _Ticket:
    key: str
    ids: set[str]
    stored: set[tuple[str, str]]
    unmappable: bool
    wanted: list[Permission] = field(default_factory=list)
    wanted_edges: set[tuple[str, str]] = field(default_factory=set)
    # The wanted grant behind each wanted edge, for a ticket whose stored grants may only be added to.
    wanted_by_edge: dict[tuple[str, str], Permission] = field(default_factory=dict)
    lookup_failed: bool = False
    # Only the token's own account could not be looked up: its grant is held, everybody else's is still checked.
    own_lookup_failed: bool = False
    add_only: bool = False
    # On a ticket that may only gain grants: the grants of ids it names who no longer read the project.
    left: list[Permission] = field(default_factory=list)
    left_principals: set[str] = field(default_factory=set)

    @property
    def holders(self) -> set[str]:
        return {principal for principal, _ in self.stored}

    @property
    def removals(self) -> set[tuple[str, str]]:
        return set() if self.add_only or self.lookup_failed else self.stored - self.wanted_edges

    @property
    def adds(self) -> set[tuple[str, str]]:
        return set() if self.lookup_failed else self.wanted_edges - self.stored

    @property
    def new_principal_adds(self) -> set[tuple[str, str]]:
        """Wanted edges from principals with no stored edge: every store writes one edge per principal and record, so
        adding one for a principal that has an edge would rewrite that edge's role."""
        held = self.holders
        return {edge for edge in self.adds if edge[0] not in held}

    @property
    def left_removals(self) -> set[tuple[str, str]]:
        """On a ticket that may only gain grants, the stored edges of the ids it names who left: only the protected
        ids' grants must stay, so these go one by one."""
        if self.lookup_failed or self.writable_as_wanted:
            return set()
        wanted = {principal for principal, _ in self.wanted_edges}
        return {edge for edge in self.stored if edge[0] in self.left_principals - wanted}

    @property
    def writable_as_wanted(self) -> bool:
        """Whether writing the wanted grants, which replaces the stored ones, removes nothing it may not. A grant on a
        principal this cannot name would go with the rewrite, and one this run must keep can only be kept by adding."""
        return not self.lookup_failed and not self.unmappable and (not self.add_only or self.stored <= self.wanted_edges)


def _edge_principal(edge: dict) -> str | None:
    """``<collection>/<key>`` of a permission edge's principal; None when it is not one a grant here can name. Neo4j
    names the ends only as ``from_collection``/``from_id``, ArangoDB only as ``_from``; PostgreSQL gives both."""
    collection, key = edge.get("from_collection"), edge.get("from_id")
    if not (isinstance(collection, str) and isinstance(key, str)):
        source = edge.get("_from")
        if not isinstance(source, str) or source.count("/") != 1:
            return None
        collection, key = source.split("/")
    return f"{collection}/{key}" if collection in _PRINCIPAL_COLLECTIONS and key and "/" not in key else None


def _account_grant(address: str, gitlab_id: str) -> Permission:
    """A confidential issue's grant to one GitLab account, by its address. It names the account, or a grant to an address
    that belonged to another account before would reach nobody."""
    return Permission(email=address, external_id=gitlab_id, type=PermissionType.OWNER, entity_type=EntityType.USER)


class GitLabProjectsPermissionsMixin:
    """The permission-reading half of ``ProjectsSync`` (``self.c`` is the connector)."""

    async def _copies_no_source_access(self) -> bool:
        """Without a licence key a company-wide connector reads no access from GitLab. The processor then keeps
        every stored grant and pseudo-group whatever is handed to it (``skips_permission_writes``), so a project
        or group is written with no grants: still synced, and not taken for one whose members could not be read."""
        return await self.c.data_entities_processor.skips_permission_writes(self.c.connector_id)

    async def _group_member_permissions(self, group_path: str) -> list[Permission] | None:
        """The grants of a GitLab group's members at Guest or above, and the creator's; None when the members
        could not be read, which keeps the group's stored access."""
        if await self._copies_no_source_access():
            return []
        # Defined beside ProjectsSync, whose module imports this one.
        from app.connectors.sources.gitlab.projects import PrincipalLookupError

        c = self.c
        members_res = await c.runtime.ds_call(
            c.data_source.list_group_members, group_id=group_path, get_all=True,
        )
        group_permissions: list[Permission] | None = None
        if not members_res.success:
            self.logger.warning(
                "Could not list members for GitLab group %s: %s. Keeping its stored access.",
                group_path, members_res.error,
            )
            c.note_failed_read(f"members of group {group_path}", members_res)
        else:
            group_permissions = []
            for member in members_res.data or []:
                # Minimal Access (5) cannot see the group's projects. Guest is 10.
                if (getattr(member, "access_level", 0) or 0) < 10 or not member_has_access(member):
                    continue
                try:
                    permission = await self._transform_restrictions_to_permissions(member)
                except PrincipalLookupError as e:
                    # One unknown grant makes the list unknown: keep the stored one.
                    self.logger.warning(
                        "Could not resolve a member of GitLab group %s: %s. Keeping its stored access.",
                        group_path, error_text(e),
                    )
                    c.note_sync_problem(f"members of group {group_path}: {e}")
                    group_permissions = None
                    break
                if permission:
                    group_permissions.append(permission)

        if group_permissions is not None:
            creator_permission = c.creator_token_view_permission()
            if creator_permission is not None and not any(
                getattr(p, "email", None) == creator_permission.email for p in group_permissions
            ):
                group_permissions.append(creator_permission)
        return group_permissions

    async def _sync_project_members_as_pseudo(self, project: Project) -> None:
        """Sync project members; create RecordGroups with correct permissions.

        Falls back to creator-only permissions when ``list_project_members_all``
        fails or returns an empty list (GitLab returns ``200 OK + []`` instead of
        403 for tokens below the required role on private projects).
        """
        c = self.c
        if await self._copies_no_source_access():
            # The five groups are still written, as containers for the project's content.
            await c.data_entities_processor.on_new_record_groups(
                [(group, []) for group in self._build_project_record_groups(project)]
            )
            return
        # Defined beside ProjectsSync, whose module imports this one.
        from app.connectors.sources.gitlab.projects import PrincipalLookupError

        project_id = project.id
        project_name = project.name
        dict_member: dict[int, GroupMember] = {}
        self.logger.debug("Syncing users for project %s", project_name)
        c._project_reader_ids.pop(int(project_id), None)
        members_res = await c.runtime.ds_call(WholePages(c.data_source.list_project_members_all), project_id=project_id)
        listing_failed = not members_res.success
        listing_empty = members_res.success and not (members_res.data or [])
        if listing_failed or listing_empty:
            # Read once per run. Who may read the project is unknown, so no confidential issue of it keeps an author
            # or assignee grant this run: the next run with its members gives them back.
            c._project_readers_unknown.add(int(project_id))
            withheld = await self._rejudge_confidential_exceptions(project, None)

        if listing_failed:
            # The project itself was listed this run, so a refused member list is not a project gone: a token may
            # read a project but not its members.
            c.note_sync_problem(f"members of project {project.path_with_namespace}: {members_res.error}")
        if (listing_failed or listing_empty) and await c.data_entities_processor.has_stored_permissions(
            "record_group", c.connector_id, str(project_id), keep=True,
        ):
            # A list that could not be read, or came back empty, is not "nobody": the
            # stored grants stay until a real list replaces them.
            self.logger.warning(
                "Members of project %s (%s) unreadable or empty; keeping its stored access.",
                project_id, project_name,
            )
            if listing_empty:
                # GitLab answers [] to a token below the role that lists members. The stored access, and the author
                # and assignee access of its confidential issues, stay unchecked: the run must say so.
                c.note_sync_problem(
                    f"members of project {project.path_with_namespace}: GitLab listed none, so the access stored for "
                    "it was not checked and its confidential issues' author and assignee access was "
                    + ("withheld" if withheld else "not checked")
                )
            kept = self._build_project_record_groups(project)
            await c.data_entities_processor.on_new_record_groups([(group, None) for group in kept])
            return
        if listing_failed or listing_empty:
            creator_perm = c.creator_token_view_permission()
            if creator_perm is None:
                if listing_failed:
                    self.logger.error(
                        "Error fetching members for project %s (%s): %s",
                        project_id, project_name, getattr(members_res, "error", "unknown"),
                    )
                else:
                    self.logger.debug("No members found for project %s", project_id)
                # Access is unknown: the groups are written with no grants (hidden) so the
                # project's records still sit under their named groups.
                await c.data_entities_processor.on_new_record_groups(
                    [(group, None) for group in self._build_project_record_groups(project)]
                )
                return
            if listing_failed:
                self.logger.error(
                    "Error fetching members for project %s (%s): %s. "
                    "Falling back to creator-only permissions.",
                    project_id, project_name, getattr(members_res, "error", "unknown"),
                )
            else:
                self.logger.warning(
                    "No members returned for project %s (%s); GitLab returns [] for tokens "
                    "below the required role on private projects. Falling back to creator-only.",
                    project_id, project_name,
                )
            await self._apply_creator_fallback_for_project(project)
            return

        members = members_res.data
        # Keep highest access_level when a user appears via multiple sources
        for member in members:
            existing = dict_member.get(member.id)
            if existing is None:
                dict_member[member.id] = member
                continue
            new_level = getattr(member, "access_level", 0) or 0
            old_level = getattr(existing, "access_level", 0) or 0
            if new_level > old_level:
                dict_member[member.id] = member

        # Inject creator so Admin/Auditor personas (no membership row) get access, but only
        # when the creator gets the token's view: a creator listed under their own account
        # gets what their own membership gives.
        # The project folder is granted to every member at Guest or above. Restricting
        # it to direct members drops people who arrive through the group, a filter
        # that omitted an ancestor, or a project/group share. Work items inherit the
        # project, so a duplicate grant is harmless and a missing one hides the folder.
        # Only an admin or an auditor reads the project without a membership: for any other token the injected row is
        # not one, so the token's account that left the project keeps no confidential issue it wrote.
        readers = dict_member if c._is_admin or c._is_auditor else dict(dict_member)
        if c._creator_token_view:
            c.users._inject_creator_member_into(dict_member)
        c._project_reader_ids[int(project_id)] = project_reader_ids(readers.values())
        c._project_readers_unknown.discard(int(project_id))

        permission_project_level: list[Permission] = []
        permission_work_items_level: list[Permission] = []
        permission_confidential_level: list[Permission] = []
        permission_code_repo_level: list[Permission] = []
        permission_merge_requests_level: list[Permission] = []

        for member in dict_member.values():
            level: int = getattr(member, "access_level", 0) or 0
            # Minimal Access (5) cannot see the project. Skip it before the lookup, so an
            # unreadable member who would get no grant cannot hold back the rewrite.
            if level < 10 or not member_has_access(member):
                continue
            try:
                permission = await self._transform_restrictions_to_permissions(member)
            except PrincipalLookupError as e:
                # A member whose identity could not be read is unknown, not gone: keep the
                # stored grants rather than rewrite them without that member.
                self.logger.warning(
                    "Could not resolve a member of project %s (%s): %s. Keeping its stored access.",
                    project_id, project_name, error_text(e),
                )
                c.note_sync_problem(f"members of project {project.path_with_namespace}: {e}")
                await c.data_entities_processor.on_new_record_groups(
                    [(group, None) for group in self._build_project_record_groups(project)]
                )
                return
            if not permission:
                continue
            permission_project_level.append(permission)
            if level == 10:
                permission_work_items_level.append(permission)
            elif level >= 20:
                permission_work_items_level.append(permission)
                permission_confidential_level.append(permission)
                permission_merge_requests_level.append(permission)
                permission_code_repo_level.append(permission)
            elif level >= 15:
                permission_work_items_level.append(permission)
                permission_confidential_level.append(permission)
            else:
                self.logger.warning(
                    "Member %s has unrecognized access level %s, skipping", member.id, level
                )

        (
            project_record_group,
            work_items_record_group,
            confidential_record_group,
            merge_requests_record_group,
            code_repo_record_group,
        ) = self._build_project_record_groups(project)
        await c.data_entities_processor.on_new_record_groups(
            [
                (project_record_group, permission_project_level),
                (work_items_record_group, permission_work_items_level),
                (confidential_record_group, permission_confidential_level),
                (code_repo_record_group, permission_code_repo_level),
                (merge_requests_record_group, permission_merge_requests_level),
            ]
        )
        await self._rejudge_confidential_exceptions(project, list(readers.values()))

    async def _exception_holder_permission(self, user_id: str) -> Permission | None:
        """The grant a confidential issue's author or assignee gets; None for none."""
        found = await self._exception_holder(user_id)
        return found if isinstance(found, Permission) else None

    async def _exception_holder(self, user_id: str) -> Permission | _NotTheirs | None:
        """The grant a confidential issue's author or assignee gets. The link of an account the token signs in as, or
        signed in as before, can answer a previous authenticator, so its user counts only when their address is one
        GitLab showed for that account: from GET /user while the token signed in as it and, for a former one, on this
        run's row. ``NOT_THEIRS`` when the id answers a user under another address: the account's own user may still
        hold a grant, which is then not removed."""
        # Defined beside ProjectsSync, whose module imports this one.
        from app.connectors.sources.gitlab.projects import PrincipalLookupError

        c = self.c
        current = user_id in c.current_token_ids()
        if current or user_id in (c.retired_token_ids() or set()):
            shown = c.current_token_addresses(user_id) if current else c.retired_token_addresses(user_id)
            if not shown:
                return None
            try:
                user = await c.data_entities_processor.get_user_by_source_id(
                    source_user_id=user_id, connector_id=c.connector_id, raise_on_error=True,
                )
            except Exception as e:
                raise PrincipalLookupError(f"user {user_id}: {e}") from e
            email = (getattr(user, "email", None) or "").strip()
            if not email:
                return None
            if email.lower() not in shown:
                return NOT_THEIRS
            # The address is remembered before it is granted, so that it is still named once she has left.
            if not await c.remember_row_address(user_id, email):
                raise PrincipalLookupError(f"user {user_id}: its address could not be remembered")
            return _account_grant(email, user_id)
        return await self._create_permission_from_principal(
            EntityType.USER.value, user_id, PermissionType.OWNER.value, create_pseudo_group_if_missing=True,
        )

    async def _leaver_principals(self, user_id: str) -> list[Permission]:
        """Whom a GitLab id that no longer reads the project holds grants as: its linked user, or its pseudo-group. A
        retired token id holds them as every address GitLab showed for it, and is not looked up: its link may answer
        another user (the creator), whose grant is not hers. Nothing is created; a failed read raises."""
        c = self.c
        if user_id in (c.retired_token_ids() or set()):
            # Not an address a current token id shows now: the grant on it is that account's own. The start-up
            # account's addresses count only while it is still the token's: after a re-authorisation they are hers.
            startup = c._gitlab_user_addresses if str(c._gitlab_user_id) in c.current_token_ids() else set()
            taken = startup | c._token_account_addresses
            return [_account_grant(address, user_id) for address in sorted(c.retired_token_addresses(user_id) - taken)]
        processor = c.data_entities_processor
        user = await processor.get_user_by_source_id(
            source_user_id=user_id, connector_id=c.connector_id, raise_on_error=True,
        )
        if user and getattr(user, "email", None):
            return [_account_grant(user.email, user_id)]
        group = await processor.get_user_group_by_external_id(
            connector_id=c.connector_id, external_id=user_id, raise_on_error=True,
        )
        if group:
            return [Permission(external_id=group.source_user_group_id, type=PermissionType.OWNER, entity_type=EntityType.GROUP)]
        return []

    async def _rejudge_confidential_exceptions(self, project: Project, members: list[GroupMember] | None) -> bool:
        """Give each stored confidential issue of the project the author and assignee grants this run's members
        allow, from the ids stored on it: an issue that is not edited is not listed again, so this is the only place a
        member who left loses it, and where one who was missed once gets it back. ``None`` members (unknown) withhold
        them all. A read that fails changes nothing. False when the issues were not checked."""
        c = self.c
        try:
            return await self._rejudge_project(project, members)
        except Exception as e:
            log_failure(
                self.logger, "gitlab.confidential.rejudge_failed", e, include_error_text=False,
                project_id=int(project.id),
            )
            c.note_sync_problem(
                f"confidential issues of project {project.path_with_namespace}: their author and assignee access "
                "could not be checked"
            )
            return False

    async def _rejudge_project(self, project: Project, members: list[GroupMember] | None) -> bool:
        c = self.c
        withhold = members is None
        if not c.token_ids_known():
            # Any member may be an account the token signs in as, which is never resolved: nothing is granted. Nor is
            # anything withheld: a ticket naming one of them could not be given it back.
            c.note_sync_problem(
                f"confidential issues of project {project.path_with_namespace}: not checked, the accounts the "
                "connector signs in as could not be read"
            )
            return False
        active, inactive = exception_holder_ids(members or [])
        # A run with readers only adds to a ticket naming an id the token signs or signed in as, so it could not give
        # back what withholding took: such tickets are left as they are.
        tokens = c.current_token_ids() | (c._remembered_token_ids or set()) if withhold else c.current_token_ids()
        # Ids that neither read the project nor are kept: their grants go also from a ticket that may only gain some.
        gone = (lambda ids: ids - active - inactive - tokens) if not withhold else (lambda ids: set())
        # The ids the token signs in as that still read the project: a member's, and an admin's or an auditor's without a
        # membership. None while the members are unread.
        reading = c.current_token_ids()
        if withhold:
            reading = set()
        elif not (c._is_admin or c._is_auditor):
            reading = reading & (active | inactive)
        tickets, legacy = await self._stored_confidential_tickets(int(project.id))
        if legacy:
            log_event(self.logger, "gitlab.confidential.legacy_tickets", project_id=int(project.id), tickets=legacy)
        if not tickets:
            return True

        resolved: dict[str, Permission | _NotTheirs | list[Permission] | None | Exception] = {}
        for ticket in tickets:
            ticket.add_only = ticket.unmappable or bool(ticket.ids & (inactive | tokens))
            mine = ticket.ids & c.current_token_ids()
            # The token owner's grant may be stored on the account's own node, which names no address. It stays there only
            # while the user linked to the account has an address GitLab shows for it: looked up here, listed as a member
            # or not. An account that left loses it without a lookup, so a failed one cannot keep it.
            on_node = {i for i in mine & reading if self._account_node(i) in ticket.holders}
            for user_id in sorted((ticket.ids & active) | on_node):
                if user_id not in resolved:
                    try:
                        resolved[user_id] = await self._exception_holder(user_id)
                    except Exception as e:
                        resolved[user_id] = e
                found = resolved[user_id]
                if isinstance(found, Exception):
                    if user_id in mine:
                        ticket.own_lookup_failed = True
                    else:
                        ticket.lookup_failed = True
                elif found is NOT_THEIRS:
                    ticket.add_only = True
                elif found is not None and user_id in active:
                    ticket.wanted.append(found)
            for user_id in mine:
                if isinstance(resolved.get(user_id), Exception):
                    continue
                # The token's own account loses the addresses GitLab showed for it before and shows no more. While the
                # members are unread it loses every one: it is the one holder such a ticket can be given back, on the next
                # run with members. So it does once it has left the project. By address: with no member listed, its link
                # can answer the creator.
                shown = c.current_token_addresses(user_id)
                known = shown | c._remembered_token_addresses.get(user_id, set())
                ticket.left.extend(
                    _account_grant(a, user_id) for a in sorted(known - shown if user_id in reading else known)
                )
                if user_id not in reading or not isinstance(resolved.get(user_id), Permission):
                    ticket.left_principals.add(self._account_node(user_id))
        await self._resolve_wanted_edges(tickets)
        # After the wanted grants: one with no principal yet makes its ticket add-only, and so a ticket to trim.
        for ticket in tickets:
            if ticket.add_only and not ticket.lookup_failed:
                for user_id in sorted(gone(ticket.ids)):
                    key = f"left:{user_id}"
                    if key not in resolved:
                        try:
                            resolved[key] = await self._leaver_principals(user_id)
                        except Exception as e:
                            resolved[key] = e
                    found = resolved[key]
                    if isinstance(found, Exception):
                        ticket.lookup_failed = True
                    elif isinstance(found, list):
                        ticket.left.extend(found)
                        ticket.left_principals.add(self._account_node(user_id))
        await self._resolve_left_principals(tickets)

        kept = [t for t in tickets if t.lookup_failed or t.own_lookup_failed or t.unmappable]
        if kept:
            log_event(
                self.logger, "gitlab.confidential.rejudge_kept", level=logging.WARNING,
                project_id=int(project.id), tickets=len(kept),
            )
            c.note_sync_problem(
                f"confidential issues of project {project.path_with_namespace}: {len(kept)} kept their access, as "
                "who may read them could not be worked out"
            )
        stored_edges = sum(len(t.stored) for t in tickets)
        # Withholding is not capped: the cap guards against members read wrong, and here none were read.
        ceiling = stored_edges if withhold else max(REMOVAL_FLOOR, int(stored_edges * REMOVAL_SHARE))
        pending_removals = sum(len(t.removals if t.writable_as_wanted else t.left_removals) for t in tickets)
        removed = 0
        to_write: list[_Ticket] = []
        to_add: list[_Ticket] = []
        to_trim: list[_Ticket] = []
        for ticket in tickets:
            if not ticket.writable_as_wanted:
                # Its stored grants include one this run may not remove: the missing ones are only added, and the
                # grants of the ids that left are removed one by one.
                if ticket.new_principal_adds:
                    to_add.append(ticket)
                trim = ticket.left_removals
                if trim and not (removed and removed + len(trim) > ceiling):
                    removed += len(trim)
                    to_trim.append(ticket)
                continue
            if not (ticket.adds or ticket.removals):
                continue
            if ticket.removals:
                # A run never applies more removals than the ceiling: a mapping defect would compute them every run.
                if removed and removed + len(ticket.removals) > ceiling:
                    # Its removals wait for a later run; the grants it lacks do not.
                    if ticket.new_principal_adds:
                        to_add.append(ticket)
                    continue
                removed += len(ticket.removals)
            to_write.append(ticket)
        if not withhold:
            await self._tell_removals_limited(project, pending_removals, ceiling)
        written = await self._write_rejudged(to_write, to_add, to_trim)
        log_event(
            self.logger, "gitlab.confidential.rejudged", project_id=int(project.id), tickets=len(tickets),
            written=written, removed=removed, pending_removals=pending_removals - removed, withheld=withhold,
        )
        return True

    async def _stored_confidential_tickets(self, project_id: int) -> tuple[list[_Ticket], int]:
        """The project's live confidential tickets that carry their author's id, with their direct grants, by key; and
        how many carry none (written before the ids were kept)."""
        c = self.c
        records, tickets_col = CollectionNames.RECORDS.value, CollectionNames.TICKETS.value
        async with c.data_store_provider.transaction() as tx:
            nodes = await tx.get_nodes_by_filters(
                collection=records,
                filters={
                    "connectorId": c.connector_id,
                    "externalGroupId": f"{project_id}-confidential-work-items",
                    "recordType": RecordTypes.TICKET.value,
                },
                return_fields=["_key", "isDeleted"],
                raise_on_error=True,
            )
            keys = sorted({str(n.get("_key") or n.get("id")) for n in nodes if not n.get("isDeleted")} - {"None"})
            docs: dict[str, dict] = {}
            for i in range(0, len(keys), _READ_CHUNK):
                for doc in await tx.get_nodes_by_field_in(
                    tickets_col, "_key", keys[i:i + _READ_CHUNK],
                    ["_key", "reporter_source_id", "assignee_source_id"], raise_on_error=True,
                ):
                    docs[str(doc.get("_key") or doc.get("id"))] = doc
            out: list[_Ticket] = []
            legacy = 0
            for key in keys:
                doc = docs.get(key) or {}
                reporter = doc.get("reporter_source_id")
                if not reporter:
                    legacy += 1
                    continue
                ids = {str(reporter), *(str(a) for a in (doc.get("assignee_source_id") or []) if a is not None)}
                stored: set[tuple[str, str]] = set()
                unmappable = False
                for edge in await tx.get_edges_to_node(
                    f"{records}/{key}", CollectionNames.PERMISSION.value, raise_on_error=True,
                ):
                    principal = _edge_principal(edge)
                    if principal is None:
                        unmappable = True
                    else:
                        stored.add((principal, str(edge.get("role"))))
                out.append(_Ticket(key=key, ids=ids, stored=stored, unmappable=unmappable))
        return out, legacy

    async def _resolve_wanted_edges(self, tickets: list[_Ticket]) -> None:
        """The edges the processor would write for each ticket's wanted grants, read without creating anything and
        with the same address check as the write, so a ticket is rewritten only where the write would differ. A wanted
        address with no principal yet makes its ticket add-only."""
        c = self.c
        found: dict[tuple[str, str, str | None], str | None] = {}
        async with c.data_store_provider.transaction() as tx:
            for ticket in tickets:
                held = ticket.holders
                for permission in ticket.wanted:
                    named = permission.entity_type == EntityType.USER and permission.external_id
                    account = self._account_node(permission.external_id) if named else None
                    principal = account if account in held else await self._stored_principal(permission, tx, found)
                    if principal:
                        edge = (principal, permission.type.value)
                        ticket.wanted_edges.add(edge)
                        ticket.wanted_by_edge.setdefault(edge, permission)
                    elif permission.entity_type == EntityType.USER:
                        # The write would give this address a new person, so the user's stored grant may be theirs
                        # under a node this lookup cannot reach (one with no org named): only add.
                        ticket.add_only = True

    async def _resolve_left_principals(self, tickets: list[_Ticket]) -> None:
        """The stored principals of each ticket's grants of the ids that left, read as ``_resolve_wanted_edges`` does."""
        if not any(ticket.left for ticket in tickets):
            return
        c = self.c
        found: dict[tuple[str, str, str | None], str | None] = {}
        async with c.data_store_provider.transaction() as tx:
            for ticket in tickets:
                for permission in ticket.left:
                    principal = await self._stored_principal(permission, tx, found)
                    if principal:
                        ticket.left_principals.add(principal)

    def _account_node(self, gitlab_id: str) -> str:
        """``<collection>/<key>`` of a GitLab account's own node. With the connector's accounts kept in the graph
        (``graph_mode_key``), a grant that names the account is written on it and not on its user. The key is derived, so
        this reads nothing, and without that setting no grant has it."""
        c = self.c
        key = account_node_id(c.data_entities_processor.org_id, c.connector_id, gitlab_id)
        return f"{CollectionNames.SOURCE_ACCOUNTS.value}/{key}"

    async def _stored_principal(
        self, permission: Permission, tx: object, found: dict[tuple[str, str, str | None], str | None],
    ) -> str | None:
        """``<collection>/<key>`` of the user, person or group a grant write would give ``permission`` to, without creating
        one."""
        c = self.c
        if permission.entity_type == EntityType.USER:
            principal = ("email", str(permission.email), permission.external_id)
        else:
            principal = ("group", str(permission.external_id), None)
        if principal not in found:
            if principal[0] == "email":
                hit = await c.data_entities_processor._resolve_principal(
                    principal[1], tx, create_if_missing=False, account=(c.connector_id, principal[2]),
                )
                found[principal] = f"{hit[1]}/{hit[0]}" if hit else None
            else:
                group = await tx.get_user_group_by_external_id(
                    connector_id=c.connector_id, external_id=principal[1], raise_on_error=True,
                )
                found[principal] = f"{CollectionNames.GROUPS.value}/{group.id}" if group else None
        return found[principal]

    async def _write_rejudged(self, tickets: list[_Ticket], add_to: list[_Ticket], trim: list[_Ticket] = ()) -> int:
        """Write the wanted grants of each of ``tickets`` in place of its stored ones, add the missing ones to each of
        ``add_to``, and remove those of the ids that left from each of ``trim``; the first failure stops the rest until
        the next run."""
        c = self.c
        if not tickets and not add_to and not trim:
            return 0
        processor = c.data_entities_processor
        stored = await processor.get_typed_records_by_ids(
            sorted({t.key for t in (*tickets, *add_to, *trim)}), raise_on_error=True,
        )
        written = 0
        writes = [*((t, "replace") for t in tickets), *((t, "add") for t in add_to), *((t, "trim") for t in trim)]
        for ticket, how in writes:
            record = stored.get(ticket.key)
            if record is None:
                continue
            try:
                if how == "replace":
                    await processor.on_updated_record_permissions(record, ticket.wanted)
                elif how == "trim":
                    await processor.remove_record_permissions(
                        record, sorted({principal for principal, _ in ticket.left_removals}),
                    )
                else:
                    await processor.add_record_permissions(
                        record, [ticket.wanted_by_edge[edge] for edge in sorted(ticket.new_principal_adds)],
                    )
            except Exception as e:
                log_failure(self.logger, "gitlab.confidential.rejudge_write_failed", e, include_error_text=False)
                c.note_sync_problem("confidential issues: an author or assignee access change could not be saved")
                break
            written += 1
        return written

    async def _tell_removals_limited(self, project: Project, pending: int, ceiling: int) -> None:
        """Tell the owner when removals wait for later runs, again when the number of runs they need changes, at most
        daily. Never raises."""
        c = self.c
        key = REMOVALS_LIMITED_KEY.format(project_id=int(project.id))
        runs = math.ceil(pending / ceiling) if pending > ceiling else 0
        try:
            told = await c.record_sync_point.read_sync_point(key) or {}
            told_runs = int(told.get("runs") or 0)
            now = get_epoch_timestamp_in_ms()
            if runs == 0:
                if told_runs:
                    await c.record_sync_point.update_sync_point(key, {"runs": 0, "toldAt": 0})
                return
            if runs == told_runs or now - int(told.get("toldAt") or 0) < _REMOVALS_NOTICE_INTERVAL_MS:
                return
            log_event(
                self.logger, "gitlab.confidential.removals_limited", level=logging.WARNING,
                project_id=int(project.id), pending=pending, ceiling=ceiling,
            )
            outcome = await c.notify_and_wait(
                type=NotificationType.CONNECTOR_WARNING,
                severity=NotificationSeverity.WARNING,
                title=c._notification_title("removing confidential issue access slowly"),
                message=(
                    f"Confidential issue access in project {project.path_with_namespace}: {pending} removals are being "
                    f"applied at most {ceiling} per sync. If members were not removed in GitLab, check the "
                    "connector's account."
                ),
            )
            if outcome is NotificationOutcome.SENT:
                # Saved only once delivered, so a notice that did not go out is tried again next run.
                await c.record_sync_point.update_sync_point(key, {"runs": runs, "toldAt": now})
        except Exception as e:
            log_failure(self.logger, "gitlab.confidential.removals_notice_failed", e, include_error_text=False)

    async def _transform_restrictions_to_permissions(
        self, member: GroupMember
    ) -> Permission | None:
        """Build a ``Permission`` object for a member by looking up the AppUser or creating a pseudo-group."""
        return await self._create_permission_from_principal(
            EntityType.USER.value,
            str(member.id),
            PermissionType.OWNER.value,
            create_pseudo_group_if_missing=True,
        )

    async def _create_permission_from_principal(
        self,
        principal_type: str,
        principal_id: str,
        permission_type: PermissionType,
        *,
        create_pseudo_group_if_missing: bool = False,
    ) -> Permission | None:
        """Look up a principal in the DB and return the appropriate ``Permission`` object.

        When a user is not found and ``create_pseudo_group_if_missing`` is True,
        creates a pseudo-group to preserve the permission until a real AppUser
        row is created on the next sync. A lookup or write that fails raises
        ``PrincipalLookupError``: the grant is unknown, which is not "no grant".
        """
        # Defined beside ProjectsSync, whose module imports this one.
        from app.connectors.sources.gitlab.projects import PrincipalLookupError

        c = self.c
        try:
            if principal_type == EntityType.USER.value:
                user = await c.data_entities_processor.get_user_by_source_id(
                    source_user_id=principal_id,
                    connector_id=c.connector_id,
                    raise_on_error=True,
                )
                if user:
                    # The GitLab user id the member is listed with (``id`` on each member, Group and project members
                    # API), so at a re-used address the grant reaches only the account holding it now.
                    return Permission(
                        email=user.email,
                        external_id=principal_id,
                        type=permission_type,
                        entity_type=EntityType.USER,
                    )
                if create_pseudo_group_if_missing:
                    pseudo_group = await c.data_entities_processor.get_user_group_by_external_id(
                        connector_id=c.connector_id,
                        external_id=principal_id,
                        raise_on_error=True,
                    )
                    if not pseudo_group:
                        pseudo_group = await self._create_pseudo_group(principal_id)
                    else:
                        await self._keep_pseudo_group(principal_id)
                    if pseudo_group:
                        self.logger.debug(
                            "Using pseudo-group for user %s (no email available)", principal_id
                        )
                        return Permission(
                            external_id=pseudo_group.source_user_group_id,
                            type=permission_type,
                            entity_type=EntityType.GROUP,
                        )
                self.logger.debug("User %s not found in DB, skipping permission", principal_id)
                return None
        except Exception as e:
            raise PrincipalLookupError(f"user {principal_id}: {e}") from e

    async def _keep_pseudo_group(self, account_id: str) -> None:
        """Note every stored copy of a reused pseudo-group kept, so the unlink after a full
        sync leaves them alone (older syncs could store several, and grants may sit on any);
        a lookup that fails makes the run incomplete instead."""
        c = self.c
        try:
            # It stands for one account, its only member: there is no member list to read.
            await c.data_entities_processor.note_kept_user_group(c.connector_id, account_id, access_read=True)
        except Exception as e:
            self.logger.error("Could not keep the pseudo-group of user %s: %s", account_id, error_text(e))
            c.note_sync_problem(f"pseudo-group of user {account_id}: could not be kept: {e}")

    async def _create_pseudo_group(self, account_id: str) -> AppUserGroup:
        """Create a pseudo-group for a user without an email address.

        The pseudo-group preserves the permission until the user's real
        AppUser row is created on the next sync. A failed write raises.
        """
        c = self.c
        pseudo_group = AppUserGroup(
            app_name=Connectors.GITLAB,
            connector_id=c.connector_id,
            source_user_group_id=account_id,
            name=f"{PSEUDO_USER_GROUP_PREFIX}_{account_id}",
            org_id=c.data_entities_processor.org_id,
        )
        await c.data_entities_processor.on_new_user_groups([(pseudo_group, [])])
        self.logger.debug("Created pseudo-group for user without email: %s", account_id)
        return pseudo_group


class GitLabIssuesPermissionsMixin:
    """The permission-reading half of ``IssuesSync``: who keeps a confidential issue. Without a licence key
    nobody new does; the processor keeps the stored grants."""

    async def _confidential_exception_permissions(self, issue: ProjectIssue) -> list[Permission]:
        """Principals who see a confidential issue regardless of their project role.

        Resolved through the same path as member permissions, so an author without a resolvable identity is parked on
        a pseudo-group rather than dropped. A lookup that fails raises, so the issue is retried instead of rewritten
        without that grant; only the token's own account is left out instead, so that its lookup never holds an edit
        that takes somebody else's grant, and the stored-issue check of a later run gives it its own back. Empty when the project's readers, or the accounts the token signs in as, are unknown: the
        grants are withheld, not kept, and the stored-issue check of the run that reads them gives them back.
        """
        # Defined beside ProjectsSync, whose module imports this one.
        from app.connectors.sources.gitlab.projects import PrincipalLookupError

        if await self.c.data_entities_processor.skips_permission_writes(self.c.connector_id):
            return []
        c = self.c
        candidates: list[int] = []
        author = getattr(issue, "author", None) or {}
        people = [author, *(getattr(issue, "assignees", None) or [])]
        # A blocked or banned author or assignee reads nothing on GitLab.
        candidates.extend(
            int(person["id"]) for person in people
            if isinstance(person, dict) and person.get("id") is not None
            and (person.get("state") or "active") == "active"
        )
        # The exception sits on top of reading the project: an author removed from it, or one
        # who filed it while the project was public, reads nothing there on GitLab. The grant
        # is direct, so it would outlive the project membership it depends on.
        if not c.token_ids_known():
            # Any author may be an account the token signs in as, which is never resolved.
            self.logger.warning(
                "Accounts the token signs in as unknown; confidential issue %s of project %s gets no author or "
                "assignee grant", getattr(issue, "iid", issue.id), issue.project_id,
            )
            return []
        readers = await self._project_readers(issue.project_id)
        if readers is None:
            self.logger.warning(
                "Members of project %s unreadable; confidential issue %s gets no author or assignee grant",
                issue.project_id, getattr(issue, "iid", issue.id),
            )
            return []
        candidates = [user_id for user_id in candidates if user_id in readers]

        permissions: list[Permission] = []
        seen: set[int] = set()
        for user_id in candidates:
            if user_id in seen:
                continue
            seen.add(user_id)
            try:
                permission = await c.projects._exception_holder_permission(str(user_id))
            except PrincipalLookupError as e:
                if str(user_id) not in c.current_token_ids():
                    raise
                log_failure(
                    self.logger, "gitlab.confidential.own_account_unread", e, include_error_text=False,
                    project_id=int(issue.project_id),
                )
                problem = (
                    f"confidential issues of project {issue.project_id}: the connector's own account could not be looked "
                    "up, so it gets its access to the ones it wrote or is assigned on a later sync"
                )
                if problem not in c.sync_problems:
                    c.note_sync_problem(problem)
                continue
            if permission:
                permissions.append(permission)
        return permissions

    async def _project_readers(self, project_id: int | str) -> set[int] | None:
        """This run's reader ids of the project; read now when a reindex comes outside a sync. None if unknown. Read
        at most once per run: a project whose members could not be read stays unknown until the next run."""
        c = self.c
        pid = int(project_id)
        readers = c._project_reader_ids.get(pid)
        if readers is not None:
            return readers
        if pid in c._project_readers_unknown:
            return None
        res = await c.runtime.ds_call(WholePages(c.data_source.list_project_members_all), project_id=pid)
        if not res.success or not res.data:
            c._project_readers_unknown.add(pid)
            return None
        c._project_reader_ids[pid] = readers = project_reader_ids(res.data)
        return readers
