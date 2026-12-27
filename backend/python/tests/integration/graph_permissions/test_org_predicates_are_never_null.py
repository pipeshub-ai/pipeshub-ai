"""Every organisation predicate of ``org_scope`` reads true or false on Neo4j, never null.

Cypher compares a missing property to null, and ``NOT null`` is null: a walk that negates a predicate (``WHEN NOT <in org> THEN
null``) would let a node that stores no ``orgId`` through. Each predicate is therefore checked negated against nodes that store no
organisation, an empty one, and another one: the negation must read true.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.common.org_scope import (
    cypher_agent_in_org,
    cypher_app_in_org,
    cypher_group_or_role_of_org,
    cypher_principal_of_org,
    cypher_team_of_org,
    cypher_user_in_org,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

P = "dup-np-"
ORG = f"{P}oa"

# (label, predicate builder, extra properties); each node is created three times: no orgId, orgId "" and orgId of another org.
CASES = [
    ("User", cypher_user_in_org, {}),
    ("Teams", cypher_team_of_org, {}),
    ("Group", cypher_group_or_role_of_org, {"connectorId": f"{P}no-app"}),
    ("Role", cypher_group_or_role_of_org, {"connectorId": f"{P}no-app"}),
    ("Teams", cypher_principal_of_org, {}),
    ("App", cypher_app_in_org, {}),
    ("Agent", cypher_agent_in_org, {"createdBy": f"{P}no-user"}),
]
ORGS = {"absent": None, "empty": "", "other": f"{P}ob"}


@pytest.fixture
async def neo(neo4j_provider) -> AsyncIterator:
    async def drop() -> None:
        await neo4j_provider.client.execute_query(f"MATCH (n) WHERE n.id STARTS WITH '{P}' DETACH DELETE n")
    await drop()
    yield neo4j_provider
    await drop()


@pytest.mark.parametrize("org_case", list(ORGS))
@pytest.mark.parametrize(("label", "pred", "extra"), CASES, ids=[f"{c[0]}-{c[1].__name__}" for c in CASES])
async def test_a_node_outside_the_org_reads_false_not_null(neo, label: str, pred, extra: dict, org_case: str) -> None:
    node_id = f"{P}{label.lower()}-{org_case}"
    props = {"id": node_id, **extra}
    if ORGS[org_case] is not None:
        props["orgId"] = ORGS[org_case]
    await neo.client.execute_query(f"CREATE (n:{label}) SET n = $props", parameters={"props": props})
    rows = await neo.client.execute_query(
        f"MATCH (n:{label} {{id: $id}}) RETURN {pred('n', '$org')} AS inside, NOT {pred('n', '$org')} AS outside",
        parameters={"id": node_id, "org": ORG})
    assert [(r["inside"], r["outside"]) for r in rows] == [(False, True)]
