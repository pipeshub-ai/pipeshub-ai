# ruff: noqa: ANN401 - the provider fixtures are Neo4j and ArangoDB providers, one test body for both
"""The permission stamp graph's subtree walk on a real Neo4j and a real ArangoDB: the records under a changed root (the root itself when it is
a record), reached through hierarchy edges only, of the root's organisation only, with their virtual record ids. The scope rewrite stamps
the record index documents of exactly these records, so a record missing here keeps a stale stamp, and a record of another organisation or
reached through a link would be stamped from someone else's structure. PostgreSQL has no stamp graph
(`tests/unit/services/permissions/test_scope_fields_graph_capability.py`).

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD (tests/integration/graph_db/README.md).
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.permissions.errors import ViewerScopesUnavailable
from app.services.permissions.ports import SUBTREE_DEPTH
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("permission-subtree-it")
RECORDS, GROUPS, RELATIONS = CollectionNames.RECORDS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.NODE_RELATIONS.value


@pytest.fixture(params=["neo4j", "arango"])
async def provider(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")      # a hand-built graph, not the payloads the application writes
    try:
        graph = (await connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                 else await connect_arango(logger, "permission_subtree_it"))
    except pytest.skip.Exception:
        raise
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield graph
    await graph.disconnect()


class World:
    def __init__(self) -> None:
        tag = uuid.uuid4().hex[:8]
        self.org, self.other_org, self.conn = f"st-org-{tag}", f"st-other-{tag}", f"st-conn-{tag}"
        self.key = lambda name: f"st-{name}-{tag}"
        self.records: list[str] = []
        self.groups: list[str] = []

    def record(self, name: str, org: str | None = None) -> dict[str, Any]:
        key = self.key(name)
        self.records.append(key)
        return {"_key": key, "orgId": org or self.org, "connectorId": self.conn, "recordName": name, "recordType": "FILE",
                "externalRecordId": f"ext-{key}", "origin": "CONNECTOR", "virtualRecordId": f"vr-{key}", "isDeleted": False,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1}

    def group(self, name: str) -> dict[str, Any]:
        key = self.key(name)
        self.groups.append(key)
        return {"_key": key, "orgId": self.org, "connectorId": self.conn, "groupName": name, "externalGroupId": f"ext-{key}",
                "groupType": "DRIVE", "connectorName": "DRIVE", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}

    def edge(self, parent: str, child: str, kind: str, *, parent_is_group: bool = False) -> dict[str, Any]:
        return {"from_collection": GROUPS if parent_is_group else RECORDS, "from_id": self.key(parent), "to_collection": RECORDS,
                "to_id": self.key(child), "relationshipType": kind}

    async def purge(self, provider: Any) -> None:
        await provider.delete_nodes_and_edges(self.records, RECORDS)
        await provider.delete_nodes_and_edges(self.groups, GROUPS)


async def _seed(provider: Any, world: World) -> None:
    """drive → folder → doc → reply, folder → attachment; folder links to an outside page (not a hierarchy edge); the drive also lists a
    record of another organisation (never reached)."""
    await provider.batch_upsert_nodes([world.group("drive")], GROUPS)
    await provider.batch_upsert_nodes([world.record(n) for n in ("folder", "doc", "reply", "attachment", "outside")]
                                      + [world.record("foreign", world.other_org)], RECORDS)
    await provider.batch_create_edges([
        world.edge("drive", "folder", "PARENT_CHILD", parent_is_group=True),
        world.edge("drive", "foreign", "PARENT_CHILD", parent_is_group=True),
        world.edge("folder", "doc", "PARENT_CHILD"),
        world.edge("doc", "reply", "PARENT_CHILD"),
        world.edge("folder", "attachment", "ATTACHMENT"),
        world.edge("folder", "outside", "LINKED_TO"),
    ], RELATIONS)


async def test_the_subtree_is_the_hierarchy_below_the_root_in_its_organisation(provider: Any) -> None:
    world = World()
    await _seed(provider, world)
    try:
        stamps = provider.permission_stamp_graph()
        under_drive = sorted(world.key(n) for n in ("folder", "doc", "reply", "attachment"))
        assert await stamps.subtree_records(world.org, [world.key("drive")]) == under_drive
        assert await stamps.subtree_vrids(world.org, [world.key("drive")]) == sorted(f"vr-{k}" for k in under_drive)
        # a record root is in its own subtree; two roots overlapping give each record once
        assert await stamps.subtree_records(world.org, [world.key("doc"), world.key("folder")]) == under_drive
        assert await stamps.subtree_records(world.org, [world.key("doc")]) == sorted([world.key("doc"), world.key("reply")])
        records, vrids = await stamps.subtree(world.org, [world.key("doc")])
        assert (records, vrids) == (sorted([world.key("doc"), world.key("reply")]), sorted([f"vr-{world.key('doc')}", f"vr-{world.key('reply')}"]))
        # another organisation's id is no root, and an unknown one is nothing
        assert await stamps.subtree_records(world.other_org, [world.key("drive")]) == []
        assert await stamps.subtree_records(world.org, [world.key("missing")]) == []
        assert await stamps.subtree_records(world.org, []) == []
    finally:
        await world.purge(provider)


async def test_a_subtree_deeper_than_the_walk_is_refused_not_cut(provider: Any) -> None:
    world = World()
    chain = [f"n{i}" for i in range(SUBTREE_DEPTH + 2)]
    await provider.batch_upsert_nodes([world.record(n) for n in chain], RECORDS)
    await provider.batch_create_edges([world.edge(a, b, "PARENT_CHILD") for a, b in zip(chain, chain[1:])], RELATIONS)
    try:
        with pytest.raises(ViewerScopesUnavailable):
            await provider.permission_stamp_graph().subtree_records(world.org, [world.key(chain[0])])
    finally:
        await world.purge(provider)
