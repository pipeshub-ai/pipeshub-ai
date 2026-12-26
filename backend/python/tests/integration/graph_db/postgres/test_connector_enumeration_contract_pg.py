"""The connector search scope on PostgreSQL equals the same independent walk the Neo4j and ArangoDB contract uses
(tests/integration/graph_db/test_connector_enumeration_contract.py), on the same generated worlds.

PostgreSQL's ``get_accessible_virtual_record_ids`` is unchanged by the bounded Neo4j walk; this pins that the three providers
answer one question with one answer. Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db.test_connector_enumeration_contract import (
    SEEDS,
    build_world,
)

from .test_access import APP, World
from .test_access import w as w

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_search_scope_equals_an_independent_walk(w: World, seed: int) -> None:
    world = build_world(seed, group_roots=True, shared=False, below_deleted=False)
    await w.nodes("users", {"_key": "ctr", "userId": "uid-ctr"})
    await w.nodes("groups", {"_key": "g", "connectorId": APP})
    await w.member("ctr", "g")
    await w.edge("permission", ("users", "ctr"), ("apps", APP), type="USER", role="READER")  # the connector's gate: what it holds is then read record by record
    for coll, key, props in world.nodes:
        if coll == "records":
            await w.nodes("records", {"_key": key, "connectorId": APP, "recordName": key, "origin": "CONNECTOR", "recordType": "FILE",
                                      "isDeleted": props["isDeleted"], "indexingStatus": props["indexingStatus"],
                                      **({"virtualRecordId": props["virtualRecordId"]} if "virtualRecordId" in props else {})})
        elif coll == "recordGroups":
            await w.nodes("recordGroups", {"_key": key, "connectorId": APP})
            await w.child(("apps", APP), ("recordGroups", key), inherits=False)
    for coll, (fc, fk), (tc, tk), _props in world.edges:
        if coll == "inheritPermissions":
            await w.child((tc, tk), (fc, fk))  # PARENT_CHILD and the inheritance edge, as a connector writes them
        elif fc == "users" and tc == "groups":
            continue  # the user's membership of the group was written above
        elif fc == "users":
            await w.edge("permission", ("users", "ctr"), (tc, tk), type="USER", role="READER")
        elif fc == "groups":
            await w.edge("permission", ("groups", "g"), (tc, tk), type="GROUP", role="READER")
    got = await w.p.get_accessible_virtual_record_ids("uid-ctr", w.org)
    want = world.expected()
    assert got == want, f"seed {seed}: missing {sorted(set(want) - set(got))}, extra {sorted(set(got) - set(want))}"
