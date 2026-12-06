"""
Project synchronisation for the GitLab connector.

Responsibilities:
- Resolve the set of projects to sync (applying GROUP_IDS / PROJECT_IDS filters).
- Create group-level and project-level ``RecordGroup`` nodes with correct permissions.
- Build the included-group hierarchy so the browse-view tree resolves correctly.
- Handle the ``list_project_members_all`` failure / empty-result fallback chain.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from gitlab.v4.objects import GroupMember, Project

from app.config.constants.arangodb import Connectors, PermissionModel
from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError, listed
from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
from app.models.entities import AppUserGroup, RecordGroup, RecordGroupType
from app.models.permission import EntityType, Permission, PermissionType

from .constants import PSEUDO_USER_GROUP_PREFIX

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.connectors.sources.gitlab.connector import GitLabConnector


class PrincipalLookupError(Exception):
    """A member's stored identity could not be read: their grant is unknown, not absent."""


def _parent_when_synced(full_path: str, group_paths: list[str]) -> str | None:
    """Parent path only when that ancestor is in this sync.

    A parent that is not being written becomes an empty placeholder. Children
    that inherit from it never reach the app, so the project is invisible.
    """
    if "/" not in str(full_path):
        return None
    parent_path = str(full_path).rsplit("/", 1)[0]
    if parent_path not in {str(path) for path in group_paths}:
        return None
    return parent_path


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


def _filter_op_val(f: Any) -> str:
    """Lower-cased string value of a Filter's operator."""
    op = f.operator
    return (op.value if hasattr(op, "value") else str(op)).lower()


class ProjectsSync:
    """Handles project-level record-group creation and permission syncing."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def sync_all_projects(self) -> None:
        """Sync all project record groups, issues, MRs, and code repos."""
        from app.connectors.core.base.sync_point.sync_point import generate_record_sync_point_key
        from app.utils.time_conversion import get_epoch_timestamp_in_ms
        from .models import GitlabLiterals

        current_timestamp = get_epoch_timestamp_in_ms()
        gitlab_record_group_sync_key = generate_record_sync_point_key(
            Connectors.GITLAB.value,
            GitlabLiterals.RECORD_GROUP.value,
            GitlabLiterals.GLOBAL.value,
        )
        await self._sync_projects()
        await self.c.record_sync_point.update_sync_point(
            gitlab_record_group_sync_key,
            {GitlabLiterals.LAST_SYNC_TIME.value: current_timestamp},
        )

    async def _sync_projects(self) -> None:
        """Sync each project: members, issues, MRs, and code repository."""
        projects = await self._resolve_projects_with_filters(prune=True)
        if not projects:
            self.logger.warning("No projects to sync after applying filters")
            return
        self.c.progress.set_units("project", 0, len(projects))
        incomplete: list[str] = []
        for project in projects:
            project_id: int = project.id
            project_path: str = project.path_with_namespace
            problems_before = len(self.c.sync_problems)
            for step_name, step in (
                ("members", lambda: self._sync_project_members_as_pseudo(project)),
                ("issues", lambda: self.c.issues.fetch_issues_batched(project_id)),
                ("milestones and iterations", lambda pid=project_id: self.c.work_periods.sync_project(pid)),
                # Before the MRs: indexing links an MR to the code files it changed (MODIFIES) through
                # the code checkpoint, which a first walk writes only when it ends. An MR indexed before
                # that is never linked, and it is not indexed again until it changes.
                (
                    "code",
                    lambda: self.c.repos.run(project_id, project_path, project.default_branch),
                ),
                ("merge_requests", lambda: self.c.merge_requests.fetch_prs_batched(project_id)),
            ):
                self.c.run_state.raise_if_rejected()
                try:
                    await step()
                except ReconnectRequiredError:
                    raise
                except Exception as e:
                    self.logger.error(
                        "Unhandled error syncing %s for project %s (%s); continuing: %s",
                        step_name, project_id, project_path, e, exc_info=True,
                    )
                    self.c.note_sync_problem(f"{step_name} of project {project_path}: {e}")
            self.c.progress.advance_units("project")
            if len(self.c.sync_problems) > problems_before:
                incomplete.append(project_path)
        self.c.run_state.raise_if_rejected()
        if incomplete:
            self.c.run_state.note(
                f"These projects did not sync completely: {listed(incomplete)}. The next sync tries again; if it "
                "keeps failing, check that the connected account can read them and that a selected branch exists."
            )

    # ------------------------------------------------------------------
    # Project resolution
    # ------------------------------------------------------------------

    async def _resolve_projects_with_filters(self, *, prune: bool = False) -> list[Project]:
        """Resolve projects to sync from sync filters.

        Semantics:
        - ``PROJECT_IDS IN`` is authoritative: only listed projects sync.
        - ``GROUP_IDS IN`` (without ``PROJECT_IDS IN``): expand to all projects
          under each listed group/subgroup hierarchy.
        - ``NOT_IN`` filters are subtractive.

        Also seeds ``c._gitlab_included_group_paths`` so each project's
        ``RecordGroup`` can be linked to a parent group node. ``prune`` (the sync's
        own call) removes stored projects a complete listing no longer names.
        """
        c = self.c
        if not c.data_source:
            raise Exception("GitLab data source not initialized")
        c._gitlab_included_group_paths = None
        sf = c.sync_filters

        grp_f = sf.get(SyncFilterKey.GROUP_IDS) if sf else None
        proj_f = sf.get(SyncFilterKey.PROJECT_IDS) if sf else None
        grp_paths = list(grp_f.value) if (grp_f and not grp_f.is_empty()) else []  # type: ignore[arg-type]
        proj_paths = list(proj_f.value) if (proj_f and not proj_f.is_empty()) else []  # type: ignore[arg-type]
        grp_op = _filter_op_val(grp_f) if grp_paths else None
        proj_op = _filter_op_val(proj_f) if proj_paths else None

        grp_in = grp_paths if grp_op == FilterOperator.IN else []
        grp_not_in = grp_paths if grp_op == FilterOperator.NOT_IN else []
        proj_in = proj_paths if proj_op == FilterOperator.IN else []
        proj_not_in = proj_paths if proj_op == FilterOperator.NOT_IN else []

        by_id: dict[int, Project] = {}
        listing_complete = True
        unreadable: list[str] = []

        if proj_in:
            for pth in proj_in:
                res = await c.runtime.ds_call(c.data_source.get_project, pth)
                project = res.data if res.success else None
                if not project and res.status_code == 404:
                    project = await c.removed_projects.moved_or_remove(pth)
                if not project:
                    self.logger.error("Repository not found or inaccessible: %s (%s)", pth, res.error)
                    if res.status_code in (403, 404):
                        unreadable.append(pth)
                    if res.status_code != 404:
                        c.note_failed_read(f"project {pth}", res)
                    continue
                by_id[int(project.id)] = project
                await c.removed_projects.remember(pth, int(project.id))
        elif grp_in:
            for gp in grp_in:
                gres = await c.runtime.paged_list(
                    c.data_source.list_group_projects, gp,
                    include_subgroups=True,
                    progress_label=f"list_group_projects({gp})",
                )
                if not gres.success:
                    self.logger.error("Could not list projects for group %s: %s", gp, gres.error)
                    if gres.status_code in (403, 404):
                        unreadable.append(gp)
                    c.note_failed_read(f"projects of group {gp}", gres)
                    listing_complete = False
                    continue
                for p in gres.data or []:
                    by_id[int(p.id)] = p
        else:
            res = await c.scope.paged_list_projects_with_role_fallback(
                pagination="keyset", order_by="id", sort="asc", per_page=100,
                progress_label="list_projects unscoped",
            )
            if not res.success:
                raise Exception("Error in fetching projects")
            for p in res.data or []:
                by_id[int(p.id)] = p

        if unreadable and prune:
            c.run_state.note(
                f"These selected projects or groups were deleted, moved, or are not readable by the connected "
                f"account: {listed(unreadable)}. Give the account access, or remove them from the filter."
            )

        candidates = list(by_id.values())
        if proj_not_in:
            excluded = set(proj_not_in)
            candidates = [
                p for p in candidates
                if getattr(p, "path_with_namespace", None) not in excluded
            ]
        if grp_not_in:
            candidates = [
                p for p in candidates
                if not _namespace_under_any_prefix(_namespace_full_path(p), grp_not_in)
            ]

        if prune and listing_complete and not proj_in:
            # The path filter answers a missing project by its own 404 above; here a project
            # that left the listing (transferred out of the group, deleted, unreadable) would
            # otherwise keep the members it had on its last sync.
            await c.removed_projects.remove_unlisted({int(p.id) for p in candidates})

        if not candidates:
            return []

        included_group_paths = await self._build_included_group_hierarchy(
            candidates=candidates, grp_in=grp_in, grp_not_in=grp_not_in, proj_in=proj_in,
        )
        if included_group_paths:
            await self._ensure_gitlab_group_record_groups(included_group_paths)
            c._gitlab_included_group_paths = included_group_paths

        return candidates

    async def _build_included_group_hierarchy(
        self,
        *,
        candidates: list[Project],
        grp_in: list[str],
        grp_not_in: list[str],
        proj_in: list[str],
    ) -> list[str]:
        """Compute namespace paths whose ``RecordGroup`` nodes must exist for
        candidate projects to be reachable in the browse view."""
        seen: set[str] = set()
        ordered: list[str] = []

        def _add(path: str | None) -> None:
            if path and path not in seen:
                seen.add(path)
                ordered.append(path)

        for gp in grp_in:
            _add(gp)

        if proj_in:
            for p in candidates:
                if _namespace_is_group(p):
                    _add(_namespace_full_path(p))

        if grp_not_in and not grp_in and not proj_in:
            groups_res = await self.c.scope.paged_list_groups_with_role_fallback(
                per_page=100,
                progress_label="list_groups group NOT_IN hierarchy",
            )
            if groups_res.success and groups_res.data:
                excluded_set = set(grp_not_in)
                for g in groups_res.data:
                    gfp = getattr(g, "full_path", None)
                    if (
                        gfp
                        and gfp not in excluded_set
                        and not _namespace_under_any_prefix(gfp, grp_not_in)
                    ):
                        _add(gfp)

        return ordered

    # ------------------------------------------------------------------
    # Group RecordGroups
    # ------------------------------------------------------------------

    async def _ensure_gitlab_group_record_groups(self, group_paths: list[str]) -> None:
        """Create GitLab group record groups, parents first, before project groups reference them.

        A group whose member list cannot be read keeps its stored grants: projects
        inherit their group, so any substitute list would open every project to it.
        """
        c = self.c
        if not c.data_source:
            return
        self.logger.info("Ensuring GitLab group record groups for %s", group_paths)
        for group_path in sorted(group_paths, key=lambda path: str(path).count("/")):
            group_res = await c.runtime.ds_call(c.data_source.get_group, group_path)
            if not group_res.success and group_res.status_code != 404:
                c.note_failed_read(f"group {group_path}", group_res)
                if await c.data_entities_processor.has_stored_permissions(
                    "record_group", c.connector_id, group_path, keep=True,
                ):
                    # Unreadable for now is not gone: the stored group and its grants stay.
                    continue
            if not group_res.success or not group_res.data:
                creator_permission = c.creator_token_view_permission()
                if creator_permission is None:
                    self.logger.error(
                        "GitLab group %s not found/inaccessible (%s) and no creator to grant it to "
                        "(no creator identity, or a creator with their own GitLab account); "
                        "child projects will be orphaned in the browse view.",
                        group_path, group_res.error,
                    )
                    continue
                self.logger.warning(
                    "GitLab group %s not found/inaccessible (%s); creating creator-only RecordGroup.",
                    group_path, group_res.error,
                )
                group_rg = RecordGroup(
                    org_id=c.data_entities_processor.org_id,
                    name=group_path,
                    group_type=RecordGroupType.PROJECT.value,
                    connector_name=c.connector_name,
                    connector_id=c.connector_id,
                    external_group_id=group_path,
                    web_url=None,
                )
                await c.data_entities_processor.on_new_record_groups([(group_rg, [creator_permission])])
                continue

            group = group_res.data
            full_path = getattr(group, "full_path", None) or str(getattr(group, "id", group_path))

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
                            group_path, e,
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

            parent_path = _parent_when_synced(full_path, group_paths)
            group_rg = RecordGroup(
                org_id=c.data_entities_processor.org_id,
                name=getattr(group, "name", full_path) or full_path,
                group_type=RecordGroupType.PROJECT.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                external_group_id=full_path,
                parent_external_group_id=parent_path,
                web_url=getattr(group, "web_url", None),
                inherit_permissions=parent_path is not None,
            )
            await c.data_entities_processor.on_new_record_groups([(group_rg, group_permissions)])

    # ------------------------------------------------------------------
    # Project member sync
    # ------------------------------------------------------------------

    async def _sync_project_members_as_pseudo(self, project: Project) -> None:
        """Sync project members; create RecordGroups with correct permissions.

        Falls back to creator-only permissions when ``list_project_members_all``
        fails or returns an empty list (GitLab returns ``200 OK + []`` instead of
        403 for tokens below the required role on private projects).
        """
        c = self.c
        project_id = project.id
        project_name = project.name
        dict_member: dict[int, GroupMember] = {}
        self.logger.info("Syncing users for project %s", project_name)
        c._project_reader_ids.pop(int(project_id), None)
        members_res = await c.runtime.ds_call(
            c.data_source.list_project_members_all, project_id=project_id, get_all=True,
        )
        listing_failed = not members_res.success
        listing_empty = members_res.success and not (members_res.data or [])

        if listing_failed:
            c.note_failed_read(f"members of project {project.path_with_namespace}", members_res)
        if (listing_failed or listing_empty) and await c.data_entities_processor.has_stored_permissions(
            "record_group", c.connector_id, str(project_id), keep=True,
        ):
            # A list that could not be read, or came back empty, is not "nobody": the
            # stored grants stay until a real list replaces them.
            self.logger.warning(
                "Members of project %s (%s) unreadable or empty; keeping its stored access.",
                project_id, project_name,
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
                    self.logger.info("No members found for project %s", project_id)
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
        if c._creator_token_view:
            c.users._inject_creator_member_into(dict_member)
        c._project_reader_ids[int(project_id)] = project_reader_ids(dict_member.values())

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
                    project_id, project_name, e,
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
                    "Member %s has unrecognized access level %s, skipping", member.name, level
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

    def _build_project_record_groups(
        self, project: Project
    ) -> tuple[RecordGroup, RecordGroup, RecordGroup, RecordGroup, RecordGroup]:
        """Return ``(project, work_items, confidential_work_items, merge_requests,
        code_repo)`` record groups.

        Single source of truth for the five-RG shape to keep the creator-fallback
        path and the normal member-sync path in sync.

        Confidential work items are a separate group rather than a per-record ACL:
        the platform resolves access as a union with no deny, so a confidential issue
        left inheriting from the ordinary work-items group would still be reachable
        by every Guest holding it. A narrower group keeps the restriction while
        membership changes continue to propagate on their own.
        """
        c = self.c
        parent_for_project_rg: str | None = None
        if c._gitlab_included_group_paths:
            ns_path = _namespace_full_path(project)
            parent_for_project_rg = _longest_matching_group_path(
                ns_path, c._gitlab_included_group_paths
            )

        return (
            RecordGroup(
                org_id=c.data_entities_processor.org_id,
                name=project.path_with_namespace,
                group_type=RecordGroupType.PROJECT.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                external_group_id=str(project.id),
                parent_external_group_id=parent_for_project_rg,
                inherit_permissions=parent_for_project_rg is not None,
            ),
            RecordGroup(
                org_id=c.data_entities_processor.org_id,
                name="Work items",
                group_type=RecordGroupType.PROJECT.value,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                external_group_id=f"{project.id}-work-items",
                parent_external_group_id=str(project.id),
                inherit_permissions=True,
            ),
            RecordGroup(
                org_id=c.data_entities_processor.org_id,
                name="Confidential work items",
                group_type=RecordGroupType.PROJECT.value,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                external_group_id=f"{project.id}-confidential-work-items",
                parent_external_group_id=str(project.id),
            ),
            RecordGroup(
                org_id=c.data_entities_processor.org_id,
                name="Merge requests",
                group_type=RecordGroupType.PROJECT.value,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                external_group_id=f"{project.id}-merge-requests",
                parent_external_group_id=str(project.id),
            ),
            RecordGroup(
                org_id=c.data_entities_processor.org_id,
                name="Code repository",
                group_type=RecordGroupType.PROJECT.value,
                permission_model=PermissionModel.RECORD_GROUP_LEVEL,
                connector_name=c.connector_name,
                connector_id=c.connector_id,
                external_group_id=f"{project.id}-code-repository",
                parent_external_group_id=str(project.id),
            ),
        )

    async def _apply_creator_fallback_for_project(self, project: Project) -> None:
        """Create the five project ``RecordGroup`` nodes with creator-only ACLs.

        Called when ``list_project_members_all`` fails or returns empty.
        """
        c = self.c
        creator_permission = c.creator_token_view_permission()
        if creator_permission is None:
            self.logger.error(
                "Cannot fall back to creator-only permissions for project %s (%s): no creator to "
                "grant it to (no creator identity, or a creator with their own GitLab account). "
                "Downstream records on this project will not be ingested.",
                project.id, project.path_with_namespace,
            )
            return
        (
            project_record_group,
            work_items_record_group,
            confidential_record_group,
            merge_requests_record_group,
            code_repo_record_group,
        ) = self._build_project_record_groups(project)
        perms = [creator_permission]
        await c.data_entities_processor.on_new_record_groups(
            [
                (project_record_group, perms),
                (work_items_record_group, perms),
                (confidential_record_group, perms),
                (code_repo_record_group, perms),
                (merge_requests_record_group, perms),
            ]
        )
        self.logger.info(
            "Applied creator-only fallback permissions to project %s (%s) for %s",
            project.id, project.path_with_namespace, c.creator_email,
        )

    # ------------------------------------------------------------------
    # Permission helpers
    # ------------------------------------------------------------------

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
        c = self.c
        try:
            if principal_type == EntityType.USER.value:
                user = await c.data_entities_processor.get_user_by_source_id(
                    source_user_id=principal_id,
                    connector_id=c.connector_id,
                    raise_on_error=True,
                )
                if user:
                    return Permission(
                        email=user.email,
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
            await c.data_entities_processor.note_kept_user_group(c.connector_id, account_id)
        except Exception as e:
            self.logger.error("Could not keep the pseudo-group of user %s: %s", account_id, e)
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
        self.logger.info("Created pseudo-group for user without email: %s", account_id)
        return pseudo_group


# ------------------------------------------------------------------
# Module-level static helpers (used by both projects.py and users.py)
# ------------------------------------------------------------------

def _namespace_full_path(project: Project) -> str | None:
    """Return the namespace ``full_path`` for a project, or ``None``."""
    ns = getattr(project, "namespace", None)
    if ns is None:
        return None
    fp = getattr(ns, "full_path", None)
    if isinstance(fp, str):
        return fp
    if isinstance(ns, dict):
        return ns.get("full_path")
    return None


def _namespace_is_group(project: Project) -> bool:
    """False for personal projects (user namespace); True for group namespaces."""
    ns = getattr(project, "namespace", None)
    if ns is None:
        return False
    kind = getattr(ns, "kind", None) or (ns.get("kind") if isinstance(ns, dict) else None)
    return kind != "user"


def _namespace_under_any_prefix(namespace_path: str | None, prefixes: list[str]) -> bool:
    """True if ``namespace_path`` equals or starts with any of the given prefixes."""
    if not namespace_path:
        return False
    for p in prefixes:
        if namespace_path == p or namespace_path.startswith(p + "/"):
            return True
    return False


def _longest_matching_group_path(
    namespace_path: str | None, group_paths: list[str]
) -> str | None:
    """Return the longest group path that is a prefix of ``namespace_path``."""
    if not namespace_path or not group_paths:
        return None
    best: str | None = None
    best_len = -1
    for p in group_paths:
        if namespace_path == p or namespace_path.startswith(p + "/"):
            if len(p) > best_len:
                best = p
                best_len = len(p)
    return best
