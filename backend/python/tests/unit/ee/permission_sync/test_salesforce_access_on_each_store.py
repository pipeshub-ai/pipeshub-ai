# Copyright (c) 2026 PipesHub Inc.
# Licensed under the PipesHub Enterprise License. See the LICENSE file in this
# ee folder. Free for development, testing and evaluation. Production use needs
# a PipesHub licence key.

"""Who holds access already keeps it while Salesforce syncs break, whichever graph store it is read from.

The stores do not hand out a stored grant in one shape. Here the class of each store reads it, over a driver that answers
from the grants in memory.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.neo4j import collection_to_label
from app.core.org_context import OrgContext, bind
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.support.trash_store import TrashStore
from tests.unit.connectors.sources.test_salesforce_field_security import (
    PRODUCT,
    _linked,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL, TASK
from tests.unit.ee.permission_sync.test_salesforce_access_follows_source import (
    ANA,
    BO,
    BOTH,
    BREAKS,
    CY,
    DOWN,
    HERS,
    _Org,
    _World,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

USERS, GROUPS, RECORDS = "users", "recordGroups", "records"
ENDS = ("_from", "_to")
# What the access step reads of stored grants, and the last one, whose answer differs most from store to store.
READS = ("get_record_group_grantees", "get_user_granted_records", "get_edges_from_node_with_target_name", "get_edges_to_node")


class _Grants:
    """The grants in memory, as rows for a driver."""

    def __init__(self, store: TrashStore) -> None:
        self.graph = store._s

    def at(self, end: str, node: str) -> list[tuple[dict[str, Any], str, str]]:
        """The grants with this node at ``end``: what each says, and the collection and the key of its other end."""
        other = ENDS[1 - ENDS.index(end)]
        return [({name: value for name, value in edge.items() if name not in ENDS}, *edge[other].split("/"))
                for edge in self.graph.edges.get("permission", []) if edge[end] == node]

    def holders(self, groups: list[str]) -> list[tuple[str, list[str]]]:
        found = [(row["externalGroupId"], sorted({key for _, kind, key in self.at("_to", f"{GROUPS}/{group}") if kind == USERS}))
                 for group, row in self.graph.collections[GROUPS].items() if row["externalGroupId"] in groups]
        return [(group, held) for group, held in found if held]

    def records_of(self, user: str) -> list[tuple[str, str, str]]:
        rows = self.graph.collections[RECORDS]
        return [(key, rows[key]["externalRecordId"], rows[key]["recordType"])
                for _, kind, key in self.at("_from", f"{USERS}/{user}") if kind == RECORDS]


def _neo4j(grants: _Grants) -> Neo4jProvider:
    async def execute_query(query: str, parameters: dict[str, Any], **_: object) -> list[dict[str, Any]]:
        if "group_ids" in parameters:
            return [{"externalGroupId": group, "holders": held} for group, held in grants.holders(parameters["group_ids"])]
        if "user_id" in parameters:
            return [{"id": key, "externalRecordId": ext, "recordType": kind}
                    for key, ext, kind in grants.records_of(parameters["user_id"])]
        key = parameters["key"]
        if "from_labels" in query:
            return [{"r": said, "from_id": other, "from_labels": [collection_to_label(kind)], "to_id": key,
                     "to_labels": [collection_to_label(GROUPS)]} for said, kind, other in grants.at("_to", f"{GROUPS}/{key}")]
        return [{"r": said, "target_labels": [collection_to_label(kind)], "target_id": other, "target_name": None}
                for said, kind, other in grants.at("_from", f"{USERS}/{key}")]

    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = SimpleNamespace(execute_query=execute_query)
    return provider


def _arango(grants: _Grants) -> ArangoHTTPProvider:
    async def execute_aql(query: str, bind_vars: dict[str, Any], **_: object) -> list[dict[str, Any]]:
        if "group_ids" in bind_vars:
            return [{"externalGroupId": group, "holders": held} for group, held in grants.holders(bind_vars["group_ids"])]
        if "user" in bind_vars:
            return [{"id": key, "externalRecordId": ext, "recordType": kind}
                    for key, ext, kind in grants.records_of(bind_vars["user"].partition("/")[2])]
        node, end = bind_vars["node_id"], "_to" if "edge._to == @node_id" in query else "_from"
        return [{**said, end: node, ENDS[1 - ENDS.index(end)]: f"{kind}/{other}"} for said, kind, other in grants.at(end, node)]

    provider = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
    provider.http_client = SimpleNamespace(execute_aql=execute_aql)
    return provider


def _postgres(grants: _Grants) -> PostgresGraphProvider:
    async def fetch(sql: str, _org: str, *args: object) -> list[dict[str, Any]]:
        asked = sql.partition("graph.")[2].partition(" ")[0]
        if asked == "get_record_group_grantees":
            return [{"ext": group, "holders": held} for group, held in grants.holders(args[1])]
        if asked == "get_user_granted_records":
            return [{"id": key, "ext": ext, "rtype": kind} for key, ext, kind in grants.records_of(args[0])]
        if asked == "get_edges_to_node":
            return [{"fc": kind, "fi": other, "doc": said} for said, kind, other in grants.at("_to", f"{args[1]}/{args[2]}")]
        assert asked == "get_edges_from_node_with_target_name"
        return [{"doc": said, "to_coll": kind, "to_id": other, "name": other}
                for said, kind, other in grants.at("_from", f"{args[1]}/{args[2]}")]

    async def run(work: Callable[[object], Any], **_: object) -> list[dict[str, Any]]:
        return await work(SimpleNamespace(fetch=fetch))
    return PostgresGraphProvider(logging.getLogger("test"), MagicMock(run=AsyncMock(side_effect=run)))


@pytest.fixture(params=[_neo4j, _arango, _postgres], ids=["neo4j", "arango", "postgres"])
def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    def read_by_its_class(name: str) -> Callable[..., Any]:
        async def read(store: TrashStore, *args: object, **kwargs: object) -> list[dict[str, Any]] | dict[str, list[str]]:
            provider: IGraphDBProvider = request.param(_Grants(store))
            return await getattr(provider, name)(*args, **kwargs)
        return read

    monkeypatch.setattr(TrashStore, "filter_linked_record_ids", _linked, raising=False)
    for name in READS:
        monkeypatch.setattr(TrashStore, name, read_by_its_class(name), raising=False)
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        yield _World()


STORIES = ["the sync stops", "the products get no answer", "the allowance ends"]


@pytest.mark.parametrize(("breaks", "readers"), zip(BREAKS, [BOTH, BOTH, {*BOTH, "cy"}], strict=True), ids=STORIES)
async def test_products_stay_with_who_reads_them(world: _World, breaks: Callable[[_Org], object], readers: set[str]) -> None:
    """Cy is new. The allowance ends only after the products and their readers were read."""
    await world.sync()
    world.org.join(CY)
    for _ in range(2):
        breaks(world.org)
        await world.broken_sync(Exception)
        assert world.opens(PRODUCT) == readers


@pytest.mark.parametrize("sharing", [("Read", "Private"), ("Private", "Read")], ids=["become private", "are opened"])
@pytest.mark.parametrize("breaks", BREAKS[:2], ids=STORIES[:2])
async def test_so_do_products_whose_sharing_default_changes(
    world: _World, breaks: Callable[[_Org], object], sharing: tuple[str, str],
) -> None:
    world.org.sharing["Product2"], after = sharing
    await world.sync()
    assert world.opens(PRODUCT) == BOTH

    world.org.sharing["Product2"] = after
    world.org.join(CY)
    for _ in range(2):
        breaks(world.org)
        await world.broken_sync(Exception)
        assert world.opens(PRODUCT) == BOTH


async def test_who_reads_products_as_one_of_the_organization_keeps_them(world: _World) -> None:
    """As an old version left it."""
    await world.sync()
    everybody = Permission(entity_type=EntityType.ORG, type=PermissionType.READ)
    await world.trash.processor.on_new_record_groups([(world.connector._product_record_group(), [everybody])])
    for _ in range(2):
        BREAKS[1](world.org)
        await world.broken_sync(Exception)
        assert world.opens(PRODUCT) == BOTH


async def test_who_gets_no_answer_keeps_what_they_hold(world: _World) -> None:
    world.org.sharing["Product2"] = "Private"
    await world.sync()
    world.org.no_answer = {BO: DOWN}
    world.org.closed(ANA, DEAL)
    await world.sync()

    assert world.opens(DEAL) == {"bo"}
    assert world.opens(TASK) == world.opens(PRODUCT) == BOTH


async def test_who_lost_access_loses_it_in_a_sync_that_stops_too(world: _World) -> None:
    await world.sync()
    world.org.closed(BO, DEAL, TASK)
    BREAKS[0](world.org)
    await world.broken_sync(Exception)

    assert world.opens(DEAL) == world.opens(TASK) == HERS
