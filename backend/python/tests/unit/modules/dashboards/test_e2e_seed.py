"""The seed of the dashboards journeys (deployment/e2e/seed_dashboards.py): what it writes is what the graph's own schema
takes, its dashboard is one the contract takes, and its two people must read different numbers. Without this a mistake in
it shows only after a stack was built and started."""

from __future__ import annotations

import datetime as dt
import importlib
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.permission_sync_gate import gated
from app.connectors.sources.localKB.api.models import KnowledgeBaseListItem
from app.modules.dashboards.contract import check_draft
from app.schema.node_validator import NodeSchemaValidator

E2E = str(Path(__file__).resolve().parents[6] / "deployment" / "e2e")
sys.path.insert(0, E2E)
seed = importlib.import_module("seed_dashboards")
sys.path.remove(E2E)

NAMES = seed.Names("org-1")
PEOPLE = {"admin": "node-admin", "member": "node-member"}
ACCOUNTS = {"admin": "account-admin", "member": "account-member"}


class Graph:
    """Takes what the providers take, by the validator they use."""

    def __init__(self) -> None:
        self.nodes: dict[str, list[dict[str, Any]]] = {}
        self.edges: dict[str, list[dict[str, Any]]] = {}
        self._schema = NodeSchemaValidator()

    async def batch_upsert_nodes(self, nodes: list[dict[str, Any]], collection: str) -> None:
        for node in nodes:
            self._schema.validate_node(collection, node)
        self.nodes.setdefault(collection, []).extend(nodes)

    async def batch_upsert_records(self, records: list[Any]) -> None:
        await self.batch_upsert_nodes([r.to_arango_base_record() for r in records], C.RECORDS.value)
        await self.batch_upsert_nodes([r.to_arango_record() for r in records], C.TICKETS.value)

    async def batch_create_edges(self, edges: list[dict[str, Any]], collection: str) -> None:
        for edge in edges:
            self._schema.validate_edge(collection, edge)
        self.edges.setdefault(collection, []).extend(edges)

    async def batch_create_entity_relations(self, edges: list[dict[str, Any]]) -> None:
        await self.batch_create_edges(edges, C.ENTITY_RELATIONS.value)

    async def backfill_role_carriers(self, _org: str, _app: str) -> bool:
        return True


async def test_the_graph_takes_what_it_writes() -> None:
    graph, tickets = Graph(), seed.table()
    await seed.write(graph, NAMES, PEOPLE, ACCOUNTS, tickets)
    assert len(graph.nodes[C.RECORDS.value]) == len(tickets) == 30
    known = {n.get("id") or n.get("_key") for nodes in graph.nodes.values() for n in nodes} | set(PEOPLE.values()) | {"org-1"}
    ends = {end for edges in graph.edges.values() for e in edges for end in (e.get("from_id"), e.get("to_id")) if end}
    assert ends <= known
    readers = {(e["from_id"], e["to_id"]) for e in graph.edges[C.PERMISSION.value]}
    below = {(e["to_id"], e["from_id"]) for e in graph.edges[C.NODE_RELATIONS.value] if e["to_collection"] == C.RECORDS.value}
    assert below == {(e["from_id"], e["to_id"]) for e in graph.edges[C.INHERIT_PERMISSIONS.value]}, "each inherits from its parent"
    assert (PEOPLE["admin"], NAMES.project) not in readers
    assert (PEOPLE["member"], NAMES.project) in readers


def test_a_source_has_an_id_as_a_real_one_has() -> None:
    # Node refuses a chat's turn that names a collection by anything but a UUID.
    ids = [NAMES.source(hidden=hidden) for hidden in (False, True)]
    assert [str(uuid.UUID(i)) for i in ids] == ids
    assert len({*ids, seed.Names("org-2").source(hidden=False)}) == 3


async def test_its_collection_is_one_the_list_of_collections_can_show() -> None:
    # The list is refused whole when one of its items lacks what every collection has, and the agent builder with it.
    graph = Graph()
    await seed.write(graph, NAMES, PEOPLE, ACCOUNTS, seed.table())
    [collection] = [app for app in graph.nodes[C.APPS.value] if app["type"] == Connectors.KNOWLEDGE_BASE.value]
    KnowledgeBaseListItem.model_validate(collection)
    owners = [e["from_id"] for e in graph.edges[C.PERMISSION.value] if e["to_id"] == collection["id"] and e["role"] == "OWNER"]
    assert (collection["createdBy"], owners) == (ACCOUNTS["admin"], [PEOPLE["admin"]])


async def test_the_connector_service_leaves_its_sources_as_they_are() -> None:
    # A company-wide source without ``accessLimit`` gets one from the connector service minutes later; the journeys' numbers
    # then turn to 0 in the middle of a run.
    graph = Graph()
    await seed.write(graph, NAMES, PEOPLE, ACCOUNTS, seed.table())
    limited = [app for app in graph.nodes[C.APPS.value] if gated(app)]
    # The one it concerns is written with the setting already, so there is nothing to change.
    assert [(app["id"], app["accessLimit"], app["createdBy"]) for app in limited] == [
        (NAMES.source(hidden=True), "CREATOR", ACCOUNTS["member"])]


async def test_it_closes_the_store_before_it_prints(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # A client left open warns as the process ends, on the stream the lane reads the seed's one line from.
    steps: list[str] = []

    class Store:
        async def disconnect(self) -> None:
            steps.append("closed")

    class Services:
        async def graph_provider(self) -> Store:
            return Store()

    async def run(*_: object) -> str:
        steps.append("ran")
        return '{"definition": {}}'

    monkeypatch.setattr(seed, "HarnessServices", Services)
    monkeypatch.setattr(seed, "run", run)
    monkeypatch.setattr(seed.logging, "disable", lambda _level: None)
    await seed.main("seed", "org-1", "a", "m")
    assert steps == ["ran", "closed"]
    assert capsys.readouterr().out.splitlines()[-1] == '{"definition": {}}'


def test_its_dashboard_is_one_a_person_can_save() -> None:
    check_draft(seed.definition(NAMES), issued=frozenset())


@pytest.mark.parametrize("today", [dt.date(2026, 1, 1), dt.date(2026, 3, 31), dt.date(2026, 12, 27), dt.date(2028, 2, 29)])
def test_the_two_read_different_numbers_on_any_day(today: dt.date) -> None:
    tickets = [seed.Ticket(n, today) for n in range(seed.TICKETS)]
    admin, member = (seed.expected(tickets, who) for who in ("admin", "member"))
    for part in ("all", "mine", "points", "byPriority", "byMonth", "myTitles", "underOneTicket", "inOneProject"):
        assert admin[part] != member[part], part
    assert admin["mine"] and member["mine"]
    assert admin["underOneTicket"] is None
    # The trap: tickets that are the admin's, late, and in the project they cannot open.
    assert any(t.hidden and t.overdue and t.assignee == "admin" for t in tickets)
    assert not any(seed.HIDDEN in title for title in admin["myTitles"])
