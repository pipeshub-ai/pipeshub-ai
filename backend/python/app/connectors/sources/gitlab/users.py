"""
User synchronisation for the GitLab connector.

Responsibilities:
- Resolve the sync scope (which groups/projects to walk for members).
- Walk group and project member listings (scoped and unscoped paths).
- Enrich ``GroupMember`` objects with full ``User`` objects to retrieve ``public_email``.
- Add the connector creator's user (a stub under the token account's id) when they get the token's view.
- Persist ``AppUser`` rows and migrate pseudo-group permissions.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.registry.filters import FilterOperator, SyncFilterKey
from app.models.entities import AppUser
from app.utils.error_class import log_skipped_part
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from gitlab.v4.objects import GroupMember

from .constants import _GITLAB_USER_ENRICHMENT_CONCURRENCY
from .leavers import LeaverWithdrawal
from .listing import WholePages

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector


def token_user_id_of(c: Any) -> int | None:
    """The numeric GitLab id the connector's token signs in as this run, else the one read at start-up.

    A connector stays cached across a sign-in as another account, so the start-up id may name the earlier account;
    it is kept as it is because the token-id memory records it as a former one.
    """
    token_id = getattr(c, "_token_account_id", None)
    if isinstance(token_id, str) and token_id.isdigit():
        return int(token_id)
    return c._gitlab_user_id


def _filter_op_val(f: Any) -> str:
    """Lower-cased string value of a Filter's operator."""
    op = f.operator
    return (op.value if hasattr(op, "value") else str(op)).lower()


_GUEST = 10


def _note_member(dict_member: dict, member: object) -> None:
    """Keep one row per user, but never let a membership awaiting approval replace an active one: the user can
    use GitLab through the active membership, and the row decides whether they are linked."""
    kept = dict_member.get(member.id)
    if kept is None or getattr(kept, "membership_state", "active") != "active" \
            or getattr(member, "membership_state", "active") == "active":
        dict_member[member.id] = member


def _shown_emails(field: str, *members: object) -> list[str]:
    """The addresses GitLab shows in this field of these objects of one user."""
    values = [getattr(member, field, None) for member in members]
    return list(dict.fromkeys(v.strip() for v in values if isinstance(v, str) and v.strip()))


class UsersSync:
    """Handles all GitLab user-synchronisation steps for ``GitLabConnector``."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger
        # Built anew by each sync_users; GitLab member listings name blocked and deactivated users too.
        self._listing = SourceUserListing(includes_inactive=True)
        # Whether every member read this run returned rows; a missing id is evidence only then.
        self._member_ids_complete = False
        # The configured projects (PROJECT_IDS IN), the GitLab ids their own members/all rows named this run, whether
        # every one of those reads returned rows, and when they started and ended (ms).
        self._configured_projects: list[str] | None = None
        self._project_member_ids: set[str] = set()
        self._project_rows_complete = False
        self._project_read_started: int | None = None
        self._project_read_ended: int | None = None
        # Why member ids are incomplete: a configured project GitLab refused for good (403, 404: deleted, moved or no
        # longer readable), or any other read that failed or proved nothing.
        self._members_refused = False
        self._members_unread = False

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def sync_users(self) -> None:
        """Fetch all active GitLab users of groups and projects.

        Honors ``sync_filters``: when ``GROUP_IDS`` or ``PROJECT_IDS``
        (``IN`` or ``NOT_IN``) is configured, only walks members of in-scope
        entities.  Without that early scoping a connector targeting a few
        top-level groups on a large EE deployment would scan every group the
        bot account is Guest+ on.
        """
        c = self.c
        self._listing = c._user_listing = SourceUserListing(includes_inactive=True)
        self._member_ids_complete = True
        self._configured_projects = None
        self._project_member_ids = set()
        self._project_rows_complete = True
        self._project_read_started = self._project_read_ended = None
        self._members_refused = self._members_unread = False
        c._member_row_emails = {}
        scope = await self._resolve_user_sync_scope()
        if scope is not None:
            group_paths, project_paths = scope
            self.logger.info(
                "Scoped user sync: %s group(s), %s project(s) from sync_filters",
                len(group_paths),
                len(project_paths),
            )
            await self._sync_users_scoped(group_paths, project_paths)
        else:
            await self._sync_users_unscoped()

    def _cut(self) -> None:
        """A group or project member read was skipped or failed: what was read is partial."""
        self._listing.cut("a GitLab group or project member read was skipped or failed")

    def _linkable_ids(self) -> set[str] | None:
        """The GitLab ids a row may be linked under: the configured project's own members and the token's accounts.
        None without a configured project, where every row is linked."""
        if self._configured_projects is None:
            return None
        return self._project_member_ids | self.c.current_token_ids()

    async def _after_failed_member_read(self, project_id: int | str) -> tuple[bool, int | None]:
        """Why a configured project's member read failed: ``(refused, moved_id)``, from a read of the project itself.
        Refused: the project answers 403 or 404 (deleted, no longer readable). A member list refused while the project
        reads is not that: a token may read a project but not its members. Moved: the project answers under its id
        while its old path only redirects (renamed or transferred)."""
        c = self.c
        try:
            found = await c.runtime.ds_call(c.data_source.get_project, project_id)
        except Exception:
            return False, None
        if not found.success:
            return getattr(found, "status_code", None) in (403, 404), None
        moved_id = getattr(found.data, "id", None)
        if (not isinstance(project_id, str) or moved_id is None
                or getattr(found.data, "path_with_namespace", project_id) == project_id):
            return False, None
        return False, int(moved_id)

    def _cut_members(self, *, refused: bool = False) -> None:
        """A read of member rows failed or proved nothing: an id it did not show may still be a member."""
        self._cut()
        self._member_ids_complete = False
        if refused:
            self._members_refused = True
        else:
            self._members_unread = True

    # ------------------------------------------------------------------
    # Scope resolution
    # ------------------------------------------------------------------

    async def _resolve_user_sync_scope(
        self,
    ) -> tuple[list[str], list[str]] | None:
        """Resolve ``(group_targets, project_targets)`` for the user-sync walk.

        Mirrors ``_resolve_projects_with_filters`` so user discovery walks
        the same universe of groups and projects as project discovery.

        - ``PROJECT_IDS IN`` is authoritative when set: user-sync only walks
          those projects.  ``GROUP_IDS IN`` is ignored as a sync widener in this
          case.
        - ``GROUP_IDS IN`` (without ``PROJECT_IDS IN``): walk members of the
          listed groups + every subgroup project they own.
        - ``NOT_IN``: materialise the visible set once and drop excluded ones.
        - Returns ``None`` when no group/project sync filter is configured;
          callers then fall back to the unscoped sweep.
        """
        sf = self.c.sync_filters
        if not sf:
            return None

        grp_f = sf.get(SyncFilterKey.GROUP_IDS)
        proj_f = sf.get(SyncFilterKey.PROJECT_IDS)
        grp_active = grp_f is not None and not grp_f.is_empty()
        proj_active = proj_f is not None and not proj_f.is_empty()

        if not grp_active and not proj_active:
            return None

        grp_op = _filter_op_val(grp_f) if grp_active else None
        proj_op = _filter_op_val(proj_f) if proj_active else None

        group_targets: list[str] = []
        project_targets: list[str] = []

        proj_in_short_circuits_grp_in = proj_active and proj_op == FilterOperator.IN

        if grp_active and grp_op == FilterOperator.IN and not proj_in_short_circuits_grp_in:
            group_targets = list(grp_f.value)  # type: ignore[arg-type]
        elif grp_active and grp_op == FilterOperator.NOT_IN:
            excluded = list(grp_f.value)  # type: ignore[arg-type]
            groups_res = await self.c.scope.paged_list_groups_with_role_fallback(
                per_page=100,
                progress_label="list_groups NOT_IN user-sync scope",
            )
            if not groups_res.success:
                self._cut_members()
                self.logger.warning(
                    "Could not list groups for NOT_IN user-sync scope: %s", groups_res.error
                )
            else:
                group_targets = [
                    getattr(g, "full_path", None) or ""
                    for g in (groups_res.data or [])
                    if not any(
                        (getattr(g, "full_path", None) or "").startswith(e + "/")
                        or (getattr(g, "full_path", None) or "") == e
                        for e in excluded
                    )
                ]
                group_targets = [p for p in group_targets if p]

        if proj_active and proj_op == FilterOperator.IN:
            project_targets = list(proj_f.value)  # type: ignore[arg-type]
            self._configured_projects = sorted(str(p) for p in project_targets)
        elif proj_active and proj_op == FilterOperator.NOT_IN:
            excluded_proj = list(proj_f.value)  # type: ignore[arg-type]
            # When GROUP_IDS NOT_IN is also configured, projects under any
            # excluded group prefix must also be dropped to stay consistent
            # with _resolve_projects_with_filters.
            group_prefixes = (
                list(grp_f.value)  # type: ignore[arg-type]
                if grp_active and grp_op == FilterOperator.NOT_IN
                else []
            )
            proj_res = await self.c.scope.paged_list_projects_with_role_fallback(
                pagination="keyset",
                order_by="id",
                sort="asc",
                per_page=100,
                progress_label="list_projects NOT_IN user-sync scope",
            )
            if not proj_res.success:
                self._cut_members()
                self.logger.warning(
                    "Could not list projects for NOT_IN user-sync scope: %s", proj_res.error
                )
            else:
                excluded_proj_set = set(excluded_proj)
                for p in (proj_res.data or []):
                    pth = getattr(p, "path_with_namespace", None)
                    if not pth or pth in excluded_proj_set:
                        continue
                    if group_prefixes:
                        ns_path = getattr(getattr(p, "namespace", None), "full_path", None) or ""
                        if any(
                            ns_path == gp or ns_path.startswith(gp + "/")
                            for gp in group_prefixes
                        ):
                            continue
                    project_targets.append(pth)

        # Return the tuple even when both lists are empty — returning None here
        # would fall back to the unscoped full-tenant scan, defeating the filter.
        return group_targets, project_targets

    # ------------------------------------------------------------------
    # Scoped user sync
    # ------------------------------------------------------------------

    async def _sync_users_scoped(
        self, group_paths: list[str], project_paths: list[str]
    ) -> None:
        """Walk members of explicitly-configured groups/projects only.

        Member discovery must cover the same project universe as
        ``_resolve_projects_with_filters``.  ``GET /groups/:id/members/all``
        only inherits from *ancestor* groups, not descendants, so a configured
        top-level group does not reach users added directly to a subgroup.
        This method expands each group via ``list_group_projects(include_subgroups=True)``
        to close that gap.

        When every configured target fails, the creator is the only user listed and the
        listing is incomplete; whether they get creator-only access is then decided by
        ``GitLabConnector._decide_creator_token_view``.
        """
        c = self.c
        dict_member: dict[int, GroupMember] = {}
        total_groups_synced = total_groups_skipped = 0
        total_projects_synced = total_projects_skipped = 0
        total_member_rows_seen = 0
        any_success = False
        walked_project_ids: set[int] = set()

        async def _walk_project_members(
            project_id: int | str, label: str, *, configured: bool = False,
        ) -> tuple[bool, int]:
            """Returns ``(succeeded_with_data, member_rows_returned)``. A project's ``members/all`` always holds at
            least the owners it inherits, so an empty answer is unknown, not nobody."""
            try:
                pres = await c.runtime.ds_call(
                    WholePages(c.data_source.list_project_members_all), project_id=project_id,
                )
                if not pres.success:
                    refused = False
                    if configured:
                        refused, moved_id = await self._after_failed_member_read(project_id)
                        if moved_id is not None:
                            self.logger.warning("Members of %s: the project moved, reading them by its id", label)
                            return await _walk_project_members(moved_id, label, configured=True)
                    self._cut_members(refused=refused)
                    self.logger.warning("Error fetching members for %s: %s", label, pres.error)
                    return False, 0
                rows = list(pres.data or [])
                for member in rows:
                    _note_member(dict_member, member)
                    # Minimal Access (5) cannot read the project: such a row is no evidence of membership.
                    if configured and int(getattr(member, "access_level", None) or _GUEST) >= _GUEST:
                        self._project_member_ids.add(str(member.id))
                if not rows:
                    self._cut_members()
                return bool(rows), len(rows)
            except Exception as e:
                self._cut_members()
                log_skipped_part(self.logger, e, "Error in syncing users for %s: %s", label, e)
                return False, 0

        for i, group_path in enumerate(group_paths, start=1):
            self.logger.debug(
                "syncing users for configured group %s/%s (%s)",
                i, len(group_paths), group_path,
            )
            try:
                members_res = await c.runtime.ds_call(
                    WholePages(c.data_source.list_group_members_all), group_id=group_path,
                )
                if not members_res.success:
                    self._cut_members()
                    self.logger.warning(
                        "Error fetching members for configured group %s: %s",
                        group_path, members_res.error,
                    )
                    total_groups_skipped += 1
                else:
                    rows = list(members_res.data or [])
                    for member in rows:
                        _note_member(dict_member, member)
                    if rows:
                        any_success = True
                    else:
                        # A group's members/all holds at least its owners: empty is unknown, not nobody.
                        self._cut_members()
                    total_groups_synced += 1
            except Exception as e:
                self._cut_members()
                log_skipped_part(
                    self.logger, e, "Error in syncing users for group %s: %s", group_path, e
                )

            try:
                gres = await c.runtime.paged_list(
                    c.data_source.list_group_projects,
                    group_path,
                    include_subgroups=True,
                    progress_label=f"list_group_projects user-sync({group_path})",
                )
            except Exception as e:
                self._cut_members()
                log_skipped_part(self.logger, e, "Error expanding subgroup projects for %s: %s", group_path, e)
                continue
            if not gres.success:
                self._cut_members()
                self.logger.warning(
                    "Could not fully list subgroup projects for user sync of "
                    "group %s: %s. Walking partial list (%s project(s)).",
                    group_path, gres.error, len(gres.data or []),
                )
            projects = list(gres.data or [])
            if not projects:
                continue
            total = len(projects)
            group_member_rows = group_projects_walked = 0
            for j, p in enumerate(projects, start=1):
                pid = getattr(p, "id", None)
                if pid is None or pid in walked_project_ids:
                    continue
                walked_project_ids.add(pid)
                ppath = getattr(p, "path_with_namespace", None) or str(pid)
                self.logger.debug(
                    "syncing users for subgroup project %s/%s under %s (%s)",
                    j, total, group_path, ppath,
                )
                ok, n_rows = await _walk_project_members(pid, f"subgroup project {ppath}")
                if ok:
                    any_success = True
                    total_projects_synced += 1
                    group_projects_walked += 1
                    group_member_rows += n_rows
                    total_member_rows_seen += n_rows
                else:
                    total_projects_skipped += 1
            self.logger.debug(
                "Group %s subgroup-expansion: %s/%s project(s) walked, %s member row(s) "
                "(running unique members: %s)",
                group_path, group_projects_walked, total,
                group_member_rows, len(dict_member),
            )

        configured = self._configured_projects is not None
        if configured:
            self._project_read_started = get_epoch_timestamp_in_ms()
        for i, project_path in enumerate(project_paths, start=1):
            self.logger.debug(
                "syncing users for configured project %s/%s (%s)",
                i, len(project_paths), project_path,
            )
            ok, n_rows = await _walk_project_members(
                project_path, f"configured project {project_path}", configured=configured,
            )
            if configured and not ok:
                self._project_rows_complete = False
            if ok:
                any_success = True
                total_projects_synced += 1
                total_member_rows_seen += n_rows
                self.logger.debug("Configured project %s: members_all returned %s row(s)", project_path, n_rows)
            else:
                total_projects_skipped += 1
        if configured:
            self._project_read_ended = get_epoch_timestamp_in_ms()

        # A walk cut short by dead credentials is not the membership.
        c.run_state.raise_if_rejected()
        creator_added = self._build_creator_member_stub() is not None
        all_failed = bool(group_paths or project_paths) and not any_success
        if all_failed and not creator_added:
            raise RuntimeError(
                "GitLab user sync aborted: every configured group/project failed "
                "to enumerate members and no creator identity was resolved (cannot fall back)."
            )
        if all_failed:
            self.logger.warning(
                "GitLab user sync: every configured group/project failed to enumerate members; "
                "the creator is the only user listed this run, so they get the token's view unless an "
                "earlier sync listed them."
            )

        avg_rows_per_project = (
            total_member_rows_seen / total_projects_synced if total_projects_synced else 0
        )
        self.logger.info(
            "Scoped user-sync summary: %s unique member(s) from %s member row(s) across %s "
            "project(s) (avg %.2f rows/project)",
            len(dict_member), total_member_rows_seen, total_projects_synced, avg_rows_per_project,
        )
        enriched = await self._enrich_members_with_full_user(dict_member)
        await self._sync_users_from_projects_groups(enriched, dict_member)
        self.logger.info("Users sync and migration of pseudo groups complete")

    # ------------------------------------------------------------------
    # Unscoped user sync
    # ------------------------------------------------------------------

    async def _sync_users_unscoped(self) -> None:
        """Fall-back path: scan every group/project visible to the bot.

        Streams via ``paged_list`` so the operator sees per-page INFO progress
        instead of one opaque blocking call.  Still expensive on large tenants —
        prefer scoping via ``GROUP_IDS`` / ``PROJECT_IDS`` sync filters.
        """
        c = self.c
        # Without a configured project there is no member list that decides who reads what this connector stores.
        self._member_ids_complete = False
        scope_kwargs = c.scope.list_groups_scope_kwargs()
        groups_res = await c.scope.paged_list_groups_with_role_fallback(
            per_page=100,
            progress_label=f"list_groups ({scope_kwargs})",
        )
        total_groups_synced = total_groups_skipped = 0
        total_projects_synced = total_projects_skipped = 0
        dict_member: dict[int, Any] = {}
        groups_failed = not groups_res.success
        if groups_failed:
            self._cut()
            self.logger.warning(
                "Error in fetching groups: %s, continuing with projects members", groups_res.error
            )
        if groups_res.data:
            groups = groups_res.data
            total = len(groups)
            for i, group in enumerate(groups, start=1):
                try:
                    group_id = getattr(group, "id", None)
                    if group_id is None:
                        self._cut()
                        self.logger.warning("Group missing ID, skipping")
                        total_groups_skipped += 1
                        continue
                    self.logger.debug(
                        "syncing users for group %s/%s id=%s", i, total, group_id
                    )
                    members_res = await c.runtime.ds_call(
                        c.data_source.list_group_members_all,
                        group_id=group_id,
                        get_all=True,
                    )
                    if not members_res.success:
                        self._cut()
                        self.logger.warning("Error in fetching members for group %s", group_id)
                        total_groups_skipped += 1
                        continue
                    for member in members_res.data:
                        _note_member(dict_member, member)
                    total_groups_synced += 1
                except Exception as e:
                    self._cut()
                    log_skipped_part(
                        self.logger, e, "Error in syncing users for group %s: %s", group_id, e
                    )

        proj_scope_kwargs = c.scope.list_projects_scope_kwargs()
        projects_res = await c.scope.paged_list_projects_with_role_fallback(
            pagination="keyset",
            order_by="id",
            sort="asc",
            per_page=100,
            progress_label=f"list_projects ({proj_scope_kwargs})",
        )
        projects_failed = not projects_res.success
        if projects_failed:
            self._cut()
            self.logger.warning("Error in fetching projects: %s", projects_res.error)

        # A walk cut short by dead credentials is not the membership.
        c.run_state.raise_if_rejected()
        creator_added = self._build_creator_member_stub() is not None
        if groups_failed and projects_failed and not creator_added:
            raise RuntimeError(
                "GitLab user sync aborted: both list_groups and list_projects "
                f"failed (groups: {groups_res.error}; projects: {projects_res.error}) "
                "and no creator identity was resolved (cannot fall back)."
            )
        if groups_failed and projects_failed:
            self.logger.warning(
                "GitLab user sync (unscoped): both list_groups (%s) and list_projects (%s) "
                "failed; the creator is the only user listed this run, so they get the token's view unless "
                "an earlier sync listed them.",
                groups_res.error, projects_res.error,
            )

        if projects_res.data:
            projects = projects_res.data
            total = len(projects)
            for i, project in enumerate(projects, start=1):
                # Dead credentials: the rest would be refused too, and a partial walk is not the membership.
                c.run_state.raise_if_rejected()
                try:
                    project_id = getattr(project, "id", None)
                    if project_id is None:
                        self._cut()
                        self.logger.warning("Project missing ID, skipping")
                        total_projects_skipped += 1
                        continue
                    self.logger.debug(
                        "syncing users for project %s/%s id=%s", i, total, project_id
                    )
                    members_res = await c.runtime.ds_call(
                        c.data_source.list_project_members_all,
                        project_id=project_id,
                        get_all=True,
                    )
                    if not members_res.success:
                        self._cut()
                        self.logger.warning("Error in fetching members for project %s", project_id)
                        total_projects_skipped += 1
                        continue
                    for member in members_res.data:
                        _note_member(dict_member, member)
                    total_projects_synced += 1
                except Exception as e:
                    self._cut()
                    log_skipped_part(self.logger, e, "Error in syncing users for project: %s", e)

        self.logger.info(
            "Total groups synced: %s, Total groups skipped: %s",
            total_groups_synced, total_groups_skipped,
        )
        self.logger.info(
            "Total projects synced: %s, Total projects skipped: %s",
            total_projects_synced, total_projects_skipped,
        )
        enriched = await self._enrich_members_with_full_user(dict_member)
        await self._sync_users_from_projects_groups(enriched, dict_member)
        self.logger.info("Users sync and migration of pseudo groups complete")

    # ------------------------------------------------------------------
    # Enrichment and creator injection
    # ------------------------------------------------------------------

    async def _enrich_members_with_full_user(
        self, dict_member: dict[int, Any]
    ) -> dict[int, Any]:
        """Fetch ``GET /users/:id`` per unique member to recover ``public_email``.

        The members API does not include ``public_email``; the full ``/users/:id``
        response does.  Concurrency is bounded by a ``Semaphore`` sized at
        ``_GITLAB_USER_ENRICHMENT_CONCURRENCY`` to avoid filling the dedicated
        executor pool and starving picker queries and paged sweeps.

        Falls back to the original member payload on any per-user failure so a
        single misbehaving user endpoint does not abort the whole sweep.
        """
        c = self.c
        total = len(dict_member)
        sem = asyncio.Semaphore(_GITLAB_USER_ENRICHMENT_CONCURRENCY)
        progress_every = 200

        async def fetch_full_user(member_id: int, member: Any) -> tuple[int, Any]:
            attributes = getattr(member, "attributes", None)
            listed = attributes.get("public_email") if isinstance(attributes, dict) else None
            if isinstance(listed, str) and listed.strip() and not c._is_admin:
                # GitLab 16+ members payloads carry public_email. The profile is still read when
                # it is empty, and with an admin token, which is shown the account's own email there.
                return member_id, member
            async with sem:
                if c.run_state.rejected is not None:
                    return member_id, member  # signed out: the rest would be refused too
                try:
                    user_res = await c.runtime.ds_call(
                        c.data_source.get_user,
                        member_id,
                        _gitlab_timeout=120.0,
                    )
                    if user_res.success and user_res.data is not None:
                        # The profile has no membership: keep the member row's state, or an awaiting membership
                        # ("one of awaiting or active", https://docs.gitlab.com/api/members/) would read as active.
                        full = getattr(user_res.data, "attributes", None)
                        if isinstance(full, dict):
                            membership = attributes.get("membership_state") if isinstance(attributes, dict) else None
                            return member_id, SimpleNamespace(**full, membership_state=membership)
                        return member_id, user_res.data
                    self._cut()
                    self.logger.warning(
                        "Could not fetch full GitLab user id=%s (%s); using member payload.",
                        member_id,
                        getattr(user_res, "error", "unknown"),
                    )
                    return member_id, member
                except Exception as e:
                    self._cut()
                    self.logger.warning(
                        "Exception fetching GitLab user id=%s; using member payload: %s",
                        member_id, e, exc_info=True,
                    )
                    return member_id, member

        enriched: dict[int, Any] = {}
        last_progress_logged = 0
        coros = [fetch_full_user(mid, mem) for mid, mem in dict_member.items()]
        for fut in asyncio.as_completed(coros):
            member_id, user_obj = await fut
            enriched[member_id] = user_obj
            done = len(enriched)
            if done - last_progress_logged >= progress_every or done == total:
                self.logger.debug("Enriching GitLab members: %s/%s done", done, total)
                last_progress_logged = done

        self.logger.info("Enriched %s GitLab members with full user objects", len(enriched))
        return enriched

    def _build_creator_member_stub(self) -> Any | None:
        """Return a ``GroupMember``-shaped namespace for the connector creator.

        Returns ``None`` when we lack either the GitLab numeric id or the creator
        email — in that state the id-based bypass cannot round-trip cleanly.
        Uses ``SimpleNamespace`` rather than a real ``GroupMember`` to avoid
        python-gitlab SDK constructor coupling.
        """
        c = self.c
        token_user_id = token_user_id_of(c)
        if not c.creator_email or token_user_id is None:
            return None
        return SimpleNamespace(
            id=token_user_id,
            username=(c.creator_email.split("@")[0] or "creator"),
            name=c.creator_email,
            public_email=c.creator_email,
            email=c.creator_email,
            access_level=50,  # OWNER — creator owns the records they sync
        )

    def _inject_creator_member_into(self, dict_member: dict[int, Any]) -> bool:
        """Ensure the connector creator is present in ``dict_member``.

        GitLab Admin and EE Auditor personas have cross-instance read access via
        a user-level flag, not a membership row.  They are therefore omitted from
        ``/members/all`` listings even though they can read every record.  Without
        this injection they end up with no ``AppUser`` row and lose PipesHub access.

        Uses ``setdefault`` so a real member row already in the dict is preserved.
        Returns ``True`` when the creator could be represented (stub built and
        either injected or already present).
        """
        creator = self._build_creator_member_stub()
        if creator is None:
            return False
        dict_member.setdefault(creator.id, creator)
        return True

    # ------------------------------------------------------------------
    # AppUser persistence
    # ------------------------------------------------------------------

    async def _sync_users_from_projects_groups(
        self, dict_member: dict[int, Any], listed: dict[int, Any] | None = None
    ) -> None:
        """Create ``AppUser`` rows from the enriched member dict. ``listed`` holds the rows as the
        member listings gave them, before a profile replaced some.

        Special case: the token account's own row becomes an ``AppUser`` using
        ``creator_email`` when GitLab shows it no email, but only when the
        creator is the token holder (``GET /user`` returned the creator's
        email). Without this bypass the creator becomes a pseudo-group keyed
        by a numeric id their PipesHub identity never matches. Anyone else's
        token account row stays a member whose identity is unknown.

        Every row GitLab listed goes into this sync's user listing, under every
        address GitLab shows for it; the listing is then finished. Only the
        account's own ``email``, which GitLab shows to an admin token, identifies
        a row: a public one is an address the user chose to show. Only after that
        is the creator stub added (an ``AppUser`` under the token account's GitLab
        id, for an Admin or Auditor persona GitLab lists no row for): it is never a
        row, and only a creator who gets the token's view has it, since its user
        takes over the token account's pseudo-group grants.
        """
        # A later read may have found the sign-in dead; what it missed must not be saved as the members.
        self.c.run_state.raise_if_rejected()
        c = self.c
        listing = self._listing
        creator = (c.creator_email or "").strip().lower()
        creator_holds_token = bool(creator) and c._token_account_email == creator
        # ``skipped`` counts only members no email is shown for; an account or membership that is not active is
        # left unlinked on purpose and counted apart, so the warning below is about missing emails alone.
        total_users_synced = total_users_skipped = total_users_inactive = total_users_outside = 0
        app_users: list[AppUser] = []
        blocked: set[str] = set()
        linkable = self._linkable_ids()
        for member_id, member in dict_member.items():
            seen_as = (member, (listed or {}).get(member_id))
            c._member_row_emails[str(member_id)] = {
                e.lower() for e in (*_shown_emails("email", *seen_as), *_shown_emails("public_email", *seen_as))
            }
            # Member and user rows carry the account `state` ("active" in the docs' examples), members also a
            # membership state, "one of awaiting or active" (https://docs.gitlab.com/api/members/). Anything else
            # cannot use GitLab: "A banned user: Cannot sign in or access any repositories", a deactivated one
            # "Cannot access repositories or the API", one pending approval "Is functionally identical to a
            # blocked user" (https://docs.gitlab.com/administration/moderate_users/). Linked, such an account
            # sharing an active user's address would read as that address changing hands. A row without the
            # field (the creator stand-in) is not judged by it. An account so listed and linked before is withdrawn
            # below; a membership awaiting approval is not, as the user may be an active member elsewhere.
            account_unusable = isinstance(state := getattr(member, "state", None), str) and state != "active"
            if account_unusable:
                blocked.add(str(member_id))
            if account_unusable or (
                isinstance(membership := getattr(member, "membership_state", None), str) and membership != "active"
            ):
                # Not linked, but still a row GitLab listed: the listing names an account whatever its state.
                own = _shown_emails("email", *seen_as)
                for email in (*own, *_shown_emails("public_email", *seen_as)):
                    listing.add_row(email, str(member_id))
                if not own:
                    listing.add_row(None, str(member_id))
                total_users_inactive += 1
                continue
            raw_email = getattr(member, "public_email", None)
            if isinstance(raw_email, str) and raw_email.strip():
                user_email = raw_email.strip()
            else:
                # The profile that replaced the listed row has no ``email`` for a non-admin token, but the
                # listed row has one for an enterprise user when the token is an Owner of the top-level group.
                own_emails = _shown_emails("email", *seen_as)
                user_email = own_emails[0] if own_emails else ""

            if (
                not user_email
                and creator_holds_token
                and token_user_id_of(c) is not None
                and member_id == token_user_id_of(c)
            ):
                user_email = c.creator_email
                self.logger.debug(
                    "Resolved creator AppUser %r via PipesHub identity "
                    "(public_email not set on GitLab profile, gitlab id=%s).",
                    user_email, member_id,
                )

            own = _shown_emails("email", *seen_as)
            public = _shown_emails("public_email", *seen_as)
            if user_email and user_email not in (*own, *public):
                own.append(user_email)  # the creator's, on the row of the token account they hold
            for email in (*own, *public):
                listing.add_row(email, str(member_id))
            if not own:
                # This member may be the authenticator under an address GitLab does not show.
                listing.add_row(None, str(member_id))
            if linkable is not None and str(member_id) not in linkable:
                # Listed only by a group walk: records are filed only in the configured project's groups, which
                # this account cannot read, so it is not linked.
                total_users_outside += 1
            elif not user_email:
                total_users_skipped += 1
                self.logger.debug(
                    "Email not found for user %s with id %s, skipping",
                    getattr(member, "username", "unknown"), member_id,
                )
            else:
                app_users.append(
                    AppUser(
                        app_name=c.connector_name,
                        org_id=c.data_entities_processor.org_id,
                        connector_id=c.connector_id,
                        source_user_id=str(member_id),
                        is_active=True,
                        email=user_email,
                        full_name=getattr(member, "name", user_email),
                    )
                )

        # The walk ended; a member read it skipped or lost has cut the listing.
        listing.finish()
        # Before the creator stub: it is no row, and its email is the creator's, not the account's.
        c._stored_member_emails = {u.source_user_id: u.email.strip().lower() for u in app_users}
        await c._decide_creator_token_view()
        stub = self._build_creator_member_stub() if c._creator_token_view else None
        # Also when the token account is a listed row that showed no email and GET /user gave none either: it
        # became no user and there is no account to link the creator to, so its grants sit on its pseudo-group,
        # and the creator, who gets its view, takes them over through the stub.
        unlinkable_token_row = not c._token_account_email and str(stub.id if stub else "") not in {
            u.source_user_id for u in app_users
        }
        if stub is not None and (stub.id not in dict_member or unlinkable_token_row):
            app_users.append(
                AppUser(
                    app_name=c.connector_name,
                    org_id=c.data_entities_processor.org_id,
                    connector_id=c.connector_id,
                    source_user_id=str(stub.id),
                    is_active=True,
                    email=stub.email,
                    full_name=stub.name,
                )
            )

        if app_users:
            await c.data_entities_processor.on_new_app_users(app_users)
            total_users_synced += len(app_users)
            for user in app_users:
                try:
                    await c.data_entities_processor.migrate_group_to_user_by_external_id(
                        group_external_id=user.source_user_id,
                        user_email=user.email,
                        connector_id=c.connector_id,
                    )
                except Exception as e:
                    self.logger.warning(
                        "Failed to migrate pseudo-group permissions for user %s: %s",
                        user.source_user_id, e, exc_info=True,
                    )

        # The row states the account itself, so a walk that missed other groups still decides it.
        if blocked:
            # A failed withdrawal must not stop the membership rewrites after it, which leave these accounts out.
            try:
                gone = [
                    u for u in await c.data_entities_processor.get_app_user_links(c.connector_id)
                    if u.source_user_id in blocked
                ]
                if gone:
                    await c.data_entities_processor.withdraw_app_user_access(c.connector_id, gone)
            except Exception as e:
                log_skipped_part(self.logger, e, "Withdrawing blocked accounts failed; tried again next sync: %s", e)

        await LeaverWithdrawal(self, {str(i) for i in dict_member}).run()

        self.logger.info(
            "Total users synced: %s, Total users skipped: %s, not active in GitLab: %s, "
            "outside the configured project: %s",
            total_users_synced, total_users_skipped, total_users_inactive, total_users_outside,
        )
        if total_users_skipped:
            # A skipped member's grants sit on a pseudo-group no PipesHub user is in, so they see nothing. Only a
            # missing email raises this: a blocked, banned, deactivated or awaiting member is meant to see nothing,
            # and is given in ``inactive`` for the reader of the line.
            log_event(
                self.logger, "gitlab.users.skipped_without_email", level=logging.WARNING,
                skipped=total_users_skipped, members=len(dict_member), admin_token=bool(c._is_admin),
                inactive=total_users_inactive,
            )
