"""Emptying a connector in small steps, before the delete that removes its app.

Neo4j refuses a transaction over ``db.memory.transaction.max`` (200 MiB on a 4 GB server: about 50,000 links, or the ids of
400,000 records in one answer), ArangoDB a stream transaction over 512 MiB (about 110,000 records). Both roll all of it back,
the same way at every retry, so a statement or a transaction that grows with the connector makes a large one impossible to
delete. ``_empty_connector`` removes everything but the app in steps of bounded size that each commit on their own;
``delete_connector_instance`` then removes the app, with whatever was written meanwhile. The app stays to the end, marked as
being deleted: nobody opens what is left, and the next call goes on where one stopped.

What only a record leads to is read before the record goes: its type documents, the ids the delete's answer must name, and the
labels it links. The ids are noted in the store before the page's first delete, so a call that stops in between leaves them to
the next one.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from app.config.constants.arangodb import CollectionNames
from app.edition import extra_record_describing_nodes
from app.services.graph_db.common.app_visibility import is_app_deleting
from app.services.graph_db.common.orphan_nodes import PEOPLE, RECORDS, _record_link
from app.services.graph_db.conditions import EQ, IS_NULL, Cond, EdgeSpec
from app.services.graph_db.deletion_log import SCOPE_CONNECTOR
from app.services.graph_db.taxonomy import TAXONOMY_COLLECTIONS
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator

RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value

#: What names its connector, in the order it goes once the records are gone -> its count in the delete's answer, if it has one.
_NAMED: dict[str, str | None] = {
    RECORD_GROUPS: "deleted_record_groups_count",
    CollectionNames.ROLES.value: "deleted_roles_count",
    CollectionNames.GROUPS.value: "deleted_groups_count",
    CollectionNames.SYNC_POINTS.value: None,
    CollectionNames.AGENT_KNOWLEDGE.value: None,
    CollectionNames.SOURCE_ACCOUNTS.value: None,
}
_COUNTS: dict[str, str | None] = {RECORDS: "deleted_records_count", **_NAMED}

#: The kinds of notes: a delete has begun; ids its answer names; labels to look at once their page is gone (``LABEL + collection``).
STARTED = "started"
RECORD_GROUP_IDS = "recordGroup"
VIRTUAL_RECORD_IDS = "virtualRecord"
LABEL = "label:"
#: How a node of a connector is linked to the people it names who are no users, seen from the node: who wrote or owns a record, a grant or
#: a membership of an outsider, an outsider's link to the app.
PEOPLE_LINKS = (
    EdgeSpec(CollectionNames.ENTITY_RELATIONS.value, "out", PEOPLE),
    EdgeSpec(CollectionNames.PERMISSION.value, "in", PEOPLE),
    EdgeSpec(CollectionNames.USER_APP_RELATION.value, "in", PEOPLE),
)
#: The collections of ``_NAMED`` whose nodes can have such a link.
_NAME_PEOPLE = frozenset({RECORD_GROUPS, CollectionNames.GROUPS.value, CollectionNames.ROLES.value})
#: Any link keeps a person: another connector's, an upload's, a CRM's.
KEEPS_A_PERSON = (EdgeSpec(),)
#: Ids in one note, and so labels looked at in one statement.
NOTE_CHUNK = 1000

#: Pages that were not full before the rest is left to the final delete: a sync that did not stop in time adds a few as fast as they go.
_LAST_LOOKS = 3
#: Waits before a page of which nothing was removed is looked at again. While the delete that took it commits, Neo4j still lists its nodes
#: for some milliseconds, without their properties.
_SAME_PAGE_WAITS_S = (0.0, 0.1, 0.5, 2.0)
#: Deleted nodes whose edges are swept once more at the end (ArangoDB): those of the last minutes, and all of a normal connector.
_SWEPT_AGAIN = 100_000


@dataclass
class Emptied:
    """What ``_empty_connector`` did, up to date also when it raised."""

    started: bool = False      # something of the connector is gone, or may be since an earlier call
    removed: Counter[str] = field(default_factory=Counter)      # by the keys of the delete's answer
    node_ids: deque[str] = field(default_factory=lambda: deque(maxlen=_SWEPT_AGAIN))
    label_copies: deque[tuple[str, list[dict[str, Any]]]] = field(default_factory=deque)      # see ``_before_labels_go``

    def may_leave_type_documents(self, app: dict[str, Any], deleted_records: int) -> bool:
        """Whether to look for type documents without a record, which reads all of the org's: not to undo the create of a connector that
        never held a record. For one marked as being deleted, an interrupted delete of an earlier version may have left some."""
        return bool(deleted_records or self.removed["deleted_records_count"] or is_app_deleting(app))

    def add_to(self, answer: dict[str, Any]) -> dict[str, Any]:
        answer.update({key: answer[key] + n for key, n in self.removed.items() if n and key in answer})
        return answer


def label_links() -> dict[str, tuple[EdgeSpec, ...]]:
    """The collections whose nodes only describe records, with the links that keep a node: it goes with the last record it describes."""
    return {
        **{collection: (_record_link(collection),) for collection in sorted(TAXONOMY_COLLECTIONS)},
        **{collection: tuple(EdgeSpec(edge, "out", RECORDS) for edge in edges)
           for collection, (edges, _) in extra_record_describing_nodes().items()},
    }


def noted_links() -> dict[str, tuple[EdgeSpec, ...]]:
    """``label_links`` and the people: what a delete notes before the nodes that lead to it go, and removes once nothing keeps it."""
    return {**label_links(), PEOPLE: KEEPS_A_PERSON}


def removable_person(org_id: str) -> list[Cond]:
    """A person of this org that is no pen of a custom source (``push_rows.py``), which stays without a link."""
    return [Cond("orgId", EQ, org_id), Cond("pushAddress", IS_NULL)]


def cut_by_links(rows: Iterable[dict[str, Any]], *, nodes: int, links: int) -> Iterator[list[dict[str, Any]]]:
    """``rows`` (each with its ``links``) in batches of at most ``nodes`` rows and ``links`` links; a row with more is a batch of its own."""
    batch: list[dict[str, Any]] = []
    held = 0
    for row in rows:
        if batch and (len(batch) == nodes or held + row["links"] > links):
            yield batch
            batch, held = [], 0
        batch.append(row)
        held += row["links"]
    if batch:
        yield batch


def notes_of(ids_by_kind: dict[str, list[str]]) -> list[dict[str, Any]]:
    """The notes to write, ``{id, kind, ids}``. A kind given without ids is one note without ids."""
    return [
        {"id": uuid.uuid4().hex, "kind": kind, "ids": ids[i:i + NOTE_CHUNK]}
        for kind, ids in ids_by_kind.items()
        for i in range(0, max(len(ids), 1), NOTE_CHUNK)
    ]


class EmptiesConnectors:
    """The steps in their order, once for both stores; each store's provider mixes in its statements (``_connector_page`` to ``_loosen_app``)."""

    #: Nodes looked at per step.
    _delete_page_size: ClassVar[int]
    #: Whether the people go only once everything else is gone.
    _people_at_the_end: ClassVar[bool] = False

    async def _empty_connector(
        self, connector_id: str, org_id: str, emptied: Emptied, *, keep_virtual_record_ids: bool,
    ) -> None:
        """Remove everything of the connector but its app. Raises at the first step that fails; the next call goes on from there."""
        emptied.started = True      # until the notes say that no call was here before
        notes = await self._read_notes(connector_id)
        emptied.started = bool(notes)
        if not notes:
            await self._write_notes(connector_id, org_id, notes_of({STARTED: []}))
            emptied.started = True
        # The log of deletes gets one row for the whole connector, before the first of them.
        await self.log_scope_deletion(org_id, SCOPE_CONNECTOR, connector_id)

        await self._settle_labels(connector_id, org_id, notes, emptied)
        emptied.removed["deleted_blocks_count"] += await self.delete_blocks_by_connector_id(connector_id)
        await self._until_none(lambda: self._empty_records(
            connector_id, org_id, emptied, keep_virtual_record_ids=keep_virtual_record_ids))
        for collection in _NAMED:
            await self._until_none(lambda: self._empty_named(collection, connector_id, org_id, emptied))      # noqa: B023
        await self._empty_loose(connector_id, org_id)
        await self._note_people(connector_id, org_id, CollectionNames.APPS.value, [connector_id])
        await self._loosen_app(connector_id, emptied)
        # After the app's links: one of them would keep an outsider who had access.
        await self._settle_labels(connector_id, org_id, await self._read_notes(connector_id), emptied, last=True)

    async def _until_none(self, step: Callable[[], Awaitable[int]]) -> None:
        """Repeat ``step``, which removes a page and answers how many nodes it found, until it finds none (or ``_LAST_LOOKS``)."""
        looks = 0
        while looks < _LAST_LOOKS and (found := await step()):
            looks += found < self._delete_page_size

    async def _empty_records(
        self, connector_id: str, org_id: str, emptied: Emptied, *, keep_virtual_record_ids: bool,
    ) -> int:
        page = await self._connector_page(RECORDS, connector_id)
        if not page:
            return 0
        labels = notes_of({LABEL + collection: ids for collection, ids in (await self._labels_of(page)).items()})
        vrids = sorted({row["virtualRecordId"] for row in page if row.get("virtualRecordId")}) if keep_virtual_record_ids else []
        await self._write_notes(connector_id, org_id, [*labels, *(notes_of({VIRTUAL_RECORD_IDS: vrids}) if vrids else [])])
        labels += await self._note_people(connector_id, org_id, RECORDS, [row["id"] for row in page])
        await self._remove(RECORDS, connector_id, page, emptied)
        await self._settle_labels(connector_id, org_id, labels, emptied)
        return len(page)

    async def _empty_named(self, collection: str, connector_id: str, org_id: str, emptied: Emptied) -> int:
        page = await self._connector_page(collection, connector_id)
        if not page:
            return 0
        if collection == RECORD_GROUPS:
            await self._write_notes(connector_id, org_id, notes_of({RECORD_GROUP_IDS: [row["id"] for row in page if row["id"]]}))
        people = await self._note_people(connector_id, org_id, collection, [row["id"] for row in page]) if collection in _NAME_PEOPLE else []
        await self._remove(collection, connector_id, page, emptied)
        await self._settle_labels(connector_id, org_id, people, emptied)
        return len(page)

    async def _note_people(self, connector_id: str, org_id: str, collection: str, ids: list[str]) -> list[dict[str, Any]]:
        """Note the people these nodes name, a page at a time: a group or an app can name as many as the source has."""
        notes: list[dict[str, Any]] = []
        for link in PEOPLE_LINKS:
            after = ""
            while people := await self._people_of(collection, ids, link, after):
                page = notes_of({LABEL + PEOPLE: list(dict.fromkeys(people))})
                await self._write_notes(connector_id, org_id, page)
                notes += page
                after = people[-1]
        return notes

    async def _remove(self, collection: str, connector_id: str, page: list[dict[str, Any]], emptied: Emptied) -> None:
        removed = await self._remove_page(collection, connector_id, page, emptied)
        if not removed and await self._stays(page, lambda: self._connector_page(collection, connector_id)):
            raise RuntimeError(f"{len(page)} {collection} of the connector could not be removed")
        if key := _COUNTS[collection]:
            emptied.removed[key] += removed

    async def _stays(self, page: list[dict[str, Any]], look: Callable[[], Awaitable[list[dict[str, Any]]]]) -> bool:
        """Whether nothing takes ``page``, of which a delete removed nothing: a rival delete may have taken it first, or be about to commit."""
        for wait in _SAME_PAGE_WAITS_S:
            await asyncio.sleep(wait)
            again = await look()
            if not again or again[0]["ref"] != page[0]["ref"]:
                return False
        return True

    async def _before_labels_go(self, collection: str, keys: list[str], emptied: Emptied) -> None:
        """Called before labels no record links are deleted: a store whose delete can miss a link keeps what it needs to look again."""

    async def _remove_people(self, org_id: str, ids: list[str]) -> None:
        """A save that looked one up before this and links them after it misses them, and runs again (``people_gone.look_up_again``)."""
        await self.delete_nodes_if(PEOPLE, ids, conditions=removable_person(org_id), unless_edges=KEEPS_A_PERSON)

    async def _settle_labels(
        self, connector_id: str, org_id: str, notes: list[dict[str, Any]], emptied: Emptied, *, last: bool = False,
    ) -> None:
        """Delete the noted labels no record links any more, and the noted people nothing links (checked in the statement that deletes),
        and forget their notes. Only cleanup:
        a failure leaves the notes to the ``last`` try, and that one leaves the labels behind, never the connector."""
        noted = [note for note in notes if note["kind"].startswith(LABEL) and (last or note["kind"] != LABEL + PEOPLE or not self._people_at_the_end)]
        noted.sort(key=lambda note: note["kind"] == LABEL + PEOPLE)      # last: a failure there leaves only people
        links = noted_links()
        try:
            for note in noted:
                collection = note["kind"].removeprefix(LABEL)
                keeping = links.get(collection)
                if keeping is None:      # noted by a build that knows the collection
                    continue
                linked = await self.keys_with_edges(collection, note["ids"], match=keeping)
                lone = [key for key in note["ids"] if key not in linked]
                if not lone:
                    continue
                await self._before_labels_go(collection, lone, emptied)
                if collection in TAXONOMY_COLLECTIONS:
                    emptied.removed["deleted_orphan_taxonomy_count"] += await self.delete_unlinked_taxonomy_nodes(org_id, {collection: lone})
                elif collection == PEOPLE:
                    await self._remove_people(org_id, lone)
                else:
                    _, count = extra_record_describing_nodes()[collection]
                    emptied.removed[count] += len(await self.delete_nodes_if(collection, lone, unless_edges=keeping))
            if noted:
                await self._drop_notes(connector_id, [note["id"] for note in noted])
        except Exception as e:
            if last:
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                        op="_empty_connector", step="label_sweep", connector_id=connector_id)
