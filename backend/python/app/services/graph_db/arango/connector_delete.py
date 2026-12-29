"""The statements that empty a connector on ArangoDB; ``common/connector_delete.py`` holds their order and the reason for the steps.

Every statement commits on its own and holds no lock after it: one stream transaction over all records is refused at 512 MiB, starts over
for one conflict, and keeps every collection from a writer that needs it alone. A document another writer holds is skipped by the
statement (``ignoreErrors``) and tried again: ``RETURN OLD`` has no row for it, a ``RETURN`` of anything else has.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, TypeVar

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.attr_rev import RECORD_VALUES
from app.services.graph_db.common.cascade_retry import (
    CASCADE_ATTEMPTS,
    CONNECTOR_DELETE_BASE_SECONDS,
)
from app.services.graph_db.common.cascade_retry import backoff as cascade_backoff
from app.services.graph_db.common.connector_delete import (
    LABEL,
    RECORDS,
    EmptiesConnectors,
    label_links,
    noted_links,
)
from app.services.graph_db.common.orphan_nodes import PEOPLE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.services.graph_db.common.connector_delete import Emptied
    from app.services.graph_db.conditions import EdgeSpec

    _T = TypeVar("_T")

#: Ids a connector's delete must still know when the documents are gone. Not in the graph and not in ``CollectionNames``: only a running delete has any.
DELETE_NOTES = "connectorDeleteHandles"
#: Edges one statement removes per collection and direction: a group can have as many members as the source has people.
EDGES_PER_DELETE = 10_000
#: Resolved values of records one statement removes.
_VALUES_PER_DELETE = 5000
_NOTES_PER_DELETE = 100
#: Statements' worth of deleted labels kept for a second look, some pages later.
_LABEL_COPIES = 20


def _written_with_a_removal(collection: str) -> str:
    """What the statement that removes a record writes in place of its resolved values: only then does a write of them that read the
    record before, and commits after, meet this delete as a conflict instead of leaving them behind."""
    from app.services.graph_db.arango.arango_http_provider import (
        _aql_remove_record_values,  # deferred: it imports this module
    )
    return _aql_remove_record_values(collection)


class ArangoEmptiesConnectors(EmptiesConnectors):
    """Mixed into ``ArangoHTTPProvider``."""

    _delete_page_size: ClassVar[int] = 1000
    _people_at_the_end: ClassVar[bool] = True      # each removal waits for the syncs that run

    async def _ready_notes(self) -> None:
        """Make the notes' collection when the first delete needs it (looked for once per process), so no start or migration has to run first."""
        if self.__dict__.get("_delete_notes_ready"):
            return
        if not await self.http_client.collection_exists(DELETE_NOTES, raise_on_error=True):
            await self.http_client.create_collection(DELETE_NOTES)
            # another process may have created it first
            if not await self.http_client.collection_exists(DELETE_NOTES, raise_on_error=True):
                raise RuntimeError("the collection for a connector delete's notes could not be created")
        await self.http_client.ensure_persistent_index(DELETE_NOTES, ["connectorId"])
        self.__dict__["_delete_notes_ready"] = True

    async def _read_notes(self, connector_id: str) -> list[dict[str, Any]]:
        """The connector's notes; the ids only of the labels to look at, as the others can be many."""
        await self._ready_notes()
        return await self.http_client.execute_aql(
            f"FOR h IN {DELETE_NOTES} FILTER h.connectorId == @connector_id "
            "RETURN {id: h._key, kind: h.kind, ids: STARTS_WITH(h.kind, @label) ? h.ids : []}",
            {"connector_id": connector_id, "label": LABEL},
        ) or []

    async def _write_notes(self, connector_id: str, org_id: str, notes: list[dict[str, Any]]) -> None:
        if notes:
            await self.http_client.execute_aql(
                f"FOR note IN @notes INSERT {{_key: note.id, orgId: @org_id, connectorId: @connector_id, kind: note.kind, ids: note.ids}} INTO {DELETE_NOTES}",
                {"connector_id": connector_id, "org_id": org_id, "notes": notes},
            )

    async def _drop_notes(self, connector_id: str, note_ids: list[str] | None = None) -> None:
        """Forget these notes, or all of them, a few per statement."""
        await self._ready_notes()
        dropped = _NOTES_PER_DELETE
        while dropped == _NOTES_PER_DELETE:
            dropped = len(await self.http_client.execute_aql(
                f"FOR h IN {DELETE_NOTES} FILTER h.connectorId == @connector_id FILTER @ids == null OR h._key IN @ids LIMIT @batch "
                f"REMOVE h IN {DELETE_NOTES} RETURN 1",
                {"connector_id": connector_id, "ids": note_ids, "batch": _NOTES_PER_DELETE},
            ) or [])

    async def _noted_ids(self, connector_id: str, kind: str) -> list[str]:
        """The ids of one kind that this delete and earlier calls of it noted."""
        rows = await self.http_client.execute_aql(
            f"FOR h IN {DELETE_NOTES} FILTER h.connectorId == @connector_id FILTER h.kind == @kind RETURN h.ids",
            {"connector_id": connector_id, "kind": kind}, batch_size=100,
        )
        return list(dict.fromkeys(i for ids in rows or [] for i in ids))

    async def _before_labels_go(self, collection: str, keys: list[str], emptied: Emptied) -> None:
        if len(emptied.label_copies) >= _LABEL_COPIES:
            await self._put_linked_labels_back(emptied, 1)
        docs = await self.http_client.execute_aql(
            "FOR key IN @keys LET doc = DOCUMENT(@@collection, key) FILTER doc != null RETURN UNSET(doc, '_id', '_rev')",
            {"@collection": collection, "keys": keys},
        )
        emptied.label_copies.append((collection, docs or []))

    async def _remove_people(self, org_id: str, ids: list[str]) -> None:
        """While no other transaction can write a record's links: an edge locks no node here, so a save that looked a person up has to
        end first, and one that begins later finds them gone. Not granted in time, the people stay for the janitor."""
        links_held = await self._begin_purge_transaction(read=[], write=[], exclusive=[CollectionNames.ENTITY_RELATIONS.value])
        try:
            await super()._remove_people(org_id, ids)
        finally:
            await self.rollback_transaction(links_held)

    async def _put_linked_labels_back(self, emptied: Emptied, oldest: int | None = None) -> None:
        """Write deleted labels (and people) back that a record was linked to meanwhile: an edge locks no node here, so the delete does not see the
        link of a transaction still open, nor that one the delete. Hence some pages later and from a copy. Their edges to other
        labels stay gone until a record that uses them is indexed."""
        for _ in range(oldest or len(emptied.label_copies)):
            collection, docs = emptied.label_copies[0]
            linked = await self.keys_with_edges(collection, [doc["_key"] for doc in docs], match=noted_links()[collection])
            if linked:
                await self.http_client.execute_aql(
                    "FOR doc IN @docs INSERT doc INTO @@collection OPTIONS { overwriteMode: 'ignore' }",
                    {"@collection": collection, "docs": [doc for doc in docs if doc["_key"] in linked]},
                )
            emptied.label_copies.popleft()

    async def _connector_page(self, collection: str, connector_id: str) -> list[dict[str, Any]]:
        return await self.http_client.execute_aql(
            "FOR n IN @@collection FILTER n.connectorId == @connector_id LIMIT @limit "
            "RETURN {ref: n._key, id: n._key, virtualRecordId: n.virtualRecordId}",
            {"@collection": collection, "connector_id": connector_id, "limit": self._delete_page_size},
        ) or []

    async def _labels_of(self, page: list[dict[str, Any]]) -> dict[str, list[str]]:
        links = label_links()
        ends = {(spec.collection, spec.direction) for keeping in links.values() for spec in keeping}
        found: dict[str, list[str]] = {}
        for edge_collection, direction in sorted(ends):
            # The direction is the label's: `in` is an edge from the record to it.
            record, label = ("_from", "_to") if direction == "in" else ("_to", "_from")
            for node_id in await self.http_client.execute_aql(
                f"FOR e IN @@edges FILTER e.{record} IN @ids RETURN DISTINCT e.{label}",
                {"@edges": edge_collection, "ids": [f"{RECORDS}/{row['id']}" for row in page]},
            ) or []:
                collection, _, key = node_id.partition("/")
                if collection in links:
                    found.setdefault(collection, []).append(key)
        return {collection: list(dict.fromkeys(keys)) for collection, keys in found.items()}

    async def _people_of(self, collection: str, ids: list[str], link: EdgeSpec, after: str) -> list[str]:
        """The next people after id ``after`` that the nodes name by ``link``, in order of id; one can be there more than once."""
        node, person = ("_from", "_to") if link.direction == "out" else ("_to", "_from")
        return await self.http_client.execute_aql(
            f"FOR e IN @@edges FILTER e.{node} IN @ids AND STARTS_WITH(e.{person}, @people) LET person = PARSE_IDENTIFIER(e.{person}).key "
            "FILTER person > @after SORT person LIMIT @limit RETURN person",
            {"@edges": link.collection, "ids": [f"{collection}/{i}" for i in ids], "people": f"{PEOPLE}/", "after": after, "limit": self._delete_page_size},
        ) or []

    async def _remove_page(self, collection: str, connector_id: str, page: list[dict[str, Any]], emptied: Emptied) -> int:
        keys = [row["id"] for row in page]
        node_ids = [f"{collection}/{key}" for key in keys]
        if collection == RECORDS:
            # First, while the edges still say where the records live: their link keys get a token and their link rows go.
            await self._ensure_link_collections()
            await self._again_on_conflict(lambda: self._link_hard_delete(keys, None))
            # Before the edges that lead to them: a stop in between leaves the rest to be found again.
            others: dict[str, list[str]] = {}
            for target in await self._collect_isoftype_targets_for_keys(None, keys):
                others.setdefault(target["collection"], []).append(target["key"])
            typed = await self._again_on_conflict(lambda: self._delete_type_docs_matching_record_keys(None, keys))
            for type_collection, type_keys in others.items():
                typed += await self._remove_keys(type_collection, type_keys)
            emptied.removed["deleted_isoftype_targets_count"] += typed
        if collection != CollectionNames.SYNC_POINTS.value:      # a sync point has no edge
            emptied.removed["deleted_edges_count"] += await self._clear_edges(node_ids)
        removed = await self._remove_keys(collection, keys)
        emptied.node_ids.extend(node_ids)
        return removed

    async def _remove_keys(self, collection: str, keys: list[str]) -> int:
        """Remove the documents of these keys, until none is left. Raises when one stays held by another writer."""
        removed = 0
        left = list(dict.fromkeys(keys))
        for attempt in range(CASCADE_ATTEMPTS):
            rows = await self.http_client.execute_aql(
                f"FOR key IN @keys REMOVE key IN @@collection OPTIONS {{ ignoreErrors: true }} {_written_with_a_removal(collection)} RETURN OLD._key",
                {"@collection": collection, "keys": left},
            )
            gone = [key for key in rows or [] if key]      # with something written beside it, a skipped document has a row too, without a key
            removed += len(gone)
            if len(gone) == len(left) or not (left := sorted(await self.get_existing_keys(collection, left))):
                return removed
            if attempt + 1 < CASCADE_ATTEMPTS:
                await cascade_backoff(attempt, base=CONNECTOR_DELETE_BASE_SECONDS)
        raise RuntimeError(f"{len(left)} document(s) of {collection} could not be removed")

    async def _clear_edges(self, node_ids: Iterable[str]) -> int:
        """Remove every edge that starts or ends at one of these nodes. Raises when one stays held by another writer."""
        ids = list(node_ids)
        everywhere = await self._node_edge_collections()
        removed = 0
        for start in range(0, len(ids), self._delete_page_size):
            collections = everywhere
            attempt = 0
            while collections:
                steps = "\n".join(
                    f"LET found{i} = UNION_DISTINCT((FOR x IN `{c}` FILTER x._from IN @ids LIMIT @slice RETURN x._key), "
                    f"(FOR x IN `{c}` FILTER x._to IN @ids LIMIT @slice RETURN x._key))\n"
                    f"LET gone{i} = (FOR k IN found{i} REMOVE k IN `{c}` OPTIONS {{ ignoreErrors: true }} RETURN OLD._key)"
                    for i, c in enumerate(collections)
                )
                rows = await self.http_client.execute_aql(
                    f"{steps}\nRETURN [{', '.join(f'[LENGTH(found{i}), LENGTH(gone{i})]' for i in range(len(collections)))}]",
                    {"ids": ids[start:start + self._delete_page_size], "slice": EDGES_PER_DELETE},
                )
                counts = rows[0] if rows else []
                gone = sum(n for _, n in counts)
                removed += gone
                # Again where there may be more, or where one was skipped: removed by a rival delete, or held by a writer.
                collections = [c for c, (found, n) in zip(collections, counts, strict=False) if found >= EDGES_PER_DELETE or n < found]
                if collections and not gone:
                    if attempt + 1 >= CASCADE_ATTEMPTS:
                        raise RuntimeError(f"edges in {collections} could not be removed")
                    await cascade_backoff(attempt, base=CONNECTOR_DELETE_BASE_SECONDS)
                    attempt += 1
        return removed

    async def _again_on_conflict(self, step: Callable[[], Awaitable[_T]]) -> _T:
        """Run a step that commits on its own, again while it loses a conflict to a writer: nothing of it landed."""
        attempt = 0
        while True:
            try:
                return await step()
            except Exception as e:
                if attempt + 1 >= CASCADE_ATTEMPTS or not self.is_write_conflict(e):
                    raise
                await cascade_backoff(attempt, base=CONNECTOR_DELETE_BASE_SECONDS)
                attempt += 1

    async def _empty_loose(self, connector_id: str, org_id: str) -> None:
        _, done = await self._again_on_conflict(lambda: self._delete_stage_states_by_connector_id(None, connector_id))
        if not done:
            raise RuntimeError("the stage states of the connector could not be removed")
        removed = _VALUES_PER_DELETE if await self.http_client.collection_exists(RECORD_VALUES, raise_on_error=True) else 0
        while removed == _VALUES_PER_DELETE:
            removed = len(await self._again_on_conflict(lambda: self.http_client.execute_aql(
                f"FOR rv IN {RECORD_VALUES} FILTER rv.orgId == @org_id AND rv.connectorId == @connector_id LIMIT @batch "
                f"REMOVE rv IN {RECORD_VALUES} RETURN 1",
                {"org_id": org_id, "connector_id": connector_id, "batch": _VALUES_PER_DELETE},
            )) or [])

    async def _loosen_app(self, connector_id: str, emptied: Emptied) -> None:
        """Take the app's edges: every directory user of a large source is linked to it."""
        emptied.removed["deleted_edges_count"] += await self._clear_edges([f"{CollectionNames.APPS.value}/{connector_id}"])
