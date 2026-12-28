"""Removing a project once GitLab says it is gone, or once the repository filter does not select it.

GitLab answers 404 for a project that was deleted and for one the sync account can no
longer read. Either way nobody may keep reading it through PipesHub. Any other failure
(401, 5xx, a timeout) says nothing about the project and removes nothing.

A renamed or transferred project also answers 404 by its old path when the redirect
GitLab sends cannot be followed (gitlab.com breaks it at the first dot of the path), so
the project is looked up by its id before anything is removed.

A project the repository filter does not select goes at once, whatever GitLab answers for the
one it selects. A full sync would unlink it, but only one that could read everything, and its
members are not read any more: whoever leaves it on GitLab would keep it here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.utils.error_class import log_skipped_part

from .code_scheme import delete_code_scheme
from .work_periods import ITERATIONS_SUFFIX, MILESTONES_SUFFIX

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.connector import GitLabConnector
    from gitlab.v4.objects import Project

_PROJECT_GROUP_SUFFIXES = ("-work-items", "-merge-requests", "-code-repository")


def _ref_key(project_path: str) -> str:
    return generate_record_sync_point_key(Connectors.GITLAB.value, f"project-ref:{project_path}", "")


class RemovedProjects:
    """Remembers which project id a configured path resolved to, and removes that project
    with everything under it when the path answers 404."""

    def __init__(self, connector: "GitLabConnector") -> None:
        self.c = connector
        self.logger = connector.logger

    async def remember(self, project_path: str, project_id: int) -> None:
        """Kept through a full sync: a project renamed since is known as the selected one by this alone."""
        await self.c.record_sync_point.update_sync_point(
            _ref_key(project_path), {"project_id": project_id, "keepOnFullSync": True})

    async def _remembered_id(self, project_path: str) -> int | None:
        state = await self.c.record_sync_point.read_sync_point(_ref_key(project_path)) or {}
        return int(state["project_id"]) if state.get("project_id") else None

    async def known_id(self, project_path: str) -> int | None:
        """The project this path led to when a sync last read it."""
        project_id = await self._remembered_id(project_path) or await self._stored_project_id(project_path)
        return int(project_id) if project_id is not None else None

    async def _stored_project_id(self, project_path: str) -> str | None:
        """A project synced before its path was remembered: its group is named after the path."""
        c = self.c
        async with c.data_store_provider.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_filters(
                collection=CollectionNames.RECORD_GROUPS.value,
                filters={"connectorId": c.connector_id, "groupName": project_path},
            )
        ids = [str(n.get("externalGroupId")) for n in nodes
               if str(n.get("externalGroupId") or "").isdigit() and not n.get("isDeletedAtSource")]
        return ids[0] if len(ids) == 1 else None

    async def moved_or_remove(self, project_path: str) -> Project | None:
        """The configured path answered 404. Returns the project if it still exists under
        its id (renamed or transferred); removes it if the id answers 404 too."""
        c = self.c
        project_id = await self.known_id(project_path)
        if project_id is None:
            return None
        res = await c.runtime.ds_call(c.data_source.get_project, project_id)
        if res.success and res.data:
            self.logger.warning(
                "GitLab project %s moved to %s: syncing it by id. Select the new path in the connector's filter.",
                project_path, getattr(res.data, "path_with_namespace", project_id),
            )
            return res.data
        if res.status_code != 404:
            c.note_failed_read(f"project {project_path} (id {project_id})", res)
            return None
        await self._remove(project_path, project_id)
        return None

    async def remove_deselected(
        self, selected_ids: set[int], refused: dict[str, int | None], *, undecided: bool = False,
    ) -> None:
        """Remove each stored project the repository filter does not select.

        The filter names paths. ``selected_ids`` are the projects GitLab showed at them, ``refused`` the paths it showed
        none at, each with the project it led to before: that one is still selected. A refused path that leads to no
        stored project may be the new path of one (renamed, then selected by it), so GitLab is asked where each project
        about to go is now, and one it does not answer for stays. ``undecided``: GitLab only failed on such a path. It may
        as well be the former path of a project renamed since, so a project goes only if it was selected by the path it
        is stored under, which the filter does not name now.
        """
        c = self.c
        try:
            async with c.data_store_provider.transaction() as tx_store:
                nodes = await tx_store.get_nodes_by_filters(
                    collection=CollectionNames.RECORD_GROUPS.value, filters={"connectorId": c.connector_id},
                    raise_on_error=True,
                )
        except Exception as e:
            log_skipped_part(self.logger, e, "Could not read which GitLab projects are stored: %s", type(e).__name__)
            c.note_sync_problem("could not read which projects are stored: none that is no longer selected was removed")
            return
        # With the trash on, the groups of a removed project stay until the purge, marked as gone.
        groups = {str(n.get("externalGroupId") or ""): n.get("groupName") for n in nodes if not n.get("isDeletedAtSource")}
        # A project group is its numeric id with a work-items group beside it; a GitLab group's path may be all digits too.
        stored = {i: name for i, name in groups.items() if i.isdigit() and f"{i}-work-items" in groups}
        unknown = {path.lower() for path, known_id in refused.items() if str(known_id) not in stored}
        for project_id in sorted(set(stored) - {str(i) for i in (*selected_ids, *refused.values())}, key=int):
            if undecided and await self._remembered_id(stored[project_id] or "") != int(project_id):
                continue
            if unknown:
                res = await c.runtime.ds_call(c.data_source.get_project, int(project_id))
                if not res.success and res.status_code != 404:
                    c.note_sync_problem(f"project id {project_id}, which may not be selected any more, was not removed: {res.error}")
                    continue
                if res.success and str(getattr(res.data, "path_with_namespace", "")).lower() in unknown:
                    continue
            await self._remove(stored[project_id] or project_id, project_id)

    async def remove_unlisted(self, listed_ids: set[int]) -> None:
        """Remove each stored project a complete listing no longer names because GitLab changed
        it: 404 (deleted or unreadable), or found under another path (transferred or renamed
        out of the selection).

        A project still at its stored path left the listing because the filter changed; the full
        sync a filter change runs unlinks it and keeps its records. An empty listing removes
        nothing, and any other answer keeps the project.
        """
        if not listed_ids:
            return
        c = self.c
        async with c.data_store_provider.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_filters(
                collection=CollectionNames.RECORD_GROUPS.value,
                filters={"connectorId": c.connector_id},
            )
        nodes = [n for n in nodes or [] if isinstance(n, dict)]
        ids = {str(n.get("externalGroupId") or "") for n in nodes}
        # A project group is its numeric id with a work-items group beside it, named after the
        # project's path; a GitLab group is keyed by its path, which may be all digits too.
        stored_paths = {
            str(n.get("externalGroupId")): n.get("name")
            for n in nodes
            if str(n.get("externalGroupId") or "").isdigit() and f"{n.get('externalGroupId')}-work-items" in ids
        }
        for project_id in sorted(set(stored_paths) - {str(i) for i in listed_ids}, key=int):
            res = await c.runtime.ds_call(c.data_source.get_project, int(project_id))
            if not res.success and res.status_code != 404:
                c.note_failed_read(f"project id {project_id}", res)
                continue
            path = getattr(res.data, "path_with_namespace", None) if res.success else None
            if res.success and (not path or path == stored_paths[project_id]):
                continue
            await self._remove(path or project_id, project_id)

    async def _remove(self, project_path: str, project_id: int | str) -> None:
        c = self.c
        self.logger.warning(
            "GitLab project %s (id %s) is gone or no longer selected: removing it from PipesHub", project_path, project_id,
        )
        # The project group holds the work-item, merge-request and code groups below it.
        stored = await c.data_entities_processor.get_record_group_by_external_id(c.connector_id, str(project_id))
        if stored is not None and not await c.data_entities_processor.on_record_group_deleted(
            str(project_id), c.connector_id
        ):
            c.note_sync_problem(f"could not remove project {project_path}, which is gone or no longer selected")
            return
        for suffix in (
            *_PROJECT_GROUP_SUFFIXES, "-work-items-deletion-check", "-merge-requests-deletion-check",
            MILESTONES_SUFFIX, ITERATIONS_SUFFIX,
        ):
            await c.record_sync_point.delete_sync_point(
                generate_record_sync_point_key(Connectors.GITLAB.value, f"{project_id}{suffix}", ""))
        if await self._remembered_id(project_path) == int(project_id):      # else another project is at this path now
            await c.record_sync_point.delete_sync_point(_ref_key(project_path))
        # Its key is not of the f"{project_id}{suffix}" form above.
        await delete_code_scheme(c.record_sync_point, project_id)
