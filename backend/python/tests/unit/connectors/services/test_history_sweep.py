"""The history sweep: one leader, every org that holds a history (a gone org too), bounded pages, failures isolated."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.connectors.services import history_sweep
from app.connectors.services.history_sweep import MAX_PAGES_PER_ORG, HistorySweeper
from app.core.org_context import current_org_id, peek
from app.services.graph_db.record_history import PURGE_PAGE

if TYPE_CHECKING:
    import pytest


class Lock:
    def __init__(self, leader: bool = True) -> None:
        self.leader = leader
        self.released = 0

    async def try_acquire(self) -> bool:
        return self.leader

    async def release(self) -> None:
        self.released += 1


class Graph:
    def __init__(self, orphans: dict[str, int], failing: frozenset[str] = frozenset()) -> None:
        self.orphans = dict(orphans)
        self.failing = failing
        self.listed: list[tuple[str, int]] = []

    async def list_history_orgs(self, *, after: str, limit: int) -> list[str]:
        assert peek() is not None and peek().kind == "system"
        self.listed.append((after, limit))
        return [o for o in sorted(self.orphans) if o > after][:limit]

    async def sweep_record_histories(self, org_id: str, *, limit: int) -> int:
        assert current_org_id() == org_id
        if org_id in self.failing:
            raise RuntimeError("store down")
        n = min(limit, self.orphans[org_id])
        self.orphans[org_id] -= n
        return n


def _sweeper(graph: Graph, lock: Lock) -> HistorySweeper:
    return HistorySweeper(logger=logging.getLogger("t"), graph_provider=graph, lock=lock)


async def test_every_listed_org_is_swept_page_by_page() -> None:
    graph, lock = Graph({"a": PURGE_PAGE + 3, "b": 0}), Lock()
    out = await _sweeper(graph, lock).tick()
    assert out == {"orgs": 2, "orphans": PURGE_PAGE + 3, "failed": 0}
    assert graph.orphans == {"a": 0, "b": 0} and lock.released == 1


async def test_a_tick_stops_at_its_page_bound() -> None:
    graph = Graph({"a": PURGE_PAGE * (MAX_PAGES_PER_ORG + 2)})
    out = await _sweeper(graph, Lock()).tick()
    assert out["orphans"] == PURGE_PAGE * MAX_PAGES_PER_ORG and graph.orphans["a"] == PURGE_PAGE * 2


async def test_one_org_failing_leaves_the_others_swept() -> None:
    graph = Graph({"a": 2, "b": 3}, failing=frozenset({"a"}))
    out = await _sweeper(graph, Lock()).tick()
    assert out == {"orgs": 2, "orphans": 3, "failed": 1}


async def test_orgs_are_listed_in_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(history_sweep, "ORG_PAGE", 2)
    graph = Graph({f"o{i}": 0 for i in range(5)})
    assert (await _sweeper(graph, Lock()).tick())["orgs"] == 5
    assert graph.listed == [("", 2), ("o1", 2), ("o3", 2)]


async def test_a_follower_does_nothing() -> None:
    graph, lock = Graph({"a": 1}), Lock(leader=False)
    assert await _sweeper(graph, lock).tick() == {"not_leader": 1}
    assert graph.orphans == {"a": 1} and graph.listed == [] and lock.released == 0


class GraphWithNoOrgDocuments(Graph):
    """A full provider surface: every org and app document is gone, as after an org's own document was deleted first."""

    async def get_document(self, document_key: str, collection: str, *_: object, **__: object) -> None:
        return None

    async def get_nodes_by_filters(self, *_: object, **__: object) -> list:
        return []


async def test_an_org_whose_org_document_is_gone_is_still_swept() -> None:
    """A history goes only when its record is gone: a missing org or app document is no reason to skip an org (or to remove
    its histories), and the org's orphans must still go."""
    graph = GraphWithNoOrgDocuments({"gone-org": 3})
    out = await _sweeper(graph, Lock()).tick()
    assert out == {"orgs": 1, "orphans": 3, "failed": 0} and graph.orphans == {"gone-org": 0}
