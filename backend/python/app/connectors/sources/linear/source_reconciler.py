"""Finds what PipesHub still holds that Linear no longer has in the sync's scope, and what
Linear has there that PipesHub does not hold.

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

The other way round, an item restored from Linear's trash keeps every date it had, so no
"changed since" listing names it either. The same listings show it: Linear has it, and
PipesHub holds no record of it but one this connector put in the trash.

They also show where each issue is now. No "changed since" listing of a synced team names one
that moved to a sub-team outside the sync, and one stored in the wrong place keeps its readers.

It also finds the issues and projects a comment or project update was deleted from (``changed_discussions``).
"""

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from logging import Logger
from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.sync_point.sync_point import SyncPoint
from app.connectors.sources.linear import discussion
from app.connectors.sources.linear.api_gateway import LinearGateway, LinearNotFound
from app.connectors.sources.linear.listing_checkpoint import OVERLAP_MS
from app.connectors.sources.linear.record_removal import RecordRemover
from app.models.entities import Record, RecordType
from app.services.graph_db.common.record_visibility import in_connector_trash

ID_PAGE = 250
PROJECT_PAGE = 25  # the project listing also carries each project's link and milestone ids
CONFIRM_BATCH = 50
STAMP_BATCH = 500
# A pass that needed more than this many API calls is repeated once a day, not every sync.
CHEAP_PASS_CALLS = 200
EXPENSIVE_PASS_INTERVAL_MS = 24 * 3600 * 1000
SYNC_POINT_KEY = "reconciliation"
DISCUSSION_SYNC_POINT_KEY = "discussion_reconciliation"
SUB_ISSUES_SYNC_POINT_KEY = "sub_issues_of_restored"
# So many issues and projects that name other comments than the listing are read again in a day.
LEFT_OUT_READS_A_DAY = 500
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
        # What the last pass found Linear to have and PipesHub not to hold, for the connector to read: issues and
        # projects as listed, and by its id each stored issue or project that lacks an attachment or document
        self.unheld_issues: list[dict[str, Any]] = []
        self.unheld_projects: list[dict[str, Any]] = []
        self.incomplete: dict[str, Record] = {}
        # Stored issues to read again, as they stand elsewhere in Linear, and those past the end of the date filter
        self.misplaced: list[str] = []
        self.past_the_end: dict[str, Record] = {}
        self._read_for_children: dict[str, int] = {}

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

    async def _of_type(self, record_type: RecordType) -> list[Record]:
        """This connector's records of one type, trashed ones and placeholders included."""
        return await self._processor.get_records_by_record_type(self._connector_id, record_type) or []

    @staticmethod
    def _live_in(records: list[Record], scope: list[str]) -> list[Record]:
        return [
            r for r in records
            if r.external_record_group_id in scope
            and getattr(r, "is_placeholder", False) is not True
            and getattr(r, "is_deleted", False) is not True
        ]

    async def _stored(self, record_type: RecordType, scope: list[str]) -> list[Record]:
        """This connector's live records of one type that are filed under a synced team."""
        return self._live_in(await self._of_type(record_type), scope)

    @staticmethod
    def _held(records: list[Record]) -> set[str]:
        """The source ids that need no reading. One a person deleted is among them: it stays where they put it. One this
        connector put in the trash is not, nor is a placeholder."""
        return {r.external_record_id for r in records
                if not in_connector_trash(r) and getattr(r, "is_placeholder", False) is not True}

    async def run_projects(
        self, team_ids: Iterable[str]
    ) -> tuple[int, dict[str, dict[str, Any]], dict[str, Record]]:
        """Projects are few; they are compared on every sync.

        Returns how many were removed, what Linear listed (by id) and what is stored (by
        id), so the caller can also spot projects whose links or milestones changed.
        """
        scope = sorted(set(team_ids))
        self.unheld_projects = []
        if not scope:
            return 0, {}, {}
        records = await self._of_type(RecordType.PROJECT)
        stored = self._live_in(records, scope)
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
        # Linear's team filter also returns the projects of sub-teams, which may be outside the sync.
        teams = {project_id: {t.get("id") for t in node["teams"]["nodes"]} for project_id, node in listed.items()}
        listed = {project_id: node for project_id, node in listed.items()
                  if not teams[project_id] or teams[project_id] & set(scope)}
        held = self._held(records)
        self.unheld_projects = [node for project_id, node in listed.items() if project_id not in held]
        removed = 0
        kept: dict[str, Record] = {}
        for record in stored:
            if record.external_record_id in listed:
                kept[record.external_record_id] = record
            else:
                await self._remover.remove_record(record)
                removed += 1
        return removed, listed, kept

    async def remove_moved_out(self, team_ids: Iterable[str]) -> int:
        """Between two passes of a large workspace. An issue that moved to a team outside the sync is named by no
        listing of the synced teams, and would keep the readers of its old team until the next pass. This lists what
        changed anywhere since the last look; a move changes the issue."""
        scope = sorted(set(team_ids))
        state = await self._sync_point.read_sync_point(SYNC_POINT_KEY) or {}
        since, started = (state.get("looked") or state.get("last_run") or 0) - OVERLAP_MS, self._now()
        after = datetime.fromtimestamp(max(0, since) / 1000, tz=timezone.utc).isoformat(timespec="milliseconds")
        changed = await self._ids("issueIds", "issues", {
            "filter": {"updatedAt": {"gt": after.replace("+00:00", "Z")}}, "includeArchived": True})
        outside = [n["id"] for n in changed if (n.get("team") or {}).get("id") not in (None, *scope)]
        stored = await self._processor.get_records_by_external_ids(self._connector_id, outside) if outside else {}
        moved = self._live_in(list(stored.values()), scope)
        for record in moved:
            await self._remover.remove_record(record)
        await self._sync_point.update_sync_point(SYNC_POINT_KEY, {**state, "looked": started})
        return len(moved)

    async def run(
        self, team_ids: Iterable[str], is_past_the_end: Callable[[dict[str, Any]], bool] = lambda _: False,
    ) -> dict[str, int]:
        """One pass over issues, attachments and documents of the synced teams. ``is_past_the_end``: whether an issue,
        as Linear lists it, was edited after the date filter's end.
        Returns counts of removals; see the attributes for what the connector has to do."""
        scope = sorted(set(team_ids))
        started = self._now()  # what moves while this pass runs, after its page was listed, is for the next look
        self._calls = 0
        self.unheld_issues, self.incomplete, self.misplaced, self.past_the_end = [], {}, [], {}
        counts = {"issues": 0, "attachments": 0, "documents": 0}
        if not scope:
            return counts

        counts["issues"], parents = await self._reconcile_issues(
            scope, await self._of_type(RecordType.TICKET), is_past_the_end)
        parents.update({r.external_record_id: r for r in await self._stored(RecordType.PROJECT, scope)})
        counts["attachments"] = await self._reconcile_attachments(
            scope, await self._of_type(RecordType.LINK), parents)
        counts["documents"] = await self._reconcile_documents(
            scope, await self._of_type(RecordType.WEBPAGE), parents)
        self._leave_out_read_lately()

        await self._sync_point.update_sync_point(
            SYNC_POINT_KEY, {"last_run": self._now(), "calls": self._calls, "looked": started})
        if any(counts.values()):
            self._logger.info("Linear reconciliation removed %s", counts)
        return counts

    async def _reconcile_issues(
        self, scope: list[str], records: list[Record], is_past_the_end: Callable[[dict[str, Any]], bool],
    ) -> tuple[int, dict[str, Record]]:
        """Also returns, by id, the issues stored where Linear has them now."""
        stored = self._live_in(records, scope)
        if not stored and not any(map(in_connector_trash, records)):
            return 0, {}
        live = {
            n["id"]: n for n in await self._ids(
                "issueIds", "issues",
                {"filter": {"team": {"id": {"in": scope}}}, "includeArchived": True})
            if n.get("id") and not n.get("trashed")
        }
        held = self._held(records)
        team_of = {issue_id: (n.get("team") or {}).get("id") for issue_id, n in live.items()}
        # Linear's team filter also returns the issues of sub-teams, which may be outside the sync.
        self.unheld_issues = [n for issue_id, n in live.items() if issue_id not in held and team_of[issue_id] in scope]
        in_trash = {r.external_record_id for r in records if in_connector_trash(r)}
        # A parent the sync does not cover stands here as a stub, filed under the team of the sub-issue that came first.
        stub_teams = {r.external_record_id: r.external_record_group_id for r in records
                      if getattr(r, "is_placeholder", False) is True and r.external_record_id not in in_trash}
        in_place: dict[str, Record] = {}
        removed = 0
        for record in stored:
            if (issue_id := record.external_record_id) not in live:
                continue
            if (team_id := team_of[issue_id]) is not None and team_id not in scope:
                await self._remover.remove_record(record)
                removed += 1
            elif is_past_the_end(live[issue_id]):
                self.past_the_end[issue_id] = record
            elif team_id not in (None, record.external_record_group_id) or record.parent_external_record_id in in_trash \
                    or stub_teams.get(record.parent_external_record_id, record.external_record_group_id) \
                    != record.external_record_group_id:
                self.misplaced.append(issue_id)
            else:
                in_place[issue_id] = record
        suspects = [r for r in stored if r.external_record_id not in live]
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
        return removed, in_place

    def _note_incomplete(self, records: list[Record], listed: list[dict[str, Any]], parents: dict[str, Record]) -> None:
        """What hangs under an archived issue or project is archived with it, and no listing of the sync reads that."""
        held = self._held(records)
        for node in listed:
            parent = node.get("issue") or node.get("project") or {}
            if parent.get("id") in parents and not parent.get("archivedAt") and not node.get("trashed") \
                    and node.get("id") not in held:
                self.incomplete[parent["id"]] = parents[parent["id"]]

    def _leave_out_read_lately(self) -> None:
        """One read for this that still lacks something is read again after a day: its own list leaves out what the
        workspace's names, and asking with every sync would not change that."""
        now = self._now()
        lately = {i: at for i, at in self._read_for_children.items()
                  if i in self.incomplete and now - at < EXPENSIVE_PASS_INTERVAL_MS}
        self.incomplete = {i: r for i, r in self.incomplete.items() if i not in lately}
        self._read_for_children = {**lately, **dict.fromkeys(self.incomplete, now)}

    async def sub_issues_owed(self, *, add: Iterable[str] = (), drop: Iterable[str] = ()) -> list[str]:
        """The restored issues whose live sub-issues are still to be hung under them. Kept in the store: once such an
        issue is stored itself, no pass finds it to be missing."""
        state = await self._sync_point.read_sync_point(SUB_ISSUES_SYNC_POINT_KEY) or {}
        kept = state.get("parents") or []
        owed = sorted({*kept, *add} - {*drop})
        if owed != kept:
            await self._sync_point.update_sync_point(SUB_ISSUES_SYNC_POINT_KEY, {"parents": owed})
        return owed

    async def _reconcile_attachments(self, scope: list[str], records: list[Record], parents: dict[str, Record]) -> int:
        """Issue attachments only: a project's external links are compared when the
        project is read, and are skipped here by looking at the parent's type."""
        stored = self._live_in(records, scope)
        if not stored and not any(map(in_connector_trash, records)):
            return 0
        # An archived issue's attachments are archived with it, and are left out unless asked for
        listed = await self._ids("attachmentIds", "attachments", {"includeArchived": True})
        self._note_incomplete(records, listed, parents)
        live = {n["id"] for n in listed if n.get("id")}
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

    async def _reconcile_documents(self, scope: list[str], records: list[Record], parents: dict[str, Record]) -> int:
        stored = self._live_in(records, scope)
        if not stored and not any(map(in_connector_trash, records)):
            return 0
        # A deleted document is trashed (archived); an archived issue's documents are archived too
        listed = await self._ids("documentIds", "documents", {"includeArchived": True})
        self._note_incomplete(records, listed, parents)
        live = {n["id"] for n in listed if n.get("id") and not n.get("trashed")}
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

        An issue may name a comment that the listing leaves out, and the listing stays as it is when that one is deleted.
        So such issues are read again without a difference, some every day (``_left_out_of_today``).

        A record indexed before stamps were kept takes the listing's: what is deleted from here on shows."""
        self._calls = 0
        day = self._now() // EXPENSIVE_PASS_INTERVAL_MS
        state = await self._sync_point.read_sync_point(DISCUSSION_SYNC_POINT_KEY) or {}
        listed = await self._listed_discussions()
        scope = sorted(set(team_ids))
        stored = [
            *await self._stored(RecordType.TICKET, scope), *await self._stored(RecordType.PROJECT, scope)]
        differing: list[tuple[Record, str]] = []
        unstamped: list[tuple[Record, str]] = []
        left_out: list[tuple[Record, str]] = []
        for record in filter(in_scope, stored):
            said, known = listed.get(record.external_record_id, NOTHING_SAID), discussion.stamp_of(record.external_revision_id)
            if known is None and said != NOTHING_SAID:
                unstamped.append((record, said))
            elif known is not None and known != said:
                compared = discussion.listed_of(record.external_revision_id) == said
                (left_out if compared else differing).append((record, said))
        turn: dict[str, str] = {}
        if left_out and state.get("left_out_day") != day:
            today = self._left_out_of_today(left_out, state.get("left_out_last") or "")
            turn = {"left_out_last": today[-1][0].external_record_id}
            differing += today
        await self._take_as_listed(unstamped)
        await self._sync_point.update_sync_point(DISCUSSION_SYNC_POINT_KEY, {
            # Reading the stored records costs too, also where few of them were ever commented on.
            "last_run": self._now(), "calls": max(self._calls, len(stored) // ID_PAGE), "left_out_day": day,
            **turn})
        return differing

    @staticmethod
    def _left_out_of_today(records: list[tuple[Record, str]], last_read: str) -> list[tuple[Record, str]]:
        """At most ``LEFT_OUT_READS_A_DAY`` of these: those after ``last_read``, then from the first one on. So each has
        its turn, however many days lie between two syncs."""
        ordered = sorted(records, key=lambda item: item[0].external_record_id)
        after = [item for item in ordered if item[0].external_record_id > last_read]
        return (after + ordered)[:min(len(ordered), LEFT_OUT_READS_A_DAY)]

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
        """After these were read again: one that still says the same names other comments than the listing does. It notes
        the listing's stamp beside its own, or every pass would read it again."""
        stored = await self._processor.get_records_by_external_ids(
            self._connector_id, [record.external_record_id for record, _ in read_again])
        await self._take_as_listed([
            (record, said) for record, said in read_again
            if (now := stored.get(record.external_record_id)) is not None
            and now.external_revision_id == record.external_revision_id
            and discussion.listed_of(record.external_revision_id) != said
        ])

    async def _take_as_listed(self, records: list[tuple[Record, str]]) -> None:
        for start in range(0, len(records), STAMP_BATCH):
            await self._processor.batch_update_nodes(
                [{"id": record.id, "externalRevisionId": discussion.as_listed(record.external_revision_id, said)}
                 for record, said in records[start:start + STAMP_BATCH] if record.external_revision_id],
                CollectionNames.RECORDS.value)


__all__ = ["SourceReconciler"]
