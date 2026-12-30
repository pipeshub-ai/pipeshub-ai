"""One scenario for ``get_linked_records`` against a real graph store, shared by the Neo4j, ArangoDB and PostgreSQL tests.

An issue and its project link each other both ways, as the Linear connector writes them: the issue to its project, and
the project to each of its issues. The issue also blocks the project, and links to a second issue. Each neighbour comes
back once per relation type, with or without a date bound, and the limit counts distinct rows.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.config.constants.arangodb import CollectionNames, RecordRelations
from app.models.entities import DealRecord, RecordGroupType, RecordType
from tests.integration.graph_db.test_record_organizations_real_backends import _base

RECORDS = CollectionNames.RECORDS.value
LINKED_TO, BLOCKS = RecordRelations.LINKED_TO.value, RecordRelations.BLOCKS.value


def _edge(org: str, source: str, target: str, relation: str) -> dict[str, Any]:
    return {
        "_from": f"{RECORDS}/{org}-{source}", "_to": f"{RECORDS}/{org}-{target}", "relationshipType": relation,
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceColumn": "", "targetColumn": "",
        "childTableName": "", "parentTableName": "", "constraintName": "",
    }


async def seed(provider: Any, org: str) -> None:  # noqa: ANN401
    await provider.batch_upsert_records([
        DealRecord(record_name=key, record_type=RecordType.DEAL, record_group_type=RecordGroupType.DEAL,
                   external_record_group_id="team-1", **_base(org, key, "rg"))
        for key in ("issue", "project", "other")
    ])
    await provider.batch_upsert_node_relations([
        _edge(org, "issue", "project", LINKED_TO),
        _edge(org, "project", "issue", LINKED_TO),
        _edge(org, "issue", "project", BLOCKS),
        _edge(org, "issue", "other", LINKED_TO),
    ])


async def run_scenario(provider: Any, org: str) -> None:  # noqa: ANN401
    await seed(provider, org)

    async def everyone_may_read(_user: str, _org: str, *, node_ids: Any = (), **_kw: Any) -> SimpleNamespace:  # noqa: ANN401
        return SimpleNamespace(node_ids=set(node_ids))

    provider.check_access = everyone_may_read
    try:
        relations = [LINKED_TO, BLOCKS]
        rows = await provider.get_linked_records(f"{org}-issue", org, "user", relations, limit=10)
        got = sorted((r["id"], r["relationshipType"]) for r in rows)
        assert got == [(f"{org}-other", LINKED_TO), (f"{org}-project", BLOCKS), (f"{org}-project", LINKED_TO)], got
        assert {r["name"] for r in rows} == {"other", "project"}, rows
        assert {r.get("connectorId") for r in rows} == {f"{org}-conn"}, "each row names its record's app (the link rule reads it)"

        # A date bound takes the store's dated statement, which must hold the same rule.
        dated = await provider.get_linked_records(f"{org}-issue", org, "user", relations, limit=10, created_at={"gte": 0})
        got = sorted((r["id"], r["relationshipType"]) for r in dated)
        assert got == [(f"{org}-other", LINKED_TO), (f"{org}-project", BLOCKS), (f"{org}-project", LINKED_TO)], got

        back = await provider.get_linked_records(f"{org}-project", org, "user", relations, limit=10)
        got = sorted((r["id"], r["relationshipType"]) for r in back)
        assert got == [(f"{org}-issue", BLOCKS), (f"{org}-issue", LINKED_TO)], got

        capped = await provider.get_linked_records(f"{org}-project", org, "user", [LINKED_TO], limit=2)
        got = [(r["id"], r["relationshipType"]) for r in capped]
        assert got == [(f"{org}-issue", LINKED_TO)], got
    finally:
        del provider.check_access
