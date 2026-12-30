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


LINKS = {"none": (), "own": ("a",), "own_twice": ("a", "a"), "other": ("b",), "both": ("a", "b")}
STAMPS = {"absent": None, "empty": "", "own": "a", "other": "b"}


async def test_who_is_of_the_organisation_over_every_stamp_and_link(neo) -> None:
    org = {"a": ORG, "b": f"{P}ob", "": "", None: None}
    run = neo.client.execute_query
    await run("UNWIND $ids AS id CREATE (:Organization {id: id})", parameters={"ids": [org["a"], org["b"]]})
    apps = [(f"{P}app-{stamp}-{link}", stamp, link) for stamp in STAMPS for link in LINKS]
    for app_id, stamp, link in apps:
        await run("CREATE (a:App {id: $id}) SET a.orgId = $org WITH a UNWIND $links AS l MATCH (o:Organization {id: l}) "
                  "CREATE (o)-[:ORG_APP_RELATION]->(a)",
                  parameters={"id": app_id, "org": org[STAMPS[stamp]], "links": [org[x] for x in LINKS[link]]})

    def app_is_own(stamp: str, link: str) -> bool:
        return stamp == "own" or (stamp in ("absent", "empty") and set(LINKS[link]) == {"a"})

    rows = await run(f"MATCH (n:App) WHERE n.id STARTS WITH '{P}app-' RETURN n.id AS id, {cypher_app_in_org('n', '$org')} AS inside",
                     parameters={"org": ORG})
    assert {r["id"]: r["inside"] for r in rows} == {i: app_is_own(s, link) for i, s, link in apps}

    expected: dict[str, bool] = {}
    for label in ("Group", "Role", "Teams", "User"):
        for stamp in STAMPS:
            for app_id, app_stamp, link in [*apps, (f"{P}gone", None, None)]:
                node = f"{P}{label}-{stamp}-{app_id}"
                by_connector = label in ("Group", "Role") and stamp in ("absent", "empty") and link is not None and app_is_own(app_stamp, link)
                expected[node] = label != "User" and (stamp == "own" or by_connector)
                await run(f"CREATE (n:{label} {{id: $id, connectorId: $app}}) SET n.orgId = $org",
                          parameters={"id": node, "app": app_id, "org": org[STAMPS[stamp]]})
    inside = cypher_principal_of_org("n", "$org")
    ask = f"UNWIND $ids AS id MATCH (n:Group|Role|Teams|User {{id: id}}) RETURN n.id AS id, {inside} AS inside, NOT ({inside}) AS outside"
    rows = await run(ask, parameters={"ids": list(expected), "org": ORG})
    assert {r["id"]: (r["inside"], r["outside"]) for r in rows} == {k: (v, not v) for k, v in expected.items()}
    for nobody in (None, ""):
        rows = await run(ask, parameters={"ids": list(expected), "org": nobody})
        assert not any(r["inside"] for r in rows) and all(r["outside"] for r in rows)
