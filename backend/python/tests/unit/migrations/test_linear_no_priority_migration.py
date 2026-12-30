"""The run-once rewrite of Linear tickets stored with UNKNOWN for "No priority", against a stand-in graph provider.

Real stores: ``tests/integration/graph_db/test_record_query_real_backends.py`` (``test_linear_no_priority_*``).
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

import pytest

from app import connectors_main
from app.migrations import linear_no_priority_migration as m
from app.services.graph_db.conditions import EQ, Cond

LOG = logging.getLogger("test.linear_no_priority")


class Graph:
    """Apps, records and tickets in memory; ``update_nodes_if`` checks its conditions as the stores do."""

    def __init__(self, apps: list[dict], records: list[dict], tickets: dict[str, dict], *, fail_on: str | None = None,
                 org_edges: dict[str, list[str]] | None = None) -> None:
        self.apps, self.records, self.tickets, self.fail_on = apps, records, tickets, fail_on
        self.org_edges = org_edges or {}
        self.pages: list[dict[str, Any]] = []

    async def get_edges_to_node(self, node_id: str, collection: str, *, raise_on_error: bool = False) -> list[dict]:
        assert raise_on_error is True  # an unread link must never read as "no org"
        assert collection == "orgAppRelation"
        if self.fail_on == "edges":
            raise ConnectionError("store down")
        return [{"_from": f"organizations/{org}"} for org in self.org_edges.get(node_id.rsplit("/", 1)[-1], [])]

    async def get_documents_paginated(self, collection: str, *, limit: int, sort_field: str | None = None,
                                      after_key: str | None = None, raise_on_error: bool = False,
                                      filters: dict | None = None, return_fields: list | None = None, **_: object) -> list[dict]:
        assert raise_on_error is True  # an outage must never read as an empty page
        assert sort_field == "_key"
        if self.fail_on == collection:
            raise ConnectionError("store down")
        if collection == "apps":
            docs = self.apps
        else:
            assert collection == "records" and list(filters or {}) == ["connectorId", "recordType"]
            self.pages.append({"filters": dict(filters or {}), "after": after_key})
            docs = [r for r in self.records if all(r.get(k) == v for k, v in (filters or {}).items())]
        docs = sorted((d for d in docs if after_key is None or d["_key"] > after_key), key=lambda d: d["_key"])
        page = docs[:limit]
        return [{f: d.get(f) for f in return_fields} for d in page] if return_fields else page

    async def update_nodes_if(self, collection: str, updates_by_key: dict, conditions: list[Cond]) -> list[str]:
        assert collection == "tickets"
        if self.fail_on == "tickets":
            raise ConnectionError("store down")
        assert list(conditions) == [Cond("priority", EQ, "UNKNOWN")]
        written = []
        for key, updates in updates_by_key.items():
            doc = self.tickets.get(key)
            if doc is not None and doc.get("priority") == "UNKNOWN":
                for field, value in updates.items():
                    if value is None:
                        doc.pop(field, None)
                    else:
                        doc[field] = value
                written.append(key)
        return written


class Flags:
    def __init__(self, *, unreadable: bool = False, unwritable: bool = False, refused: bool = False) -> None:
        self.values: dict[str, Any] = {}
        self.unreadable, self.unwritable, self.refused = unreadable, unwritable, refused

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        if self.unreadable:
            raise ConnectionError("kv down")
        return self.values.get(key, default)

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        if self.unwritable:
            raise ConnectionError("kv down")
        if self.refused:
            return False  # a store that answers a failed write with False, not an error
        self.values[key] = value
        return True


def _world(n: int = 5) -> Graph:
    apps = [{"_key": "lin-1", "orgId": "o1", "type": "Linear"}, {"_key": "zen-1", "orgId": "o1", "type": "Zendesk"},
            {"_key": "lin-2", "orgId": "o2", "type": "LINEAR"}]
    records, tickets = [], {}
    for i in range(n):
        key = f"r{i:03d}"
        records.append({"_key": key, "connectorId": "lin-1", "recordType": "TICKET"})
        tickets[key] = {"priority": "UNKNOWN" if i % 2 == 0 else "HIGH"}
    records.append({"_key": "z1", "connectorId": "zen-1", "recordType": "TICKET"})
    tickets["z1"] = {"priority": "UNKNOWN"}
    records.append({"_key": "p1", "connectorId": "lin-2", "recordType": "PROJECT"})
    tickets["p1"] = {"priority": "UNKNOWN"}  # not a ticket record: never read
    records.append({"_key": "q1", "connectorId": "lin-2", "recordType": "TICKET"})
    tickets["q1"] = {"priority": "UNKNOWN"}
    return Graph(apps, records, tickets)


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "PAUSE_SECONDS", 0)


async def test_only_linear_tickets_holding_unknown_lose_it_and_the_run_is_marked_done() -> None:
    graph, flags = _world(), Flags()
    result = await m.run_linear_no_priority_rewrite(graph, flags, LOG)
    assert result == {"success": True, "cleared": 4}
    assert {k: d.get("priority") for k, d in graph.tickets.items()} == {
        "r000": None, "r001": "HIGH", "r002": None, "r003": "HIGH", "r004": None, "z1": "UNKNOWN", "p1": "UNKNOWN", "q1": None}
    assert flags.values[m.MIGRATION_FLAG_KEY]["done"] is True
    assert {p["filters"]["connectorId"] for p in graph.pages} == {"lin-1", "lin-2"}


async def test_a_marked_run_reads_nothing() -> None:
    graph, flags = _world(), Flags()
    flags.values[m.MIGRATION_FLAG_KEY] = {"done": True}
    assert await m.run_linear_no_priority_rewrite(graph, flags, LOG) == {"success": True, "cleared": 0, "skipped": True}
    assert graph.pages == []


async def test_pages_walk_every_ticket_in_key_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "PAGE", 2)
    graph = _world(5)
    assert (await m.run_linear_no_priority_rewrite(graph, Flags(), LOG))["cleared"] == 4
    lin1 = [p["after"] for p in graph.pages if p["filters"]["connectorId"] == "lin-1"]
    assert lin1 == [None, "r001", "r003"]


async def test_a_second_run_without_the_mark_changes_nothing() -> None:
    graph = _world()
    await m.run_linear_no_priority_rewrite(graph, Flags(), LOG)
    before = {k: dict(d) for k, d in graph.tickets.items()}
    assert (await m.run_linear_no_priority_rewrite(graph, Flags(), LOG))["cleared"] == 0
    assert graph.tickets == before


@pytest.mark.parametrize("collection", ["apps", "records", "tickets"])
async def test_a_store_outage_fails_the_run_without_the_mark(collection: str) -> None:
    graph, flags = _world(), Flags()
    graph.fail_on = collection
    result = await m.run_linear_no_priority_rewrite(graph, flags, LOG)
    assert result["success"] is False
    assert m.MIGRATION_FLAG_KEY not in flags.values


async def test_an_unreadable_mark_runs_the_rewrite_and_an_unwritable_one_leaves_it_pending() -> None:
    graph = _world()
    result = await m.run_linear_no_priority_rewrite(graph, Flags(unreadable=True, unwritable=True), LOG)
    assert result == {"success": False, "cleared": 4, "error": "flag_unwritten"}
    assert graph.tickets["r000"].get("priority") is None


async def test_a_refused_mark_write_leaves_the_run_pending() -> None:
    flags = Flags(refused=True)
    result = await m.run_linear_no_priority_rewrite(_world(), flags, LOG)
    assert result == {"success": False, "cleared": 4, "error": "flag_unwritten"}
    assert m.MIGRATION_FLAG_KEY not in flags.values


def _legacy_world(org_edges: dict[str, list[str]], fail_on: str | None = None) -> Graph:
    """A Linear app from before apps stored an orgId, so an earlier backfill that failed left it without one."""
    return Graph([{"_key": "lin-old", "type": "Linear"}], [{"_key": "t1", "connectorId": "lin-old", "recordType": "TICKET"}],
                 {"t1": {"priority": "UNKNOWN"}}, fail_on=fail_on, org_edges=org_edges)


async def test_a_legacy_app_without_an_org_id_is_rewritten_under_the_org_that_links_it() -> None:
    graph, flags = _legacy_world(org_edges={"lin-old": ["o1"]}), Flags()
    assert await m.run_linear_no_priority_rewrite(graph, flags, LOG) == {"success": True, "cleared": 1}
    assert graph.tickets["t1"].get("priority") is None
    assert flags.values[m.MIGRATION_FLAG_KEY]["done"] is True


async def test_an_unread_org_link_leaves_the_run_pending() -> None:
    graph, flags = _legacy_world(org_edges={"lin-old": ["o1"]}, fail_on="edges"), Flags()
    result = await m.run_linear_no_priority_rewrite(graph, flags, LOG)
    assert result["success"] is False
    assert graph.tickets["t1"]["priority"] == "UNKNOWN"
    assert m.MIGRATION_FLAG_KEY not in flags.values


@pytest.mark.parametrize("orgs", [[], ["o1", "o2"]])
async def test_an_app_no_single_org_links_is_nobodys_and_is_left_alone(orgs: list[str]) -> None:
    # No org lists, runs or reads such an app; the run still completes for every app that has an owner.
    graph, flags = _legacy_world(org_edges={"lin-old": orgs}), Flags()
    assert await m.run_linear_no_priority_rewrite(graph, flags, LOG) == {"success": True, "cleared": 0, "unowned": 1}
    assert graph.tickets["t1"]["priority"] == "UNKNOWN"
    assert flags.values[m.MIGRATION_FLAG_KEY]["done"] is True


async def test_the_start_up_call_never_raises() -> None:
    graph = _world()
    graph.fail_on = "apps"
    await m.run_linear_no_priority_rewrite_at_startup(graph, Flags(), LOG)


def test_the_service_starts_it_beside_itself_and_stops_it_when_it_ends() -> None:
    source = inspect.getsource(connectors_main)
    assert "app.state.linear_no_priority_task = spawn_detached(" in source
    assert '"linear_no_priority_task",\n' in source
