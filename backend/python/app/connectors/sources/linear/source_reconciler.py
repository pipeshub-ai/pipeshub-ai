"""Finds what PipesHub still holds that Linear no longer has in the sync's scope.

Linear offers no feed of deletions. An issue removed for good, an issue moved to a team
outside the sync, a deleted attachment or document, a deleted team: none of them show up
in "changed since" listings. The reconciler lists ids on both sides and removes what
Linear no longer returns.

What the sync filters leave out (a deselected team, an issue outside a date filter) is
not removed here. Changing a filter runs a full sync, after which the platform unlinks
what that sync did not write: the records stay, and nobody can read them.

Safety rules:
  * Ids are compared only against a listing that was read to its end; a failed or
    partial listing raises and nothing is removed.
  * An issue missing from the listing is looked up by id before it is removed.
  * A team is removed only on a definite answer: not found, or archived.

It also finds the issues and projects a comment or project update was deleted from (``changed_discussions``).
"""

from collections.abc import Callable, Iterable
from logging import Logger
from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.sync_point.sync_point import SyncPoint
from app.connectors.sources.linear import discussion
from app.connectors.sources.linear.api_gateway import LinearGateway, LinearNotFound
from app.connectors.sources.linear.record_removal import RecordRemover
from app.models.entities import Record, RecordType

ID_PAGE = 250
PROJECT_PAGE = 25  # the project listing also carries each project's link and milestone ids
CONFIRM_BATCH = 50
STAMP_BATCH = 500
# A pass that needed more than this many API calls is repeated once a day, not every sync.
CHEAP_PASS_CALLS = 200
EXPENSIVE_PASS_INTERVAL_MS = 24 * 3600 * 1000
SYNC_POINT_KEY = "reconciliation"
DISCUSSION_SYNC_POINT_KEY = "discussion_reconciliation"
NOTHING_SAID = discussion.stamp(())


class SourceReconciler:
    def __init__(
        self,
        gateway: LinearGateway,
        processor: DataSourceEntitiesProcessor,
        remover: RecordRemover,
        sync_point: SyncPoint,
        connector_id: str,
        logger: Logger,
        now: Callable[[], int],
    ) -> None:
        self._gateway = gateway
        self._processor = processor
        self._remover = remover
        self._sync_point = sync_point
        self._connector_id = connector_id
        self._logger = logger
        self._now = now
        self._calls = 0

    # ------------------------------------------------------------------ teams

    async def remove_stale_teams(self, synced_team_ids: set[str]) -> list[str]:
        """Remove stored teams Linear deleted, archived or hides from the sync account.
        Returns the removed team ids.

        A team is never judged gone merely because a listing did not return it, or
        because the team filter leaves it out: it is looked up by id.
        """
        stored = await self._processor.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value, {"connectorId": self._connector_id},
            ["externalGroupId", "isDeletedAtSource"])
        removed: list[str] = []
        for doc in stored or []:
            team_id = doc.get("externalGroupId")
            if not team_id or team_id in synced_team_ids:
                continue
            if doc.get("isDeletedAtSource"):
                continue  # already removed; kept only until its records leave the trash
            if not await self._team_is_gone(team_id):
                continue
            await self._remover.remove_group(team_id)
            removed.append(team_id)
        return removed

    async def _team_is_gone(self, team_id: str) -> bool:
        """Deleted, archived, or no longer visible to the sync account. A team Linear
        still returns by id is kept, whatever the listing said."""
        try:
            data = await self._gateway.call("team", {"id": team_id})
        except LinearNotFound:
            return True
        team = data.get("team") or {}
        return not team or bool(team.get("archivedAt"))

    # ------------------------------------------------------------------ cadence

    async def due(self, *, forced: bool, key: str = SYNC_POINT_KEY) -> bool:
        if forced:
            return True
        state = await self._sync_point.read_sync_point(key) or {}
        last_run, last_calls = state.get("last_run"), state.get("calls") or 0
        if not last_run or last_calls <= CHEAP_PASS_CALLS:
            return True
        return self._now() - last_run >= EXPENSIVE_PASS_INTERVAL_MS

    async def _ids(
        self, operation: str, root: str, variables: dict[str, Any], page_size: int = ID_PAGE
    ) -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        async for page, _, _ in self._gateway.pages(operation, [root], variables, page_size=page_size):
            self._calls += 1
            nodes.extend(page)
        return nodes

    # ------------------------------------------------------------------ the pass

    async def _stored(self, record_type: RecordType, scope: list[str]) -> list[Record]:
        """This connector's live records of one type that are filed under a synced team."""
        records = await self._processor.get_records_by_record_type(self._connector_id, record_type)
        return [
            r for r in records or []
            if r.external_record_group_id in scope
            and getattr(r, "is_placeholder", False) is not True
            and getattr(r, "is_deleted", False) is not True
        ]

    async def run_projects(
        self, team_ids: Iterable[str]
    ) -> tuple[int, dict[str, dict[str, Any]], dict[str, Record]]:
        """Projects are few; they are compared on every sync.

        Returns how many were removed, what Linear listed (by id) and what is stored (by
        id), so the caller can also spot projects whose links or milestones changed.
        """
        scope = sorted(set(team_ids))
        if not scope:
            return 0, {}, {}
        stored = await self._stored(RecordType.PROJECT, scope)
        listed = {
            n["id"]: n for n in await self._ids(
                "projectIds", "projects",
                {"filter": {"accessibleTeams": {"some": {"id": {"in": scope}}}},
                 "includeArchived": True}, page_size=PROJECT_PAGE)
            if n.get("id") and not n.get("trashed")
        }
        for node in listed.values():
            # The stamp covers every team, link and milestone of a project, so a long list is read to its end.
            for field, operation in (("teams", "projectTeams"), ("externalLinks", "projectExternalLinks"),
                                     ("projectMilestones", "projectMilestones")):
                await self._gateway.complete(node, field, operation, ["project", field], page_size=PROJECT_PAGE)
        removed = 0
        kept: dict[str, Record] = {}
        for record in stored:
            if record.external_record_id in listed:
                kept[record.external_record_id] = record
            else:
                await self._remover.remove_record(record)
                removed += 1
        return removed, listed, kept

    async def run(self, team_ids: Iterable[str]) -> dict[str, int]:
        """One pass over issues, attachments and documents of the synced teams.
        Returns counts of removals."""
        scope = sorted(set(team_ids))
        self._calls = 0
        counts = {"issues": 0, "attachments": 0, "documents": 0}
        if not scope:
            return counts

        counts["issues"] = await self._reconcile_issues(scope, await self._stored(RecordType.TICKET, scope))
        counts["attachments"] = await self._reconcile_attachments(await self._stored(RecordType.LINK, scope))
        counts["documents"] = await self._reconcile_documents(await self._stored(RecordType.WEBPAGE, scope))

        await self._sync_point.update_sync_point(
            SYNC_POINT_KEY, {"last_run": self._now(), "calls": self._calls})
        if any(counts.values()):
            self._logger.info("Linear reconciliation removed %s", counts)
        return counts

    async def _reconcile_issues(self, scope: list[str], stored: list[Record]) -> int:
        if not stored:
            return 0
        live = {
            n["id"] for n in await self._ids(
                "issueIds", "issues",
                {"filter": {"team": {"id": {"in": scope}}}, "includeArchived": True})
            if n.get("id") and not n.get("trashed")
        }
        suspects = [r for r in stored if r.external_record_id not in live]
        removed = 0
        for start in range(0, len(suspects), CONFIRM_BATCH):
            batch = suspects[start:start + CONFIRM_BATCH]
            found = {
                n["id"]: n for n in await self._ids(
                    "issueIds", "issues",
                    {"filter": {"id": {"in": [r.external_record_id for r in batch]}},
                     "includeArchived": True})
            }
            for record in batch:
                node = found.get(record.external_record_id)
                team_id = ((node or {}).get("team") or {}).get("id")
                if node is not None and not node.get("trashed") and team_id in scope:
                    continue  # still there and still in a synced team: the listing was behind
                await self._remover.remove_record(record)
                removed += 1
        return removed

    async def _reconcile_attachments(self, stored: list[Record]) -> int:
        """Issue attachments only: a project's external links are compared when the
        project is read, and are skipped here by looking at the parent's type."""
        if not stored:
            return 0
        # An archived issue's attachments are archived with it, and are left out unless asked for
        live = {n["id"] for n in await self._ids("attachmentIds", "attachments", {"includeArchived": True}) if n.get("id")}
        removed = 0
        parent_types: dict[str, RecordType | None] = {}
        for record in stored:
            if record.external_record_id in live:
                continue
            parent_id = record.parent_external_record_id or ""
            if parent_id not in parent_types:
                parent = await self._processor.get_record_by_external_id(self._connector_id, parent_id) if parent_id else None
                parent_types[parent_id] = parent.record_type if parent else None
            if parent_types[parent_id] == RecordType.PROJECT:
                continue
            await self._remover.remove_record(record)
            removed += 1
        return removed

    async def _reconcile_documents(self, stored: list[Record]) -> int:
        if not stored:
            return 0
        # A deleted document is trashed (archived); an archived issue's documents are archived too
        live = {
            n["id"] for n in await self._ids("documentIds", "documents", {"includeArchived": True})
            if n.get("id") and not n.get("trashed")
        }
        removed = 0
        for record in stored:
            if record.external_record_id not in live:
                await self._remover.remove_record(record)
                removed += 1
        return removed

    # ------------------------------------------------------------------ comments and project updates

    async def changed_discussions(
        self, team_ids: Iterable[str], in_scope: Callable[[Record], bool]
    ) -> list[tuple[Record, str]]:
        """The issues and projects whose text was made from other comments or project updates than Linear lists now, each
        with the stamp of the listing. One a record has gained since is found by its own ``updatedAt``
        (``_sync_comment_activity``); one deleted, only here.

        A record indexed before stamps were kept takes the listing's: what is deleted from here on shows."""
        self._calls = 0
        listed = await self._listed_discussions()
        scope = sorted(set(team_ids))
        stored = [
            *await self._stored(RecordType.TICKET, scope), *await self._stored(RecordType.PROJECT, scope)]
        differing: list[tuple[Record, str]] = []
        unstamped: list[tuple[Record, str]] = []
        for record in filter(in_scope, stored):
            said, known = listed.get(record.external_record_id, NOTHING_SAID), discussion.stamp_of(record.external_revision_id)
            if known is None and said != NOTHING_SAID:
                unstamped.append((record, said))
            elif known is not None and known != said:
                differing.append((record, said))
        await self._take_as_listed(unstamped)
        await self._sync_point.update_sync_point(DISCUSSION_SYNC_POINT_KEY, {
            # Reading the stored records costs too, also where few of them were ever commented on.
            "last_run": self._now(), "calls": max(self._calls, len(stored) // ID_PAGE)})
        return differing

    async def _listed_discussions(self) -> dict[str, str]:
        """The stamp of what Linear lists as said on each issue and project, by its id."""
        said: dict[str, set[str]] = {}
        project_of_update: dict[str, str] = {}
        for update in await self._ids("projectUpdateActivity", "projectUpdates", {}):
            if project_id := (update.get("project") or {}).get("id"):
                project_of_update[update["id"]] = project_id
                said.setdefault(project_id, set()).add(discussion.entry(update))
        async for page, _, _ in self._gateway.pages(
                "commentActivity", ["comments"], {"includeArchived": True}, page_size=ID_PAGE):
            self._calls += 1
            for comment in page:
                item_id = (comment.get("issue") or {}).get("id") or (comment.get("project") or {}).get("id") \
                    or project_of_update.get((comment.get("projectUpdate") or {}).get("id"))
                if item_id:
                    said.setdefault(item_id, set()).add(discussion.entry(comment))
        return {item_id: discussion.stamp(entries) for item_id, entries in said.items()}

    async def settle_discussions(self, read_again: list[tuple[Record, str]]) -> None:
        """After these were read again: one that still says the same names other comments than the listing does. It takes
        the listing's stamp, or every pass would read it again."""
        stored = await self._processor.get_records_by_external_ids(
            self._connector_id, [record.external_record_id for record, _ in read_again])
        await self._take_as_listed([
            (record, said) for record, said in read_again
            if (now := stored.get(record.external_record_id)) is not None
            and now.external_revision_id == record.external_revision_id
        ])

    async def _take_as_listed(self, records: list[tuple[Record, str]]) -> None:
        for start in range(0, len(records), STAMP_BATCH):
            await self._processor.batch_update_nodes(
                [{"id": record.id, "externalRevisionId": discussion.as_listed(record.external_revision_id, said)}
                 for record, said in records[start:start + STAMP_BATCH] if record.external_revision_id],
                CollectionNames.RECORDS.value)


__all__ = ["SourceReconciler"]
