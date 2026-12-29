"""The statements that empty a connector on Neo4j; ``common/connector_delete.py`` holds their order and the reason for the steps.

Between two statements a node is named by its element id (a sync point need not have an ``id``). The server may give a deleted node's
element id to a new node, so every delete tests again that the node is still the one meant: its label and its condition.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import (
    collection_to_label,
    edge_collection_to_relationship,
)
from app.services.graph_db.common.cascade_retry import CONNECTOR_DELETE_BASE_SECONDS
from app.services.graph_db.common.connector_delete import (
    LABEL,
    RECORDS,
    EmptiesConnectors,
    cut_by_links,
    label_links,
)
from app.services.graph_db.common.orphan_nodes import PEOPLE
from app.services.graph_db.neo4j.link_keys import hard_delete_marks

if TYPE_CHECKING:
    from app.services.graph_db.common.connector_delete import Emptied
    from app.services.graph_db.conditions import EdgeSpec

# DETACH DELETE holds every touched node and link in the transaction's memory: a record takes its permission, hierarchy and entity links with it.
NODE_DELETE_BATCH_SIZE = 500
#: Links one delete takes with its nodes: about 40 MiB, where a 4 GB server allows one transaction 200 MiB and all of them together 400 MiB.
LINKS_PER_DELETE = 10_000
#: Finds the nodes of a collection that can name people (``PEOPLE_LINKS``).
_NAMING = {
    RECORDS: "UNWIND $ids AS id MATCH (n:Record {id: id})",
    CollectionNames.RECORD_GROUPS.value: "UNWIND $ids AS id MATCH (n:RecordGroup {id: id})",
    CollectionNames.GROUPS.value: "UNWIND $ids AS id MATCH (n:Group {id: id})",
    CollectionNames.ROLES.value: "UNWIND $ids AS id MATCH (n:Role {id: id})",
    CollectionNames.APPS.value: "UNWIND $ids AS id MATCH (n:App {id: id})",
}
#: Ids a connector's delete must still know when the nodes are gone, kept while its batches run. Deleted with the connector.
DELETE_NOTE_LABEL = "ConnectorDeleteHandle"
_OF_CONNECTOR = "n.connectorId = $connector_id"
# What goes into the text of a statement below is a label or type of the fixed mapping in ``constants/neo4j.py``, or a condition written in
# this package; every value is a parameter. That is what each ``nosemgrep`` stands for.


class Neo4jEmptiesConnectors(EmptiesConnectors):
    """Mixed into ``Neo4jProvider``."""

    _delete_page_size: ClassVar[int] = 5000

    async def _read_notes(self, connector_id: str) -> list[dict[str, Any]]:
        """The connector's notes; the ids only of the labels to look at, as the others can be many."""
        rows = await self.client.execute_query(
            # nosemgrep: pipeshub-cypher-fstring
            f"MATCH (h:{DELETE_NOTE_LABEL} {{connectorId: $connector_id}}) "
            "RETURN h.id AS id, h.kind AS kind, CASE WHEN h.kind STARTS WITH $label THEN h.ids ELSE [] END AS ids",
            parameters={"connector_id": connector_id, "label": LABEL},
        )
        return [dict(row) for row in rows or []]

    async def _write_notes(self, connector_id: str, org_id: str, notes: list[dict[str, Any]]) -> None:
        if notes:
            await self.client.execute_query(
                # nosemgrep: pipeshub-cypher-fstring
                f"UNWIND $notes AS note CREATE (h:{DELETE_NOTE_LABEL} {{connectorId: $connector_id, orgId: $org_id}}) SET h += note",
                parameters={"connector_id": connector_id, "org_id": org_id, "notes": notes},
            )

    async def _drop_notes(self, connector_id: str, note_ids: list[str] | None = None) -> None:
        """Forget these notes, or all of them, a few per transaction: a connector can have thousands."""
        await self.client.execute_query(
            # nosemgrep: pipeshub-cypher-fstring
            f"MATCH (h:{DELETE_NOTE_LABEL} {{connectorId: $connector_id}}) WHERE $ids IS NULL OR h.id IN $ids "
            "CALL (h) { DELETE h } IN TRANSACTIONS OF 100 ROWS",
            parameters={"connector_id": connector_id, "ids": note_ids},
        )

    async def _connector_page(self, collection: str, connector_id: str) -> list[dict[str, Any]]:
        return await self._page_where(collection_to_label(collection), _OF_CONNECTOR, {"connector_id": connector_id})

    async def _page_where(self, label: str, condition: str, parameters: dict[str, Any]) -> list[dict[str, Any]]:
        """Some nodes that meet ``condition`` (on ``n``), each with how many links it has (read from the node, not by following them)."""
        rows = await self.client.execute_query(
            # nosemgrep: pipeshub-cypher-fstring
            f"""
            MATCH (n:{label}) WHERE {condition}
            WITH n LIMIT $limit
            RETURN elementId(n) AS ref, n.id AS id, n.virtualRecordId AS virtualRecordId, COUNT {{ (n)--() }} AS links
            """,
            parameters={**parameters, "limit": self._delete_page_size},
        )
        return list(rows or [])

    async def _labels_of(self, page: list[dict[str, Any]]) -> dict[str, list[str]]:
        links = label_links()
        collections = {collection_to_label(collection): collection for collection in links}
        types = sorted({edge_collection_to_relationship(spec.collection) for keeping in links.values() for spec in keeping})
        rows = await self.client.execute_query(
            # nosemgrep: pipeshub-cypher-fstring
            f"""
            MATCH (n:{collection_to_label(RECORDS)})-[:{"|".join(types)}]-(d)
            WHERE elementId(n) IN $refs
            WITH DISTINCT d
            UNWIND [l IN labels(d) WHERE l IN $labels] AS label
            RETURN label, collect(d.id) AS ids
            """,
            parameters={"refs": [row["ref"] for row in page], "labels": list(collections)},
        )
        return {collections[row["label"]]: row["ids"] for row in rows or []}

    async def _people_of(self, collection: str, ids: list[str], link: EdgeSpec, after: str) -> list[str]:
        """The next people after id ``after`` that the nodes name by ``link``, in order of id; one can be there more than once."""
        rows = await self.client.execute_query(
            _NAMING[collection] + "-[r:ENTITYRELATIONS|PERMISSION|USER_APP_RELATION]-(p:Person) "
            "WHERE type(r) = $type AND p.id > $after RETURN p.id AS id ORDER BY id LIMIT $limit",
            parameters={"ids": ids, "type": edge_collection_to_relationship(link.collection), "after": after, "limit": self._delete_page_size},
        )
        return [row["id"] for row in rows or []]

    async def _remove_page(self, collection: str, connector_id: str, page: list[dict[str, Any]], emptied: Emptied) -> int:
        label = collection_to_label(collection)
        parameters = {"connector_id": connector_id}
        if collection != RECORDS:
            return await self._remove_where(label, _OF_CONNECTOR, parameters, page)
        # With its type nodes in one statement, by the link and by the id, so no stop leaves one behind that nothing names. The keys the
        # records live at get their token in it too, or what other connectors' records link by them is never looked at again.
        same_id, candidates = self._cypher_type_nodes_by_id("n.id")
        # nosemgrep: pipeshub-cypher-fstring
        rows = await self._remove_rows(label, _OF_CONNECTOR, parameters, page, f"""
            WITH collect(n) AS link_records
            {hard_delete_marks("link_records")}
            UNWIND link_records AS n
            OPTIONAL MATCH (n)-[:IS_OF_TYPE]->(t)
            WITH n, collect(t) AS linked
            {same_id}
            UNWIND linked + [{candidates}] AS candidate
            WITH n, collect(DISTINCT candidate) AS types
            WITH n, types, size(types) AS typed
            FOREACH (t IN types | DETACH DELETE t)
            DETACH DELETE n
            RETURN count(n) AS deleted_count, sum(typed) AS typed
            """)
        emptied.removed["deleted_isoftype_targets_count"] += sum(row.get("typed") or 0 for row in rows)
        return sum(row["deleted_count"] for row in rows)

    async def _remove_where(self, label: str, condition: str, parameters: dict[str, Any], page: list[dict[str, Any]]) -> int:
        """Delete the nodes of ``page`` that still meet ``condition``, with their links."""
        rows = await self._remove_rows(label, condition, parameters, page, "DETACH DELETE n RETURN count(n) AS deleted_count")
        return sum(row["deleted_count"] for row in rows)

    async def _remove_rows(
        self, label: str, condition: str, parameters: dict[str, Any], page: list[dict[str, Any]], delete: str,
    ) -> list[dict[str, Any]]:
        node = f"(n:{label}) WHERE elementId(n) IN $refs AND {condition}"
        out: list[dict[str, Any]] = []
        for batch in cut_by_links(page, nodes=NODE_DELETE_BATCH_SIZE, links=LINKS_PER_DELETE):
            refs = [row["ref"] for row in batch]
            if batch[0]["links"] > LINKS_PER_DELETE:
                await self._unlink(node, {**parameters, "refs": refs})
            await self._delete_in_halves(
                # nosemgrep: pipeshub-cypher-fstring
                f"MATCH {node} {delete}", refs, out, name="refs", node=node, parameters=parameters, backoff_base=CONNECTOR_DELETE_BASE_SECONDS,
            )
        return out

    async def _delete_where(self, label: str, condition: str, parameters: dict[str, Any]) -> int:
        """Delete every ``label`` node that meets ``condition`` (on ``n``) with its links, in transactions of bounded size."""
        total = 0
        while page := await self._page_where(label, condition, parameters):
            removed = await self._remove_where(label, condition, parameters, page)
            total += removed
            if len(page) < self._delete_page_size:
                break
            if not removed and await self._stays(page, lambda: self._page_where(label, condition, parameters)):
                raise RuntimeError(f"{len(page)} {label} nodes could not be removed")
        return total

    async def _unlink(self, node: str, parameters: dict[str, Any], other: str = "") -> None:
        """Remove every link of what ``node`` matches as ``n`` (to ``other``, a node pattern's inside, if given), ``LINKS_PER_DELETE`` per
        transaction, but the few to the keys a record lives at: the statement that removes the record marks those keys."""
        while True:
            rows = await self.client.execute_query(
                # nosemgrep: pipeshub-cypher-fstring
                f"""
                MATCH {node}
                MATCH (n)-[r:!LIVES_AT]-({other})
                WITH DISTINCT r LIMIT $links
                DELETE r
                RETURN count(r) AS deleted
                """,
                parameters={**parameters, "links": LINKS_PER_DELETE},
            )
            if not rows or rows[0]["deleted"] < LINKS_PER_DELETE:
                return

    async def _empty_loose(self, connector_id: str, org_id: str) -> None:
        _, done = await self._delete_stage_states_by_connector_id(None, connector_id)
        if not done:
            raise RuntimeError("the stage states of the connector could not be removed")

    async def _loosen_app(self, connector_id: str, emptied: Emptied) -> None:
        """Take the links of an app that has more than one transaction holds: every directory user of a large source is linked to it. Of any
        other app only those of people who are no users: with a user's, an owner could not call a delete again that fails after this."""
        node, parameters = f"(n:{collection_to_label(CollectionNames.APPS.value)}) WHERE n.id = $connector_id", {"connector_id": connector_id}
        # nosemgrep: pipeshub-cypher-fstring
        rows = await self.client.execute_query(f"MATCH {node} RETURN COUNT {{ (n)--() }} AS links", parameters=parameters)
        if rows and rows[0]["links"] > LINKS_PER_DELETE:
            await self._unlink(node, parameters)
        else:
            await self._unlink(node, parameters, f":{collection_to_label(PEOPLE)}")
