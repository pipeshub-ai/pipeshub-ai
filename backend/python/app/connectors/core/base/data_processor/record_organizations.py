"""Links from a record to the CRM account it belongs to (KG-13, slice 3a).

A CRM connector files an account's deals, cases and tasks in the account's
record group, and links that group to the account's external organisation
(``dealOf``). This module writes the record -> organisation
``entityRelations`` edge (``FOR_ACCOUNT``, origin INFERRED), so the
organisation is an entity reached from its records like a person is.

Only an organisation of the record's own org is linked: an external
organisation carries the org it belongs to as ``parentOrgId``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from app.config.constants.arangodb import CollectionNames, EntityOrigin, EntityRelations
from app.connectors.core.base.data_processor.record_people import is_programming_error
from app.models.entities import RecordType
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from logging import Logger

    from app.connectors.core.base.data_store.data_store import TransactionStore
    from app.models.entities import Record

# Record types a CRM files under an account. By record type, not record group
# type: a record read back from the graph does not carry the latter.
ACCOUNT_RECORD_TYPES = frozenset({RecordType.DEAL, RecordType.CASE, RecordType.TASK})


class OrganizationStore(Protocol):
    async def get_record_group_organization(self, record_group_id: str, org_id: str) -> str | None: ...
    async def replace_record_entity_relations(
        self, record_id: str, to_collections: list[str], origin: str, edges: list[dict],
    ) -> None: ...


def _account_edge(record_id: str, organization_id: str, connector_id: str) -> dict:
    now = get_epoch_timestamp_in_ms()
    return {
        "_from": f"{CollectionNames.RECORDS.value}/{record_id}",
        "_to": f"{CollectionNames.ORGS.value}/{organization_id}",
        "edgeType": EntityRelations.FOR_ACCOUNT.value,
        "origin": EntityOrigin.INFERRED.value,
        "source": connector_id,
        "createdAtTimestamp": now,
        "updatedAtTimestamp": now,
    }


async def link_record_organization(
    record: Record,
    store: OrganizationStore,
    logger: Logger,
    must_propagate: Callable[[Exception], bool] | None = None,
) -> int:
    """Replace ``record``'s account edge with the account its group belongs
    to now. Returns the number of edges written (0 or 1).

    A failed lookup or write leaves the existing edge alone; a failed write is logged,
    not raised, since ``FOR_ACCOUNT`` is a new edge type an older pod's schema
    can reject during a rolling deploy (as in ``record_people``). Failures
    ``must_propagate`` names (a conflict the caller retries, a failure that
    ended its transaction) are raised instead."""
    propagate = must_propagate or (lambda _exc: False)
    if record.record_type not in ACCOUNT_RECORD_TYPES or not record.record_group_id:
        return 0
    try:
        organization_id = await store.get_record_group_organization(record.record_group_id, record.org_id)
    except Exception as exc:
        if propagate(exc) or is_programming_error(exc):
            raise
        logger.warning("Account lookup failed for record %s: %s", record.id, exc)
        return 0
    edges = [_account_edge(record.id, organization_id, record.connector_id)] if organization_id else []
    try:
        # One replace, so a failed write keeps the old edge. Only INFERRED:
        # extraction's links to organisations the record names are its own to replace.
        await store.replace_record_entity_relations(
            record.id, [CollectionNames.ORGS.value], EntityOrigin.INFERRED.value, edges,
        )
    except Exception as exc:
        if propagate(exc) or is_programming_error(exc):
            raise
        logger.warning("Record %s: account edge not replaced: %s", record.id, exc)
        return 0
    return len(edges)


# Records linked anew in one transaction: on Neo4j and ArangoDB each is a call of its own, and Neo4j ends a transaction
# after two minutes.
_MOVED_AT_ONCE = 3000


async def move_group_records(
    store: TransactionStore, organizations: Mapping[str, str], connector_id: str, from_ids: Iterable[str], logger: Logger,
) -> int:
    """Link the records of the groups of ``organizations`` (group -> its account organisation now) whose account edge goes
    to one of ``from_ids`` to their group's instead: a record is otherwise linked only when it is written. Those beyond
    ``_MOVED_AT_ONCE`` keep their edge until then. Returns how many were linked. A failed read or write is raised, for
    the caller's transaction to end with."""
    linked: set[str] = set()
    for from_id in from_ids:
        for edge in await store.get_edges_to_node(
            f"{CollectionNames.ORGS.value}/{from_id}", CollectionNames.ENTITY_RELATIONS.value, raise_on_error=True,
        ):
            if edge.get("edgeType") == EntityRelations.FOR_ACCOUNT.value:
                linked.add(edge.get("from_id") or str(edge["_from"]).split("/", 1)[-1])
    if not linked:
        return 0
    rows = await store.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "id", sorted(linked), ["id", "recordGroupId"], raise_on_error=True,
    )
    edges = {
        record_id: [_account_edge(record_id, organizations[row["recordGroupId"]], connector_id)]
        for row in rows
        if row.get("recordGroupId") in organizations and (record_id := row.get("id") or row.get("_key"))
    }
    if len(edges) > _MOVED_AT_ONCE:
        logger.warning(
            "%d record(s) stay linked to the former organization of their account until they are written again",
            len(edges) - _MOVED_AT_ONCE,
        )
        edges = dict(list(edges.items())[:_MOVED_AT_ONCE])
    if edges:
        await store.replace_records_entity_relations(edges, [CollectionNames.ORGS.value], EntityOrigin.INFERRED.value)
    return len(edges)
