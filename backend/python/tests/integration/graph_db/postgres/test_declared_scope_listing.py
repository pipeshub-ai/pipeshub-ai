"""The search listing names what the access check's declared arm admits, on PostgreSQL, whether kg or the walk answers.

The access check admits a record that belongs to a group at or below a live RECORD_GROUP_LEVEL group of its connector when the user is
granted that group or the walk from the App reaches it, with no inheritance edge to the record. The listing
(``get_accessible_virtual_record_ids``, ``get_accessible_virtual_record_copies``, ``record_filter_readable``) is where record rows and
search take their candidates from, so it must name those records too. Same world and cases as
``test_declared_scope_listing_real_backends.py`` (Neo4j and ArangoDB). Needs a migrated database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

import logging

import pytest

from app.services.graph_db.postgres.provider import PostgresGraphProvider

from .pg_support import new_org
from .test_kg_derivation import ctx, edge

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]

ADMITTED = ("r-in", "r-under", "r-reach")
REFUSED = ("r-out", "r-gone")


async def _load(p: PostgresGraphProvider, org: str) -> None:
    """u passes the gate of the record-level app1. ``dec`` is declared and granted to u, ``sub`` below it; ``reach`` is declared, granted to
    nobody, and the walk from the App reaches it (OPEN, inherits from the App). ``r-in``, ``r-under`` and ``r-reach`` belong to them, RESTRICTED
    and inheriting from nothing; ``r-out`` belongs to an ordinary group, ``r-gone`` to a group below a deleted one under ``dec``."""
    group = {"connectorId": "app1", "orgId": org, "groupType": "DRIVE", "connectorName": "DRIVE"}
    declared = {**group, "permissionModel": "RECORD_GROUP_LEVEL"}
    await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
    await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u1@example.com", "userId": "u1-uid"}], "users")
    await p.batch_upsert_nodes([
        {"_key": "dec", "groupName": "dec", "accessRule": "RESTRICTED", **declared},
        {"_key": "sub", "groupName": "sub", "accessRule": "RESTRICTED", **group},
        {"_key": "gone", "groupName": "gone", "accessRule": "RESTRICTED", "isDeleted": True, **group},
        {"_key": "past-gone", "groupName": "past-gone", "accessRule": "RESTRICTED", **group},
        {"_key": "reach", "groupName": "reach", "accessRule": "OPEN", **declared},
        {"_key": "plain", "groupName": "plain", "accessRule": "RESTRICTED", **group},
    ], "recordGroups")
    await p.batch_upsert_nodes([
        {"_key": r, "recordName": r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "externalRecordId": f"x-{r}",
         "accessRule": "RESTRICTED", "indexingStatus": "COMPLETED", "virtualRecordId": f"v-{r}", "isDeleted": False, "isInternal": False}
        for r in (*ADMITTED, *REFUSED)], "records")
    await p.batch_create_edges([edge("u1", "users", "app1", "apps", syncState="COMPLETED", lastSyncUpdate=1)], "userAppRelation")
    await p.batch_create_edges([edge("u1", "users", "dec", "recordGroups", type="USER", role="READER")], "permission")
    hierarchy = [("apps", "app1", "recordGroups", "dec"), ("recordGroups", "dec", "recordGroups", "sub"),
                 ("recordGroups", "dec", "recordGroups", "gone"), ("recordGroups", "gone", "recordGroups", "past-gone"),
                 ("apps", "app1", "recordGroups", "reach"), ("apps", "app1", "recordGroups", "plain"),
                 ("recordGroups", "dec", "records", "r-in"), ("recordGroups", "sub", "records", "r-under"),
                 ("recordGroups", "reach", "records", "r-reach"), ("recordGroups", "plain", "records", "r-out"),
                 ("recordGroups", "past-gone", "records", "r-gone")]
    await p.batch_create_edges([edge(f, fc, t, tc, relationshipType="PARENT_CHILD") for fc, f, tc, t in hierarchy], "nodeRelations")
    await p.batch_create_edges([edge("reach", "recordGroups", "app1", "apps")], "inheritPermissions")
    belongs = [("recordGroups", "dec", "apps", "app1"), ("recordGroups", "reach", "apps", "app1"), ("recordGroups", "plain", "apps", "app1"),
               ("records", "r-in", "recordGroups", "dec"), ("records", "r-under", "recordGroups", "sub"),
               ("records", "r-reach", "recordGroups", "reach"), ("records", "r-out", "recordGroups", "plain"),
               ("records", "r-gone", "recordGroups", "past-gone")]
    await p.batch_create_edges([edge(f, fc, t, tc) for fc, f, tc, t in belongs], "belongsTo")


@pytest.mark.parametrize("kg", ["0", "1"])
async def test_the_listing_names_every_record_the_declared_arm_admits(pg_db, monkeypatch, kg) -> None:
    monkeypatch.setenv("PG_KG_READ", kg)
    p, org = PostgresGraphProvider(logging.getLogger("declared-scope"), pg_db), new_org()
    with ctx(org):
        await _load(p, org)
        checked = await p.check_access("u1", org, node_ids=[*ADMITTED, *REFUSED])
        listed = {str(f): await p.get_accessible_virtual_record_ids("u1-uid", org, f, raise_on_error=True)
                  for f in (None, {"apps": ["app1"]})}
        copies = await p.get_accessible_virtual_record_copies("u1-uid", org)
        pinned = await p.get_accessible_virtual_record_ids("u1-uid", org, raise_on_error=True,
                                                           virtual_record_ids=[f"v-{r}" for r in (*ADMITTED, *REFUSED)])
        bounded, complete = await p.record_filter_readable("u1-uid", org, connector_ids=["app1"], filters=None, time_range=None, ceiling=50)
    assert set(checked.node_ids) == set(ADMITTED)
    for f, got in listed.items():
        assert got == {f"v-{r}": r for r in ADMITTED}, f
    assert copies == {f"v-{r}": (r,) for r in ADMITTED}
    assert set(pinned.values()) == set(ADMITTED)
    assert complete
    assert set(bounded) == {f"v-{r}" for r in ADMITTED}
