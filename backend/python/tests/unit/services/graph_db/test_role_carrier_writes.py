"""How the edge writers note the roles a record type carries (``docs/record-query.md``, "Role carriers"): the note is
made before the edges whatever the transaction, and two writers of one connector never lose each other's pairs.
tests/integration/graph_db/test_record_query_real_backends.py runs the same on servers."""
from __future__ import annotations

import asyncio
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

PREFIX = "roleCarrier:"


def _edge(record: str, edge_type: str) -> dict[str, Any]:
    return {"from_id": record, "to_id": "u1", "from_collection": "records", "to_collection": "users",
            "edgeType": edge_type, "createdAtTimestamp": 1}


class _Store:
    """A connector node and the records pointing at it, as the two writers' statements read and write them. A
    statement that reads the node and writes it later yields in between, so another writer's statement runs there."""

    def __init__(self) -> None:
        self.app: dict[str, Any] = {"id": "app"}
        self.records = {"r1": "TICKET", "r2": "TICKET"}
        self.statements: list[str] = []

    def pairs(self) -> set[str]:
        stored = {k[len(PREFIX):] for k in self.app if k.startswith(PREFIX)}
        return stored | set(self.app.get("roleCarriers") or [])

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None,
                            **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        parameters = parameters or {}
        self.statements.append(query)
        if "DELETE old" in query:
            return []
        if "MERGE (from)" in query:
            return [{"created": len(parameters["edges"])}]
        pairs = sorted({f"{self.records[p['rid']]}:{p['edge']}" for p in parameters.get("probes", [])})
        if "SET a += n.props" in query:  # adds the properties it names: nothing it read is written back
            for note in parameters["notes"]:
                self.app.update(note["props"])
            return []
        if "SET a.roleCarriers = coalesce(a.roleCarriers, []) + added" in query:  # reads the list, then writes it back
            read = list(self.app.get("roleCarriers") or [])
            added = [c for c in pairs if c not in read]
            await asyncio.sleep(0)  # the other writer's statement runs between the read and the write
            if added:
                self.app["roleCarriers"] = [*read, *added]  # what it read, not what is there now
            return []
        if "p.rid" in query:  # the read of what is new
            added = [c for c in pairs if f"{PREFIX}{c}" not in self.app]
            await asyncio.sleep(0)
            return [{"app": "app", "added": added}] if added else []
        raise AssertionError(query)


def _provider(store: _Store) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = store.execute_query
    return p


async def test_two_writers_of_one_connector_keep_each_others_pairs() -> None:
    store = _Store()
    p = _provider(store)
    await asyncio.gather(
        p.batch_create_entity_relations([_edge("r1", "ASSIGNED_TO")]),
        p.batch_create_entity_relations([_edge("r2", "REPORTED_BY")]),
        p.batch_create_entity_relations([_edge("r1", "CREATED_BY")]),
    )
    assert store.pairs() == {"TICKET:ASSIGNED_TO", "TICKET:REPORTED_BY", "TICKET:CREATED_BY"}


async def test_a_pair_already_noted_writes_nothing_to_the_connector() -> None:
    store = _Store()
    p = _provider(store)
    await p.batch_create_entity_relations([_edge("r1", "ASSIGNED_TO")])
    store.statements.clear()
    await asyncio.gather(*[p.batch_create_entity_relations([_edge("r1", "ASSIGNED_TO")]) for _ in range(5)])
    # An ordinary batch reads the connector's pairs and never locks the node.
    assert not any("SET a" in s for s in store.statements)


@pytest.mark.parametrize("transaction", [None, "txn-1"], ids=["on-its-own", "in-a-transaction"])
async def test_the_note_is_made_before_the_edges_are_written(transaction: str | None) -> None:
    # Where NEO4J_EXPLICIT_TRANSACTIONS is false every statement commits on its own, and a stop between the edges and the
    # note would leave an edge whose pair is missing for good.
    store = _Store()
    p = _provider(store)
    await p.batch_create_entity_relations([_edge("r1", "ASSIGNED_TO")], transaction)
    first_edge = next(i for i, s in enumerate(store.statements) if "MERGE (from)" in s)
    last_note = max(i for i, s in enumerate(store.statements) if re.search(r"p\.rid|n\.props|roleCarriers", s))
    assert last_note < first_edge
    assert store.pairs() == {"TICKET:ASSIGNED_TO"}


async def test_replace_notes_before_the_statement_that_deletes_and_writes() -> None:
    store = _Store()
    p = _provider(store)
    await p.replace_record_entity_relations("r1", ["users"], "INFERRED", [{
        "_from": "records/r1", "_to": "users/u1", "edgeType": "ASSIGNED_TO", "origin": "INFERRED",
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }])
    assert "DELETE old" in store.statements[-1] and "DELETE old" not in "".join(store.statements[:-1])
    assert store.pairs() == {"TICKET:ASSIGNED_TO"}
